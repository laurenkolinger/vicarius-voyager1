"""
Module:  src/time_point_result.py
Purpose: One result file per time point (one survey of one transect) that
         Voyager 1 was asked to build, so a reader can tell three built from
         four asked without reading a console. The file says built, refused
         or failed, at which stage (preparation, extraction, build), why, and
         which run wrote it. "built" is written the moment the time point's
         own build is proven (step 1's check finds its chunk in the saved
         project, or the launcher reads the chunk from the project's files
         with the registry at complete), never on an exit code alone, and
         nothing later in the same run writes over it.
Inputs:  the time point's processing folder, its registry row, what step 0
         left in frames/<short id>/, step 1's exit code and the saved psx.
Outputs: <folder>/results/<short id>.json (schema voyager1_time_point_result,
         version 2), written in one rename. <folder> is a folder the run owns:
         the processing folder it prepared for the time point, or, for a time
         point skipped or refused before any folder was prepared, the run's
         own record folder (inprocess/run_*/).

The contract (also in README.md, section "The result of each time point"):

    schema            "voyager1_time_point_result"
    schema_version    2
    short_id          the time point, such as BTY_T2_2024_pbl; the file name
    outcome           "built", "refused" or "failed"
    stage             where the outcome was decided: "preparation",
                      "extraction" or "build"
    reason            "" for built (unless its registry write failed),
                      otherwise one sentence
    reason_code       a stable code beside the sentence, such as
                      "recording_in_parts", or ""
    written_at        ISO 8601 with the -04:00 offset
    run               {"id": the caller's VOYAGER1_RUN_ID, else the run
                       folder's own id, "started_at": ISO 8601 with offset}
    setup_run_id      the --run-id the Voyager 1 setup page passed, or ""
    run_folder        the run record folder name (inprocess/run_*), or ""
    code_commit       the full commit the run used, or ""
    code_dirty        true when the module folder had unsaved changes, false,
                      or null when unknown
    code_gpu_mask     (a result step 1 writes) the Metashape gpu_mask the
                      build used, bit i for Metashape's device i, or null
    code_gpu_cards    (with code_gpu_mask) the nvidia-smi card numbers that
                      mask enables, matched by PCI bus, or null
    processing_folder the absolute path of the time point's processing folder
    extraction        {status: ok|refused|failed|not_run, frames: int,
                       frame_record: path or null}
    build             {status: ok|failed|not_run, exit_code: int or null,
                       psx: path or null, chunk_in_project: bool or null,
                       step1_status: the registry's step 1 word for the time
                       point as Voyager 1 last wrote or read it ("running"
                       from step 1's proof until the end of the step 1 call,
                       then "complete", or "failed" when that end failed),
                       registry_pending: true while a proven build waits for
                       its registry write at the end of the call (the
                       registry may then read running or complete),
                       proven_by: "step1", "launcher" or null,
                       gap_fill: what step 1's gap fill of this run did, or
                       null when it did not run in this run (see
                       gap_fill_record); optional, so version 2 holds}
    continuation      only in a result of a continuation (--continue-project):
                      {project: the .psx the time point was added to,
                       before_record: the driver's before_manifest.json,
                       saved_copies: {path in the project: the driver's saved
                       copy of it, the way back after a cut save}}; optional,
                      so version 2 holds

The order step 1 keeps: the proof writes built with step1_status "running"
and registry_pending true; at the end of the call each time point's registry
row is written first and its result second, so a process ended at any point
leaves the result either agreeing with the registry or naming the registry
write as pending, and never "complete" ahead of the registry.

A reader counts a time point as built only when a file of the run it started
(run.id equal to the id it passed, and neither run.started_at nor written_at
earlier than the start time it passed) reads, names the same short id as its
file name and says built. A file of another run is stale and a file that does
not read is unreadable: both are named apart and never counted. summarize()
is that reader.

Runs under Metashape's Python 3.9 and the system Python; standard library only.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import tempfile
import zipfile
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional
from xml.etree import ElementTree

import gap_fill

import damaged_files

SCHEMA = "voyager1_time_point_result"
SCHEMA_VERSION = 2
CONTINUATION_KEY = "continuation"
# The code facts step 1 adds for the cards its build used (step1.GPU_USED); optional result fields, so the
# schema stays 2 and every reader that does not know them reads the result as before.
GPU_MASK_KEY = "gpu_mask"
GPU_CARDS_KEY = "gpu_cards"
CONTINUATION_FIELDS = ("project", "before_record", "saved_copies")
MAX_SAVED_COPIES = 8                      # a continuation saves four; more is not one
MAX_PATH_CHARS = 4096
RESULTS_FOLDER = "results"
RESULT_SUFFIX = ".json"
# Step 1's record of a time point's gap fill, beside its result: <short id>.gap_fill.json.
GAP_FILL_SUFFIX = ".gap_fill.json"
GAP_FILL_SCHEMA = "voyager1_gap_fill"
GAP_FILL_SCHEMA_VERSION = 1
GAP_FILL_ENDINGS = (gap_fill.ENDED_DONE, gap_fill.ENDED_TIME_LIMIT, gap_fill.ENDED_NO_PROGRESS)
# Bounds a gap fill record's numbers must keep: photos in a chunk, seconds in a round.
MAX_GAP_FILL_COUNT = 10 ** 7
MAX_GAP_FILL_SECONDS = 10 ** 7
MAX_PHOTO_NAME_CHARS = 200
OUTCOMES = ("built", "refused", "failed")
STAGES = ("preparation", "extraction", "build")
EXTRACTION_STATUSES = ("ok", "refused", "failed", "not_run")
BUILD_STATUSES = ("ok", "failed", "not_run")
PROOFS = ("step1", "launcher", None)
AST = datetime.timezone(datetime.timedelta(hours=-4))
# A short id as the registry writes it: SITE_T#_YYYYtoken, such as BTY_T2_2024_pbl.
SHORT_ID = re.compile(r"^[A-Z][A-Z0-9]{1,9}_T[0-9]{1,2}_[0-9]{4}[A-Za-z0-9_]{1,20}\Z")
# A run id: the driver's batch and turn joined, or a run folder's name.
RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}\Z")
REASON_CODE = re.compile(r"^\[([a-z][a-z0-9_]{0,40})\]\s*")
FRAME_SUFFIXES = (".jpg", ".jpeg", ".tif", ".tiff")
FRAME_RECORD_SUFFIX = ".frame_record.json"
# The registry note step 0 writes for a time point it would not start, and for one that failed.
REFUSED_NOTE = "step 0 could not start:"
FAILED_NOTE = "step 0 failed:"
NOTE_SEPARATOR = "; "
STEP1_COMPLETE = "complete"
STEP1_RUNNING = "running"
STEP1_FAILED = "failed"
PROJECT_ZIP = "project.zip"
DOC_XML = "doc.xml"
PROJECT_JSON = "project.json"
# The caller's run id, and the one variable that carries the run's facts to step 1's process.
RUN_ID_ENV = "VOYAGER1_RUN_ID"
CONTEXT_ENV = "VOYAGER1_RESULT_CONTEXT"
# A saved project's chunk list is a few kilobytes; one far larger is not a project index.
MAX_DOC_BYTES = 8 * 1024 * 1024
MAX_CHUNK_KEY_DIGITS = 9
MAX_REASON_CHARS = 600
MAX_RESULT_BYTES = 64 * 1024
MAX_CONTEXT_CHARS = 8 * 1024
MAX_PROJECT_JSON_BYTES = 256 * 1024


class ResultError(ValueError):
    """A result that cannot be built, written or read; the message is one sentence naming what and where."""


def _sentence(text: str) -> str:
    """`text` on one line, capped, ending with one full stop."""
    flat = " ".join(str(text).split()).rstrip(".")
    if len(flat) > MAX_REASON_CHARS:
        flat = flat[:MAX_REASON_CHARS - 3].rstrip() + "..."
    return flat + "." if flat else ""


def check_short_id(short_id) -> str:
    """The short id itself when it is one; ResultError otherwise (it becomes a file name)."""
    if not isinstance(short_id, str) or not SHORT_ID.match(short_id):
        raise ResultError(_sentence(f"{str(short_id)[:60]!r} is not a time point's short id, so no result is written"))
    return short_id


def result_path(folder, short_id: str) -> Path:
    """<folder>/results/<short id>.json."""
    return Path(folder) / RESULTS_FOLDER / f"{check_short_id(short_id)}{RESULT_SUFFIX}"


def now_ast() -> str:
    """The time now in Atlantic Standard Time, ISO 8601 with its offset."""
    return datetime.datetime.now(AST).isoformat(timespec="seconds")


def aware_time(text) -> Optional[datetime.datetime]:
    """The datetime of an ISO 8601 text that carries its offset, else None (no offset is no time)."""
    if not isinstance(text, str) or len(text) > 64:
        return None
    try:
        when = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    return when if when.utcoffset() is not None else None


def as_ast_text(text) -> str:
    """An ISO 8601 time as a person reads it, "YYYY-MM-DD HH:MM AST"; any other text unchanged."""
    when = aware_time(text)
    return when.astimezone(AST).strftime("%Y-%m-%d %H:%M AST") if when else str(text)


def _two_times(first: datetime.datetime, second: datetime.datetime) -> tuple:
    """Two times as a person reads them side by side: to the minute, or to the second when they share a minute.

    Example:
        05:00:12 and 05:00:30 read "2026-12-31 05:00:12 AST" and
        "2026-12-31 05:00:30 AST"; 04:41:12 and 05:00:30 read
        "2026-12-31 04:41 AST" and "2026-12-31 05:00 AST".
    """
    first, second = first.astimezone(AST), second.astimezone(AST)
    shape = "%Y-%m-%d %H:%M:%S AST" if first.strftime("%Y%m%d%H%M") == second.strftime("%Y%m%d%H%M") \
        else "%Y-%m-%d %H:%M AST"
    return first.strftime(shape), second.strftime(shape)


# --- the run a result belongs to ---------------------------------------------


def check_run_id(run_id) -> str:
    """The run id itself when it is one; ResultError naming the value otherwise."""
    if not isinstance(run_id, str) or not RUN_ID.match(run_id):
        raise ResultError(_sentence(f"{str(run_id)[:60]!r} is not a run id (letters, digits, _ . : - and "
                                    "at most 160 characters)"))
    return run_id


def run_block(run) -> dict:
    """{"id", "started_at"} checked; ResultError naming the field that does not hold."""
    if not isinstance(run, Mapping):
        raise ResultError("A result needs its run block, {id, started_at}.")
    check_run_id(run.get("id"))
    if aware_time(run.get("started_at")) is None:
        raise ResultError(_sentence(f"The run's started_at {str(run.get('started_at'))[:40]!r} is not an "
                                    "ISO 8601 time with its offset"))
    return {"id": run["id"], "started_at": run["started_at"]}


def _project_json_id(run_folder: Path, say: Callable[[str], None]) -> str:
    """The "id" in <run folder>/project.json, or "" when there is none; a damaged file is set aside."""
    path = run_folder / PROJECT_JSON
    if not path.is_file():
        return ""
    try:
        if path.stat().st_size > MAX_PROJECT_JSON_BYTES:
            raise ValueError(f"it is over {MAX_PROJECT_JSON_BYTES} bytes")
        document = json.loads(path.read_text(encoding="utf-8"))
        return check_run_id(document.get("id")) if isinstance(document, dict) else check_run_id(None)
    except Exception as exc:  # silent-ok: the file is set aside and say() gives the one line
        try:
            kept = damaged_files.set_aside(str(path))
            where = f"was set aside as {kept}"
        except OSError as move_exc:
            where = f"could not be set aside either ({move_exc})"
        say(f"  Warning: the run record {path} could not be read ({type(exc).__name__}) and {where}; "
            f"this run's id is the run folder's name, {run_folder.name}.")
        return ""


def run_identity(run_folder, started_at: str, environ: Optional[Mapping] = None,
                 say: Callable[[str], None] = print) -> dict:
    """The run block every result of this run carries.

    Parameters:
        run_folder: this run's record folder (inprocess/run_*), or None when
            the run has none.
        started_at: when the run started, ISO 8601 with its offset.
        environ: the process environment; os.environ when None.
        say: where a one-line warning goes.

    Returns:
        {"id", "started_at"}: id is VOYAGER1_RUN_ID when the caller set a
        valid one, else the run folder's project.json id, else the run
        folder's name, else voyager1_<YYYYMMDD-HHMMSS>_<process id> from
        the start time.
    """
    environ = os.environ if environ is None else environ
    started = aware_time(started_at)
    if started is None:
        raise ResultError(_sentence(f"The run start {str(started_at)[:40]!r} is not an ISO 8601 time with its offset"))
    given = environ.get(RUN_ID_ENV)
    if given:
        try:
            return {"id": check_run_id(given), "started_at": started_at}
        except ResultError as exc:
            say(f"  Warning: {RUN_ID_ENV} is not a run id ({exc}); this run's id comes from its run folder.")
    if run_folder:
        folder = Path(run_folder)
        run_id = _project_json_id(folder, say) or folder.name
        return {"id": check_run_id(run_id), "started_at": started_at}
    return {"id": f"voyager1_{started.strftime('%Y%m%d-%H%M%S')}_{os.getpid()}", "started_at": started_at}


def _path_text(value, what: str) -> str:
    """`value` when it is an absolute path of at most MAX_PATH_CHARS on one line; ResultError otherwise."""
    if not isinstance(value, str) or not os.path.isabs(value) or len(value) > MAX_PATH_CHARS \
            or any(ch in value for ch in "\n\r\x00"):
        raise ResultError(_sentence(f"The result's {what} {str(value)[:60]!r} is not an absolute path"))
    return value


def continuation_block(project, before_record, saved_copies) -> dict:
    """The continuation part of a result: the project, the before record and the way back, checked.

    Raises:
        ResultError: when a path is not absolute or the saved copies are not
            a small mapping of relative paths to absolute ones.
    """
    if not isinstance(saved_copies, Mapping) or not 0 < len(saved_copies) <= MAX_SAVED_COPIES:
        raise ResultError("The result's continuation.saved_copies is not a mapping of the saved copies.")
    copies = {}
    for rel, path in saved_copies.items():
        if not isinstance(rel, str) or not rel or os.path.isabs(rel) or ".." in rel.split("/"):
            raise ResultError(_sentence(f"The result's continuation.saved_copies names {str(rel)[:60]!r}, "
                                        "which is not a path inside the project"))
        copies[rel] = _path_text(path, f"saved copy of {rel}")
    return {"project": _path_text(project, "continuation.project"),
            "before_record": _path_text(before_record, "continuation.before_record"), "saved_copies": copies}


def _checked_continuation(block) -> dict:
    """continuation_block() of a block read back from a file or the environment."""
    if not isinstance(block, Mapping) or sorted(block) != sorted(CONTINUATION_FIELDS):
        raise ResultError("The result's continuation part does not hold project, before_record and saved_copies.")
    return continuation_block(block["project"], block["before_record"], block["saved_copies"])


def context_to_env(context: Mapping) -> str:
    """The run's facts (run, run_folder, setup_run_id, code, and a continuation's block when there is one) as the
    one text step 1 receives in CONTEXT_ENV."""
    code = context.get("code") if isinstance(context.get("code"), Mapping) else {}
    doc = {"run": run_block(context.get("run")), "run_folder": str(context.get("run_folder") or ""),
           "setup_run_id": str(context.get("setup_run_id") or ""),
           "code": {"commit": code.get("commit"), "dirty": code.get("dirty")}}
    if context.get(CONTINUATION_KEY) is not None:
        doc[CONTINUATION_KEY] = _checked_continuation(context[CONTINUATION_KEY])
    return json.dumps(doc)


def context_from_env(environ: Optional[Mapping] = None) -> Optional[dict]:
    """The run's facts from CONTEXT_ENV, or None when it is missing or does not read as one."""
    environ = os.environ if environ is None else environ
    text = environ.get(CONTEXT_ENV) or ""
    if not text or len(text) > MAX_CONTEXT_CHARS:
        return None
    try:
        context = json.loads(text)
        context["run"] = run_block(context.get("run"))
        if context.get(CONTINUATION_KEY) is not None:
            context[CONTINUATION_KEY] = _checked_continuation(context[CONTINUATION_KEY])
    except Exception:  # silent-ok: a context that does not read means step 1 writes no result; the launcher does
        return None
    return context if isinstance(context.get("code"), Mapping) else None


# --- what step 0 left -------------------------------------------------------


def extraction_facts(processing_folder, short_id: str) -> dict:
    """The frames step 0 left for a time point: {frames, frame_record}.

    frames counts the image files in frames/<short id>/ (0 when the folder
    is missing); frame_record is the path of frames/<short id>.frame_record.json
    when it exists, else None. Reads only.
    """
    frames_dir = Path(processing_folder or "") / "frames" / check_short_id(short_id)
    if not processing_folder:
        return {"frames": 0, "frame_record": None}
    try:
        frames = sum(1 for entry in os.scandir(frames_dir)
                     if entry.is_file() and entry.name.lower().endswith(FRAME_SUFFIXES))
    except FileNotFoundError:
        frames = 0
    except OSError as exc:
        raise ResultError(_sentence(f"The frames of {short_id} in {frames_dir} could not be listed ({exc})")) from exc
    record = frames_dir.parent / f"{short_id}{FRAME_RECORD_SUFFIX}"
    return {"frames": frames, "frame_record": str(record) if record.is_file() else None}


def step0_note(notes: str) -> tuple:
    """(kind, reason, code) from the newest step 0 note in a registry notes cell.

    kind is "refused" for "step 0 could not start: ...", "failed" for
    "step 0 failed: ...", or "" when the cell holds neither; reason is the
    sentence after the prefix; code is the bracketed reason code in front of
    the sentence, such as "recording_in_parts", or "".
    """
    for part in reversed(str(notes or "").split(NOTE_SEPARATOR)):
        part = part.strip()
        for prefix, kind in ((REFUSED_NOTE, "refused"), (FAILED_NOTE, "failed")):
            if part.startswith(prefix):
                reason = part[len(prefix):].strip()
                code = REASON_CODE.match(reason)
                return kind, reason[code.end():] if code else reason, code.group(1) if code else ""
    return "", "", ""


# --- what step 1 saved ------------------------------------------------------


def read_doc(archive: Path, what: str) -> ElementTree.Element:
    """The root of doc.xml inside one of a project's zip files; ResultError when it does not read."""
    try:
        with zipfile.ZipFile(archive) as bundle:
            info = bundle.getinfo(DOC_XML)
            if info.file_size > MAX_DOC_BYTES:
                raise ResultError(_sentence(f"The {what} {archive} holds a doc.xml of {info.file_size} bytes, "
                                            "too large to be a chunk list"))
            return ElementTree.fromstring(bundle.read(DOC_XML))
    except ResultError:
        raise
    except (OSError, KeyError, zipfile.BadZipFile, ElementTree.ParseError) as exc:
        raise ResultError(_sentence(f"The {what} {archive} could not be read ({type(exc).__name__}: {exc})")) from exc


def _chunk_key(psx: Path, text) -> int:
    """A chunk's key from the project index, as a number; ResultError when it is not one."""
    if not isinstance(text, str) or not text.isdigit() or len(text) > MAX_CHUNK_KEY_DIGITS:
        raise ResultError(_sentence(f"The project index of {psx} names a chunk with the key {str(text)[:20]!r}, "
                                    "which is not a number"))
    return int(text)


def psx_chunk_table(psx) -> dict:
    """Every chunk of a saved Metashape project, read from its files without Metashape.

    A project <name>.psx keeps <name>.files/project.zip, whose doc.xml lists
    each chunk's key and folder; each chunk's <folder>/chunk.zip holds a
    doc.xml whose root carries the label. Voyager 1 labels a chunk with its
    short id.

    Returns:
        {"chunks": [{"key": int, "label": str, "path": str}] in the index's
        order, "next_key": the key Metashape gives the next chunk added}.

    Raises:
        ResultError: naming the file, when the project or a chunk does not read.
    """
    psx = Path(psx)
    if not psx.is_file():
        raise ResultError(_sentence(f"The project {psx} is not on disk"))
    files = psx.with_suffix(".files")
    index = read_doc(files / PROJECT_ZIP, "project index")
    chunks = []
    for chunk in index.iter("chunk"):
        relative = chunk.get("path") or ""
        if not relative or relative.startswith("/") or ".." in relative.split("/"):
            raise ResultError(_sentence(f"The project index of {psx} names a chunk at {relative[:80]!r}, "
                                        "which is not a folder inside the project"))
        key = _chunk_key(psx, chunk.get("id"))
        chunks.append({"key": key, "label": read_doc(files / relative, "chunk").get("label") or "",
                       "path": relative})
    following = max([c["key"] for c in chunks], default=-1) + 1
    listed = index.find("chunks")
    stated = listed.get("next_id") if listed is not None else None
    if isinstance(stated, str) and stated.isdigit() and len(stated) <= MAX_CHUNK_KEY_DIGITS:
        following = max(following, int(stated))
    return {"chunks": chunks, "next_key": following}


def psx_chunk_labels(psx) -> list:
    """The labels of every chunk in a saved Metashape project, in the index's order (psx_chunk_table).

    Raises:
        ResultError: naming the file, when the project or a chunk does not read.
    """
    return [chunk["label"] for chunk in psx_chunk_table(psx)["chunks"]]


def chunk_in_project(psx, short_id: str) -> tuple:
    """(True or False, reason) for whether the saved project holds a chunk labelled `short_id`.

    The reason is "" when it does, and one sentence when it does not or the
    project cannot be read.
    """
    if not psx:
        return False, _sentence(f"The registry names no project for {short_id}")
    try:
        labels = psx_chunk_labels(psx)
    except ResultError as exc:
        return False, str(exc)
    if short_id in labels:
        return True, ""
    return False, _sentence(f"The saved project {psx} holds {len(labels)} chunk(s) "
                            f"({', '.join(labels) or 'none'}) and none is {short_id}")


# --- the decision -----------------------------------------------------------


def gap_fill_path(folder, short_id: str) -> Path:
    """<folder>/results/<short id>.gap_fill.json, step 1's record of the time point's gap fill."""
    return Path(folder) / RESULTS_FOLDER / f"{check_short_id(short_id)}{GAP_FILL_SUFFIX}"


def _count(value, high: int) -> Optional[int]:
    """A whole number from 0 to high, or None for anything else (a true or false is never a number)."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= high:
        return None
    return value


def _seconds(value) -> Optional[float]:
    """Seconds from 0 to MAX_GAP_FILL_SECONDS to one decimal, or None for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= MAX_GAP_FILL_SECONDS:
        return None
    return round(float(value), 1)


def _round_record(entry: Mapping) -> dict:
    """One gap fill round as the result keeps it."""
    return {"round": _count(entry.get("round"), gap_fill.MAX_ROUNDS_LIMIT), "seconds": _seconds(entry.get("seconds")),
            "aligned_before": _count(entry.get("aligned_before"), MAX_GAP_FILL_COUNT),
            "aligned_after": _count(entry.get("aligned_after"), MAX_GAP_FILL_COUNT),
            "ended_by": entry.get("ended_by") if entry.get("ended_by") in GAP_FILL_ENDINGS else "",
            "restored": entry.get("restored") is True}


def gap_fill_record(summary) -> Optional[dict]:
    """The part of gap_fill.gap_fill_alignment's summary a result keeps, every value checked; None for a non-mapping.

    A number that is not a whole number in range is null, a word that is not
    one of the endings is "", and at most gap_fill.MAX_UNALIGNED_LISTED
    photo names of at most MAX_PHOTO_NAME_CHARS characters are kept.

    Returns:
        {"total", "aligned_before", "aligned_after", "rounds_run", "rounds":
        [{"round", "seconds", "aligned_before", "aligned_after", "ended_by",
        "restored"}], "limit_minutes", "ended_by", "unaligned",
        "unaligned_photos", "unaligned_listed_all"}, or None.
    """
    if not isinstance(summary, Mapping):
        return None
    rounds = summary.get("rounds") if isinstance(summary.get("rounds"), list) else []
    rounds = [_round_record(entry) for entry in rounds[:gap_fill.MAX_ROUNDS_LIMIT] if isinstance(entry, Mapping)]
    photos = summary.get("unaligned_photos") if isinstance(summary.get("unaligned_photos"), list) else []
    photos = [name[:MAX_PHOTO_NAME_CHARS] for name in photos[:gap_fill.MAX_UNALIGNED_LISTED] if isinstance(name, str)]
    ended_by = summary.get("ended_by")
    return {"total": _count(summary.get("total"), MAX_GAP_FILL_COUNT),
            "aligned_before": _count(summary.get("aligned_before"), MAX_GAP_FILL_COUNT),
            "aligned_after": _count(summary.get("aligned_after"), MAX_GAP_FILL_COUNT),
            "rounds_run": len(rounds), "rounds": rounds,
            "limit_minutes": _count(summary.get("limit_minutes"), gap_fill.MAX_ROUND_TIME_LIMIT_MINUTES),
            "ended_by": ended_by if ended_by in GAP_FILL_ENDINGS else "",
            "unaligned": _count(summary.get("unaligned"), MAX_GAP_FILL_COUNT),
            "unaligned_photos": photos, "unaligned_listed_all": summary.get("unaligned_listed_all") is True}


def _gap_fill_of_run(processing_folder, short_id: str, run_id: str) -> Optional[dict]:
    """Step 1's gap fill record of this time point in this run, or None (no file, another run or schema version, or a
    file that does not read)."""
    if not processing_folder:
        return None
    try:
        path = gap_fill_path(processing_folder, short_id)
        if not path.is_file() or path.stat().st_size > MAX_RESULT_BYTES:
            return None
        doc = json.loads(path.read_text(encoding="utf-8"))
        version = doc.get("schema_version") if isinstance(doc, Mapping) else None
        if not isinstance(doc, Mapping) or doc.get("schema") != GAP_FILL_SCHEMA or doc.get("run_id") != run_id \
                or isinstance(version, bool) or version != GAP_FILL_SCHEMA_VERSION:
            return None
        return gap_fill_record(doc.get("gap_fill"))
    except Exception:  # silent-ok: a record that does not read is no record, and the result says null
        return None


def record_gap_fill(processing_folder, short_id: str, summary, environ: Optional[Mapping] = None,
                    say: Callable[[str], None] = print) -> Optional[Path]:
    """Write step 1's record of a time point's gap fill the moment it ends, for every later result of the run; never raises.

    The record goes beside the result, <processing folder>/results/<short
    id>.gap_fill.json, with the run's id, so a result written later in
    this run (step 1's proof, or the launcher's decision, built or failed)
    carries it as build.gap_fill. Without the run's facts (CONTEXT_ENV, a
    step 1 started by hand) nothing is written.

    Returns:
        the path written, or None when nothing was written (said in one line).
    """
    context = context_from_env(environ)
    if context is None:
        say(f"No gap fill record for {short_id} from step 1: the run's facts ({CONTEXT_ENV}) were not passed.")
        return None
    try:
        folder = Path(processing_folder)
        if not folder.is_absolute() or not folder.is_dir():
            raise ResultError(_sentence(f"The folder {str(folder)[:200]} is not a folder on this machine"))
        path = gap_fill_path(folder, short_id)
        doc = {"schema": GAP_FILL_SCHEMA, "schema_version": GAP_FILL_SCHEMA_VERSION, "short_id": short_id,
               "run_id": context["run"]["id"],
               "written_at": now_ast(), "gap_fill": gap_fill_record(summary)}
        _write_json(path, doc)
        return path
    except Exception as exc:  # silent-ok: say() gives the one line; a record never stops a build
        say(f"The gap fill record of {short_id} could not be written ({type(exc).__name__}: {exc}); "
            "its result will say null for the gap fill.")
        return None


def _write_json(path: Path, doc: Mapping) -> None:
    """Write doc as JSON to path in one rename; OSError or ValueError when it cannot be."""
    text = json.dumps(doc, indent=1, sort_keys=False, allow_nan=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def _card_number(value) -> bool:
    """True for a card index or card mask: a whole number of 0 or more, never true or false."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _gpu_facts(code: Mapping) -> dict:
    """The card mask step 1 gave Metashape and the cards it enables, as result fields; {} when the code facts carry
    no mask (a result the launcher writes, or a step 1 from before the mask was recorded)."""
    if GPU_MASK_KEY not in code:
        return {}
    mask, cards = code.get(GPU_MASK_KEY), code.get(GPU_CARDS_KEY)
    return {"code_gpu_mask": mask if _card_number(mask) else None,
            "code_gpu_cards": [int(c) for c in cards] if isinstance(cards, list) and all(map(_card_number, cards))
            else None}


def _check_gpu_facts(result: Mapping) -> None:
    """ResultError when a result's code_gpu_mask or code_gpu_cards is there and is not a card mask or card list."""
    if "code_gpu_mask" in result and result["code_gpu_mask"] is not None and not _card_number(result["code_gpu_mask"]):
        raise ResultError("The result's code_gpu_mask is not a card mask (a whole number of 0 or more) or null.")
    cards = result.get("code_gpu_cards")
    if cards is not None and not (isinstance(cards, list) and all(map(_card_number, cards))):
        raise ResultError("The result's code_gpu_cards is not a list of card numbers or null.")


def _skeleton(short_id: str, processing_folder, run, setup_run_id: str, run_folder: str,
              code: Optional[Mapping], extraction: Mapping, step1_exit, psx, step1_status: str,
              continuation: Optional[Mapping] = None) -> dict:
    """A result with every field filled from the run's facts, outcome failed at build until decided; a result of
    a continuation also names its project, before record and saved copies."""
    code = code if isinstance(code, Mapping) else {}
    run = run_block(run)
    result = {
        "schema": SCHEMA, "schema_version": SCHEMA_VERSION, "short_id": check_short_id(short_id),
        "outcome": "failed", "stage": "build", "reason": "", "reason_code": "", "written_at": now_ast(),
        "run": run_block(run), "setup_run_id": str(setup_run_id or ""), "run_folder": str(run_folder or ""),
        "code_commit": str(code.get("commit") or ""),
        "code_dirty": code.get("dirty") if isinstance(code.get("dirty"), bool) else None,
        **_gpu_facts(code),
        "processing_folder": str(processing_folder or ""),
        "extraction": {"status": "not_run", "frames": int(extraction.get("frames") or 0),
                       "frame_record": extraction.get("frame_record")},
        "build": {"status": "not_run", "exit_code": step1_exit, "psx": psx, "chunk_in_project": None,
                  "step1_status": step1_status, "registry_pending": False, "proven_by": None,
                  "gap_fill": _gap_fill_of_run(processing_folder, short_id, run["id"])},
    }
    if continuation is not None:
        result[CONTINUATION_KEY] = _checked_continuation(continuation)
    return result


def proven_build(short_id: str, processing_folder, psx: str, run, setup_run_id: str = "", run_folder: str = "",
                 code: Optional[Mapping] = None, continuation: Optional[Mapping] = None) -> dict:
    """The built result step 1 writes the moment its own check finds the time point's saved chunk.

    Step 1's check reopens the saved project and finds the chunk with its
    model and texture; that is the proof. The registry still reads
    "running" (step 1 writes "complete" only at the end of its call), so the
    result says that word and names the registry write as pending.
    """
    extraction = extraction_facts(processing_folder, short_id)
    result = _skeleton(short_id, processing_folder, run, setup_run_id, run_folder, code, extraction, None,
                       str(psx), STEP1_RUNNING, continuation=continuation)
    result["extraction"]["status"] = "ok"
    result["build"].update(status="ok", chunk_in_project=True, proven_by="step1", registry_pending=True)
    result.update(outcome="built", reason="")
    return validate(result)


def decide(short_id: str, row: Mapping, processing_folder, extraction: Mapping, step1_exit: Optional[int],
           refusal: str = "", refusal_stage: str = "preparation", failure: str = "",
           not_reached: str = "", run=None, setup_run_id: str = "", run_folder: str = "",
           code: Optional[Mapping] = None, chunk_check=chunk_in_project,
           continuation: Optional[Mapping] = None) -> dict:
    """The result of one time point from the evidence, as the contract above.

    Parameters:
        short_id: the time point.
        row: its registry row after the run (stage, step1_status, notes, psx_file).
        processing_folder: its processing folder (read only here).
        extraction: extraction_facts() for it.
        step1_exit: step 1's exit code in this run for its folder, or None
            when step 1 did not run for it.
        refusal: a sentence when Voyager 1 declined the time point (low
            disk, a lock held by another process, a selection skip); the
            outcome is then refused at refusal_stage.
        refusal_stage: "preparation" (the default) or "build".
        failure: a sentence when a step stopped with an error for it.
        not_reached: a sentence when the run stopped before this time point
            had its turn. The evidence is read first: a time point step 1
            already built in this run is built; one whose build never began
            is failed at preparation with this sentence.
        run: the run block, {id, started_at}; required.
        setup_run_id, run_folder, code: the run's other facts.
        chunk_check: chunk_in_project, replaceable in tests.
        continuation: continuation_block() of a continuation, or None.

    Returns:
        the result mapping, already checked by validate().
    """
    row = row if isinstance(row, Mapping) else {}
    step1_status = str(row.get("step1_status") or "")
    psx = str(row.get("psx_file") or "") or None
    result = _skeleton(short_id, processing_folder, run, setup_run_id, run_folder, code, extraction, step1_exit,
                       psx, step1_status, continuation=continuation)
    note_kind, note_reason, note_code = step0_note(row.get("notes"))
    extracted = result["extraction"]["frames"] > 0 and (bool(result["extraction"]["frame_record"]) or not note_kind)
    if refusal or (not_reached and step1_exit is None):
        result["extraction"]["status"] = "ok" if extracted else "not_run"
        outcome, stage = ("refused", refusal_stage) if refusal else ("failed", "preparation")
        result.update(outcome=outcome, stage=stage, reason=_sentence(refusal or not_reached))
        return validate(result)
    if step1_exit is not None and step1_status == STEP1_COMPLETE:
        found, why = chunk_check(psx, short_id)
        result["build"]["chunk_in_project"] = bool(found)
        if found:
            result["extraction"]["status"] = "ok"
            result["build"].update(status="ok", proven_by="launcher")
            result.update(outcome="built", reason="")
            return validate(result)
        result["extraction"]["status"] = "ok" if extracted else "not_run"
        result["build"]["status"] = "failed"
        ended = "ended cleanly" if step1_exit == 0 else f"ended with exit code {step1_exit}"
        result["reason"] = _sentence(f"Step 1 {ended} and the registry reads step 1 complete, but no chunk "
                                     f"of {short_id} is in the saved project: {why}")
        return validate(result)
    if not extracted:
        kind = note_kind or "failed"
        result["extraction"]["status"] = kind
        reason = note_reason if note_kind else (failure or not_reached or f"Step 0 left no frames for {short_id}")
        result.update(outcome=kind, stage="extraction", reason=_sentence(reason), reason_code=note_code)
        return validate(result)
    result["extraction"]["status"] = "ok"
    if step1_exit is None:
        result["reason"] = _sentence(failure or f"Step 1 did not run for {short_id}")
        return validate(result)
    if not_reached and not step1_status:
        result.update(stage="preparation", reason=_sentence(not_reached))
        return validate(result)
    result["build"]["status"] = "failed"
    ended = "ended cleanly" if step1_exit == 0 else f"ended with exit code {step1_exit}"
    result["reason"] = _sentence(failure or f"Step 1 {ended} but the registry reads step 1 "
                                 f"{step1_status or 'blank'} for {short_id}")
    return validate(result)


# --- checking, writing and reading -----------------------------------------


def validate(result) -> dict:
    """The result itself when it keeps the contract; ResultError naming the first field that does not."""
    if not isinstance(result, Mapping):
        raise ResultError(_sentence(f"A result is a mapping, not {type(result).__name__}"))
    if result.get("schema") != SCHEMA or result.get("schema_version") != SCHEMA_VERSION:
        raise ResultError(_sentence(f"The result names schema {str(result.get('schema'))[:60]!r} version "
                                    f"{str(result.get('schema_version'))[:20]!r}, not {SCHEMA} version {SCHEMA_VERSION}"))
    check_short_id(result.get("short_id"))
    for field, allowed in (("outcome", OUTCOMES), ("stage", STAGES)):
        if result.get(field) not in allowed:
            raise ResultError(_sentence(f"The result's {field} {str(result.get(field))[:40]!r} is not one of "
                                        f"{', '.join(allowed)}"))
    for part, allowed in (("extraction", EXTRACTION_STATUSES), ("build", BUILD_STATUSES)):
        section = result.get(part)
        if not isinstance(section, Mapping) or section.get("status") not in allowed:
            raise ResultError(_sentence(f"The result's {part} part is missing or its status is not one of "
                                        f"{', '.join(allowed)}"))
    if result["build"].get("proven_by") not in PROOFS:
        raise ResultError("The result's build.proven_by is not step1, launcher or null.")
    if not isinstance(result["build"].get("registry_pending"), bool):
        raise ResultError("The result's build.registry_pending is not true or false.")
    if result["build"].get("gap_fill") is not None and not isinstance(result["build"]["gap_fill"], Mapping):
        raise ResultError("The result's build.gap_fill is not a mapping or null.")
    if CONTINUATION_KEY in result:
        _checked_continuation(result[CONTINUATION_KEY])
    _check_gpu_facts(result)
    if not isinstance(result.get("reason"), str) or not isinstance(result.get("reason_code", ""), str):
        raise ResultError("The result's reason or reason_code is not text.")
    if aware_time(result.get("written_at")) is None:
        raise ResultError(_sentence(f"The result's written_at {str(result.get('written_at'))[:40]!r} "
                                    "is not an ISO 8601 time with its offset"))
    run_block(result.get("run"))
    built = result["outcome"] == "built"
    needs_reason = not built or result["build"].get("step1_status") == STEP1_FAILED
    if needs_reason == (result["reason"] == ""):
        raise ResultError(_sentence("A built result carries no reason unless its registry write failed, and every "
                                    "other result carries one"))
    if built and (result["build"].get("status") != "ok" or result["build"].get("chunk_in_project") is not True):
        raise ResultError(_sentence("A built result needs a build status of ok and its chunk found in the project"))
    return dict(result)


def _built_of_the_same_run(path: Path, run_id: str) -> bool:
    """True when the file at path is a readable built result written by the run run_id."""
    try:
        earlier = read_result(path)
    except ResultError:
        return False
    return earlier["outcome"] == "built" and earlier["run"]["id"] == run_id


def write_result(folder, result) -> Path:
    """Write the checked result to <folder>/results/<short id>.json in one rename.

    A built result of the same run already in the file is never replaced by
    one that is not built: a time point proven built stays built for the
    rest of its run. The file then keeps the built result and its path is
    returned; read it back to see what is recorded.

    Raises:
        ResultError: for a result that breaks the contract, or naming the
            path and the cause when the file cannot be written.
    """
    result = validate(result)
    folder = Path(folder)
    if not folder.is_absolute() or not folder.is_dir():
        raise ResultError(_sentence(f"The folder {str(folder)[:200]} is not a folder on this machine, "
                                    f"so no result of {result['short_id']} is written there"))
    path = result_path(folder, result["short_id"])
    if result["outcome"] != "built" and _built_of_the_same_run(path, result["run"]["id"]):
        return path
    text = json.dumps(result, indent=1, sort_keys=False) + "\n"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, path)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)
    except OSError as exc:
        raise ResultError(_sentence(f"The result of {result['short_id']} could not be written to {path} ({exc})")) from exc
    return path


def read_result(path) -> dict:
    """The checked result in one file; ResultError naming the file for any file that is missing or does not read.

    Never raises anything else: a file of hostile content (deep nesting,
    bytes that are not UTF-8, a time with no offset) is a ResultError too.
    """
    path = Path(path)
    try:
        size = path.stat().st_size
        if size > MAX_RESULT_BYTES:
            raise ResultError(_sentence(f"The result file {path} is {size} bytes, too large to be one result"))
        result = json.loads(path.read_text(encoding="utf-8"))
        result = validate(result)
    except ResultError as exc:
        if str(path) in str(exc):
            raise
        raise ResultError(_sentence(f"The result file {path} breaks the contract: {exc}")) from exc
    except Exception as exc:  # RecursionError, UnicodeDecodeError, OSError, ValueError: all mean unreadable
        raise ResultError(_sentence(f"The result file {path} could not be read ({type(exc).__name__}: "
                                    f"{str(exc)[:120]})")) from exc
    if f"{result['short_id']}{RESULT_SUFFIX}" != path.name:
        raise ResultError(_sentence(f"The result file {path} names {result['short_id']}, not the time point of its name"))
    return result


def record_proven_build(processing_folder, short_id: str, psx: str, environ: Optional[Mapping] = None,
                        say: Callable[[str], None] = print, code_extra: Optional[Mapping] = None) -> Optional[Path]:
    """Write the built result of a time point step 1 has just proven; never raises.

    The run's facts come from CONTEXT_ENV, which the launcher sets for step
    1's process. Without them (step 1 started by hand) no result is written
    and the launcher's own record stands.

    Returns:
        the path written, or None when nothing was written (said in one line).
    """
    context = context_from_env(environ)
    if context is None:
        say(f"No result file for {short_id} from step 1: the run's facts ({CONTEXT_ENV}) were not passed.")
        return None
    try:
        code = dict(context.get("code") or {}, **{key: value for key, value in (code_extra or {}).items()
                                                  if key in (GPU_MASK_KEY, GPU_CARDS_KEY)})
        result = proven_build(short_id, processing_folder, psx, run=context["run"],
                              setup_run_id=context.get("setup_run_id") or "",
                              run_folder=context.get("run_folder") or "", code=code,
                              continuation=context.get(CONTINUATION_KEY))
        return write_result(processing_folder, result)
    except Exception as exc:  # silent-ok: say() gives the one line; a record never stops a build
        say(f"The built result of {short_id} could not be written ({type(exc).__name__}: {exc}); "
            "its file is missing, which reads as no result.")
        return None


def record_registry_word(processing_folder, short_id: str, word: str, psx: Optional[str] = None,
                         reason: str = "", reason_code: str = "", environ: Optional[Mapping] = None,
                         say: Callable[[str], None] = print) -> Optional[Path]:
    """Give this run's built result of short_id the registry word step 1 has just written; never raises.

    Step 1 calls it right after its registry write at the end of the call:
    "complete" after the registry success, "failed" (with the reason) when
    the end of the call failed. registry_pending becomes false, and psx the
    final name when given. Nothing is written without the run's facts
    (a step 1 started by hand), or when the folder holds no built result of
    this run (said in one line).

    Returns:
        the path written, or None.
    """
    context = context_from_env(environ)
    if context is None:
        return None
    path = Path(processing_folder) / RESULTS_FOLDER / f"{short_id}.json"
    try:
        if not _built_of_the_same_run(path, context["run"]["id"]):
            say(f"No built result of run {context['run']['id']} for {short_id} in {path.parent} to give the "
                f"registry's word {word!r}; the registry write itself stands.")
            return None
        result = read_result(path)
        result["build"].update(step1_status=str(word), registry_pending=False)
        if psx:
            result["build"]["psx"] = str(psx)
        if reason:
            result.update(reason=_sentence(reason), reason_code=str(reason_code or ""))
        result["written_at"] = now_ast()
        return write_result(processing_folder, validate(result))
    except Exception as exc:  # silent-ok: say() gives the one line; a record never stops a build
        say(f"The registry word of {short_id} could not be written into its result ({type(exc).__name__}: "
            f"{exc}); the result still names the registry write as pending.")
        return None


# --- the reader ---------------------------------------------------------------


def _stale_reason(result: Mapping, short_id: str, run_id: Optional[str],
                  not_before: Optional[datetime.datetime]) -> str:
    """A sentence when the result belongs to another run or an earlier time, else ""."""
    run = result["run"]
    if run_id and run["id"] != run_id:
        return _sentence(f"The only result for {short_id} belongs to run {run['id']}, written at "
                         f"{as_ast_text(result['written_at'])}, not to run {run_id}")
    if not_before is not None:
        for field, stamp in (("written", result["written_at"]), ("started", run["started_at"])):
            when = aware_time(stamp).replace(microsecond=0)
            if when < not_before:
                what = "was written" if field == "written" else "comes from a run that started"
                then, start = _two_times(when, not_before)
                return _sentence(f"The only result for {short_id} {what} at {then}, before this "
                                 f"run started at {start}")
    return ""


def _folder_list(where) -> list:
    """The folders to look in for one time point: a folder, or a list or tuple of folders."""
    if not where:
        return []
    return [str(folder) for folder in where if folder] if isinstance(where, (list, tuple)) else [str(where)]


def _judge_one(short_id: str, where, run_id, not_before) -> tuple:
    """(kind, reason) for one time point: kind is built, gap, stale or unreadable."""
    folders = _folder_list(where)
    if not folders:
        return "gap", _sentence(f"Voyager 1 has no folder for {short_id}, so it wrote no result")
    mine, stale, unreadable = [], "", ""
    for folder in folders:
        try:
            path = result_path(folder, short_id)
        except ResultError as exc:
            return "gap", str(exc)
        if not path.exists():
            continue
        try:
            result = read_result(path)
        except ResultError as exc:
            unreadable = unreadable or str(exc)
            continue
        why = _stale_reason(result, short_id, run_id, not_before)
        if why:
            stale = stale or why
        else:
            mine.append(result)
    if any(result["outcome"] == "built" for result in mine):
        return "built", ""
    if mine:
        newest = max(mine, key=lambda result: aware_time(result["written_at"]))
        return "gap", _sentence(f"{short_id} {newest['outcome']} at {newest['stage']}: {newest['reason']}")
    if unreadable:
        return "unreadable", unreadable
    if stale:
        return "stale", stale
    return "gap", _sentence(f"Voyager 1 wrote no result for {short_id} in {', '.join(folders)} "
                            "(a process ended before the time point's outcome was final leaves none)")


def summarize(asked: Iterable[str], folders: Mapping, run_id: Optional[str] = None,
              not_before: Optional[str] = None) -> dict:
    """What a reader such as the driver concludes for the time points it asked for.

    Parameters:
        asked: the short ids sent to Voyager 1 (a list or tuple; a repeat counts once).
        folders: {short id: a folder, or a list of folders}, each holding
            results/<short id>.json: the processing folder the run prepared
            and, for a time point the run skipped, the run's record folder.
        run_id: the run id the reader passed as VOYAGER1_RUN_ID; a result of
            another run is stale.
        not_before: ISO 8601 time (with offset) the reader started the run;
            a result written, or of a run started, earlier is stale. Compared
            to the whole second.

    Returns:
        {"outcome", "built": [ids], "gaps": {id: reason}, "stale": {id: reason},
         "unreadable": {id: reason}}, in the order asked. gaps holds every id
        asked that is not built, stale and unreadable among them. outcome is
        "complete" when every id asked is built, "partial" when some are,
        "nothing_built" when none is (or none was asked). Never raises on the
        contents of a file.

    Raises:
        ValueError: when neither run_id nor not_before is given (a result of
            an earlier run would count as this run's), for a run id or start
            time that does not read, or for asked given as one string.
    """
    if not run_id and not not_before:
        raise ValueError("summarize needs the run id the reader started (run_id) or the time it started the run "
                         "(not_before): without either, a result of an earlier run would count as this run's.")
    if run_id:
        check_run_id(run_id)
    start = None
    if not_before:
        start = aware_time(not_before)
        if start is None:
            raise ValueError(_sentence(f"The start time {str(not_before)[:40]!r} is not an ISO 8601 time with its offset"))
        start = start.replace(microsecond=0)
    if isinstance(asked, (str, bytes)):
        raise ValueError("asked is a list of short ids, not one string.")
    built, gaps, stale, unreadable = [], {}, {}, {}
    for short_id in dict.fromkeys(asked):
        kind, reason = _judge_one(short_id, folders.get(short_id), run_id, start)
        if kind == "built":
            built.append(short_id)
            continue
        gaps[short_id] = reason
        if kind == "stale":
            stale[short_id] = reason
        elif kind == "unreadable":
            unreadable[short_id] = reason
    if built and not gaps:
        outcome = "complete"
    else:
        outcome = "partial" if built else "nothing_built"
    return {"outcome": outcome, "built": built, "gaps": gaps, "stale": stale, "unreadable": unreadable}

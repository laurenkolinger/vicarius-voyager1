"""
Module:  src/time_point_result.py
Purpose: One result file per time point (one survey of one transect) that
         Voyager 1 was asked to build, written when its outcome is final, so
         the driver can tell three built from four asked without reading a
         console. The file says built, refused or failed, at which stage
         (preparation, extraction, build), and why; "built" is written only
         when the time point's chunk is found in the saved project by reading
         the project's own files, never on an exit code alone.
Inputs:  the time point's processing folder, its registry row, what step 0
         left in frames/<short id>/, step 1's exit code and the saved psx.
Outputs: <processing folder>/results/<short id>.json (schema
         voyager1_time_point_result, version 1), written atomically.

The contract (also in README.md, section "The result of each time point"):

    schema            "voyager1_time_point_result"
    schema_version    1
    short_id          the time point, such as BTY_T2_2024_pbl; the file name
    outcome           "built", "refused" or "failed"
    stage             where the outcome was decided: "preparation",
                      "extraction" or "build"
    reason            "" for built, otherwise one sentence
    written_at        ISO 8601 with the -04:00 offset
    run_id            the run id the driver passed (--run-id), or ""
    run_folder        the run record folder name (inprocess/run_*), or ""
    code_commit       the full commit the run used, or ""
    code_dirty        true when the module folder had unsaved changes, false,
                      or null when unknown
    processing_folder the absolute path of the processing folder
    extraction        {status: ok|refused|failed|not_run, frames: int,
                       frame_record: path or null}
    build             {status: ok|failed|not_run, exit_code: int or null,
                       psx: path or null, chunk_in_project: bool or null,
                       step1_status: the registry's word or ""}

The evidence decides, in this order. A refusal by the launcher (low disk,
a lock held elsewhere) is refused. A time point whose registry row reads
step 1 complete and whose chunk is in the saved project is built, whatever
the exit code (step 1 may stop later on a sibling). Otherwise extraction is
checked: frames in frames/<short id>/ with step 0's frame record beside
them, frames/<short id>.frame_record.json, count as extracted (step 0
writes the record after the last part and never on a failure); frames with
no record count as extracted only when the row carries no step 0 note,
because extractions made before 2026-12 have no record. A row whose newest
"step 0 could not start" or "step 0 failed" note stands without a record
is refused or failed at extraction with that note as its reason. Anything
else is failed at build with what is missing.

A reader counts a time point as built only when its file is there, reads,
names the same short id as its file name, was written no earlier than the
run the reader started, and says outcome "built". A missing, unreadable or
older file is a gap with its reason. summarize() is that reader.

Runs under the system Python 3.10 or newer and imports nothing outside the
standard library.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import tempfile
import zipfile
from pathlib import Path
from typing import Iterable, Mapping, Optional
from xml.etree import ElementTree

SCHEMA = "voyager1_time_point_result"
SCHEMA_VERSION = 1
RESULTS_FOLDER = "results"
RESULT_SUFFIX = ".json"
OUTCOMES = ("built", "refused", "failed")
STAGES = ("preparation", "extraction", "build")
EXTRACTION_STATUSES = ("ok", "refused", "failed", "not_run")
BUILD_STATUSES = ("ok", "failed", "not_run")
AST = datetime.timezone(datetime.timedelta(hours=-4))
# A short id as the registry writes it: SITE_T#_YYYYtoken, such as BTY_T2_2024_pbl.
SHORT_ID = re.compile(r"^[A-Z][A-Z0-9]{1,9}_T[0-9]{1,2}_[0-9]{4}[A-Za-z0-9_]{1,20}\Z")
FRAME_SUFFIXES = (".jpg", ".jpeg", ".tif", ".tiff")
FRAME_RECORD_SUFFIX = ".frame_record.json"
# The registry note step 0 writes for a time point it would not start, and for one that failed.
REFUSED_NOTE = "step 0 could not start:"
FAILED_NOTE = "step 0 failed:"
NOTE_SEPARATOR = "; "
STEP1_COMPLETE = "complete"
PROJECT_ZIP = "project.zip"
DOC_XML = "doc.xml"
# A saved project's chunk list is a few kilobytes; one far larger is not a project index.
MAX_DOC_BYTES = 8 * 1024 * 1024
MAX_REASON_CHARS = 600
MAX_RESULT_BYTES = 64 * 1024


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


def result_path(processing_folder, short_id: str) -> Path:
    """<processing folder>/results/<short id>.json."""
    return Path(processing_folder) / RESULTS_FOLDER / f"{check_short_id(short_id)}{RESULT_SUFFIX}"


def now_ast() -> str:
    """The time now in Atlantic Standard Time, ISO 8601 with its offset."""
    return datetime.datetime.now(AST).isoformat(timespec="seconds")


# --- what step 0 left -------------------------------------------------------


def extraction_facts(processing_folder, short_id: str) -> dict:
    """The frames step 0 left for a time point: {frames, frame_record}.

    frames counts the image files in frames/<short id>/ (0 when the folder
    is missing); frame_record is the path of frames/<short id>.frame_record.json
    when it exists, else None.
    """
    frames_dir = Path(processing_folder) / "frames" / check_short_id(short_id)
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
    """(kind, reason) from the newest step 0 note in a registry notes cell.

    kind is "refused" for "step 0 could not start: ...", "failed" for
    "step 0 failed: ...", or "" when the cell holds neither; reason is the
    text after the prefix.
    """
    for part in reversed(str(notes or "").split(NOTE_SEPARATOR)):
        part = part.strip()
        if part.startswith(REFUSED_NOTE):
            return "refused", part[len(REFUSED_NOTE):].strip()
        if part.startswith(FAILED_NOTE):
            return "failed", part[len(FAILED_NOTE):].strip()
    return "", ""


# --- what step 1 saved ------------------------------------------------------


def _read_xml(archive: Path, what: str) -> ElementTree.Element:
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


def psx_chunk_labels(psx) -> list:
    """The labels of every chunk in a saved Metashape project, read from its files without Metashape.

    A project <name>.psx keeps <name>.files/project.zip, whose doc.xml lists
    each chunk's folder; each chunk's <folder>/chunk.zip holds a doc.xml whose
    root carries the label. Voyager 1 labels a chunk with its short id.

    Raises:
        ResultError: naming the file, when the project or a chunk does not read.
    """
    psx = Path(psx)
    if not psx.is_file():
        raise ResultError(_sentence(f"The project {psx} is not on disk"))
    files = psx.with_suffix(".files")
    index = _read_xml(files / PROJECT_ZIP, "project index")
    labels = []
    for chunk in index.iter("chunk"):
        relative = chunk.get("path") or ""
        if not relative or relative.startswith("/") or ".." in relative.split("/"):
            raise ResultError(_sentence(f"The project index of {psx} names a chunk at {relative[:80]!r}, "
                                        "which is not a folder inside the project"))
        labels.append(_read_xml(files / relative, "chunk").get("label") or "")
    return labels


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


def decide(short_id: str, row: Mapping, processing_folder, extraction: Mapping, step1_exit: Optional[int],
           refusal: str = "", refusal_stage: str = "preparation", failure: str = "",
           not_reached: str = "", code: Optional[Mapping] = None, run_id: str = "", run_folder: str = "",
           chunk_check=chunk_in_project) -> dict:
    """The result of one time point from the evidence, as the contract above.

    Parameters:
        short_id: the time point.
        row: its registry row after the run (stage, step1_status, notes, psx_file).
        processing_folder: its processing folder.
        extraction: extraction_facts() for it.
        step1_exit: step 1's exit code, or None when step 1 did not run for it.
        refusal: a sentence when Voyager 1 declined the time point before
            step 0 (low disk, a lock held by another process); the outcome
            is then refused at refusal_stage.
        refusal_stage: "preparation" (the default) or "build" (declined
            after step 0, for low disk before step 1).
        failure: a sentence when a step stopped with an error for it.
        not_reached: a sentence when the run stopped on an earlier time
            point before this one began; the outcome is failed at preparation.
        code: the run record's code block ({commit, dirty}), when known.
        run_id: the run id the driver passed, when known.
        run_folder: the run record folder's name, when known.
        chunk_check: chunk_in_project, replaceable in tests.

    Returns:
        the result mapping, already checked by validate().
    """
    check_short_id(short_id)
    row = row if isinstance(row, Mapping) else {}
    code = code if isinstance(code, Mapping) else {}
    frames = int(extraction.get("frames") or 0)
    frame_record = extraction.get("frame_record")
    step1_status = str(row.get("step1_status") or "")
    psx = str(row.get("psx_file") or "") or None
    result = {
        "schema": SCHEMA, "schema_version": SCHEMA_VERSION, "short_id": short_id,
        "outcome": "failed", "stage": "build", "reason": "", "written_at": now_ast(),
        "run_id": str(run_id or ""), "run_folder": str(run_folder or ""),
        "code_commit": str(code.get("commit") or ""),
        "code_dirty": code.get("dirty") if isinstance(code.get("dirty"), bool) else None,
        "processing_folder": str(processing_folder),
        "extraction": {"status": "not_run", "frames": frames, "frame_record": frame_record},
        "build": {"status": "not_run", "exit_code": step1_exit, "psx": psx, "chunk_in_project": None,
                  "step1_status": step1_status},
    }
    note_kind, note_reason = step0_note(row.get("notes"))
    extracted = frames > 0 and (bool(frame_record) or not note_kind)
    if refusal or not_reached:
        result["extraction"]["status"] = "ok" if extracted else "not_run"
        outcome, stage = ("refused", refusal_stage) if refusal else ("failed", "preparation")
        result.update(outcome=outcome, stage=stage, reason=_sentence(refusal or not_reached))
        return validate(result)
    if step1_exit is not None and step1_status == STEP1_COMPLETE:
        found, why = chunk_check(psx, short_id)
        result["build"]["chunk_in_project"] = bool(found)
        if found:
            result["extraction"]["status"] = "ok"
            result["build"]["status"] = "ok"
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
        reason = note_reason if note_kind else (failure or f"Step 0 left no frames for {short_id}")
        result.update(outcome=kind, stage="extraction", reason=_sentence(reason))
        return validate(result)
    result["extraction"]["status"] = "ok"
    build = result["build"]
    if step1_exit is None:
        result["reason"] = _sentence(failure or f"Step 1 did not run for {short_id}")
        return validate(result)
    build["status"] = "failed"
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
        raise ResultError(_sentence(f"The result names schema {result.get('schema')!r} version "
                                    f"{result.get('schema_version')!r}, not {SCHEMA} version {SCHEMA_VERSION}"))
    check_short_id(result.get("short_id"))
    checks = (("outcome", OUTCOMES), ("stage", STAGES))
    for field, allowed in checks:
        if result.get(field) not in allowed:
            raise ResultError(_sentence(f"The result's {field} {result.get(field)!r} is not one of {', '.join(allowed)}"))
    for part, allowed in (("extraction", EXTRACTION_STATUSES), ("build", BUILD_STATUSES)):
        section = result.get(part)
        if not isinstance(section, Mapping) or section.get("status") not in allowed:
            raise ResultError(_sentence(f"The result's {part} part is missing or its status is not one of "
                                        f"{', '.join(allowed)}"))
    if not isinstance(result.get("reason"), str):
        raise ResultError("The result's reason is not text.")
    try:
        datetime.datetime.fromisoformat(str(result.get("written_at")))
    except ValueError as exc:
        raise ResultError(_sentence(f"The result's written_at {str(result.get('written_at'))[:40]!r} "
                                    "is not an ISO 8601 time")) from exc
    built = result["outcome"] == "built"
    if built != (result["reason"] == ""):
        raise ResultError(_sentence("A built result carries no reason and every other result carries one"))
    if built and (result["build"].get("status") != "ok" or result["build"].get("chunk_in_project") is not True):
        raise ResultError(_sentence("A built result needs a build status of ok and its chunk found in the project"))
    return dict(result)


def write_result(processing_folder, result) -> Path:
    """Write the checked result to <processing folder>/results/<short id>.json in one rename.

    Raises:
        ResultError: for a result that breaks the contract, or naming the
            path and the cause when the file cannot be written.
    """
    result = validate(result)
    folder = Path(processing_folder)
    if not folder.is_absolute() or not folder.is_dir():
        raise ResultError(_sentence(f"The processing folder {str(processing_folder)[:200]} is not a folder "
                                    f"on this machine, so no result of {result['short_id']} is written there"))
    path = result_path(folder, result["short_id"])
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
    """The checked result in one file; ResultError naming the file when it is missing, too large or broken."""
    path = Path(path)
    try:
        size = path.stat().st_size
        if size > MAX_RESULT_BYTES:
            raise ResultError(_sentence(f"The result file {path} is {size} bytes, too large to be one result"))
        result = json.loads(path.read_text(encoding="utf-8"))
    except ResultError:
        raise
    except (OSError, ValueError) as exc:
        raise ResultError(_sentence(f"The result file {path} could not be read ({type(exc).__name__}: {exc})")) from exc
    try:
        result = validate(result)
    except ResultError as exc:
        raise ResultError(_sentence(f"The result file {path} breaks the contract: {exc}")) from exc
    if f"{result['short_id']}{RESULT_SUFFIX}" != path.name:
        raise ResultError(_sentence(f"The result file {path} names {result['short_id']}, not the time point of its name"))
    return result


def _written_before(result: Mapping, not_before: Optional[str]) -> bool:
    """True when the result's written_at is earlier than not_before (both ISO 8601 with offsets)."""
    if not not_before:
        return False
    written = datetime.datetime.fromisoformat(str(result.get("written_at")))
    return written < datetime.datetime.fromisoformat(not_before)


def summarize(asked: Iterable[str], folders: Mapping, not_before: Optional[str] = None) -> dict:
    """What a reader such as the driver concludes for the time points it asked for.

    Parameters:
        asked: the short ids sent to Voyager 1.
        folders: {short id: its processing folder}; a short id with no folder
            is a gap.
        not_before: ISO 8601 time the reader started the run; a result
            written earlier is from an older run and counts as a gap.

    Returns:
        {"outcome", "built": [short ids], "gaps": {short id: reason}}, the
        lists in the order asked. outcome is "complete" when every time
        point asked is built, "partial" when some are, "nothing_built" when
        none is (or none was asked). Nothing that is not a readable built
        result of this run counts as built.
    """
    if not_before is not None:
        try:
            if datetime.datetime.fromisoformat(str(not_before)).utcoffset() is None:
                raise ValueError("no offset")
        except ValueError as exc:
            raise ResultError(_sentence(f"The start time {str(not_before)[:40]!r} is not an ISO 8601 time "
                                        "with its offset")) from exc
    built, gaps = [], {}
    for short_id in asked:
        folder = folders.get(short_id)
        if not folder:
            gaps[short_id] = _sentence(f"Voyager 1 has no processing folder for {short_id}, so it wrote no result")
            continue
        try:
            result = read_result(result_path(folder, short_id))
        except ResultError as exc:
            gaps[short_id] = _sentence(f"Voyager 1 wrote no readable result for {short_id}: {exc}")
            continue
        if _written_before(result, not_before):
            gaps[short_id] = _sentence(f"The only result for {short_id} was written at {result.get('written_at')}, "
                                       f"before this run started at {not_before}")
        elif result["outcome"] == "built":
            built.append(short_id)
        else:
            gaps[short_id] = _sentence(f"{short_id} {result['outcome']} at {result['stage']}: {result['reason']}")
    if built and not gaps:
        outcome = "complete"
    else:
        outcome = "partial" if built else "nothing_built"
    return {"outcome": outcome, "built": built, "gaps": gaps}

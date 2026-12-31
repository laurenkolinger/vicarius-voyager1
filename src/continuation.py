"""
Module:  src/continuation.py
Purpose: The checks that let Voyager 1 add one missing time point to a
         project whose other time points are already built (a
         continuation), and refuse it, before the project is touched,
         whenever the project is not exactly what the driver recorded.

         A continuation never rebuilds, renames or removes a built chunk. It
         goes on only when the saved project's chunk list equals
         --expect-chunks key by key, every built chunk holds photos and a
         model, no other program has the project open, the turn holds the
         transect, every file of the project equals the before record the
         driver wrote (format 1), apart from the three a run changes before
         the build (the processing lock, status.csv, analysis_params.yaml)
         and the files a build adds, and the driver's saved copies of the
         four files a build rewrites, the way back after a cut save, are
         there and equal the record. Each refusal is one sentence that names
         the exact difference.
Inputs:  the flags --continue-project, --expect-chunks, --before-manifest
         and --ids (through run_phase1), the project's files, the before
         record, the process table under /proc, and the registry's hold
         facts.
Outputs: None, or ContinuationRefused with one sentence. Reads only: no file
         is created, written, renamed or removed here.

Python 3.9 and the standard library only: step 1 imports this module inside
Metashape's own Python.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

import time_point_result

# --- constants ----------------------------------------------------------------

ENV_NAME = "VOYAGER1_CONTINUATION"          # how run_phase1 hands the continuation to step 1
MAX_ENV_CHARS = 64 * 1024
MANIFEST_FORMAT = 1
MANIFEST_NAME = "before_manifest.json"
RECORD_FOLDER = "record"
RECORD_STAMP = re.compile(r"^continuation_[0-9]{8}-[0-9]{6}\Z")
MAX_MANIFEST_BYTES = 256 * 1024 * 1024
MAX_PSX_BYTES = 64 * 1024
PSX_INDEX_PATH = "{projectname}.files/project.zip"
NEW_TIME_POINTS = 1                          # a continuation adds exactly this many
PSX_SUFFIX = ".psx"
FILES_SUFFIX = ".files"
PROJECT_ZIP = time_point_result.PROJECT_ZIP
METASHAPE_LOCK = "lock"                      # <stem>.files/lock while Metashape has the project open writable
PROCESSING_LOCK = ".processing.lock"
HASH_BLOCK_BYTES = 8 * 1024 * 1024
HASH_WORKERS = 4
PROGRESS_SECONDS = 60
MAX_DIFFERENCES_SHOWN = 5
MAX_CMDLINE_BYTES = 64 * 1024
PROC_ROOT = "/proc"
SHA256_HEX = re.compile(r"^[0-9a-f]{64}\Z")
PROJECT_FOLDER = re.compile(r"^(?P<site>[A-Z][A-Z0-9]{1,9})_(?P<transect>T[0-9]{1,2})_3D\Z")
ID_PARTS = re.compile(r"^(?P<site>[A-Z][A-Z0-9]{1,9})_(?P<transect>T[0-9]{1,2})_(?P<year>[0-9]{4})")
HOLD_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,159}\Z")
HOLD_TURN_MARK = "/turn"
HOLD_SECTION = "continuation"
HELD_BY_KEY = "held_by"
COPY_KEY = "copy"
# The files a build rewrites in place (the driver's ALLOWED_CHANGED); <stem> is the project's name.
ALLOWED_CHANGED = (PROCESSING_LOCK, "{stem}.psx", "{stem}.files/" + PROJECT_ZIP, "status.csv", "analysis_params.yaml")
# The files that may differ from the before record before the build: the launcher's preparation rewrites them.
# The project file and its index are Metashape's alone and change only in step 1's one save.
CHANGED_BEFORE_BUILD = (PROCESSING_LOCK, "status.csv", "analysis_params.yaml")
# The driver keeps a copy of each file a build rewrites beside its before record, in <record folder>/saved/
# under the file's path in the project: the way back after a cut save (design A3).
SAVED_FOLDER = "saved"
SHA_WORDS = "its SHA-256"                    # how a fingerprint difference is named
SAVED_FILES = ("{stem}.psx", "{stem}.files/" + PROJECT_ZIP, "status.csv", "analysis_params.yaml")
# The folders a build adds files under, and the files it adds (the driver's ALLOWED_NEW).
ALLOWED_NEW_FOLDERS = ("{stem}.files/{key}/", "frames/{gap}/", "console/")
ALLOWED_NEW_FILES = ("frames/{gap}.frame_record.json", "reports/{gap}_step1.pdf", "results/{gap}.json",
                     "results/{gap}.gap_fill.json")


class ContinuationRefused(RuntimeError):
    """One sentence saying why a continuation does not go on; nothing was changed."""


@dataclass(frozen=True)
class Continuation:
    """What a continuation was asked to do.

    Attributes:
        psx: the absolute project file the missing time point is added to.
        expect: the labels the project's chunks must carry, key by key.
        new_ids: the time points to add; exactly one is accepted.
        manifest: the absolute path of the before record the driver wrote.
        hold_id: the hold this turn wrote on every row of the transect
            (--hold-id); step 1 refuses a continuation without one.
    """

    psx: str
    expect: tuple
    new_ids: tuple
    manifest: str = ""
    hold_id: str = ""


def _sentence(text: str) -> str:
    """`text` on one line, ending with one full stop."""
    flat = " ".join(str(text).split()).rstrip(".")
    return flat + "." if flat else ""


def _refused(text: str) -> ContinuationRefused:
    """The refusal carrying `text` as one sentence."""
    return ContinuationRefused(_sentence(text))


# --- the flags ----------------------------------------------------------------


def _short_id(text, flag: str) -> str:
    """`text` when it is a time point id; ValueError naming `flag` otherwise."""
    if not isinstance(text, str) or not time_point_result.SHORT_ID.match(text):
        raise ValueError(f"{flag} names {str(text)[:40]!r}, which is not a time point id")
    return text


def parse_expect(text) -> tuple:
    """The --expect-chunks labels in their order, e.g. ("BTY_T2_2023ann", "BTY_T2_2024ann").

    Raises:
        ValueError: one sentence, for an empty list, a part that is not a
            time point id, or a label named twice.
    """
    if not isinstance(text, str) or not text.strip(" ,"):
        raise ValueError("--expect-chunks names no chunk")
    labels = tuple(_short_id(part.strip(), "--expect-chunks") for part in text.split(","))
    seen = set()
    for label in labels:
        if label in seen:
            raise ValueError(f"--expect-chunks names {label} twice")
        seen.add(label)
    return labels


def require_absolute(path, what: str) -> str:
    """`path` as text when it is absolute; ValueError (one sentence) when it is not, before any disk is read."""
    text = str(path or "")
    if not text or "\x00" in text or not os.path.isabs(text):
        raise ValueError(f"{what} {text!r} is not an absolute path")
    return text


def from_flags(psx, expect_text, manifest, ids_text, hold_id: str = "") -> Continuation:
    """The continuation the flags ask for; ValueError (one sentence) when they cannot be read."""
    ids = tuple(_short_id(part.strip(), "--ids") for part in str(ids_text or "").split(",") if part.strip())
    if not ids:
        raise ValueError("--continue-project needs --ids naming the time point to add")
    return Continuation(psx=require_absolute(psx, "--continue-project"), expect=parse_expect(expect_text),
                        new_ids=ids, manifest=require_absolute(manifest, "--before-manifest"),
                        hold_id=check_hold_id(hold_id) if hold_id else "")


def check_hold_id(text) -> str:
    """The --hold-id text when it is one; ValueError otherwise."""
    if not isinstance(text, str) or not HOLD_ID.match(text):
        raise ValueError("--hold-id may hold only letters, digits and _.:/- (at most 160), "
                         f"not {str(text)[:40]!r}")
    return text


def to_env(c: Continuation) -> str:
    """The continuation as the text step 1 reads from ENV_NAME."""
    return json.dumps({"psx": c.psx, "expect": list(c.expect), "new_ids": list(c.new_ids), "manifest": c.manifest,
                       "hold_id": c.hold_id})


def from_env(environ: Optional[Mapping] = None) -> Optional[Continuation]:
    """The continuation run_phase1 handed to this process, or None when there is none.

    Raises:
        ValueError: when ENV_NAME is set but does not hold a whole continuation.
    """
    environ = os.environ if environ is None else environ
    text = environ.get(ENV_NAME)
    if text is None or text == "":
        return None
    if len(text) > MAX_ENV_CHARS:
        raise ValueError(f"{ENV_NAME} holds {len(text)} characters, more than a continuation needs")
    try:
        doc = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{ENV_NAME} is not JSON ({exc})") from exc
    if not isinstance(doc, dict) or not all(isinstance(doc.get(k), str) for k in ("psx", "manifest")) \
            or not all(isinstance(doc.get(k), list) for k in ("expect", "new_ids")):
        raise ValueError(f"{ENV_NAME} does not hold psx, expect, new_ids and manifest")
    hold_id = doc.get("hold_id", "")
    if not isinstance(hold_id, str):
        raise ValueError(f"{ENV_NAME} holds a hold_id that is not text")
    return Continuation(psx=require_absolute(doc["psx"], "The project"),
                        expect=parse_expect(",".join(str(x) for x in doc["expect"])),
                        new_ids=tuple(_short_id(x, "new_ids") for x in doc["new_ids"]),
                        manifest=require_absolute(doc["manifest"], "The before record"),
                        hold_id=check_hold_id(hold_id) if hold_id else "")


# --- names (the 3D library's naming3d rules, kept here for Metashape's Python) ---


def processing_folder_name(site: str, transect: str) -> str:
    """A transect's one processing folder, {SITE}_{T#}_3D (naming3d.processing_folder_name)."""
    return f"{site.upper()}_{transect.upper()}_3D"


def psx_name(site: str, transect: str, first: int, last: int) -> str:
    """A project named for its years, {SITE}_{T#}_{first}_{last}.psx (naming3d.psx_range_name)."""
    return f"{site.upper()}_{transect.upper()}_{first}_{last}{PSX_SUFFIX}"


def _psx_years(psx: str, site: str, transect: str) -> tuple:
    """(first year, last year) of a project named for its years; refused when it is not so named."""
    pattern = re.compile(rf"^{re.escape(site)}_{re.escape(transect)}_(?P<first>[0-9]{{4}})_(?P<last>[0-9]{{4}})"
                         rf"{re.escape(PSX_SUFFIX)}\Z")
    match = pattern.match(os.path.basename(psx))
    if not match or int(match.group("first")) > int(match.group("last")):
        raise _refused(f"The project {psx} is not named for {site}_{transect}'s years "
                       f"({site}_{transect}_<first year>_<last year>{PSX_SUFFIX})")
    return int(match.group("first")), int(match.group("last"))


# --- paths -----------------------------------------------------------------------


def _first_link(path: str) -> str:
    """The first folder or file along the absolute `path` that is a link, or ""."""
    current = os.sep
    for part in path.strip(os.sep).split(os.sep):
        current = os.path.join(current, part)
        if os.path.islink(current):
            return current
    return ""


def checked_path(path, what: str) -> str:
    """`path` when it is absolute, in its plain form and through no link; refused otherwise.

    A link anywhere along the way could send the build into another project,
    so a continuation names its files the way they are on disk.
    """
    try:
        text = require_absolute(path, what)
    except ValueError as exc:
        raise _refused(str(exc)) from exc
    if os.path.normpath(text) != text:
        raise _refused(f"{what} {text} is not in its plain form (no '.', '..', doubled or closing '/')")
    link = _first_link(text)
    if link:
        raise _refused(f"{what} {text} passes through the link {link}")
    return text


def _check_place(psx: str, gap_id: str) -> tuple:
    """(site, transect, label) of the processing folder {SITE}_{T#}_3D that holds the project file directly.

    When the folder above the project is not one, the sentence names the
    folder the time point to add belongs in.
    """
    match = PROJECT_FOLDER.match(os.path.basename(os.path.dirname(psx)))
    if not match:
        parts = ID_PARTS.match(gap_id or "")
        wanted = (processing_folder_name(parts.group("site"), parts.group("transect")) if parts
                  else "of a transect ({SITE}_{T#}_3D)")
        raise _refused(f"The project {psx} is not directly inside the processing folder {wanted}")
    site, transect = match.group("site"), match.group("transect")
    return site, transect, f"{site}_{transect}"


def _check_ids(c: Continuation, label: str, first: int, last: int) -> None:
    """Exactly one new time point, every id of the project's own transect, and the new one inside its years."""
    if len(c.new_ids) != NEW_TIME_POINTS:
        raise _refused(f"A continuation adds exactly one time point, and {len(c.new_ids)} were asked for "
                       f"({', '.join(c.new_ids) or 'none'})")
    for short_id in tuple(c.new_ids) + tuple(c.expect):
        if not short_id.startswith(label + "_") or not ID_PARTS.match(short_id):
            raise _refused(f"{short_id} is not a time point of {label}, whose project is {c.psx}")
    gap = c.new_ids[0]
    year = int(ID_PARTS.match(gap).group("year"))
    if not first <= year <= last:
        renamed = psx_name(*label.split("_"), min(first, year), max(last, year))
        raise _refused(f"{gap}'s year {year} lies outside the project's years {first} to {last}; adding it "
                       f"would rename the project to {renamed}, which a continuation never does")


def _check_record_place(manifest: str, folder: str, label: str) -> None:
    """The before record sits at <transect folder>/record/continuation_<YYYYMMDD-HHMMSS>/before_manifest.json."""
    stamp = os.path.dirname(manifest)
    record = os.path.dirname(stamp)
    if (os.path.basename(manifest) != MANIFEST_NAME or not RECORD_STAMP.match(os.path.basename(stamp))
            or os.path.basename(record) != RECORD_FOLDER or os.path.dirname(record) != os.path.dirname(folder)):
        raise _refused(f"The before record {manifest} is not a before record of {label}: one sits at "
                       f"{os.path.dirname(folder)}/{RECORD_FOLDER}/continuation_<YYYYMMDD-HHMMSS>/{MANIFEST_NAME}")


# --- the project file and its chunks --------------------------------------------


def _check_psx_document(psx: str) -> None:
    """The project file is the small XML document Metashape writes, naming its own project.zip."""
    try:
        size = os.path.getsize(psx)
        if size > MAX_PSX_BYTES:
            raise _refused(f"The project file {psx} holds {size} bytes, too many for a Metashape project file")
        with open(psx, "rb") as handle:
            root = time_point_result.ElementTree.fromstring(handle.read(MAX_PSX_BYTES))
    except ContinuationRefused:
        raise
    except (OSError, time_point_result.ElementTree.ParseError) as exc:
        raise _refused(f"The project file {psx} is not a Metashape project file "
                       f"({type(exc).__name__}: {exc})") from exc
    if root.tag != "document" or root.get("path") != PSX_INDEX_PATH:
        raise _refused(f"The project file {psx} is not a Metashape project file that names its own {PROJECT_ZIP}")


def _chunk_table(psx: str) -> dict:
    """time_point_result.psx_chunk_table, refused with its sentence when the project does not read."""
    try:
        return time_point_result.psx_chunk_table(psx)
    except time_point_result.ResultError as exc:
        raise _refused(str(exc)) from exc


def chunk_list_difference(chunks: Sequence[Mapping], expected: Sequence[str]) -> str:
    """How the saved chunks differ from the expected labels, key by key, or "" when they are equal."""
    found = [chunk["label"] for chunk in chunks]
    if found == list(expected):
        return ""
    if sorted(found) == sorted(expected):
        return f"the project holds the same chunks in another order ({', '.join(found)})"
    if len(found) == len(expected):
        return ", ".join(f"the chunk with key {chunk['key']} is labelled {chunk['label']} where {want} is expected"
                         for chunk, want in zip(chunks, expected) if chunk["label"] != want)
    parts = [f"{want} is expected and is not in the project" for want in expected if want not in found]
    parts += [f"{have} is in the project and is not expected" for have in found if have not in expected]
    return ", ".join(parts)


def _check_chunk_list(psx: str, chunks: Sequence[Mapping], c: Continuation, cap: int) -> None:
    """The saved chunks are the expected ones, key by key, none is the gap, and one more fits under the cap."""
    labels = [chunk["label"] for chunk in chunks]
    seen = set()
    for label in labels:
        if label in seen:
            raise _refused(f"The project {psx} is damaged: two chunks carry the label {label}")
        seen.add(label)
    gap = c.new_ids[0]
    if gap in labels:
        raise _refused(f"{gap} is already a chunk of the project {psx}; a continuation never rebuilds a built chunk")
    difference = chunk_list_difference(chunks, c.expect)
    if difference:
        raise _refused(f"The project {psx} holds the chunks {', '.join(labels) or 'none'} and --expect-chunks names "
                       f"{', '.join(c.expect)}: {difference}")
    if len(labels) + NEW_TIME_POINTS > cap:
        raise _refused(f"The project {psx} holds {len(labels)} chunks, and its limit of {cap} chunks leaves no room "
                       f"for {gap}")


def _inside(base: Path, relative: str, what: str, psx: str) -> Path:
    """base/relative when `relative` is a plain path inside `base`; refused otherwise."""
    parts = relative.split("/") if relative else []
    if not parts or relative.startswith("/") or any(part in ("", ".", "..") for part in parts):
        raise _refused(f"The project {psx} names a {what} at {relative[:80]!r}, which is not a folder inside the "
                       "project")
    return base.joinpath(*parts)


def _read(archive: Path, what: str):
    """time_point_result.read_doc, refused with its sentence."""
    try:
        return time_point_result.read_doc(archive, what)
    except time_point_result.ResultError as exc:
        raise _refused(str(exc)) from exc


def _check_chunk_contents(psx: str, chunk: Mapping) -> None:
    """A built chunk holds photos, and each of its frames holds a model whose file is on disk."""
    files = Path(psx[:-len(PSX_SUFFIX)] + FILES_SUFFIX)
    name = f"The chunk {chunk['label']} (key {chunk['key']})"
    archive = _inside(files, chunk["path"], "chunk", psx)
    doc = _read(archive, "chunk")
    cameras = doc.find("cameras")
    if cameras is None or not list(cameras):
        raise _refused(f"{name} holds no photos, so it is not a built chunk")
    frames = doc.find("frames")
    if frames is None or not list(frames):
        raise _refused(f"{name} holds no frame, so it is not a built chunk")
    for frame in frames:
        frame_zip = _inside(archive.parent, frame.get("path") or "", "frame", psx)
        model = _read(frame_zip, "frame").find("model")
        if model is None or not model.get("path"):
            raise _refused(f"{name} holds no model, so it is not a built chunk")
        model_file = _inside(frame_zip.parent, model.get("path"), "model", psx)
        if not model_file.is_file():
            raise _refused(f"{name} holds a model, but its model file {model_file.relative_to(files).as_posix()} "
                           "is not on disk")


def _check_frame_records(expect: Sequence[str], frames_dir: str) -> None:
    """Every built time point keeps its frames folder and its frame record."""
    for label in expect:
        folder = os.path.join(frames_dir, label)
        record = folder + time_point_result.FRAME_RECORD_SUFFIX
        if not os.path.isdir(folder):
            raise _refused(f"{label} has no frames folder ({folder}), so its photos cannot be proven unchanged")
        if not os.path.isfile(record):
            raise _refused(f"{label} has no frame record ({record}), so its photos cannot be proven unchanged")


# --- open elsewhere ----------------------------------------------------------------


def _parent_pid(proc_root: str, pid: int) -> Optional[int]:
    """The parent of `pid` from <proc_root>/<pid>/stat, or None when it cannot be read."""
    try:
        with open(os.path.join(proc_root, str(pid), "stat"), encoding="utf-8", errors="replace") as handle:
            text = handle.read(4096)
        return int(text.rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):  # silent-ok: a process that ended has no parent to follow
        return None


def own_line(proc_root: str = PROC_ROOT) -> set:
    """This process and every process above it: the launcher, its shell and the driver are not other programs."""
    pids, pid = set(), os.getpid()
    while pid and pid not in pids:
        pids.add(pid)
        pid = _parent_pid(proc_root, pid) or 0
    return pids


def _process_name(entry: str) -> str:
    """The short name of a process, or "unknown"."""
    try:
        with open(os.path.join(entry, "comm"), encoding="utf-8", errors="replace") as handle:
            return handle.read(64).strip() or "unknown"
    except OSError:  # silent-ok: the name only decorates the sentence
        return "unknown"


def _names_project(text: str, psx: str, files: str) -> bool:
    """True when a command-line word or an open file is the project file or lies inside its .files folder."""
    text = text.split("=", 1)[1] if text.startswith("-") and "=" in text else text
    path = os.path.normpath(text) if os.path.isabs(text) else text
    return path == psx or path == files or path.startswith(files + os.sep)


def _holder(proc_root: str, pid: str, psx: str, files: str) -> str:
    """How process `pid` has the project, as words after "process <pid> (<name>)", or ""."""
    entry = os.path.join(proc_root, pid)
    try:
        with open(os.path.join(entry, "cmdline"), "rb") as handle:
            words = handle.read(MAX_CMDLINE_BYTES).split(b"\0")
        if any(_names_project(word.decode("utf-8", "replace"), psx, files) for word in words if word):
            return "was started on it"
        for fd in os.listdir(os.path.join(entry, "fd")):
            target = os.readlink(os.path.join(entry, "fd", fd))
            if _names_project(target, psx, files):
                return f"holds {target} open"
    except OSError:  # silent-ok: another user's process, or one that ended while it was read, cannot hold our project
        return ""
    return ""


def _holders(psx: str, proc_root: str) -> list:
    """[(pid, name, words)] for every process outside this one's line that has the project."""
    files = psx[:-len(PSX_SUFFIX)] + FILES_SUFFIX
    mine = own_line()
    found = []
    try:
        pids = sorted((p for p in os.listdir(proc_root) if p.isdigit()), key=int)
    except OSError as exc:
        raise _refused(f"The process table {proc_root} could not be read ({exc}), so Voyager 1 cannot tell whether "
                       f"another program has {psx} open") from exc
    for pid in pids:
        if int(pid) in mine:
            continue
        words = _holder(proc_root, pid, psx, files)
        if words:
            found.append((int(pid), _process_name(os.path.join(proc_root, pid)), words))
    return found


def _processing_lock_words(folder: str) -> str:
    """Words when another process holds the folder's processing lock, else ""; probes without creating it."""
    path = os.path.join(folder, PROCESSING_LOCK)
    try:
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return ""
    except OSError as exc:
        return f"its processing lock {path} could not be read ({exc})"
    try:
        fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return f"its processing lock {path} is held by another process"
    except OSError as exc:
        return f"its processing lock {path} could not be tested ({exc})"
    else:
        fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        os.close(handle)
    return ""


def open_elsewhere(psx: str, *, proc_root: str = PROC_ROOT, processing_lock: bool = True) -> str:
    """One sentence when another program has the project open, else "".

    Parameters:
        psx: the absolute project file.
        proc_root: the process table to read.
        processing_lock: False inside step 1, which holds the folder's lock itself.
    """
    files = psx[:-len(PSX_SUFFIX)] + FILES_SUFFIX
    lock = os.path.join(files, METASHAPE_LOCK)
    holders = _holders(psx, proc_root)
    if os.path.lexists(lock):
        holding = [h for h in holders if h[2] == f"holds {lock} open"]
        who = (f", held open by process {holding[0][0]} ({holding[0][1]})" if holding else
               ", which no running process holds: a Metashape that ended without closing the project left it, and "
               "nothing is built until it is gone")
        return _sentence(f"The project {psx} carries Metashape's lock file {lock}{who}")
    if holders:
        pid, name, words = holders[0]
        return _sentence(f"The project {psx} is open in another program: process {pid} ({name}) {words}")
    words = _processing_lock_words(os.path.dirname(psx)) if processing_lock else ""
    if words:
        return _sentence(f"The project folder {os.path.dirname(psx)} is in use: {words}")
    return ""


# --- the hold ----------------------------------------------------------------------


def hold_of(facts_by_id: Mapping, readable_id: str) -> tuple:
    """(held_by, copy) of a row's continuation hold, blank strings when it carries none."""
    section = ((facts_by_id or {}).get(readable_id) or {}).get(HOLD_SECTION) or {}

    def value(key):
        cell = section.get(key) or {}
        return str(cell.get("value") or "").strip() if isinstance(cell, Mapping) else ""

    return value(HELD_BY_KEY), value(COPY_KEY)


def held_sentence(label: str, held_by: str, copy: str) -> str:
    """The sibling rule's sentence for a continuation hold (identical in the desktop's and the driver's copies)."""
    batch = held_by.split(HOLD_TURN_MARK, 1)[0] if HOLD_TURN_MARK in held_by else held_by
    return f"{label} is held: the continuation of working copy {copy or 'unnamed'} is running (batch {batch})"


def hold_refusal(label: str, rows: Sequence[Mapping], facts_by_id: Mapping, hold_id: str) -> str:
    """One sentence unless every row of the transect carries this turn's own hold, else "".

    The driver writes the hold on every row before the build may start; a
    row without it, or with another turn's, means this turn does not own the
    transect.
    """
    for row in rows:
        short_id = row.get("readable_id")
        held_by, _copy = hold_of(facts_by_id, short_id)
        if held_by != hold_id:
            what = f"carries the hold {held_by}" if held_by else "carries no hold"
            return _sentence(f"{label} is not held by this turn ({hold_id}); nothing was built: {short_id} {what}")
    return ""


def transect_hold_refusal(c: Continuation, rows, facts_by_id) -> str:
    """hold_refusal over the registry rows of the continued transect, "" when every row carries c.hold_id.

    Parameters:
        rows: every registry row (registry_client.all_rows()), None when the registry could not be read.
        facts_by_id: every row's facts (registry_client.all_fact_sections_by_id()), or None.
    """
    gap = c.new_ids[0] if c.new_ids else ""
    if not c.hold_id:
        return _sentence(f"The continuation of {gap} was handed no hold id, so the transect's hold cannot be "
                         "proven and nothing was built")
    parts = ID_PARTS.match(gap)
    if rows is None or facts_by_id is None or parts is None:
        return _sentence(f"The registry could not be read, so the hold {c.hold_id} on the rows of {gap}'s "
                         "transect cannot be proven and nothing was built")
    site, transect = parts.group("site"), parts.group("transect")
    mine = [row for row in rows if row.get("site") == site and row.get("transect") == transect]
    if not any(row.get("readable_id") == gap for row in mine):
        return _sentence(f"The registry holds no row {gap}, so nothing was built")
    return hold_refusal(f"{site}_{transect}", mine, facts_by_id, c.hold_id)


# --- the before record ---------------------------------------------------------------


def _plain_relative(path) -> bool:
    """True for a relative path with no empty, '.' or '..' part and no NUL."""
    if not isinstance(path, str) or not path or path.startswith("/") or "\x00" in path:
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))


def _whole_number(value) -> bool:
    """True for an int that is not a bool and not negative."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _file_entry(manifest: str, entry) -> tuple:
    """(path, entry) for one valid line of the record's file list; refused otherwise."""
    if not isinstance(entry, Mapping) or not _plain_relative(entry.get("path")):
        shown = entry.get("path") if isinstance(entry, Mapping) else entry
        raise _refused(f"The before record {manifest} names the file {str(shown)[:80]!r}, which is not a plain path "
                       "inside the project")
    kind = entry.get("kind")
    good = _whole_number(entry.get("size")) and _whole_number(entry.get("mtime_ns"))
    if kind == "file":
        good = good and isinstance(entry.get("sha256"), str) and bool(SHA256_HEX.match(entry["sha256"]))
    elif kind == "link":
        good = good and isinstance(entry.get("target"), str)
    else:
        good = False
    if not good:
        raise _refused(f"The before record {manifest} lists {entry['path']} without a whole kind, size, time and "
                       "fingerprint")
    return entry["path"], entry


def read_manifest(path: str, folder: str) -> dict:
    """The before record of `folder`, checked: {"path", "files": {relative path: entry}, "chunks": [...]}.

    Raises:
        ContinuationRefused: when it cannot be read, is not format 1, is not
            complete, is the record of another folder, or holds a line that
            is not whole.
    """
    try:
        size = os.stat(path).st_size
        if size > MAX_MANIFEST_BYTES:
            raise _refused(f"The before record {path} holds {size} bytes, more than a before record needs")
        with open(path, "rb") as handle:
            raw = handle.read(MAX_MANIFEST_BYTES + 1)
    except ContinuationRefused:
        raise
    except OSError as exc:
        raise _refused(f"The before record {path} could not be read ({type(exc).__name__}: {exc})") from exc
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise _refused(f"The before record {path} could not be read as JSON ({type(exc).__name__})") from exc
    if not isinstance(doc, dict):
        raise _refused(f"The before record {path} is not a JSON object")
    if doc.get("format") != MANIFEST_FORMAT or isinstance(doc.get("format"), bool):
        raise _refused(f"The before record {path} is format {doc.get('format')}, and Voyager 1 reads format "
                       f"{MANIFEST_FORMAT}")
    if doc.get("complete") is not True:
        raise _refused(f"The before record {path} is not complete: the driver had not finished writing it")
    if doc.get("root") != folder:
        raise _refused(f"The before record {path} is the record of {doc.get('root')}, not of {folder}")
    if not isinstance(doc.get("files"), list) or not isinstance(doc.get("chunks"), list):
        raise _refused(f"The before record {path} holds no file list or no chunk table")
    files = {}
    for line in doc["files"]:
        rel, entry = _file_entry(path, line)
        if rel in files:
            raise _refused(f"The before record {path} lists {rel} twice")
        files[rel] = entry
    return {"path": path, "files": files, "chunks": doc["chunks"]}


def _check_manifest_chunks(doc: Mapping, chunks: Sequence[Mapping]) -> None:
    """The record's chunk table equals the project's, key, label and path."""
    recorded = doc["chunks"]
    for index, chunk in enumerate(chunks):
        line = recorded[index] if index < len(recorded) else None
        same = isinstance(line, Mapping) and all(line.get(k) == chunk[k] for k in ("key", "label", "path"))
        if not same:
            listed = (f"lists the chunk with key {line.get('key')} as {line.get('label')} at {line.get('path')}"
                      if isinstance(line, Mapping) else f"lists no chunk with key {chunk['key']}")
            raise _refused(f"The before record {doc['path']} does not describe the project's chunks: the before "
                           f"record {listed}, and the project holds {chunk['label']} at {chunk['path']}")
    if len(recorded) != len(chunks):
        raise _refused(f"The before record {doc['path']} lists {len(recorded)} chunks, and the project holds "
                       f"{len(chunks)}")


def allowed_changed(stem: str) -> frozenset:
    """The files a build may rewrite in place, relative to the project folder."""
    return frozenset(name.format(stem=stem) for name in ALLOWED_CHANGED)


def way_back_refusal(c: Continuation, outcome: str) -> str:
    """"" when the driver's saved copies are there and equal the before record, else one sentence ending in
    `outcome`; step 1 asks right before its save, since Metashape's save is in place and not atomic."""
    try:
        manifest = checked_path(c.manifest, "The before record")
        check_way_back(c, read_manifest(manifest, os.path.dirname(c.psx)), outcome)
    except ContinuationRefused as exc:
        return _ending(str(exc), outcome)
    except (OSError, ValueError) as exc:
        return _sentence(f"The saved copies of {c.psx} could not be checked ({type(exc).__name__}: {exc}), so "
                         f"{outcome}")
    return ""


def changed_before_build() -> frozenset:
    """The files that may differ from the before record at the check before the build."""
    return frozenset(CHANGED_BEFORE_BUILD)


def _stem(psx: str) -> str:
    """The project's name without its folder and .psx."""
    name = os.path.basename(psx)
    return name[:-len(PSX_SUFFIX)] if name.endswith(PSX_SUFFIX) else name


def saved_copies(c: Continuation) -> dict:
    """{path in the project: the driver's saved copy of it}, for the four files a build rewrites.

    The copies sit beside the before record, in <record folder>/saved/ under
    the file's own path in the project (design A3, the driver's protect stage).
    """
    record = os.path.dirname(c.manifest)
    stem = _stem(c.psx)
    return {rel: os.path.join(record, SAVED_FOLDER, rel) for rel in (name.format(stem=stem) for name in SAVED_FILES)}


def _ending(sentence: str, outcome: str) -> str:
    """`sentence` as one sentence ending ", so <outcome>", unless it already ends with `outcome`."""
    flat = " ".join(str(sentence).split()).rstrip(".")
    return _sentence(flat if flat.endswith(outcome) else f"{flat}, so {outcome}")


def check_way_back(c: Continuation, doc: Mapping, outcome: str = "nothing was built") -> None:
    """Refuse unless each saved copy is a plain file of one name, reached without a link, equal to its record line.

    Metashape's save rewrites the project file and its index in place and
    is not atomic: after a cut save these copies are the way back. Each is
    compared by size and SHA-256 with the record's line for the file it
    copies. `outcome` ends each refusal: what was left undone.

    Raises:
        ContinuationRefused: one sentence naming the copy.
    """
    for rel, path in saved_copies(c).items():
        entry = doc["files"].get(rel)
        if not isinstance(entry, Mapping) or entry.get("kind") != "file":
            raise _refused(f"The before record {c.manifest} lists no file {rel}, so its saved copy {path} cannot be "
                           f"proven as the way back and {outcome}")
        _check_saved_copy(c, rel, path, entry, outcome)


def _check_saved_copy(c: Continuation, rel: str, path: str, entry: Mapping, outcome: str) -> None:
    """Refuse unless the saved copy `path` of the project's `rel` can bring that file back (check_way_back)."""
    try:
        checked_path(path, f"The saved copy of {rel}")
        info = os.lstat(path)
    except ContinuationRefused as exc:
        raise _refused(_ending(str(exc), outcome)) from None
    except FileNotFoundError:
        raise _refused(f"The saved copy of {rel} at {path}, the way back if Metashape's save is cut, is missing, "
                       f"so {outcome}") from None
    except OSError as exc:
        raise _refused(f"The saved copy of {rel} at {path} could not be read ({exc}), so {outcome}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise _refused(f"The saved copy of {rel} at {path} is not a plain file, so {outcome}")
    _check_one_name(c, rel, path, info, outcome)
    if info.st_size != entry["size"]:
        words = f"its size: {entry['size']} bytes in the record, {info.st_size} in the copy"
    else:
        words = _hash_one(os.path.join(os.path.dirname(c.manifest), SAVED_FOLDER), rel, entry)
        words = SHA_WORDS if words.endswith(f"({SHA_WORDS})") else words
    if words:
        raise _refused(f"The saved copy of {rel} at {path} does not match the before record ({words}), so it "
                       f"is no way back and {outcome}")


def _check_one_name(c: Continuation, rel: str, path: str, info: os.stat_result, outcome: str) -> None:
    """Refuse a saved copy that is the live file under a second name, or that has any second name (a hard link).

    A rewrite in place through any of its names changes the copy too, so
    such a copy is no way back even while its bytes equal the record.
    """
    live = os.path.join(os.path.dirname(c.psx), rel)
    try:
        now = os.lstat(live)
    except OSError:  # silent-ok: a live file that is not there cannot share the copy; the link count still counts
        now = None
    if now is not None and (now.st_dev, now.st_ino) == (info.st_dev, info.st_ino):
        raise _refused(f"The saved copy of {rel} at {path} is the project's own {rel} under a second name (a hard "
                       f"link), which a rewrite in place would change too, so it is no way back and {outcome}")
    if info.st_nlink > 1:
        raise _refused(f"The saved copy of {rel} at {path} has {info.st_nlink} names on its disk (a hard link), "
                       f"which a rewrite through another name would change too, so it is no way back and {outcome}")


def allowed_new(rel: str, stem: str, new_key: int, gap_id: str) -> bool:
    """True when `rel` is a file a build of `gap_id` into chunk key `new_key` may add."""
    folders = tuple(f.format(stem=stem, key=new_key, gap=gap_id) for f in ALLOWED_NEW_FOLDERS)
    files = {f.format(gap=gap_id) for f in ALLOWED_NEW_FILES}
    return rel in files or rel.startswith(folders)


def _walk(folder: str) -> tuple:
    """({relative path: (kind, size, mtime_ns, link target)}, [problems]) of every file and link under `folder`."""
    found, problems, pending = {}, [], [""]
    while pending:
        rel_dir = pending.pop()
        here = os.path.join(folder, rel_dir) if rel_dir else folder
        try:
            entries = list(os.scandir(here))
        except OSError as exc:
            problems.append(f"the folder {rel_dir or '.'} could not be listed ({exc})")
            continue
        for entry in entries:
            rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                found[rel] = ("link", 0, info.st_mtime_ns, os.readlink(entry.path))
            elif stat.S_ISDIR(info.st_mode):
                pending.append(rel)
            elif stat.S_ISREG(info.st_mode):
                found[rel] = ("file", info.st_size, info.st_mtime_ns, None)
            else:
                problems.append(f"{rel} is neither a file nor a link")
    return found, problems


def _stat_difference(entry: Mapping, now: tuple) -> str:
    """Words for how a file's kind, link, size or time differs from its record line, or ""."""
    kind, size, mtime_ns, target = now
    if kind != entry["kind"]:
        return f"a {entry['kind']} before, a {kind} now"
    if kind == "link" and target != entry["target"]:
        return f"its link target: {entry['target']} before, {target} now"
    if kind == "file" and size != entry["size"]:
        return f"its size: {entry['size']} bytes before, {size} now"
    if mtime_ns != entry["mtime_ns"]:
        return f"its modification time: {entry['mtime_ns']} ns before, {mtime_ns} now"
    return ""


def _hash_one(folder: str, rel: str, entry: Mapping) -> str:
    """"" when the file's SHA-256 equals its record line, else the difference."""
    path = os.path.join(folder, rel)
    try:
        before = os.stat(path, follow_symlinks=False)
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(HASH_BLOCK_BYTES), b""):
                digest.update(block)
        after = os.stat(path, follow_symlinks=False)
    except OSError as exc:
        return f"{rel} could not be read ({exc})"
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        return f"{rel} changed while it was read"
    if digest.hexdigest() != entry["sha256"]:
        return f"{rel} differs from the before record (its SHA-256)"
    return ""


def _hash_differences(folder: str, entries: Sequence[tuple], workers: int, say: Optional[Callable]) -> list:
    """The SHA-256 differences of `entries` ([(rel, record line)]), read by `workers` threads."""
    total_bytes = sum(entry["size"] for _rel, entry in entries)
    if say:
        say(f"  Reading {len(entries)} files ({total_bytes / 1e9:.1f} GB) against the before record.")
    differences, done, done_bytes, said_at = [], 0, 0, time.monotonic()
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for (rel, entry), words in zip(entries, pool.map(lambda pair: _hash_one(folder, *pair), entries)):
            done, done_bytes = done + 1, done_bytes + entry["size"]
            if words:
                differences.append(words)
            if say and time.monotonic() - said_at >= PROGRESS_SECONDS:
                said_at = time.monotonic()
                say(f"  Read {done} of {len(entries)} files ({done_bytes / 1e9:.1f} of {total_bytes / 1e9:.1f} GB).")
    return differences


def compare_with_manifest(doc: Mapping, folder: str, *, stem: str, new_key: int, gap_id: str,
                          workers: int = HASH_WORKERS, say: Optional[Callable] = None,
                          after_build: bool = False) -> list:
    """Every way the project folder differs from its before record, beyond what a run may change or add.

    A file of the record must be there with the same kind, link target,
    size, time and SHA-256, apart from the ones that may change: before the
    build only the processing lock, status.csv and analysis_params.yaml
    (changed_before_build), after it also the project file and its index
    (allowed_changed). A file the record does not list must be one a build
    of `gap_id` adds. The fingerprints are read only when nothing cheaper
    differs.

    Returns:
        The differences as phrases, [] when there is none.
    """
    found, differences = _walk(folder)
    changing = allowed_changed(stem) if after_build else changed_before_build()
    to_hash = []
    for rel in sorted(doc["files"]):
        entry = doc["files"][rel]
        if rel in changing:
            continue
        now = found.get(rel)
        if now is None:
            differences.append(f"{rel} is in the before record and is missing")
            continue
        words = _stat_difference(entry, now)
        if words:
            differences.append(f"{rel} differs from the before record ({words})")
        elif entry["kind"] == "file":
            to_hash.append((rel, entry))
    for rel in sorted(found):
        if rel not in doc["files"] and rel not in changing and not allowed_new(rel, stem, new_key, gap_id):
            differences.append(f"{rel} is new")
    if differences:
        return differences
    return _hash_differences(folder, to_hash, workers, say)


# --- the two checks --------------------------------------------------------------------


def check_project(c: Continuation, *, cap: int, frames_dir: str, proc_root: str = PROC_ROOT,
                  processing_lock: bool = True) -> dict:
    """Everything about the project a continuation needs, short of the before record; refused otherwise.

    Parameters:
        c: the continuation.
        cap: processing.max_chunks_per_psx.
        frames_dir: the project folder's frames/ folder.
        proc_root: the process table to read.
        processing_lock: False inside step 1, which holds the folder's lock itself.

    Returns:
        {"folder", "label", "stem", "chunks": [{key, label, path}], "next_key"}.
    """
    psx = checked_path(c.psx, "The project")
    if not psx.endswith(PSX_SUFFIX):
        raise _refused(f"The project {psx} is not a {PSX_SUFFIX} file")
    site, transect, label = _check_place(psx, c.new_ids[0] if c.new_ids else "")
    first, last = _psx_years(psx, site, transect)
    _check_ids(c, label, first, last)
    if not os.path.isfile(psx):
        raise _refused(f"The project {psx} is not on disk")
    folder = os.path.dirname(psx)
    if os.path.normpath(str(frames_dir)) != os.path.join(folder, "frames"):
        raise _refused(f"The frames folder {frames_dir} is not the frames folder of {folder}")
    words = open_elsewhere(psx, proc_root=proc_root, processing_lock=processing_lock)
    if words:
        raise _refused(words)
    _check_psx_document(psx)
    table = _chunk_table(psx)
    _check_chunk_list(psx, table["chunks"], c, cap)
    for chunk in table["chunks"]:
        _check_chunk_contents(psx, chunk)
    _check_frame_records(c.expect, str(frames_dir))
    return {"folder": folder, "label": label, "stem": os.path.basename(psx)[:-len(PSX_SUFFIX)],
            "chunks": table["chunks"], "next_key": table["next_key"]}


def check_continuation(c: Continuation, *, cap: int, frames_dir: str, proc_root: str = PROC_ROOT,
                       workers: int = HASH_WORKERS, say: Optional[Callable] = None) -> None:
    """Refuse the continuation, before the project is touched, unless everything holds.

    check_project's checks, then the before record: it sits in this
    transect's record folder, is complete, describes this folder and its
    chunks, and every file equals it apart from what a build may change or
    add (compare_with_manifest).

    Raises:
        ContinuationRefused: one sentence naming the exact difference.
    """
    manifest = checked_path(c.manifest, "The before record")
    facts = check_project(c, cap=cap, frames_dir=frames_dir, proc_root=proc_root)
    _check_record_place(manifest, facts["folder"], facts["label"])
    doc = read_manifest(manifest, facts["folder"])
    _check_manifest_chunks(doc, facts["chunks"])
    check_way_back(c, doc)
    differences = compare_with_manifest(doc, facts["folder"], stem=facts["stem"], new_key=facts["next_key"],
                                        gap_id=c.new_ids[0], workers=workers, say=say)
    if differences:
        shown = ", ".join(differences[:MAX_DIFFERENCES_SHOWN])
        more = f", and {len(differences) - MAX_DIFFERENCES_SHOWN} more" if len(differences) > MAX_DIFFERENCES_SHOWN \
            else ""
        raise _refused(f"The project folder {facts['folder']} differs from its before record {manifest} in "
                       f"{len(differences)} place(s): {shown}{more}")

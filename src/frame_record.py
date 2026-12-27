#!/usr/bin/env python3
"""The frame record of extraction: every frame step 0 wrote, by name, bytes and SHA-256.

Module:  src/frame_record.py
Purpose: write one JSON record beside a season's frame folder,
         <processing folder>/frames/<short id>.frame_record.json, listing every
         frame's name, bytes and SHA-256 and the decode path ffmpeg used
         (graphics card or software). Step 0 writes it after a timepoint's last
         part and before it marks the timepoint extracted; the shared frame
         codec reads it (frames_codec.py compress --expect) so a compressed
         season is proven against the frames as they were extracted. Run as a
         command, it writes the same record for a frame folder that already
         exists (a season extracted before step 0 wrote records).
Inputs:  a season's frame folder (frames only: single TIFF files); its short id,
         which is the folder's own name; for step 0, the decode lines of each
         video part.
Outputs: the record file, written whole through <record>.partial and a rename;
         one line on standard output when run as a command.

Command line (dry run by default; --apply writes):
    /usr/bin/python3 -B src/frame_record.py --frames <folder> --short-id <id> [--apply] [--supersede]
Exit 0 when the record was written, would be written, or already lists these
frames; 1 when the folder or an existing record refuses it (one sentence says
why); 2 on bad input.

Rules: the record never sits inside the frame folder, so the codec's refusal of
a non-TIFF file there never meets it. A frame is never opened for writing. A
record that lists other frames is never overwritten and never left in force
once the frames are drawn afresh: step 0, after it drew them, and the command
with --supersede rename it beside itself as
<short id>.frame_record.superseded-<YYYYMMDD-HHMMSS>.json (Atlantic Standard
Time) and write the new record; without --supersede the command refuses and
says so. A superseded record is never read again here, by the frame codec
(only the current record is passed to --expect) or by the 3D move tool, which
carries it beside the frames. A record cut off by a
stopped run (not readable as JSON) is replaced, and the reply says so. A frame
that changes while it is read, or a folder that gains or loses a frame, stops
the record. Python 3.9 syntax and the standard library only: step 0 runs on
the interpreter Metashape ships.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import fcntl
import hashlib
import json
import os
import platform
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

RECORD_FORMAT = 1
RECORD_KIND = "frame record of extraction"
RECORD_SUFFIX = ".frame_record.json"
PARTIAL_SUFFIX = ".partial"
FRAME_SUFFIXES = (".tif", ".tiff")          # the frame codec's own rule (frames_codec.FRAME_SUFFIXES)
HASH_CHUNK_BYTES = 8 * 1024 * 1024
DEFAULT_WORKERS = 4
MAX_WORKERS = 64
MAX_SHORT_ID_CHARS = 200
WRITER_STEP0 = "step 0"
WRITER_BACKFILL = "backfill"
DECODE_GRAPHICS_CARD = "graphics card"
DECODE_SOFTWARE = "software"
DECODE_MIXED = "mixed"
DECODE_NOT_RECORDED = "not recorded"
ACTION_WRITTEN = "written"
ACTION_WOULD_WRITE = "would write"
ACTION_ALREADY_RECORDED = "already recorded"
ACTION_REPLACED_HALF_WRITTEN = "replaced a record cut off by a stopped run"
ACTION_WOULD_REPLACE_HALF_WRITTEN = "would replace a record cut off by a stopped run"
ACTION_SUPERSEDED = "written, the record of other frames set aside"
ACTION_WOULD_SUPERSEDE = "would set aside the record of other frames and write"
SUPERSEDED_INFIX = ".frame_record.superseded-"
SUPERSEDED_STAMP_FORMAT = "%Y%m%d-%H%M%S"
EXIT_OK, EXIT_REFUSED, EXIT_BAD_INPUT = 0, 1, 2
BYTES_PER_GB = 1_000_000_000
AST = timezone(timedelta(hours=-4))
FFMPEG_VERSION_LINE = re.compile(r"^ffmpeg version (\S+)", re.MULTILINE)
LIBAVCODEC_LINE = re.compile(r"^\s*libavcodec\s+(\d+)\.\s*(\d+)\.\s*(\d+)", re.MULTILINE)
TOOL_PATH = os.path.abspath(__file__)


class FrameRecordError(ValueError):
    """The folder or an existing record refuses the record; one sentence says what and where."""


class FrameRecordInputError(FrameRecordError):
    """An argument is wrong (a missing folder, a short id that is no plain name)."""


@dataclass(frozen=True)
class RecordResult:
    """What write_record did: its action, the record's path, and what it lists."""
    action: str
    path: Path
    frames: int
    total_bytes: int
    seconds: float
    superseded: Optional[Path] = None       # where a record of other frames was set aside (or would be)


def _plain_name(value: Any) -> bool:
    """True for one plain file name: no folder part, no control character, not hidden, not empty."""
    return (isinstance(value, str) and 0 < len(value) <= MAX_SHORT_ID_CHARS and value not in (".", "..")
            and not value.startswith(".") and "/" not in value and "\\" not in value
            and not any(ord(ch) < 32 for ch in value))


def record_path(frames_folder: Path, short_id: str) -> Path:
    """The record's path for a season's frame folder: <frames>/<short id>.frame_record.json.

    Parameters: frames_folder, the season's folder (<processing folder>/frames/<short id>);
    short_id, the season's short id, which must be the folder's own name.
    Returns the path beside the folder, never inside it.
    Raises FrameRecordInputError for a short id that is no plain name or is not the folder's name.
    Example: record_path(Path("/p/frames/SCP_T2_2023ann"), "SCP_T2_2023ann")
             == Path("/p/frames/SCP_T2_2023ann.frame_record.json")
    """
    if not _plain_name(short_id):
        raise FrameRecordInputError(
            f"The short id {short_id!r} is not a plain name (no folder part, no control character, "
            "not starting with a dot); no record was written.")
    folder = Path(frames_folder)
    if folder.name != short_id:
        raise FrameRecordInputError(
            f"The frame folder {folder} is named {folder.name!r}, not {short_id!r}; a season's frames "
            "sit in a folder named for its short id, so no record was written.")
    return folder.parent / f"{short_id}{RECORD_SUFFIX}"


def list_frames(folder: Path) -> List[Path]:
    """Every frame of a season folder, sorted by name, by the frame codec's own rule.

    Refuses (FrameRecordError) a folder that cannot be listed, holds no frames, or holds anything
    that is not a single TIFF file with a plain name: the codec refuses such a folder as well.
    """
    try:
        entries = sorted(Path(folder).iterdir(), key=lambda p: p.name)
    except OSError as exc:
        raise FrameRecordError(f"The frame folder {folder} cannot be listed ({exc.strerror or exc}); "
                               "no record was written.") from exc
    for entry in entries:
        if not entry.is_file() or not entry.name.lower().endswith(FRAME_SUFFIXES):
            raise FrameRecordError(f"{entry.name!r} in {folder} is not a TIFF frame; a frame folder holds "
                                   "frames only, so no record was written.")
        if not _plain_name(entry.name):
            raise FrameRecordError(f"{entry.name!r} in {folder} is not a plain frame file name (a control "
                                   "character or a backslash); no record was written.")
    if not entries:
        raise FrameRecordError(f"The frame folder {folder} holds no frames; no record was written.")
    return entries


def _digest_stream(handle: Any) -> Tuple[int, str]:
    """Read an open file to its end; return (bytes read, SHA-256 hex)."""
    digest = hashlib.sha256()
    count = 0
    while True:
        chunk = handle.read(HASH_CHUNK_BYTES)
        if not chunk:
            break
        digest.update(chunk)
        count += len(chunk)
    return count, digest.hexdigest()


def _same_file(before: os.stat_result, after: os.stat_result) -> bool:
    """True when two readings of one file show the same file, size and modification time."""
    return ((before.st_ino, before.st_dev, before.st_size, before.st_mtime_ns)
            == (after.st_ino, after.st_dev, after.st_size, after.st_mtime_ns))


def hash_frame(path: Path) -> Dict[str, Any]:
    """One frame's record line, {"name", "bytes", "sha256"}, read only.

    Raises FrameRecordError when the frame cannot be read, or when it changed while it was read
    (another size, modification time or file before and after, or fewer bytes read than it holds).
    """
    path = Path(path)
    try:
        before = os.stat(path)
        with open(path, "rb") as handle:
            count, sha = _digest_stream(handle)
            during = os.fstat(handle.fileno())
        after = os.stat(path)
    except OSError as exc:
        raise FrameRecordError(f"Frame {path.name} in {path.parent} cannot be read "
                               f"({exc.strerror or exc}); no record was written.") from exc
    if not (_same_file(before, during) and _same_file(before, after)) or count != before.st_size:
        raise FrameRecordError(f"Frame {path.name} in {path.parent} changed while it was read; no record "
                               "was written. Write the record once nothing writes the folder.")
    return {"name": path.name, "bytes": count, "sha256": sha}


def hash_frames(frames: Sequence[Path], workers: int = DEFAULT_WORKERS) -> List[Dict[str, Any]]:
    """The record lines of every frame, in the order given, hashed by `workers` threads."""
    if not isinstance(workers, int) or isinstance(workers, bool) or not 1 <= workers <= MAX_WORKERS:
        raise FrameRecordInputError(f"workers must be a whole number from 1 to {MAX_WORKERS}, not {workers!r}.")
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(hash_frame, frames))


def ffmpeg_versions(stderr_text: str) -> Dict[str, str]:
    """The ffmpeg and libavcodec versions from ffmpeg's banner, the first lines it writes to stderr.

    Example: ffmpeg_versions("ffmpeg version 6.1.1-3ubuntu5 ...\\n  libavcodec 60. 31.102 / ...")
             == {"ffmpeg": "6.1.1-3ubuntu5", "libavcodec": "60.31.102"}
    Returns an empty value for a key the text does not carry.
    """
    text = stderr_text if isinstance(stderr_text, str) else ""
    version = FFMPEG_VERSION_LINE.search(text)
    codec = LIBAVCODEC_LINE.search(text)
    return {"ffmpeg": version.group(1) if version else "",
            "libavcodec": ".".join(codec.groups()) if codec else ""}


def decode_part(video_path: str, *, hwaccel_args: Sequence[str], graphics_card_failed: bool,
                rate_fps: float, window: Optional[Sequence[float]], start_number: int, frames: int,
                ffmpeg_stderr: str) -> Dict[str, Any]:
    """One video part's decode line for the record, as step 0 ran it.

    Parameters: video_path, the part read; hwaccel_args, the hardware decode options tried first
    ([] when none was tried); graphics_card_failed, True when that decode failed and the software
    retry wrote the frames; rate_fps, the ffmpeg fps filter rate; window, (start s, length s) or
    None; start_number, the first frame number; frames, frames written; ffmpeg_stderr, the
    successful run's standard error (its banner names the versions).
    """
    on_card = bool(hwaccel_args) and not graphics_card_failed
    try:
        video_bytes: Optional[int] = os.path.getsize(video_path)
    except OSError:
        video_bytes = None          # the record still names the part; its size is unknown
    line = {"video": os.path.basename(video_path), "video_path": video_path, "video_bytes": video_bytes,
            "decode": DECODE_GRAPHICS_CARD if on_card else DECODE_SOFTWARE,
            "hwaccel_args": list(hwaccel_args) if on_card else [],
            "graphics_card_failed": bool(graphics_card_failed), "rate_fps": rate_fps,
            "window_s": list(window) if window is not None else None,
            "start_number": int(start_number), "frames": int(frames)}
    line.update(ffmpeg_versions(ffmpeg_stderr))
    return line


def _decode_block(parts: Optional[Sequence[Mapping[str, Any]]]) -> Dict[str, Any]:
    """The record's decode block: one summary path and the lines of every part."""
    if not parts:
        return {"path": DECODE_NOT_RECORDED, "parts": []}
    paths = {part.get("decode") for part in parts}
    summary = paths.pop() if len(paths) == 1 else DECODE_MIXED
    return {"path": summary, "parts": [dict(part) for part in parts]}


def build_record(folder: Path, short_id: str, lines: Sequence[Mapping[str, Any]], *, writer: str,
                 decode_parts: Optional[Sequence[Mapping[str, Any]]] = None) -> Dict[str, Any]:
    """The record document for a season's frame lines."""
    return {
        "record_format": RECORD_FORMAT, "kind": RECORD_KIND, "short_id": short_id,
        "frames_folder": Path(folder).name, "frames_folder_path": str(Path(folder).resolve()),
        "written_by": writer, "made_at": datetime.now(AST).isoformat(timespec="seconds"),
        "tool": {"name": "frame_record", "path": TOOL_PATH, "python": platform.python_version()},
        "frame_count": len(lines), "total_bytes": sum(int(line["bytes"]) for line in lines),
        "decode": _decode_block(decode_parts),
        "frames": [dict(line) for line in lines],
    }


def _frames_key(lines: Any) -> Optional[List[Tuple[Any, Any, Any]]]:
    """(name, bytes, sha256) of every line, or None when `lines` is not a list of mappings."""
    if not isinstance(lines, list) or not all(isinstance(line, dict) for line in lines):
        return None
    return [(line.get("name"), line.get("bytes"), line.get("sha256")) for line in lines]


def _existing_state(path: Path, lines: Sequence[Mapping[str, Any]]) -> str:
    """'absent', 'same', 'half written' (not readable as JSON) or the first difference, a sentence."""
    if not path.exists():
        return "absent"
    if not path.is_file():
        raise FrameRecordInputError(f"The record path {path} is a folder or another non-file; "
                                    "no record was written.")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise FrameRecordError(f"The record {path} exists but cannot be read ({exc.strerror or exc}); "
                               "it was left as it is.") from exc
    except UnicodeDecodeError:
        return "half written"
    try:
        doc = json.loads(text)
    except ValueError:
        return "half written"
    old = _frames_key(doc.get("frames")) if isinstance(doc, dict) else None
    new = _frames_key(list(lines))
    if old == new:
        return "same"
    return _first_difference(path, old or [], new or [])


def _first_difference(path: Path, old: Sequence[Tuple[Any, Any, Any]],
                      new: Sequence[Tuple[Any, Any, Any]]) -> str:
    """A sentence naming the first frame where an existing record and the folder disagree."""
    old_by_name = {entry[0]: entry for entry in old}
    new_by_name = {entry[0]: entry for entry in new}
    for name in sorted(set(old_by_name) | set(new_by_name), key=str):
        if old_by_name.get(name) != new_by_name.get(name):
            return (f"The record {path} lists other frames than the folder holds (first difference: "
                    f"frame {name}); it was left as it is and no record was written.")
    return f"The record {path} lists other frames than the folder holds; it was left as it is."


@contextlib.contextmanager
def _lock_folder(folder: Path) -> Iterator[None]:
    """Hold an exclusive lock on the folder that holds the record, through its own descriptor.

    No lock file is made. A second writer at the same moment is refused instead of waiting.
    """
    try:
        fd = os.open(str(folder), os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        raise FrameRecordError(f"The folder {folder} cannot be opened ({exc.strerror or exc}); "
                               "no record was written.") from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise FrameRecordError(f"Another writer is writing a record in {folder} now; no record was "
                                   "written by this one. Run it again once that writer ends.") from exc
        yield
    finally:
        os.close(fd)


def _write_whole(path: Path, doc: Mapping[str, Any]) -> None:
    """Write `doc` as JSON to <path>.partial, flush it to the disk, then rename it to `path`."""
    partial = Path(str(path) + PARTIAL_SUFFIX)
    data = (json.dumps(doc, indent=1, sort_keys=False) + "\n").encode("utf-8")
    try:
        fd = os.open(str(partial), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(str(partial), str(path))
        folder_fd = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(folder_fd)
        finally:
            os.close(folder_fd)
    except OSError as exc:
        with contextlib.suppress(OSError):
            partial.unlink()
        raise FrameRecordError(f"The record {path} could not be written ({exc.strerror or exc}); "
                               "no record was left under its name.") from exc


def _clear_stale_partial(path: Path) -> None:
    """Remove <record>.partial left by a stopped run; called only while the folder lock is held."""
    partial = Path(str(path) + PARTIAL_SUFFIX)
    if not partial.is_file():
        return
    try:
        partial.unlink()
    except OSError as exc:
        raise FrameRecordError(f"A partial record {partial} left by a stopped run cannot be removed "
                               f"({exc.strerror or exc}); no record was written.") from exc


def now_compact() -> str:
    """Now in Atlantic Standard Time as YYYYMMDD-HHMMSS, the stamp of a superseded record's name."""
    return datetime.now(AST).strftime(SUPERSEDED_STAMP_FORMAT)


def superseded_path(path: Path, short_id: str, stamp: str) -> Path:
    """<frames>/<short id>.frame_record.superseded-<stamp>.json beside the record at `path`."""
    return path.parent / f"{short_id}{SUPERSEDED_INFIX}{stamp}.json"


def _set_aside(path: Path, aside: Path) -> None:
    """Rename the record at `path` to `aside`; called only while the folder lock is held.

    A superseded record already under that name is never overwritten: the
    rename is refused, and both files stay as they are.
    """
    if os.path.lexists(str(aside)):
        raise FrameRecordError(f"The record {path} lists other frames, and {aside} already exists, so it "
                               "cannot be set aside under that name; both were left as they are and no "
                               "record was written. Run it again in a second.")
    try:
        os.rename(str(path), str(aside))
    except OSError as exc:
        raise FrameRecordError(f"The record {path} lists other frames and could not be set aside as {aside} "
                               f"({exc.strerror or exc}); it was left as it is.") from exc


def _listing_unchanged(folder: Path, frames: Sequence[Path]) -> None:
    """Refuse when the folder gained or lost a frame while the frames were read."""
    now = [p.name for p in list_frames(folder)]
    if now != [p.name for p in frames]:
        raise FrameRecordError(f"The frame folder {folder} changed while it was read (frames were added "
                               "or removed); no record was written.")


def write_record(frames_folder: Path, short_id: str, *, writer: str, apply: bool,
                 decode_parts: Optional[Sequence[Mapping[str, Any]]] = None,
                 workers: int = DEFAULT_WORKERS, supersede: bool = False) -> RecordResult:
    """Hash every frame of a season folder and write (or, when apply is False, plan) its record.

    Parameters: frames_folder, <processing folder>/frames/<short id>; short_id, the folder's name;
    writer, WRITER_STEP0 or WRITER_BACKFILL; apply, False for a dry run that changes nothing;
    decode_parts, step 0's decode_part lines (None when unknown); workers, hashing threads;
    supersede, True to rename an existing record that lists other frames to
    <short id>.frame_record.superseded-<YYYYMMDD-HHMMSS>.json beside it and write the new one
    (step 0 after it drew the frames afresh, or the command's --supersede); False refuses it.
    Returns a RecordResult (its `superseded` names the set-aside record). Raises
    FrameRecordError when the folder or an existing record refuses it, FrameRecordInputError on
    a bad argument. A superseded record is never read.
    """
    started = time.monotonic()
    folder = Path(frames_folder)
    if writer not in (WRITER_STEP0, WRITER_BACKFILL):
        raise FrameRecordInputError(f"writer must be {WRITER_STEP0!r} or {WRITER_BACKFILL!r}, not {writer!r}.")
    path = record_path(folder, short_id)
    if not folder.is_dir():
        raise FrameRecordInputError(f"The frame folder {folder} does not exist or is not a folder; "
                                    "no record was written.")
    lock = _lock_folder(path.parent) if apply else contextlib.nullcontext()
    with lock:
        if apply:
            _clear_stale_partial(path)
        frames = list_frames(folder)
        lines = hash_frames(frames, workers)
        _listing_unchanged(folder, frames)
        state = _existing_state(path, lines)
        total = sum(int(line["bytes"]) for line in lines)
        if state == "same":
            return RecordResult(ACTION_ALREADY_RECORDED, path, len(lines), total, _since(started))
        differs = state not in ("absent", "half written")
        if differs and not supersede:
            raise FrameRecordError(f"{state} Run again with --supersede to set it aside as "
                                   f"{superseded_path(path, short_id, '<YYYYMMDD-HHMMSS>').name} and write "
                                   "the record of these frames.")
        aside = superseded_path(path, short_id, now_compact()) if differs else None
        if not apply:
            action = (ACTION_WOULD_SUPERSEDE if differs else
                      ACTION_WOULD_WRITE if state == "absent" else ACTION_WOULD_REPLACE_HALF_WRITTEN)
            return RecordResult(action, path, len(lines), total, _since(started), aside)
        if aside is not None:
            _set_aside(path, aside)
        _write_whole(path, build_record(folder, short_id, lines, writer=writer, decode_parts=decode_parts))
    action = (ACTION_SUPERSEDED if differs else
              ACTION_WRITTEN if state == "absent" else ACTION_REPLACED_HALF_WRITTEN)
    return RecordResult(action, path, len(lines), total, _since(started), aside)


def _since(started: float) -> float:
    """Seconds since `started`, to the millisecond."""
    return round(time.monotonic() - started, 3)


def backfill_command(frames_folder: str, short_id: str) -> str:
    """The command that writes the record later for a folder step 0 could not record."""
    return (f"/usr/bin/python3 -B {TOOL_PATH} --frames {frames_folder} --short-id {short_id} --apply")


def describe(result: RecordResult, folder: Path) -> str:
    """The one line the command prints for a result."""
    size = f"{result.frames} frames, {result.total_bytes / BYTES_PER_GB:.2f} GB"
    if result.action == ACTION_ALREADY_RECORDED:
        return f"{result.path} already lists these {result.frames} frames of {folder}; nothing was written."
    if result.action == ACTION_WOULD_SUPERSEDE:
        return (f"Dry run: {result.path} lists other frames; it would be set aside as {result.superseded} and "
                f"a record of {size} of {folder} written (read in {result.seconds:.1f} s); nothing was changed. "
                "Run again with --apply to do it.")
    if result.action in (ACTION_WOULD_WRITE, ACTION_WOULD_REPLACE_HALF_WRITTEN):
        return (f"Dry run: {result.action} {result.path} ({size} of {folder}, read in {result.seconds:.1f} s); "
                "nothing was changed. Run again with --apply to write it.")
    if result.action == ACTION_SUPERSEDED:
        return (f"Record written: {result.path} ({size}, in {result.seconds:.1f} s); the record of other frames "
                f"was set aside as {result.superseded}.")
    if result.action == ACTION_REPLACED_HALF_WRITTEN:
        return f"Record written over one cut off by a stopped run: {result.path} ({size}, in {result.seconds:.1f} s)."
    return f"Record written: {result.path} ({size}, in {result.seconds:.1f} s)."


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Write the frame record for a season's frame folder that already exists (dry run by default)."""
    parser = argparse.ArgumentParser(
        description="Write the frame record of extraction for a season's frame folder that already exists.")
    parser.add_argument("--frames", required=True, type=Path,
                        help="the season's frame folder, <processing folder>/frames/<short id>")
    parser.add_argument("--short-id", required=True, help="the season's short id, the folder's own name")
    parser.add_argument("--apply", action="store_true", help="write the record; without it nothing changes")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="frames read at once")
    parser.add_argument("--supersede", action="store_true",
                        help="set an existing record of other frames aside as "
                             "<id>.frame_record.superseded-<YYYYMMDD-HHMMSS>.json and write the new one")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return EXIT_OK if exc.code == 0 else EXIT_BAD_INPUT
    try:
        result = write_record(args.frames, args.short_id, writer=WRITER_BACKFILL, apply=args.apply,
                              workers=args.workers, supersede=args.supersede)
    except FrameRecordInputError as exc:
        print(f"Bad input: {exc}", file=sys.stderr)
        return EXIT_BAD_INPUT
    except FrameRecordError as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    print(describe(result, args.frames))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())

"""
Module:  src/room.py
Purpose: Tell a write that failed for want of room from every other failure, and read the room a folder's disk has
         left, so that Voyager 1 pauses for room (exit 42, the pause its steps and the driver already share) instead
         of marking the time point failed and going on to the next one, which would fail the same way.
Inputs:  an exception (Python's OSError, Metashape's RuntimeError) or an error text (ffmpeg's output); a folder;
         the project's parameters (processing.min_free_disk_gb, the floor in GiB; 0 turns it off).
Outputs: is_room_failure(), path_in_text(), failed_folder(), read_room() (a RoomReading), floor_gib() and
         pause_sentence(), the one plain sentence a pause for room says.

How a full disk shows itself (the shapes tests/test_room.py pins):
    Python       OSError with errno ENOSPC (28) or EDQUOT (122): "[Errno 28] No space left on device: '<path>'".
    Metashape    RuntimeError "No space left on device (28): <path>" (2.2, the full temp disk of 2026-05-02).
    ffmpeg       exit status 228 (AVERROR(ENOSPC)) and "Error submitting a packet to the muxer: No space left on
                 device" in its output (6.1.1); the last frame it wrote is cut short.

Runs under Metashape's Python 3.9 and the system Python; standard library only.
"""
import errno
import math
import os
import re
from typing import Callable, NamedTuple, Optional

ROOM_ERRNOS = frozenset((errno.ENOSPC, errno.EDQUOT))
# The words each writer uses for a full disk, lower case: the system's text for ENOSPC and EDQUOT (Python, Qt,
# Metashape and ffmpeg all print it) and the Windows text for the same two errors.
ROOM_TEXTS = ("no space left on device", "disk quota exceeded", "not enough space on the disk")
MAX_TEXT_CHARS = 1000000      # an error text is read only this far: ffmpeg's output can run to megabytes
MAX_CHAIN = 16                # causes followed from one error to the one it was raised from
MAX_CAUSE_CHARS = 300         # how much of a failed write's own words the pause sentence carries
MAX_SENTENCE_CHARS = 900
MAX_PARENT_STEPS = 64         # a missing folder is read on its nearest existing folder, at most this far up
DEFAULT_FLOOR_GIB = 200.0     # processing.min_free_disk_gb when the setting is missing (analysis_params.yaml)
FLOOR_KEY = "min_free_disk_gb"
GIB = 1024 ** 3
PATH_IN_TEXT = re.compile(r"(/[^\s'\"(),;:]+)")


class RoomReading(NamedTuple):
    """One reading of the room a folder's disk has left.

    Fields:
        folder: the folder named in what is said (the nearest existing folder of the one asked about).
        free: bytes free for an ordinary writer (statvfs f_bavail times f_frsize), or None when unreadable.
        floor_gib: the floor the reading is compared with, in GiB; 0 turns the comparison off.
        error: why the disk could not be read, or "".
    """
    folder: str
    free: Optional[int]
    floor_gib: float
    error: str

    @property
    def short(self) -> bool:
        """True when the floor is on and the disk holds less than it, or cannot be read at all."""
        if self.floor_gib <= 0:
            return False
        return self.free is None or self.free < self.floor_gib * GIB


def _text_of(failure) -> str:
    """The words of one error or text, bounded to MAX_TEXT_CHARS; "" when it has none that can be read."""
    if failure is None:
        return ""
    if isinstance(failure, (bytes, bytearray)):
        return bytes(failure[-MAX_TEXT_CHARS:]).decode("utf-8", errors="replace")
    try:
        text = failure if isinstance(failure, str) else str(failure)
    except Exception:  # silent-ok: an error whose text cannot be made has no words to read; it is judged on its number
        return ""
    return text[-MAX_TEXT_CHARS:]


def _chain(failure):
    """The error, the one it was raised from and the one it met while handling, and theirs; each once."""
    seen, queue, found = set(), [failure], []
    while queue and len(found) < MAX_CHAIN:
        item = queue.pop(0)
        if item is None or id(item) in seen:
            continue
        seen.add(id(item))
        found.append(item)
        if isinstance(item, BaseException):
            queue.extend((item.__cause__, item.__context__))
    return found


def is_room_failure(failure) -> bool:
    """True when `failure` is a write that failed for want of room.

    Parameters:
        failure: an exception (its causes are followed), an error text, bytes of output, or anything else.

    Returns:
        True for errno ENOSPC or EDQUOT, or the words of either, anywhere in the chain; False otherwise.

    Example: is_room_failure(RuntimeError("No space left on device (28): /tmp/a/pyramids2.data")) is True.
    """
    for item in _chain(failure):
        if getattr(item, "errno", None) in ROOM_ERRNOS:
            return True
        text = _text_of(item).lower()
        if any(words in text for words in ROOM_TEXTS):
            return True
    return False


def path_in_text(text) -> Optional[str]:
    """The first absolute path `text` names, or None."""
    found = PATH_IN_TEXT.search(_text_of(text))
    return found.group(1) if found else None


def _nearest_folder(path: str) -> str:
    """`path` itself when it is a folder, else its nearest existing parent folder."""
    current = os.path.abspath(path)
    for _ in range(MAX_PARENT_STEPS):
        if os.path.isdir(current):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return current


def failed_folder(failure, default: str) -> str:
    """The folder on the disk a failed write was aimed at: the nearest existing folder of the path the error
    names (OSError.filename first, then the first path in its words), else `default`."""
    for item in _chain(failure):
        named = getattr(item, "filename", None)
        if isinstance(named, str) and named.startswith("/"):
            return _nearest_folder(named)
        found = path_in_text(item)
        if found:
            return _nearest_folder(found)
    return default


def _check_floor(floor_gib) -> float:
    """`floor_gib` as a float, refused with ValueError when it is not a finite number of 0 or more."""
    if isinstance(floor_gib, bool) or not isinstance(floor_gib, (int, float)):
        raise ValueError(f"The floor must be a number of GiB, not {floor_gib!r}.")
    if not math.isfinite(floor_gib) or floor_gib < 0:
        raise ValueError(f"The floor must be 0 or more GiB, not {floor_gib!r}.")
    return float(floor_gib)


def read_room(folder, floor_gib) -> RoomReading:
    """Read, once, the bytes free on the disk that holds `folder` (or its nearest existing parent).

    Parameters:
        folder: a path; it need not exist yet.
        floor_gib: the floor in GiB, 0 or more; 0 turns the comparison off.

    Returns:
        A RoomReading; free is None and error says why when the disk cannot be read.
    """
    floor = _check_floor(floor_gib)
    where = _nearest_folder(str(folder))
    try:
        stats = os.statvfs(where)
    except OSError as exc:
        return RoomReading(where, None, floor, f"{type(exc).__name__}: {exc}")
    return RoomReading(where, int(stats.f_bavail) * int(stats.f_frsize), floor, "")


def floor_gib(params, say: Optional[Callable[[str], None]] = None) -> float:
    """processing.min_free_disk_gb from the project's parameters, the floor the launcher and both steps share.

    Parameters:
        params: the parsed analysis_params.yaml (a mapping).
        say: called with one sentence when the setting is there but unusable.

    Returns:
        The floor in GiB; DEFAULT_FLOOR_GIB when the setting is missing or unusable, 0 when it is turned off.
    """
    processing = (params or {}).get("processing") if isinstance(params, dict) else None
    if not isinstance(processing, dict) or FLOOR_KEY not in processing:
        return DEFAULT_FLOOR_GIB
    value = processing[FLOOR_KEY]
    try:
        return _check_floor(value)
    except ValueError:
        if say is not None:
            say(f"The setting processing.{FLOOR_KEY} is {value!r}, not a number of GiB of 0 or more, so the "
                f"built-in floor of {DEFAULT_FLOOR_GIB:g} GiB is used.")
        return DEFAULT_FLOOR_GIB


def _one_line(text: str, limit: int) -> str:
    """`text` on one line, its sentence breaks softened, cut to `limit` characters."""
    flat = " ".join(str(text).split()).replace(". ", ", ").rstrip(".")
    return flat if len(flat) <= limit else flat[:limit - 3].rstrip() + "..."


def pause_sentence(reading: RoomReading, where: str, cause="") -> str:
    """The one plain sentence a pause for room says: where it stopped, the folder, the free bytes read, what to do.

    Parameters:
        reading: the RoomReading taken when the pause was decided.
        where: where the run stopped, such as "before the build of TST_T1_2024ann".
        cause: the failed write's error or its words, or "" for a pause at the floor.

    Example:
        "Voyager 1 paused for room before the build of TST_T1_2024ann: /mnt/tear/3d/x has 12,345,678 bytes free
        (0.0 GiB), under its floor of 200 GiB; make room on that disk, then press Resume."
    """
    if reading.free is None:
        room_words = f"the free room of {reading.folder} could not be read ({_one_line(reading.error, 200)})"
    else:
        room_words = f"{reading.folder} has {reading.free:,} bytes free ({reading.free / GIB:.1f} GiB)"
        if reading.floor_gib > 0 and reading.free < reading.floor_gib * GIB:
            room_words += f", under its floor of {reading.floor_gib:g} GiB"
    opening = f"Voyager 1 paused for room {_one_line(where, 200)}: "
    if cause:
        opening += f"a write failed for want of room ({_one_line(_text_of(cause), MAX_CAUSE_CHARS)}); "
    sentence = f"{opening}{room_words}; make room on that disk, then press Resume."
    return sentence if len(sentence) <= MAX_SENTENCE_CHARS else _one_line(sentence, MAX_SENTENCE_CHARS - 1) + "."

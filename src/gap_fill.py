"""
Module:  src/gap_fill.py
Purpose: The Voyager 1 gap fill after photo alignment: the photos that did
         not align are reset and aligned again against the aligned set,
         round after round, until a round adds none or the configured number
         of rounds is spent. One function does it, gap_fill_alignment, called
         by step 1 right after alignCameras.
Inputs:  a Metashape.Chunk (or a stand-in with the same cameras, meta,
         matchPhotos, alignCameras and region), and the analysis parameters
         mapping (processing.gap_fill.max_rounds, processing.gap_fill.rematch,
         and processing.metashape.defaults as the match settings a chunk's
         own metadata does not name).
Outputs: {total, aligned_before, rounds: [{round, seconds, aligned_before,
         aligned_after, ended_by, restored}], aligned_after, gained,
         limit_minutes, ended_by, unaligned, unaligned_photos,
         unaligned_listed_all}, the counts step 1 writes to its log and to
         the time point's result file.

Each round has a time limit (processing.gap_fill.round_time_limit_minutes,
default 90, 0 for none), counted from the round's start, its rematch
included. A round still aligning at the limit is stopped from inside
alignCameras: its progress callback raises RoundTimeLimit at the first call
after the limit, the one way Metashape's Python API offers to end a call.
What the round aligned is kept when it is at least as good as before the
round (every camera aligned before still aligned, and no fewer aligned);
otherwise the transforms of before the round are put back. No round follows
a stopped one, and the build goes on with what is aligned. A round whose
alignCameras never calls its progress callback cannot be stopped: the job
logs show Metashape calling it at least once every 21 minutes, even inside
its brute-force search for a starting pair.

A chunk whose enabled cameras all carry a transform is returned at once with
no Metashape call: the single pass this replaces called alignCameras with an
empty camera list, which may realign every camera. Cameras added with
reset_alignment off stay in the chunk's frame, so markers, scale bars and the
chunk transform of an edited project keep their meaning on their own.
alignCameras resets the chunk's region regardless (a real run on MRS T2
measured it: 301.5 x 72.3 x 58.0 internal units shrank to 294.1 x 61.7 x
54.3), so gap_fill_alignment reads the region once before the first round
and puts it back after the last, so a region set by hand in a manual edit
is not lost.

Runs under Metashape's own Python 3.9, so it uses no newer syntax.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Optional

DEFAULT_MAX_ROUNDS = 3
DEFAULT_REMATCH = True
# A round is a full alignment of the unaligned cameras; more than this many is
# a configuration mistake, not a gap fill.
MAX_ROUNDS_LIMIT = 10
GAP_FILL_KEY = "gap_fill"
MAX_ROUNDS_KEY = "max_rounds"
REMATCH_KEY = "rematch"
ROUND_TIME_LIMIT_KEY = "round_time_limit_minutes"
# A round's own time limit in minutes; 0 means no limit, and a day is the most
# a limit may be (a turn of the driver has ten hours for all its time points).
DEFAULT_ROUND_TIME_LIMIT_MINUTES = 90
MAX_ROUND_TIME_LIMIT_MINUTES = 1440
SECONDS_PER_MINUTE = 60
# How a round ended: it finished and gained, it was stopped at its time limit,
# or it finished and gained nothing.
ENDED_DONE, ENDED_TIME_LIMIT, ENDED_NO_PROGRESS = "done", "time_limit", "no_progress"
# How a stopped alignCameras call came back: with the stop's own exception, with an error of
# Metashape's own, or as a normal return (Metashape passed over the stop).
ENDING_HANDED_BACK, ENDING_OWN_ERROR, ENDING_RETURNED = "handed_back", "own_error", "returned"
# The photos left unaligned are named in the result up to this many; the count is always given.
MAX_UNALIGNED_LISTED = 100
# A put-back that fails names this many photos that could not be put back; the count is always given.
MAX_NOT_RESTORED_NAMED = 5
MAX_STOP_ERROR_CHARS = 300
# Metashape keeps the settings a chunk was matched with as metadata strings
# under "MatchPhotos/<argument>": on the tie point cloud in Metashape 2.x
# (chunk.tie_points.meta), on the chunk in some older projects (chunk.meta).
# The first holder that names a setting wins; the configured defaults fill
# what neither names.
MATCH_META_PREFIX = "MatchPhotos/"
SOURCE_TIE_POINTS, SOURCE_CHUNK, SOURCE_DEFAULTS = "tie_points.meta", "chunk.meta", "processing.metashape.defaults"
MATCH_SETTINGS = (("downscale", int), ("keypoint_limit", int), ("tiepoint_limit", int),
                  ("generic_preselection", bool), ("reference_preselection", bool),
                  ("filter_stationary_points", bool))
TRUE_WORDS = ("true", "1", "yes", "on")
FALSE_WORDS = ("false", "0", "no", "off")


class RegionRestoreError(Exception):
    """A round realigned a chunk's cameras but its region could not be put back afterward.

    Carries `result`, gap_fill_alignment's otherwise-complete counts
    (aligned_before, aligned_after, rounds, gained, and match when a rematch
    ran), so a caller whose own exception handling sees only the message
    (str(exc), or a bare "{type(exc).__name__}: {exc}") can still recover the
    chunk's alignment outcome instead of losing it to the one step that failed.
    """

    def __init__(self, message: str, result: dict):
        """Hold the descriptive message (also the str() a caller logs) and the gap fill's result."""
        super().__init__(message)
        self.result = result


class RoundTimeLimit(Exception):
    """Raised from a gap fill round's alignCameras progress callback once the round has run past its time limit."""


class AlignmentRestoreError(Exception):
    """The alignment of before a stopped round could not be put back whole, so the time point stops unbuilt.

    Carries `result`, gap_fill_alignment's counts up to the stop, like
    RegionRestoreError. Step 1 fails the time point and never saves the
    chunk: building on, or saving, a chunk worse than before the round is
    what this guards against.
    """

    def __init__(self, message: str, result: dict):
        """Hold the sentence naming what could not be put back, and the gap fill's result."""
        super().__init__(message)
        self.result = result


def _monotonic() -> float:
    """Seconds on the monotonic clock; looked up at each call so tests can stand a clock in."""
    return time.monotonic()


def _gap_fill_block(cfg) -> Mapping:
    """processing.gap_fill of the parameters, {} when absent; TypeError when a level is not a mapping."""
    if not isinstance(cfg, Mapping):
        raise TypeError(f"the analysis parameters must be a mapping, got {type(cfg).__name__}")
    processing = cfg.get("processing") or {}
    if not isinstance(processing, Mapping):
        raise TypeError(f"processing in the analysis parameters must be a mapping, got {type(processing).__name__}")
    block = processing.get(GAP_FILL_KEY)
    block = {} if block is None else block
    if not isinstance(block, Mapping):
        raise TypeError(f"processing.gap_fill must be a mapping, got {type(block).__name__}")
    return block


def round_time_limit_minutes(cfg) -> int:
    """processing.gap_fill.round_time_limit_minutes of the parameters, validated; the default when absent.

    Raises:
        ValueError: with the sentence that refuses the run, when the value is
            not a whole number of minutes from 0 to MAX_ROUND_TIME_LIMIT_MINUTES
            (a block that is not a mapping is said the same way).
    """
    try:
        block = _gap_fill_block(cfg)
    except TypeError as exc:
        raise ValueError(f"Voyager 1 cannot read its gap fill settings: {exc}.") from exc
    value = block.get(ROUND_TIME_LIMIT_KEY, DEFAULT_ROUND_TIME_LIMIT_MINUTES)
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_ROUND_TIME_LIMIT_MINUTES:
        raise ValueError(f"processing.gap_fill.{ROUND_TIME_LIMIT_KEY} must be a whole number of minutes from 0 to "
                         f"{MAX_ROUND_TIME_LIMIT_MINUTES} (0 means no limit), got {str(repr(value))[:40]}.")
    return value


def _max_rounds(block: Mapping) -> int:
    """processing.gap_fill.max_rounds of the block; TypeError or ValueError when it does not read."""
    rounds = block.get(MAX_ROUNDS_KEY, DEFAULT_MAX_ROUNDS)
    if isinstance(rounds, bool) or not isinstance(rounds, int):
        raise TypeError(f"processing.gap_fill.max_rounds must be a whole number, got {rounds!r}")
    if not 1 <= rounds <= MAX_ROUNDS_LIMIT:
        raise ValueError(f"processing.gap_fill.max_rounds must be 1 to {MAX_ROUNDS_LIMIT}, got {rounds}")
    return rounds


def _rematch_setting(block: Mapping) -> bool:
    """processing.gap_fill.rematch of the block; TypeError when it is not true or false."""
    rematch = block.get(REMATCH_KEY, DEFAULT_REMATCH)
    if not isinstance(rematch, bool):
        raise TypeError(f"processing.gap_fill.rematch must be true or false, got {rematch!r}")
    return rematch


def _limit_setting(block: Mapping) -> int:
    """processing.gap_fill.round_time_limit_minutes of the block; ValueError when it does not read."""
    return round_time_limit_minutes({"processing": {GAP_FILL_KEY: block}})


# Each setting, its default, and the function that reads it from the block on its own.
SETTINGS = ((MAX_ROUNDS_KEY, DEFAULT_MAX_ROUNDS, _max_rounds), (REMATCH_KEY, DEFAULT_REMATCH, _rematch_setting),
            (ROUND_TIME_LIMIT_KEY, DEFAULT_ROUND_TIME_LIMIT_MINUTES, _limit_setting))


def read_each_setting(cfg) -> tuple:
    """Each gap fill setting read on its own: ({setting: value} for those that read, {setting: why not} for the rest).

    Raises:
        TypeError: when cfg, processing or gap_fill is not a mapping (no
            setting can be read then).
    """
    block = _gap_fill_block(cfg)
    values, errors = {}, {}
    for key, _default, read in SETTINGS:
        try:
            values[key] = read(block)
        except (TypeError, ValueError) as exc:
            errors[key] = str(exc)
    return values, errors


def gap_fill_settings(cfg) -> dict:
    """The gap fill settings of an analysis parameter mapping, validated.

    Parameters:
        cfg: the analysis parameters ({processing: {gap_fill: {max_rounds,
            rematch, round_time_limit_minutes}}}); a missing block or key
            takes its default.

    Returns:
        {"max_rounds": int, "rematch": bool, "round_time_limit_minutes": int}.

    Raises:
        TypeError: when cfg, processing or gap_fill is not a mapping, the
            round count is not a whole number, or rematch is not true or false.
        ValueError: when the round count is outside 1 to MAX_ROUNDS_LIMIT, or
            the time limit does not read (round_time_limit_minutes).
    """
    block = _gap_fill_block(cfg)
    return {"max_rounds": _max_rounds(block), "rematch": _rematch_setting(block),
            ROUND_TIME_LIMIT_KEY: round_time_limit_minutes(cfg)}


def _match_defaults(cfg: Mapping) -> Mapping:
    """processing.metashape.defaults of the parameters, or {} when absent or not a mapping."""
    metashape = (cfg.get("processing") or {}).get("metashape") or {}
    defaults = metashape.get("defaults") if isinstance(metashape, Mapping) else None
    return defaults if isinstance(defaults, Mapping) else {}


def _meta_value(holder, key: str):
    """The metadata string of `holder` (a chunk or its tie points) under `key`, or None when it holds none."""
    meta = getattr(holder, "meta", None)
    if meta is None:
        return None
    try:
        return meta[key]
    except (KeyError, TypeError, IndexError, AttributeError):
        return None


def _meta_holders(chunk) -> tuple:
    """(source name, object) of each place a chunk's match settings may be kept, in the order they are read."""
    return ((SOURCE_TIE_POINTS, getattr(chunk, "tie_points", None)), (SOURCE_CHUNK, chunk))


def _parse(text, kind):
    """A metadata string as `kind` (int or bool), or None when it does not read as one."""
    word = str(text).strip().lower()
    if kind is bool:
        if word in TRUE_WORDS:
            return True
        return False if word in FALSE_WORDS else None
    try:
        return int(word)
    except ValueError:
        return None


def match_settings_with_sources(chunk, defaults: Mapping) -> tuple:
    """The matchPhotos settings a rematch of this chunk uses, and where each one came from.

    Parameters:
        chunk: the chunk; its tie points' metadata, then its own, name the
            settings it was matched with.
        defaults: processing.metashape.defaults, for the settings neither names.

    Returns:
        ({argument: value}, {argument: SOURCE_TIE_POINTS, SOURCE_CHUNK or
        SOURCE_DEFAULTS}) for every MATCH_SETTINGS argument some source
        names; an argument none names is left to Metashape's own default.
    """
    settings, sources = {}, {}
    for name, kind in MATCH_SETTINGS:
        for source, holder in _meta_holders(chunk):
            raw = _meta_value(holder, MATCH_META_PREFIX + name) if holder is not None else None
            value = _parse(raw, kind) if raw is not None else None
            if value is not None:
                settings[name], sources[name] = value, source
                break
        else:
            if defaults.get(name) is not None:
                settings[name], sources[name] = defaults[name], SOURCE_DEFAULTS
    return settings, sources


def _is_aligned(camera) -> bool:
    """True when the camera carries a transform."""
    return getattr(camera, "transform", None) is not None


def aligned_count(chunk) -> int:
    """How many cameras of the chunk carry a transform."""
    return sum(1 for camera in chunk.cameras if _is_aligned(camera))


def unaligned_cameras(chunk) -> list:
    """The enabled cameras of the chunk with no transform; a camera a person turned off is never one."""
    return [camera for camera in chunk.cameras if getattr(camera, "enabled", True) and not _is_aligned(camera)]


def _progress_for(progress, label: str) -> dict:
    """{"progress": callback} from a progress factory for one call, or {} when there is none."""
    return {"progress": progress(label)} if progress is not None else {}


class _RoundWatch:
    """The time limit of one round: a progress callback that raises RoundTimeLimit once the round is past it."""

    def __init__(self, limit_s: float, clock, started: float):
        """Watch a round that began at `started` on `clock`, with a limit of limit_s seconds (0: none)."""
        self.limit_s, self.clock, self.started = limit_s, clock, started
        self.tripped = False
        self.before = []
        self.ending = ""

    def elapsed(self) -> float:
        """Seconds since the round began."""
        return self.clock() - self.started

    def callback(self, inner):
        """A progress callback that reports to `inner` (or nothing), then raises once the limit has passed.

        It keeps raising on every later call, in case Metashape passes over
        the first.
        """
        def watched(pct):
            if inner is not None:
                inner(pct)
            if not self.tripped and self.elapsed() >= self.limit_s:
                self.tripped = True
            if self.tripped:
                raise RoundTimeLimit(f"the round passed its time limit of {self.limit_s / SECONDS_PER_MINUTE:g} min")
        return watched


def _transforms(chunk) -> list:
    """Each camera's transform, in the chunk's camera order, for putting a round back."""
    return [getattr(camera, "transform", None) for camera in chunk.cameras]


def _keep_or_put_back(chunk, before: list, say, label: str) -> tuple:
    """After a stopped round: keep what it aligned when that is at least as good, else put back `before`.

    At least as good: every camera aligned before the round still carries a
    transform, and no fewer cameras are aligned. A put-back sets every
    camera it can, even past one that refuses, and is then read back: a
    camera aligned before the round that refused the write or carries no
    transform now, a camera the round aligned that still carries one, and
    a chunk whose photo count changed are each not put back.

    Returns:
        (put back, NotPutBack); the NotPutBack is empty when nothing was put
        back or the put-back is whole.
    """
    now = [getattr(camera, "transform", None) for camera in chunk.cameras]
    kept_every = len(now) == len(before) and all(n is not None for n, b in zip(now, before) if b is not None)
    if kept_every and sum(n is not None for n in now) >= sum(b is not None for b in before):
        return False, NotPutBack()
    refused = set()
    for index, (camera, transform) in enumerate(zip(chunk.cameras, before)):
        try:
            camera.transform = transform
        except Exception as exc:  # silent-ok: every camera is tried, and each one that refused is named below
            refused.add(index)
            say(f"Gap fill for {label}: the transform of {_camera_name(camera, index)} could not be put back "
                f"({type(exc).__name__}: {exc})")
    missing = _not_put_back(chunk, before, refused)
    if not missing:
        say(f"Gap fill for {label}: the stopped round left the alignment worse, so the alignment of before the "
            "round was put back")
    return True, missing


@dataclass(frozen=True)
class NotPutBack:
    """What a put-back left unlike the alignment of before the round, each kind apart.

    Attributes:
        aligned_before: the photos aligned before the round that refused
            the write or carry no transform now.
        round_aligned: the photos the round aligned that still carry a
            transform after the write that sets them back to not aligned.
        photo_count: (photos now, photos before) when the chunk's photo
            count changed, else None.
    """

    aligned_before: tuple = ()
    round_aligned: tuple = ()
    photo_count: Optional[tuple] = None

    def __bool__(self) -> bool:
        """True when anything was not put back."""
        return bool(self.aligned_before or self.round_aligned or self.photo_count)


def _not_put_back(chunk, before: list, refused: set) -> NotPutBack:
    """The put-back read back against `before`, camera by camera, with the photo count compared apart."""
    aligned_before, round_aligned = [], []
    for index, (camera, transform) in enumerate(zip(chunk.cameras, before)):
        now = getattr(camera, "transform", None)
        if transform is not None and (index in refused or now is None):
            aligned_before.append(_camera_name(camera, index))
        elif transform is None and now is not None:
            round_aligned.append(_camera_name(camera, index))
    count = (len(chunk.cameras), len(before)) if len(chunk.cameras) != len(before) else None
    return NotPutBack(tuple(aligned_before), tuple(round_aligned), count)


def _photos(names: tuple) -> str:
    """"1 photo" or "N photos" for `names`."""
    return "1 photo" if len(names) == 1 else f"{len(names)} photos"


def _named(names: tuple) -> str:
    """The first MAX_NOT_RESTORED_NAMED names, then how many more."""
    more = len(names) - MAX_NOT_RESTORED_NAMED
    return ", ".join(names[:MAX_NOT_RESTORED_NAMED]) + (f" and {more} more" if more > 0 else "")


def _not_restored_sentence(label: str, missing: NotPutBack, region_error) -> str:
    """The one sentence that stops a time point whose alignment of before a stopped round was not put back whole.

    Each kind is counted apart: photos aligned before the round, photos the
    round aligned, and the chunk's photo count, so a count is never called
    a photo and a photo the round aligned is never called aligned before it.
    """
    parts = []
    if missing.aligned_before:
        parts.append(f"{_photos(missing.aligned_before)} aligned before the round could not be put back "
                     f"({_named(missing.aligned_before)})")
    if missing.round_aligned:
        parts.append(f"{_photos(missing.round_aligned)} the round aligned could not be set back to not aligned "
                     f"({_named(missing.round_aligned)})")
    if missing.photo_count:
        parts.append(f"the chunk now holds {missing.photo_count[0]} photos where it held {missing.photo_count[1]}")
    region = (f", and its region could not be put back either ({type(region_error).__name__}: {region_error})"
              if region_error is not None else ", and its region was put back")
    return (f"Gap fill for {label}: the round stopped at its time limit left the alignment worse, and "
            f"{', and '.join(parts)}{region}, so nothing is built on this chunk and it is not saved")


def _camera_name(camera, index: int) -> str:
    """The photo a camera stands for: its label, or its place in the chunk when it has none."""
    return str(getattr(camera, "label", "") or f"camera {index}")


def _unaligned_summary(chunk) -> dict:
    """The count of enabled cameras left unaligned, and their photo names up to MAX_UNALIGNED_LISTED."""
    names = [_camera_name(camera, i) for i, camera in enumerate(chunk.cameras)
             if getattr(camera, "enabled", True) and not _is_aligned(camera)]
    return {"unaligned": len(names), "unaligned_photos": names[:MAX_UNALIGNED_LISTED],
            "unaligned_listed_all": len(names) <= MAX_UNALIGNED_LISTED}


def _region_values(chunk) -> tuple:
    """The chunk's region center, size and rot, copied out as plain values before a round can
    replace chunk.region with a new object (alignCameras does, which is the defect this guards)."""
    region = chunk.region
    return region.center, region.size, region.rot


def _restore_region(chunk, values: tuple, say, label: str, result: dict) -> None:
    """Put the chunk's region back to `values` (center, size, rot) after a round replaced it.

    Metashape 2.2 only commits a region change when the chunk's own region
    object has its fields set and is then reassigned to chunk.region, so
    this fetches whatever region the last round left behind, sets its
    fields to the saved values, and reassigns it.

    Parameters:
        chunk: the chunk whose region a round may have reset.
        values: (center, size, rot) as _region_values read them before the first round.
        say: the log callable (one line).
        label: the chunk's label, for the log line.
        result: gap_fill_alignment's otherwise-complete result, carried on a
            RegionRestoreError so a caller does not lose it.

    Raises:
        RegionRestoreError: wrapping whatever reading region.center/size/rot
            or assigning chunk.region raised (chained as __cause__), its
            message naming the failure so it survives into a caller's own
            "{type(exc).__name__}: {exc}" formatting rather than reading as
            an unlabeled Metashape error. Logged through `say` first, so the
            failure is never silently dropped.
    """
    try:
        region = chunk.region
        region.center, region.size, region.rot = values
        chunk.region = region
    except Exception as exc:
        message = f"Gap fill for {label}: could not put the region back after the gap fill: {exc}"
        say(message)
        raise RegionRestoreError(message, result) from exc


def gap_fill_alignment(chunk, cfg, log=None, progress=None, on_round=None, clock=None) -> dict:
    """Align the chunk's unaligned cameras again, round after round, until a round adds none or one is stopped.

    Each round resets the unaligned cameras' alignment, re-matches them
    against the aligned set (first round only, with matches kept and the
    chunk's own settings, when processing.gap_fill.rematch is on: a later
    round would compute the same pairs), and aligns only them with the
    existing alignment kept. A chunk with at least one unaligned camera has
    its region read once before the first round and put back after the
    last, since alignCameras replaces the region regardless of which
    cameras it touches; a chunk with nothing unaligned returns before any
    of this, so its region is never even read. A round past its time limit
    is stopped (see the module docstring) and is the last round.

    Parameters:
        chunk: a Metashape.Chunk, or a stand-in with cameras, meta,
            matchPhotos, alignCameras and region.
        cfg: the analysis parameters (gap_fill_settings and the match defaults).
        log: a callable taking one line; None logs at INFO.
        progress: a factory (label) -> Metashape progress callback, or None.
        on_round: a callable (round number, aligned, total) told as each
            round begins, or None; step 1 hands it to the heartbeat.
        clock: monotonic seconds for the time limit; None is the system's.

    Returns:
        {"total", "aligned_before", "rounds": [{"round", "seconds",
        "aligned_before", "aligned_after", "ended_by", "restored"}],
        "aligned_after", "gained", "limit_minutes", "ended_by", "unaligned",
        "unaligned_photos", "unaligned_listed_all"}; rounds is empty when
        nothing was unaligned. ended_by is the last round's (ENDED_DONE when
        no round ran). When the rematch ran, "match" also names its settings
        and the source of each: {"settings": {argument: value}, "sources":
        {argument: source}}.

    Raises:
        TypeError, ValueError: for malformed parameters or an object with no
            cameras, before any Metashape call.
        Exception: whatever Metashape raises inside a round (the caller records it).
        RegionRestoreError: when the region could not be put back after the
            last round; carries this call's otherwise-complete result (see
            _restore_region), never a silently dropped failure.
    """
    settings = gap_fill_settings(cfg)
    if not hasattr(chunk, "cameras"):
        raise TypeError(f"gap_fill_alignment needs a chunk with cameras, got {type(chunk).__name__}")
    say = log if log is not None else logging.info
    clock = clock if clock is not None else _monotonic
    limit_s = settings[ROUND_TIME_LIMIT_KEY] * SECONDS_PER_MINUTE
    label = str(getattr(chunk, "label", "") or "chunk")
    total = len(chunk.cameras)
    before = aligned_count(chunk)
    result = {"total": total, "aligned_before": before, "rounds": [], "aligned_after": before, "gained": 0,
              "limit_minutes": settings[ROUND_TIME_LIMIT_KEY], "ended_by": ENDED_DONE, "stop_error": ""}
    unaligned = unaligned_cameras(chunk)
    if not unaligned:
        say(f"Gap fill for {label}: every enabled camera is aligned ({before} of {total}); nothing to do")
        result.update(_unaligned_summary(chunk))
        return result
    # Said before the first round, not only in the summary after the last:
    # on 2026-12-28 BTY_T1_2023ann spent 8 hours inside round 1 and the
    # going-in count reached no log, because the summary is written at the end.
    say(f"Gap fill for {label}: {before} of {total} aligned going in, {len(unaligned)} unaligned, "
        f"up to {settings['max_rounds']} round(s)")
    current = before
    region_values = _region_values(chunk)
    for number in range(1, settings["max_rounds"] + 1):
        if on_round is not None:
            on_round(number, current, total)
        watch = _RoundWatch(limit_s, clock, clock())
        restored = False
        if settings["rematch"] and number == 1:
            _rematch(chunk, cfg, progress, say, label, result)
        stopped, stop_error = _align_round(chunk, unaligned, progress, label, number, watch)
        result["stop_error"] = stop_error
        if stopped:
            restored, missing = _keep_or_put_back(chunk, watch.before, say, label)
            if missing:
                _stop_unbuilt(chunk, region_values, say, label, result, (number, current), watch, missing)
        after = aligned_count(chunk)
        ended_by = ENDED_TIME_LIMIT if stopped else (ENDED_DONE if after > current else ENDED_NO_PROGRESS)
        result["rounds"].append({"round": number, "seconds": round(watch.elapsed(), 1), "aligned_before": current,
                                 "aligned_after": after, "ended_by": ended_by, "restored": restored})
        result["ended_by"] = ended_by
        if stopped:
            say(f"Gap fill for {label}: round {number} stopped at its time limit of "
                f"{settings[ROUND_TIME_LIMIT_KEY]} min, {after} of {total} aligned; no further round runs. "
                f"{_stop_ending(stop_error, watch)}")
        else:
            say(f"Gap fill for {label}: round {number} aligned {after - current} more, {after} of {total} aligned")
        added, current = after - current, after
        unaligned = unaligned_cameras(chunk)
        if stopped or added <= 0 or not unaligned:
            break
    result["aligned_after"] = current
    result["gained"] = current - before
    result.update(_unaligned_summary(chunk))
    _restore_region(chunk, region_values, say, label, result)
    return result


def _rematch(chunk, cfg, progress, say, label: str, result: dict) -> None:
    """The first round's matchPhotos over the enabled cameras, matches kept, with the chunk's own settings."""
    enabled = [camera for camera in chunk.cameras if getattr(camera, "enabled", True)]
    chosen, sources = match_settings_with_sources(chunk, _match_defaults(cfg))
    result["match"] = {"settings": dict(chosen), "sources": dict(sources)}
    say(f"Gap fill for {label}: matching again with " + ", ".join(
        f"{name}={value} ({sources[name]})" for name, value in chosen.items()))
    chunk.matchPhotos(cameras=enabled, reset_matches=False, **chosen,
                      **_progress_for(progress, f"Matching unaligned photos again for {label}"))


def _align_round(chunk, unaligned: list, progress, label: str, number: int, watch: _RoundWatch) -> tuple:
    """One round's alignCameras over the unaligned cameras.

    The transforms of before the round are kept on the watch (watch.before)
    for _keep_or_put_back. With no limit the call is the one made before
    the limit existed. With a limit, any exception out of alignCameras after
    the callback has raised is the stop (Metashape may hand back its own
    error for a cancelled call), and so is a normal return after it; an
    exception that is not the stop's own RoundTimeLimit is kept as text.

    Returns:
        (stopped, stop error): True when the time limit stopped the round,
        and "<class>: <text>" of what Metashape raised after the stop when
        that was its own error, else "".
    """
    for camera in unaligned:
        camera.transform = None
    watch.before = _transforms(chunk)
    call_label = f"Gap fill round {number} for {label}"
    if watch.limit_s <= 0:
        chunk.alignCameras(cameras=unaligned, reset_alignment=False, **_progress_for(progress, call_label))
        return False, ""
    inner = progress(call_label) if progress is not None else None
    try:
        chunk.alignCameras(cameras=unaligned, reset_alignment=False, progress=watch.callback(inner))
    except RoundTimeLimit:
        watch.ending = ENDING_HANDED_BACK
        return True, ""
    except Exception as exc:  # silent-ok: after the callback raised this is the stop, kept as text and logged
        if not watch.tripped:
            raise
        watch.ending = ENDING_OWN_ERROR
        return True, " ".join(f"{type(exc).__name__}: {exc}".split())[:MAX_STOP_ERROR_CHARS]
    watch.ending = ENDING_RETURNED if watch.tripped else ""
    return watch.tripped, ""


def _stop_ending(stop_error: str, watch: _RoundWatch) -> str:
    """How alignCameras ended after the stop, as one sentence for the stop line."""
    if watch.ending == ENDING_OWN_ERROR:
        return f"Metashape raised its own error after the stop: {stop_error}."
    if watch.ending == ENDING_RETURNED:
        return ("alignCameras returned normally after the stop, so Metashape may have passed over it and run the "
                "round to its end.")
    return "Metashape handed back the stop itself."


def _stop_unbuilt(chunk, region_values: tuple, say, label: str, result: dict, round_in: tuple, watch: _RoundWatch,
                  missing: NotPutBack) -> None:
    """Put the region back whatever happens, then stop the time point: the alignment was not put back whole.

    round_in is (round number, cameras aligned going into the round).

    Raises:
        AlignmentRestoreError: always, naming the photos not put back and
            whether the region was; carries the counts up to the stop.
    """
    region_error = None
    try:
        _restore_region(chunk, region_values, say, label, result)
    except RegionRestoreError as exc:  # silent-ok: _restore_region said it, and the sentence below names it again
        region_error = exc.__cause__ if exc.__cause__ is not None else exc
    after = aligned_count(chunk)
    number, aligned_in = round_in
    result["rounds"].append({"round": number, "seconds": round(watch.elapsed(), 1),
                             "aligned_before": aligned_in, "aligned_after": after,
                             "ended_by": ENDED_TIME_LIMIT, "restored": False})
    result.update({"ended_by": ENDED_TIME_LIMIT, "aligned_after": after, "gained": after - result["aligned_before"]})
    result.update(_unaligned_summary(chunk))
    message = _not_restored_sentence(label, missing, region_error)
    say(message)
    raise AlignmentRestoreError(message, result)

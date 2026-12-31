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
Outputs: {total, aligned_before, rounds: [{aligned_after}], aligned_after,
         gained}, the counts step 1 writes to its log.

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
from collections.abc import Mapping

DEFAULT_MAX_ROUNDS = 3
DEFAULT_REMATCH = True
# A round is a full alignment of the unaligned cameras; more than this many is
# a configuration mistake, not a gap fill.
MAX_ROUNDS_LIMIT = 10
GAP_FILL_KEY = "gap_fill"
MAX_ROUNDS_KEY = "max_rounds"
REMATCH_KEY = "rematch"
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


def gap_fill_settings(cfg) -> dict:
    """The gap fill settings of an analysis parameter mapping, validated.

    Parameters:
        cfg: the analysis parameters ({processing: {gap_fill: {max_rounds,
            rematch}}}); a missing block or key takes its default.

    Returns:
        {"max_rounds": int, "rematch": bool}.

    Raises:
        TypeError: when cfg, processing or gap_fill is not a mapping, the
            round count is not a whole number, or rematch is not true or false.
        ValueError: when the round count is outside 1 to MAX_ROUNDS_LIMIT.
    """
    if not isinstance(cfg, Mapping):
        raise TypeError(f"the analysis parameters must be a mapping, got {type(cfg).__name__}")
    processing = cfg.get("processing") or {}
    if not isinstance(processing, Mapping):
        raise TypeError(f"processing in the analysis parameters must be a mapping, got {type(processing).__name__}")
    block = processing.get(GAP_FILL_KEY)
    block = {} if block is None else block
    if not isinstance(block, Mapping):
        raise TypeError(f"processing.gap_fill must be a mapping, got {type(block).__name__}")
    rounds = block.get(MAX_ROUNDS_KEY, DEFAULT_MAX_ROUNDS)
    if isinstance(rounds, bool) or not isinstance(rounds, int):
        raise TypeError(f"processing.gap_fill.max_rounds must be a whole number, got {rounds!r}")
    if not 1 <= rounds <= MAX_ROUNDS_LIMIT:
        raise ValueError(f"processing.gap_fill.max_rounds must be 1 to {MAX_ROUNDS_LIMIT}, got {rounds}")
    rematch = block.get(REMATCH_KEY, DEFAULT_REMATCH)
    if not isinstance(rematch, bool):
        raise TypeError(f"processing.gap_fill.rematch must be true or false, got {rematch!r}")
    return {"max_rounds": rounds, "rematch": rematch}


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


def gap_fill_alignment(chunk, cfg, log=None, progress=None, on_round=None) -> dict:
    """Align the chunk's unaligned cameras again, round after round, until a round adds none.

    Each round resets the unaligned cameras' alignment, re-matches them
    against the aligned set (first round only, with matches kept and the
    chunk's own settings, when processing.gap_fill.rematch is on: a later
    round would compute the same pairs), and aligns only them with the
    existing alignment kept. A chunk with at least one unaligned camera has
    its region read once before the first round and put back after the
    last, since alignCameras replaces the region regardless of which
    cameras it touches; a chunk with nothing unaligned returns before any
    of this, so its region is never even read.

    Parameters:
        chunk: a Metashape.Chunk, or a stand-in with cameras, meta,
            matchPhotos, alignCameras and region.
        cfg: the analysis parameters (gap_fill_settings and the match defaults).
        log: a callable taking one line; None logs at INFO.
        progress: a factory (label) -> Metashape progress callback, or None.
        on_round: a callable (round number, aligned, total) told as each
            round begins, or None; step 1 hands it to the heartbeat.

    Returns:
        {"total", "aligned_before", "rounds": [{"aligned_after"}],
        "aligned_after", "gained"}; rounds is empty when nothing was unaligned.
        When the rematch ran, "match" also names its settings and the source
        of each: {"settings": {argument: value}, "sources": {argument: source}}.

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
    label = str(getattr(chunk, "label", "") or "chunk")
    total = len(chunk.cameras)
    before = aligned_count(chunk)
    result = {"total": total, "aligned_before": before, "rounds": [], "aligned_after": before, "gained": 0}
    unaligned = unaligned_cameras(chunk)
    if not unaligned:
        say(f"Gap fill for {label}: every enabled camera is aligned ({before} of {total}); nothing to do")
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
        for camera in unaligned:
            camera.transform = None
        if settings["rematch"] and number == 1:
            enabled = [camera for camera in chunk.cameras if getattr(camera, "enabled", True)]
            chosen, sources = match_settings_with_sources(chunk, _match_defaults(cfg))
            result["match"] = {"settings": dict(chosen), "sources": dict(sources)}
            say(f"Gap fill for {label}: matching again with " + ", ".join(
                f"{name}={value} ({sources[name]})" for name, value in chosen.items()))
            chunk.matchPhotos(cameras=enabled, reset_matches=False, **chosen,
                              **_progress_for(progress, f"Matching unaligned photos again for {label}"))
        chunk.alignCameras(cameras=unaligned, reset_alignment=False,
                           **_progress_for(progress, f"Gap fill round {number} for {label}"))
        after = aligned_count(chunk)
        result["rounds"].append({"aligned_after": after})
        say(f"Gap fill for {label}: round {number} aligned {after - current} more, {after} of {total} aligned")
        added, current = after - current, after
        unaligned = unaligned_cameras(chunk)
        if added <= 0 or not unaligned:
            break
    result["aligned_after"] = current
    result["gained"] = current - before
    _restore_region(chunk, region_values, say, label, result)
    return result

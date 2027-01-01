"""
Step 1: reconstruction, one psx per site and transect

Each timepoint is one folder under frames/ (named by its readable id in
TCRMP mode, by the video's file stem otherwise) and becomes one chunk
labeled with that id.

TCRMP mode: the chunk is appended to the site and transect's current psx - a
range-named bundle {SITE}_{T#}_{first year}_{last year}.psx that is renamed
on disk as its range grows - until it holds processing.max_chunks_per_psx
chunks, after which the next timepoint starts a new psx. Timepoints are
processed chronologically so the range grows forward. Non-TCRMP mode keeps
the original batching and psx_{N}_{date}.psx naming.

One document is opened per psx per timepoint: open or create, append the
chunk, process, report, save, verify, rename to the range it now covers,
then write the run's numbers back to the registry (a no-op outside TCRMP
mode). Nothing flips a status row to complete until the save has been
reopened and verified on disk.

Scale never blocks the run: PASS when at least two bars agree under the
threshold, MANUAL_NEEDED otherwise, with the mean error recorded in mm, ppm
and percent of the bar length (scale_length_m) and the timepoint listed at
the manual gate. scale_type is written automatic, so a later manual edit
fix (scale_type manual) can be told apart without opening the notes. The
DEM is built into the psx and stays there - step 1 exports no raster.
"""

import os
import gc
import logging
import Metashape
import datetime
import math
import re
import sys
import time
import traceback
import fcntl
import shutil
import socket
import subprocess
from config import (
    DIRECTORIES,
    PROJECT_NAME,
    METASHAPE_DEFAULTS,
    SUBDIVIDE_TASK,
    FRAMES_PER_TRANSECT,
    USE_GPU,
    PARAMS,
    OWN_PROJECT_PER_JOB,
    update_tracking,
    get_transect_status,
    step_log_path,
    TIMESTAMP
)
import registry_client
import scale_utils
import selection_utils
import rebuild_stages
import manifest
import gap_fill
import heartbeat
import time_point_result
import card_check
import continuation
import room

# Minimum free space on the temp volume (TMPDIR or /tmp) before we start.
# Metashape spills depth_maps_pyramids here; running out mid-build is the
# original FLC T6 failure mode (see _DOCS/archive/incidents/INCIDENT_2026-05_parallel_step1_flc_t6.md).
MIN_TEMP_FREE_GB = int(os.environ.get("STEP1_MIN_TEMP_FREE_GB", "50"))
# Room a save must find on the processing disk. Metashape's save rewrites the project in place and is not atomic
# (continue_model), so a save that runs out of room could cut short the project holding every chunk already
# proven; below this the built chunk is left unsaved and step 1 pauses for room instead.
SAVE_HEADROOM_GIB = 20

# The project directory is the processing folder (flat layout); config
# created these on import.
print(f"Step 1 for project {PROJECT_NAME}")
for _key, _path in DIRECTORIES.items():
    print(f"  {_key}: {_path}")

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(step_log_path("step1")),
        logging.StreamHandler()
    ]
)

# Maximum number of chunks per PSX file
MAX_CHUNKS_PER_PSX = PARAMS['processing'].get('max_chunks_per_psx', 4)

# Longest note this module writes into the registry's operator-owned notes
# column (see registry_note).
NOTE_MAX_CHARS = 500

# Metashape's quality presets, keyed by the downscale factor the parameters
# carry, for the registry's params_summary line.
MATCH_QUALITY = {0: "Highest", 1: "High", 2: "Medium", 4: "Low", 8: "Lowest"}
DEPTH_QUALITY = {1: "UltraHigh", 2: "High", 4: "Medium", 8: "Low", 16: "Lowest"}

# Cooperative-pause contract (shared across step1/step2/step3 + run_phaseN.py +
# the VICARIUS runner). When the UI / queue requests a pause it drops a sentinel
# file in the project root; we check it only at safe model/batch boundaries
# (after the tracking CSV is updated and the PSX is saved), finish nothing
# mid-flight, and exit with PAUSE_EXIT_CODE so the orchestrator knows this was a
# clean pause (not a failure). Re-running the module resumes: completed models
# are skipped (idempotent). The exclusive project lock is released automatically
# when the process exits, so a paused run frees the GPU + the lock.
PAUSE_EXIT_CODE = 42
PAUSE_SENTINEL = ".pause_requested"
# A continuation step 1 refuses (src/continuation.py) exits with this code after one sentence; the project is
# left exactly as its last save had it.
CONTINUATION_REFUSED_EXIT = 2

# GPU traffic (TODO T20260930-132925): Metashape ignores CUDA_VISIBLE_DEVICES,
# so the cards a launcher pinned there (card UUIDs or nvidia-smi indexes)
# become Metashape.app.gpu_mask by matching each enumerated device's
# pci_bus_id to the card's PCI bus as nvidia-smi reports it.
CUDA_VISIBLE_DEVICES_ENV = "CUDA_VISIBLE_DEVICES"
CARD_BUS_QUERY = ("nvidia-smi", "--query-gpu=index,uuid,pci.bus_id", "--format=csv,noheader")
CARD_BUS_TIMEOUT_S = 10
CARD_BUS_FIELDS = 3
# nvidia-smi's pci.bus_id, an optional hex domain then bus:device.function
# ("00000000:A1:00.0"); the bus is the captured group, read as hex.
PCI_BUS_ID_PATTERN = re.compile(r"^(?:[0-9A-Fa-f]{4,8}:)?([0-9A-Fa-f]{2}):[0-9A-Fa-f]{2}\.[0-7]$")
HEX_BASE = 16


# --- shared naming/registry library -----------------------------------------
# naming3d and registry live at $VICARIUS_ROOT/_METADATA/3d and are reached by
# the same sys.path insert registry_client uses. Imported on first use so a
# non-TCRMP run never needs them.

_naming3d_module = None
_registry_module = None


def _library_dir():
    root = os.environ.get("VICARIUS_ROOT", "/mnt/rip/vicarius_drive/vicarius")
    return os.path.join(root, "_METADATA", "3d")


def _on_library_path():
    lib_dir = _library_dir()
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)


def naming3d():
    """The shared naming3d module (readable-id parsing and psx range names)."""
    global _naming3d_module
    if _naming3d_module is None:
        _on_library_path()
        import naming3d as _n
        _naming3d_module = _n
    return _naming3d_module


def registry():
    """The shared registry module. Only tally_size_gb is used here; every
    registry write goes through registry_client, which owns the module's
    configuration (call it only after registry_client.configure())."""
    global _registry_module
    if _registry_module is None:
        _on_library_path()
        import registry as _r
        _registry_module = _r
    return _registry_module


# --- psx naming (pure) ------------------------------------------------------

PSX_RANGE_PATTERN = re.compile(
    r"^(?P<site>[A-Za-z0-9]+)_(?P<transect>T\d+)_(?P<first>\d{4})_(?P<last>\d{4})\.psx$")


def psx_range_parts(psx_name):
    """(site, transect, first year, last year) for a range-named psx file
    name, or None when the name is not one: a non-TCRMP psx_1_20260826.psx, a
    quarantined .corrupt_ bundle, a numbered collision sibling, anything else.
    """
    match = PSX_RANGE_PATTERN.match(os.path.basename(psx_name))
    if not match:
        return None
    return (match.group("site").upper(), match.group("transect").upper(),
            int(match.group("first")), int(match.group("last")))


def range_psx_paths(project_dir, site, transect):
    """Every range-named psx for this site and transect in project_dir,
    oldest first by (first year, last year)."""
    try:
        names = os.listdir(project_dir)
    except OSError:
        return []
    found = []
    for name in names:
        parts = psx_range_parts(name)
        if parts and parts[0] == site.upper() and parts[1] == transect.upper():
            found.append((parts[2], parts[3], os.path.join(project_dir, name)))
    found.sort()
    return [path for _first, _last, path in found]


def current_psx(project_dir, site, transect, year, cap, count_chunks,
                preferred=None, label=None, has_label=None, continuation_psx=None):
    """Resolve the psx a site and transect's next timepoint belongs in.

    In a continuation, `continuation_psx` is the project it continues and
    is the only answer: it must be a project in project_dir that exists and
    holds fewer than `cap` chunks, or continuation.ContinuationRefused is
    raised; a continuation never starts a new project or picks another.

    Returns (path, is_new). `preferred` is the psx the registry already
    records for this site and transect: when it exists on disk and still
    holds fewer than `cap` chunks it wins outright, because the registry
    knows about bundles a name scan cannot reconstruct (a numbered collision
    sibling, a bundle whose range rename was refused). A preferred bundle at
    the cap still wins when it already holds a chunk labeled `label`: that is
    a forced rerun of a timepoint whose chunk is already in there, and the
    stale-chunk swap replaces it rather than adding one, so the count does
    not grow. `has_label(path, label) -> bool` is injected for the same
    reason `count_chunks` is, and defaults to reading the bundle. Otherwise
    the newest
    range-named psx for the site and transect is reused when it still holds
    fewer than `cap` chunks;
    count_chunks(path) -> int is injected so this stays testable without
    Metashape and so a bundle that cannot be opened (counted as 0) is reused
    and handled by process_model's quarantine branch. At the cap, or with no
    range-named psx in the folder, the path is a new single-year psx
    {SITE}_{T#}_{year}_{year}.psx. A name already taken by a different bundle
    (two timepoints of one year with a cap of 1) gets a numbered sibling
    rather than being opened and appended to.
    """
    if continuation_psx is not None:
        return _continuation_psx(project_dir, cap, count_chunks, continuation_psx), False
    if preferred and os.path.exists(preferred):
        if count_chunks(preferred) < cap:
            return preferred, False
        if label and (has_label or psx_has_chunk_label)(preferred, label):
            return preferred, False

    existing = range_psx_paths(project_dir, site, transect)
    if existing:
        newest = existing[-1]
        if count_chunks(newest) < cap:
            return newest, False

    new_name = naming3d().psx_range_name(site, transect, [year])
    path = os.path.join(project_dir, new_name)
    stem = new_name[:-len(".psx")]
    suffix = 1
    while os.path.exists(path):
        suffix += 1
        path = os.path.join(project_dir, f"{stem}_{suffix}.psx")
    return path, True


def _continuation_psx(project_dir, cap, count_chunks, psx):
    """The continued project when it may take one more chunk; continuation.ContinuationRefused otherwise."""
    if os.path.dirname(os.path.normpath(psx)) != os.path.normpath(project_dir):
        raise continuation.ContinuationRefused(f"The project {psx} is not in this processing folder {project_dir}, "
                                               "so nothing was built.")
    if not os.path.isfile(psx):
        raise continuation.ContinuationRefused(f"The project {psx} is not on disk, and a continuation adds to the "
                                               "project it names and never starts a new one.")
    count = count_chunks(psx)
    if count >= cap:
        raise continuation.ContinuationRefused(f"The project {psx} already holds {count} chunks, the limit of {cap} "
                                               "(processing.max_chunks_per_psx), so nothing was built.")
    return psx


def psx_range_target(path, years):
    """Where a bundle should live for `years`, or None when no move is due:
    the name is not a range name (non-TCRMP psx files are left alone), no
    years were given, or the name is already correct.

    The range only ever widens. The name's own first and last year join the
    computed years, so a document read that comes back short - a chunk whose
    model failed and no longer counts, a hand-deleted chunk - can never move
    the first year later or the last year earlier and quietly rename a
    bundle out from under the timepoints it still holds.
    """
    parts = psx_range_parts(path)
    if parts is None or not years:
        return None
    span = set(int(y) for y in years) | {parts[2], parts[3]}
    target = os.path.join(os.path.dirname(path),
                          naming3d().psx_range_name(parts[0], parts[1], span))
    if os.path.abspath(target) == os.path.abspath(path):
        return None
    return target


def files_dir_for(psx_path):
    """The sibling .files directory Metashape addresses by the psx stem."""
    return psx_path[:-len(".psx")] + ".files"


def rename_psx_range(path, years):
    """Move a range-named psx bundle to the year range its chunks now cover.

    Both halves move together: the .psx file and its sibling .files
    directory, which Metashape addresses by the project's own stem, so a
    bundle split across two names is unopenable. The move therefore refuses
    outright when EITHER target half already exists (nothing is clobbered,
    the caller records the conflict), and moves the .files directory first so
    a failure on the smaller second move can be rolled back.

    Returns the path the bundle lives at afterwards: the target on success,
    the original path when no move was due or the move was refused. Raises
    RuntimeError when the .psx move fails after the .files move landed - the
    .files move is rolled back first, so the bundle is left intact.
    """
    target = psx_range_target(path, years)
    if target is None:
        return path

    files_dir = files_dir_for(path)
    target_files = files_dir_for(target)
    taken = [p for p in (target, target_files) if os.path.exists(p)]
    if taken:
        logging.error(
            f"Cannot rename {os.path.basename(path)} to {os.path.basename(target)}: "
            f"{', '.join(os.path.basename(t) for t in taken)} already exists; "
            f"leaving the bundle where it is"
        )
        return path

    moved_files_dir = False
    if os.path.isdir(files_dir):
        os.rename(files_dir, target_files)
        moved_files_dir = True
    try:
        os.rename(path, target)
    except OSError as exc:
        if moved_files_dir:
            try:
                os.rename(target_files, files_dir)
            except OSError as rollback_exc:
                raise RuntimeError(
                    f"Could not rename {path} to {target} ({exc}), and rolling the "
                    f"project data back from {target_files} to {files_dir} also failed "
                    f"({rollback_exc}). The bundle is split across two names and must "
                    f"be repaired by hand before this timepoint is rerun."
                ) from exc
        raise RuntimeError(
            f"Could not rename {path} to {target} ({exc}); the project data was moved "
            f"back to {files_dir} and the bundle is unchanged."
        ) from exc
    logging.info(f"Renamed psx {os.path.basename(path)} to {os.path.basename(target)}")
    return target


def years_in_psx(doc):
    """Sorted unique years of the timepoints a document holds, read from its
    chunk labels (readable ids). Only chunks that actually hold a model
    count: a chunk whose reconstruction failed is still in the document, and
    letting it widen the range would name the bundle after a year it does
    not contain. Labels that are not readable ids - a hand-added "Chunk 1",
    a non-TCRMP file stem - are ignored, and so is a whole document when the
    shared naming library is not reachable: a non-TCRMP run never needs it
    and must not fail on it."""
    try:
        naming = naming3d()
    except ImportError as exc:
        logging.warning(f"Shared naming library unavailable, skipping psx range naming: {exc}")
        return []
    years = set()
    for chunk in getattr(doc, "chunks", []):
        if getattr(chunk, "model", None) is None:
            continue
        try:
            years.add(naming.id_parts(chunk.label)["year"])
        except (ValueError, AttributeError, TypeError):
            continue
    return sorted(years)


def order_models(labels, tcrmp):
    """Processing order for the pending timepoints: chronological by readable
    id in TCRMP mode (so a psx range only ever grows forward), folder order
    otherwise. A name that is not a readable id sorts last, by name."""
    if not tcrmp:
        return list(labels)
    naming = naming3d()

    def key(label):
        try:
            return (0, naming.sort_key(label), "")
        except ValueError:
            return (1, ("", 0, 0, 0), label)

    return sorted(labels, key=key)


def params_summary(texture_pages):
    """One line recording the settings this run used, for the registry."""
    products_cfg = PARAMS.get("processing", {}).get("step1_products", {}) or {}
    downscale = METASHAPE_DEFAULTS.get("downscale", 1)
    depth_downscale = METASHAPE_DEFAULTS.get("depth_downscale", 1)
    match = MATCH_QUALITY.get(downscale, f"downscale{downscale}")
    depth = DEPTH_QUALITY.get(depth_downscale, f"downscale{depth_downscale}")
    return (
        f"frames={FRAMES_PER_TRANSECT} match={match} "
        f"kp={METASHAPE_DEFAULTS.get('keypoint_limit')} "
        f"tp={METASHAPE_DEFAULTS.get('tiepoint_limit')} "
        f"sel=RU{METASHAPE_DEFAULTS.get('reconstruction_uncertainty')}"
        f"/PA{METASHAPE_DEFAULTS.get('projection_accuracy')}"
        f"/RE{METASHAPE_DEFAULTS.get('reprojection_error')} "
        f"depth={depth} decim=/{products_cfg.get('decimation_factor', 10)} "
        f"smooth={products_cfg.get('smooth_strength', 4)} tex=8192x{texture_pages} "
        f"{scale_threshold_token()}"
    )


def scale_threshold_token():
    """The params_summary token naming the scale error threshold apply_scale used.

    Returns:
        "scale_error_threshold=0.012m", or "scale_error_threshold=0.009m(default)"
        when analysis_params carries none.
    """
    model_cfg = PARAMS.get("processing", {}).get("model_processing", {}) or {}
    threshold, from_default = scale_utils.scale_threshold_m(model_cfg)
    return f"scale_error_threshold={threshold:g}m" + ("(default)" if from_default else "")


def mean_bar_length(model_cfg):
    """Mean declared scale-bar length in metres: the ppm and percent denominator."""
    lengths = []
    for bar in model_cfg.get("scale_bars", []) or []:
        try:
            length = float(bar.get("distance", 0) or 0)
        except (TypeError, ValueError):
            continue
        if length > 0:
            lengths.append(length)
    return sum(lengths) / len(lengths) if lengths else 0.0


# What this module's own scale writes record in the registry's scale_type
# cell (registry.SCALE_TYPES names the other value, manual, written only by
# the manual edit module's Confirm). A plain string, not imported from the
# registry library: registry_client talks to that library through update(),
# never by importing its constants, so a library that fails to import still
# lets every other function here run (registry_client's own docstring).
SCALE_TYPE_AUTOMATIC = "automatic"


def registry_scale_fields(status, error_m, bars, bar_length_m=None):
    """The seven registry cells a scaling attempt produces.

    SENTINEL_ERROR is a "nothing was measured" marker, not a 999 metre bar,
    so it reaches the registry as blank error cells rather than 999000 mm and
    a nine-digit ppm that would sort and chart as a real reading. The status
    and the bar count are always written: MANUAL_NEEDED with no bars is the
    fact the atlas needs. status.csv keeps the sentinel itself, so the
    operator still sees what the scaling pass returned. scale_type is always
    "automatic": this function is this module's own write, never the manual
    edit module's.

    bar_length_m defaults to the mean declared bar length in the loaded
    parameters (the ppm and percent denominator); scale_length_m and
    scale_error_pct are blank whenever it is 0 or None, the same as the two
    other error cells when nothing was measured (T20261104-170127).
    """
    if bar_length_m is None:
        bar_length_m = mean_bar_length(
            PARAMS.get("processing", {}).get("model_processing", {}) or {})
    measured = error_m is not None and float(error_m) < scale_utils.SENTINEL_ERROR
    has_length = measured and bool(bar_length_m)
    return {
        "scale_status": status,
        "scale_error_mm": round(float(error_m) * 1000, 2) if measured else "",
        "scale_error_ppm": scale_utils.ppm(error_m, bar_length_m) if measured else "",
        "scale_error_pct": round(float(error_m) / bar_length_m * 100, 3) if has_length else "",
        "scale_bars": bars,
        "scale_type": SCALE_TYPE_AUTOMATIC,
        "scale_length_m": round(float(bar_length_m), 4) if has_length else "",
    }


def print_boxed(message):
    """Print one message inside a box so it survives a long console scroll."""
    rule = "+" + "-" * (len(message) + 2) + "+"
    print(rule)
    print(f"| {message} |")
    print(rule)


def now_stamp():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# The heartbeat of each time point this process builds, and the one whose stage was set last:
# progress callbacks report to that one.
_HEARTBEATS = {}
_CURRENT_HEARTBEAT = {"beat": None}
# The timer that writes the current heartbeat once a minute while no event comes (heartbeat.Ticker).
_TICKER = {"ticker": None}
# The reason code of a built result whose end-of-call bookkeeping failed.
FINALIZATION_FAILED = "finalization_failed"


def _heartbeat_for(transect_id):
    """The heartbeat of a time point, made on first use; None, with a warning, when it cannot be made.

    A heartbeat handed out also starts the timer, when it is not running,
    that writes the current one once a minute while no event comes.
    """
    if transect_id not in _HEARTBEATS:
        try:
            path = heartbeat.heartbeat_path(DIRECTORIES["console"], transect_id)
            _HEARTBEATS[transect_id] = heartbeat.Heartbeat(path, transect_id)
        except Exception as exc:  # whatever the cause, a heartbeat never stops the build it reports on
            logging.warning(f"No heartbeat file for {transect_id} ({type(exc).__name__}: {exc}); "
                            "the build goes on without one.")
            _HEARTBEATS[transect_id] = None
    if _HEARTBEATS[transect_id] is not None:
        _start_ticker()
    return _HEARTBEATS[transect_id]


def _start_ticker():
    """Start the heartbeat timer once per call; a timer that cannot start is warned about and the build goes on."""
    if _TICKER["ticker"] is not None:
        return
    try:
        ticker = heartbeat.Ticker(lambda: [_CURRENT_HEARTBEAT["beat"]])
        ticker.start()
        _TICKER["ticker"] = ticker
    except Exception as exc:  # the timer is a measurement; the build never waits on it
        logging.warning(f"The heartbeat timer could not start ({type(exc).__name__}: {exc}); heartbeats are "
                        "written on step 1's own events only.")


def _close_heartbeats():
    """At the end of a step 1 call: stop the timer and write every waiting change at once (the final states)."""
    ticker, _TICKER["ticker"] = _TICKER["ticker"], None
    if ticker is not None:
        ticker.stop()
    heartbeat.flush_pending(list(_HEARTBEATS.values()), final=True)


def _flush_heartbeats():
    """Let every heartbeat of this process write a change that waited for its minute (a finished sibling's last state)."""
    heartbeat.flush_pending(list(_HEARTBEATS.values()))


def _set_stage(transect_id, stage):
    """Give the registry row its stage word, and the time point's heartbeat the same phase."""
    registry_client.stage(transect_id, 1, stage)
    beat = _heartbeat_for(transect_id)
    _CURRENT_HEARTBEAT["beat"] = beat
    if beat is not None:
        beat.phase(stage)
    _flush_heartbeats()


def _record_registry_word(transect_id, word, psx_path, reason="", reason_code=""):
    """Give the time point's built result the registry word just written; never raises (see time_point_result)."""
    time_point_result.record_registry_word(DIRECTORIES["base"], transect_id, word, psx_path, reason=reason,
                                           reason_code=reason_code, say=logging.warning)


def _finish_registry(results, final_psx_path):
    """Write each finished time point's numbers to the registry, then its result's registry word.

    The registry row goes first and the result second, so a process ended
    between the two leaves a result that names the registry write as
    pending, never one that says complete ahead of the registry.
    """
    finished = datetime.datetime.now()
    for transect_id, facts in results.items():
        facts["end_time"] = finished.strftime("%Y-%m-%d %H:%M:%S")
        facts["seconds"] = round((finished - facts["started_at"]).total_seconds(), 1)
        registry_success(transect_id, facts, final_psx_path)
        _record_registry_word(transect_id, "complete", final_psx_path)


def _fail_registry(results, exc):
    """Record a failed end of the call against every time point it built: the registry first, then each result."""
    for transect_id in results:
        try:
            registry_failure(
                transect_id,
                f"reconstruction completed and verified on disk, but step 1 "
                f"finalization (psx rename or registry write-back) failed: {exc}",
            )
        except Exception as note_exc:
            logging.error(
                f"Could not record the finalization failure for {transect_id}: {note_exc}")
            continue
        _record_registry_word(
            transect_id, "failed", None,
            reason=(f"Its build is saved and verified on disk, but step 1 could not finish the psx rename or "
                    f"the registry write-back: {exc}"),
            reason_code=FINALIZATION_FAILED)


def _record_proven_build(transect_id, psx_path):
    """Write the time point's built result the moment step 1's own check has found its saved chunk.

    The run's facts come from the launcher (time_point_result.CONTEXT_ENV),
    joined by the card mask setup_gpu set (GPU_USED); a step 1 started by
    hand writes none. Never raises: the record of a build never stops the
    build.
    """
    time_point_result.record_proven_build(DIRECTORIES["base"], transect_id, psx_path, say=logging.warning,
                                          code_extra=dict(GPU_USED))


def _progress_logger(label, min_interval_s=30):
    """A throttled progress callback for Metashape's long build calls.

    Returns callback(pct) that logs "<label>: <pct rounded>%" at INFO level
    at most once per min_interval_s (measured on time.monotonic, so a system
    clock change cannot mute or flood it), plus exactly once more when pct
    reaches 100 so every operation's log visibly ends. The first call always
    logs, so the tailed log shows the operation the moment it starts moving.

    The callback runs inside Metashape's C++ task loop, where a raised
    exception can abort the whole build, so it swallows every exception:
    worst case a progress line is lost, never the reconstruction.
    """
    state = {"last": None, "logged_done": False}
    beat = _CURRENT_HEARTBEAT["beat"]

    def callback(pct):
        try:
            if beat is not None:
                beat.progress(label, pct)
                _flush_heartbeats()
            if pct >= 100:
                if state["logged_done"]:
                    return
                state["logged_done"] = True
                state["last"] = time.monotonic()
                logging.info(f"{label}: 100%")
                return
            now = time.monotonic()
            if state["last"] is not None and (now - state["last"]) < min_interval_s:
                return
            state["last"] = now
            # Clamp to 99 so "100%" only ever comes from the terminal branch
            # above (a pct like 99.6 would otherwise round up and print 100%
            # twice).
            logging.info(f"{label}: {min(round(pct), 99)}%")
        except Exception:  # silent-ok: progress logging inside a Metashape callback must never interrupt the processing it reports on
            pass

    return callback


# --- gap fill after the alignment -------------------------------------------


def _with_gap_fill_block(params, block):
    """A copy of `params` whose processing.gap_fill is `block`, the rest of processing kept."""
    base = params if isinstance(params, dict) else {}
    processing = base.get("processing")
    processing = dict(processing) if isinstance(processing, dict) else {}
    processing[gap_fill.GAP_FILL_KEY] = block
    return {**base, "processing": processing}


def gap_fill_params(params):
    """The analysis parameters the gap fill reads, with its settings known to read.

    Parameters:
        params: the run's analysis parameters (PARAMS).

    Returns:
        `params` itself when its processing.gap_fill block reads (a missing
        block reads as the code defaults). Otherwise a copy in which each
        setting that does not read takes its code default alone
        (gap_fill.SETTINGS), after one warning naming each, and every setting
        that reads keeps its value: a valid time limit of 0 or 30 stays 0 or
        30. A block that is not a mapping takes every default. The rest of
        processing, the match defaults included, is kept.
    """
    try:
        gap_fill.gap_fill_settings(params)
        return params
    except (TypeError, ValueError):  # silent-ok: each setting is read again on its own below, and the warning names it
        pass
    defaults = {key: default for key, default, _read in gap_fill.SETTINGS}
    try:
        values, errors = gap_fill.read_each_setting(params)
    except TypeError as exc:
        logging.warning(f"processing.gap_fill in analysis_params.yaml does not read ({exc}); the gap fill uses "
                        f"its defaults of {gap_fill.DEFAULT_MAX_ROUNDS} rounds with the rematch "
                        f"{'on' if gap_fill.DEFAULT_REMATCH else 'off'} and a round time limit of "
                        f"{gap_fill.DEFAULT_ROUND_TIME_LIMIT_MINUTES} min")
        return _with_gap_fill_block(params, defaults)
    block = {key: values.get(key, defaults[key]) for key in defaults}
    logging.warning("Some gap fill settings in analysis_params.yaml do not read, and each takes its default alone: "
                    + ", ".join(f"{errors[key]} (default {defaults[key]!r})" for key in errors)
                    + ". Every other gap fill setting keeps its value.")
    return _with_gap_fill_block(params, block)


def log_gap_fill_counts(transect_id, result, region_kept):
    """Write one INFO line with a gap fill's counts: total, aligned before and after, rounds, gained, region."""
    logging.info(f"Gap fill for model {transect_id}: {result['total']} cameras, {result['aligned_before']} aligned "
                 f"before, {result['aligned_after']} after, {len(result['rounds'])} round(s), {result['gained']} "
                 f"gained, region {'kept' if region_kept else 'not kept'}")


# process_transect's answer for a time point whose chunk a stopped gap fill round left worse:
# failed like None, and its chunk is never saved (process_model takes it out of the project).
CHUNK_LEFT_WORSE = object()


def fill_alignment_gaps(transect_id, chunk):
    """Run the gap fill on a freshly aligned chunk and log what it did; only a partial put-back stops the time point.

    The registry row keeps the aligning stage meanwhile: the gap fill is
    part of the alignment.

    Parameters:
        transect_id: the timepoint, for the log.
        chunk: the chunk alignCameras just aligned.

    Returns:
        gap_fill.gap_fill_alignment's counts ({total, aligned_before, rounds,
        aligned_after, gained, ended_by, unaligned, ...}; a round stopped at
        its time limit is said once in the log and the heartbeat, and the
        counts are recorded for the result file, see report_gap_fill), the
        counts carried by a region that could not
        be put back, or None when the gap fill raised anything else. Every
        such failure is a warning naming the transect and the error, and the
        alignment stays as the gap fill left it. A region that was not put
        back costs nothing here: process_transect resets the region itself
        right after.

    Raises:
        gap_fill.AlignmentRestoreError: when a stopped round left the
            alignment worse and it could not be put back whole; logged as an
            error and recorded first. The time point fails, and
            process_model never saves its chunk (CHUNK_LEFT_WORSE).
    """
    beat = _CURRENT_HEARTBEAT["beat"]
    chunk_label = str(getattr(chunk, "label", "") or "chunk")

    def on_round(number, aligned, total):
        """Tell the heartbeat a gap fill round began, with the aligned count going in."""
        if beat is not None:
            beat.sub_step(f"Gap fill round {number} for {chunk_label}", number)
            beat.cameras(aligned, total)

    try:
        result = gap_fill.gap_fill_alignment(chunk, gap_fill_params(PARAMS), log=logging.info,
                                             progress=_progress_logger, on_round=on_round)
    except gap_fill.AlignmentRestoreError as exc:
        logging.error(f"Gap fill for model {transect_id}: {exc}")
        report_gap_fill(transect_id, exc.result)
        raise
    except gap_fill.RegionRestoreError as exc:
        cause = exc.__cause__ if exc.__cause__ is not None else exc
        logging.warning(f"Gap fill for model {transect_id} could not put the region back ({type(cause).__name__}: "
                        f"{cause}); the run goes on with the alignment as it stands")
        log_gap_fill_counts(transect_id, exc.result, region_kept=False)
        report_gap_fill(transect_id, exc.result)
        return exc.result
    except Exception as exc:
        logging.warning(f"Gap fill for model {transect_id} failed ({type(exc).__name__}: {exc}); the run goes on "
                        "with the alignment as it stands")
        return None
    log_gap_fill_counts(transect_id, result, region_kept=True)
    if beat is not None:
        beat.cameras(result["aligned_after"], result["total"])
    report_gap_fill(transect_id, result)
    return result


def report_gap_fill(transect_id, result):
    """Say once that a round stopped at its time limit (log and heartbeat), and record the gap fill; never raises.

    The record (time_point_result.record_gap_fill) is what the time point's
    result file carries as build.gap_fill, whatever its outcome.
    """
    try:
        if result.get("ended_by") == gap_fill.ENDED_TIME_LIMIT:
            number, left = len(result["rounds"]), result.get("unaligned")
            logging.warning(f"Gap fill for model {transect_id}: round {number} stopped at its time limit of "
                            f"{result.get('limit_minutes')} min, {left} photos left unaligned; the build goes on "
                            f"with the {result.get('aligned_after')} photos aligned")
            beat = _CURRENT_HEARTBEAT["beat"]
            if beat is not None:
                beat.note(f"gap fill round {number} stopped at its time limit, {left} photos left unaligned")
        time_point_result.record_gap_fill(DIRECTORIES["base"], transect_id, result, say=logging.warning)
    except Exception as exc:
        logging.warning(f"Gap fill for model {transect_id}: its report could not be made ({type(exc).__name__}: "
                        f"{exc}); the build goes on")


# --- registry write-back ----------------------------------------------------


def status_note(transect_id, text):
    """The status.csv Notes cell for a row with `text` appended rather than
    substituted, so recording a failure does not erase what an earlier step
    wrote there. Idempotent (a note already present is not repeated) and
    capped, so repeated reruns cannot grow the cell without bound."""
    existing = (get_transect_status(transect_id).get("Notes") or "").strip()
    if not existing:
        return text
    if text in existing:
        return existing
    combined = f"{existing}; {text}"
    return combined[-NOTE_MAX_CHARS:] if len(combined) > NOTE_MAX_CHARS else combined


def registry_note(transect_id, text):
    """Append a note to the registry row without discarding what the operator
    wrote there (notes is an operator-owned column). Idempotent: a note
    already present is not repeated, and the column is capped so repeated
    reruns cannot grow it without bound. No-op outside TCRMP mode.
    """
    if not registry_client.enabled():
        return
    existing = (registry_client.row(transect_id) or {}).get("notes", "") or ""
    if text in existing:
        return
    combined = f"{existing}; {text}" if existing else text
    if len(combined) > NOTE_MAX_CHARS:
        combined = combined[-NOTE_MAX_CHARS:]
    registry_client.update(transect_id, notes=combined)


def force_rerun_requested():
    """True when run_phase1 launched this step under --force.

    run_phase1 writes processing.force_rerun into the processing folder's
    analysis_params.yaml right before step 1 starts and clears it right
    after, so the step can tell a forced rebuild from an ordinary rerun
    without a second channel.
    """
    return bool(PARAMS.get("processing", {}).get("force_rerun", False))


MANUAL_EDIT_SKIP_NOTE = "skipped: manual edits present; use --force to rebuild"
# The registry note written when step 1 finished while the row's manual edit
# status became protected during the run; {status} names it.
MANUAL_EDIT_KEPT_NOTE = "step 1 finished but the manual edit status ({status}) was left as it is"
# The reset name that lets --force move a finished manual edit back to awaiting.
VOYAGER1_FORCE_RESET = "voyager1_force"


def stale_chunk_decision(registry_enabled, manual_edit_status, force):
    """"replace" or "skip" for a chunk already labelled with this timepoint.

    Removing a stale chunk destroys whatever straightening, cropping or hand
    scaling the operator did at the manual gate. The registry library's rule
    (registry_client.manual_edit_rebuild_refusal, ADR 0009) decides: a blank
    or awaiting chunk is replaced, a done chunk only with --force, and an
    editing, review, upload or unknown one never. Outside TCRMP mode there is
    no registry to consult and the original swap stands.
    """
    if not registry_enabled:
        return "replace"
    return "skip" if registry_client.manual_edit_rebuild_refusal(manual_edit_status, bool(force)) else "replace"


def registry_failure(transect_id, message):
    """Mark the timepoint failed in the registry and record why."""
    registry_client.update(transect_id, step1_status="failed", stage="failed")
    registry_note(transect_id, message)


def record_step1_facts(transect_id, facts):
    """Write the step 1 facts the atlas drop-down links to into the registry's
    row_facts.csv (section voyager1): the report PDF path when the report
    was generated, and this step's console log path, both as links. Called
    only from registry_success, so TCRMP mode is already established. A
    failure to write the facts is logged and never undoes the completed row.
    """
    log_path = step_log_path("step1")
    values = {"console_log_step1": log_path}
    links = {"console_log_step1": log_path}
    report = facts.get("report_file") or ""
    if report:
        values["step1_report"] = report
        links["step1_report"] = report
    try:
        registry_client.facts(transect_id, registry_client.VOYAGER1_SECTION, values, links=links)
    except Exception as exc:
        logging.warning(f"Could not record the step 1 facts for {transect_id}: {exc}")


def _manual_edit_status_after_step1(transect_id):
    """What step 1's success writes into manual_edit_status, read just before the write.

    Returns:
        (fields, reset, kept): fields to merge into the write; the reset name
        for upsert ("voyager1_force" when --force rebuilt a done edit, else
        ""); and the status left as it is when it became protected during
        the run ("" otherwise, and then fields holds awaiting).
    """
    status = ((registry_client.row(transect_id) or {}).get("manual_edit_status") or "").strip()
    force = force_rerun_requested()
    if registry_client.manual_edit_rebuild_refusal(status, force):
        return {}, "", status
    if status == "done":
        return {"manual_edit_status": "awaiting", "manual_edit_done": ""}, VOYAGER1_FORCE_RESET, ""
    return {"manual_edit_status": "awaiting"}, "", ""


def _write_step1_success(transect_id, fields, status_fields, reset):
    """Write step 1's success fields, with the manual edit status when it may still be written.

    The status was read a moment before (_manual_edit_status_after_step1).
    When it turns protected in between (a lifecycle move to review or upload),
    the registry's upsert guard refuses the whole write with ValueError; the
    write is then made again without the status and its reset, so the row
    still records step 1 complete and every number this run earned.

    Parameters:
        transect_id: the registry row.
        fields: every field of the success write except the manual edit status.
        status_fields: the manual edit status fields ({} when none are written).
        reset: the named reset for the status write, or "".

    Returns:
        The status left as it is because it changed under the write, or "".

    Raises:
        ValueError: when the write without the status is refused too.
    """
    if not status_fields:
        registry_client.update(transect_id, **fields)
        return ""
    try:
        registry_client.update(transect_id, manual_edit_reset=reset, **status_fields, **fields)
        return ""
    except ValueError as exc:
        logging.warning(f"The manual edit status of {transect_id} changed while step 1 finished; "
                        f"writing step 1 without it ({exc})")
    registry_client.update(transect_id, **fields)
    return ((registry_client.row(transect_id) or {}).get("manual_edit_status") or "").strip() or "blank"


def registry_success(transect_id, facts, psx_path):
    """Write every number this run produced back to the registry, then
    capture the snapshot the atlas reads when the folder is gone."""
    if not registry_client.enabled():
        return
    project_dir = DIRECTORIES["base"]
    numbers = {
        "step1_seconds": facts["seconds"],
        "tie_points": facts["tie_points"],
        "faces_full": facts["faces_full"],
        "faces_delivery": facts["faces_delivery"],
        "texture_pages": facts["texture_pages"],
        "dem_mm_per_pix": facts["dem_mm_per_pix"],
        "psx_file": psx_path,
        "params_summary": facts["params_summary"],
    }
    numbers.update(registry_scale_fields(
        facts["scale_status"], facts["scale_error_m"], facts["scale_bars"]))

    # Walking the folder is the one part of this that touches the whole tree,
    # so a failure there records the size as unknown rather than costing the
    # timepoint every other number it earned.
    try:
        numbers["processing_size_gb"] = registry().tally_size_gb(project_dir)
        numbers["sizes_verified"] = now_stamp()
    except Exception as exc:
        logging.warning(f"Could not tally the processing folder for {transect_id}: {exc}")

    status_fields, reset, kept = _manual_edit_status_after_step1(transect_id)
    success = dict(numbers, step1_status="complete", step1_finished=facts["end_time"], stage="done")
    kept = _write_step1_success(transect_id, success, status_fields, reset) or kept
    if kept:
        registry_note(transect_id, MANUAL_EDIT_KEPT_NOTE.format(status=kept))
    record_step1_facts(transect_id, facts)

    # The snapshot is a copy of facts already written above, so a failure
    # here is logged and the row still stands.
    try:
        registry_client.snapshot(
            transect_id,
            project_dir,
            dict(numbers),
            report_pdf=facts.get("report_file") or None,
            params_yaml=os.path.join(project_dir, "analysis_params.yaml"),
        )
    except Exception as exc:
        logging.warning(f"Could not capture the registry snapshot for {transect_id}: {exc}")


# --- run guards -------------------------------------------------------------


def pause_requested():
    """True when a pause sentinel file exists in the project root."""
    return os.path.exists(os.path.join(DIRECTORIES["base"], PAUSE_SENTINEL))


def checkpoint_pause(where, save_fn=None):
    """At a safe boundary: if a pause was requested, persist + exit cleanly.

    save_fn (optional) is called to flush in-memory document state to disk
    BEFORE exiting, so the work matching the tracking CSV is durable. The
    project lock (if held) is released by process exit.
    """
    if not pause_requested():
        return
    logging.info(f"PAUSE requested - stopping cleanly at boundary: {where}")
    if save_fn is not None:
        try:
            save_fn()
        except Exception as exc:  # pragma: no cover - best-effort flush
            logging.warning(f"pause: save before exit failed: {exc}")
    logging.info(
        "Paused. Re-run this module on the same project to resume "
        "(completed models are skipped)."
    )
    sys.exit(PAUSE_EXIT_CODE)


def room_floor_gib():
    """processing.min_free_disk_gb, the floor the launcher reads before each step and step 1 before each time point."""
    return room.floor_gib(PARAMS, say=logging.warning)


def pause_for_room(where, failure=None, transect_id=None, folder=None, floor=None):
    """Stop step 1 as paused for room: one sentence on the console, in the log and in the time point's notes; exit 42.

    Nothing is saved on the way out: the project on disk holds every chunk proven before, and a save on a full
    disk could cut it short. The time point is not marked failed: its registry row keeps step1_status
    "running", which the launcher reads on the next run as a run to resume, and status.csv keeps it unbuilt.

    Parameters:
        where: where step 1 stopped, such as "in the build of MRS_T1_2024ann".
        failure: the write's error when a write failed for want of room, else None (a pause at the floor).
        transect_id: the time point the note goes to, or None.
        folder: the folder whose room is read; default the failed write's folder, else the processing folder.
        floor: the floor in GiB the reading is compared with; default processing.min_free_disk_gb.
    """
    base = DIRECTORIES["base"]
    where_read = folder or (room.failed_folder(failure, base) if failure is not None else base)
    reading = room.read_room(where_read, room_floor_gib() if floor is None else floor)
    sentence = room.pause_sentence(reading, where, cause=failure if failure is not None else "")
    logging.error(sentence)
    if transect_id:
        try:
            registry_note(transect_id, sentence)
        except Exception as exc:  # silent-ok: said; the pause never waits on the registry, on another disk
            logging.error(f"The note of {transect_id} could not be written ({type(exc).__name__}: {exc})")
    print(sentence, flush=True)
    sys.exit(PAUSE_EXIT_CODE)


def _pause_finish_for_room(results, psx_path, failure):
    """Pause for room when the write-back after a build failed for want of room; return otherwise.

    Every time point in `results` is built and proven on disk, and status.csv says so. Nothing is marked
    failed: each result already names its registry write as pending, the state a process ended between the
    two writes leaves, and the registry keeps step1_status "running".
    """
    if failed_for_room(failure):
        first = next(iter(results), None)
        pause_for_room(f"in the registry write-back of {os.path.basename(psx_path)}", failure, first)


def failed_for_room(failure):
    """True when `failure` is a write that failed for want of room, or came while the processing folder's disk
    was under its floor (a failure there is paused like the floor itself and never counted against the time
    point; the next run meets it again once there is room)."""
    if room.is_room_failure(failure):
        return True
    return room.read_room(DIRECTORIES["base"], room_floor_gib()).short


def pause_if_short(where, transect_id=None):
    """At a boundary (before a time point or a save), pause for room when the processing folder is under its floor."""
    if room.read_room(DIRECTORIES["base"], room_floor_gib()).short:
        pause_for_room(where, transect_id=transect_id)


def save_or_pause(doc, psx_path, transect_id):
    """doc.save(psx_path) when the project's disk has room for a save, else pause for room with the chunk unsaved.

    The room asked for is SAVE_HEADROOM_GIB, or the floor when that is lower; a floor of 0 turns this off too.
    """
    headroom = min(SAVE_HEADROOM_GIB, room_floor_gib())
    folder = os.path.dirname(psx_path) or "."
    if room.read_room(folder, headroom).short:
        pause_for_room(f"before saving {os.path.basename(psx_path)} with {transect_id}",
                       transect_id=transect_id, folder=folder, floor=headroom)
    doc.save(psx_path)


def acquire_project_lock(step_name):
    """Take an exclusive flock on <project>/.processing.lock.

    Refuses to start if another step is already running for this project.
    Caller must keep the returned file object alive: closing it releases
    the lock. Stamps the file with PID, step name, hostname, and start time
    so the holder is visible if a future run is blocked.
    """
    lock_path = os.path.join(DIRECTORIES["base"], ".processing.lock")
    lock_fp = open(lock_path, "w")
    # A registry/atlas liveness probe briefly touches this lock with a shared
    # flock; a couple of quick retries make sure a probe in flight can never
    # abort a legitimate launch. A real holder keeps its exclusive lock for
    # the whole run, so retries never get past one.
    acquired = False
    for attempt in range(3):
        try:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
            break
        except BlockingIOError:
            if attempt < 2:
                time.sleep(0.2)
    if not acquired:
        lock_fp.close()
        try:
            with open(lock_path, "r") as f:
                holder = f.read().strip() or "(unknown holder)"
        except Exception:  # silent-ok: reading the lock holder's name for the message raised just below, which says (unknown holder)
            holder = "(unknown holder)"
        raise RuntimeError(
            f"Another VICARIUS 3D step is already running for this project.\n"
            f"  Lock file: {lock_path}\n"
            f"  Held by:   {holder}\n"
            f"  Refusing to launch {step_name}. If you are certain no other run is "
            f"active, delete the lock file and retry."
        )
    stamp = (
        f"pid={os.getpid()} step={step_name} "
        f"host={socket.gethostname()} "
        f"started={now_stamp()}\n"
    )
    lock_fp.write(stamp)
    lock_fp.flush()
    logging.info(f"Acquired project lock at {lock_path} ({stamp.strip()})")
    return lock_fp


def check_temp_free_space(min_gb=None):
    """Refuse to start if TMPDIR (or /tmp) has less than min_gb free.

    Metashape's depth_maps_pyramids intermediates land in TMPDIR. Running
    out of space mid-build leaves a half-saved PSX (the original 2026-05
    incident). This is a coarse preflight only, and does not guarantee
    enough space for the full run, just that we are not starting empty.
    """
    if min_gb is None:
        min_gb = MIN_TEMP_FREE_GB
    tmpdir = os.environ.get("TMPDIR", "/tmp")
    try:
        free_bytes = shutil.disk_usage(tmpdir).free
    except OSError as e:
        raise RuntimeError(f"Cannot stat TMPDIR={tmpdir}: {e}")
    free_gb = free_bytes / (1024 ** 3)
    logging.info(f"Temp volume free space: {free_gb:.1f} GiB at {tmpdir}")
    if free_gb < min_gb:
        raise RuntimeError(
            f"Refusing to start: only {free_gb:.1f} GiB free at {tmpdir}, "
            f"need at least {min_gb} GiB for Metashape intermediates. "
            f"Free space or point TMPDIR at a larger volume "
            f"(export TMPDIR=/path/with/space before launching)."
        )


# --- document inspection ----------------------------------------------------


# The role psx_seasons.mark_reference writes into a reference chunk's metadata
# (vicarius/_METADATA/3d/seasons/psx_seasons.py ROLE_KEY and REFERENCE_ROLE);
# tests/test_layout2_project.py holds the two in agreement.
CHUNK_ROLE_KEY = "vicarius_role"
REFERENCE_ROLE = "reference"


def is_reference_chunk(chunk):
    """True for a chunk the reference step appended (its metadata role is reference).

    Metashape's MetaData is not a dict, so its keys() are read first; a
    chunk with no metadata, or another role, is one of the job's own.
    """
    meta = getattr(chunk, "meta", None)
    if meta is None or CHUNK_ROLE_KEY not in list(meta.keys()):
        return False
    return meta[CHUNK_ROLE_KEY] == REFERENCE_ROLE


def count_chunks_in_psx(psx_path):
    """How many chunks an existing psx holds, read in a throwaway read-only
    Document. A bundle that is missing or unopenable counts as 0: the run
    then reuses that path and process_model's quarantine branch deals with
    the unusable bytes. In a project of its own (processing.own_project_per_job)
    a reference chunk is not counted: the cap is on the job's own seasons."""
    if not os.path.exists(psx_path):
        return 0
    try:
        probe_doc = Metashape.Document()
        probe_doc.open(psx_path, read_only=True, ignore_lock=True)
        if OWN_PROJECT_PER_JOB:
            count = sum(1 for chunk in probe_doc.chunks if not is_reference_chunk(chunk))
        else:
            count = len(probe_doc.chunks)
        probe_doc = None
        return count
    except Exception as e:
        logging.warning(f"Could not count chunks in {psx_path}: {e}")
        return 0


def psx_has_chunk_label(psx_path, label):
    """True when an existing psx already holds a chunk with this label, read
    in a throwaway read-only Document. A bundle that is missing or unopenable
    answers False, which sends the caller down the same path as an empty
    one."""
    if not os.path.exists(psx_path):
        return False
    try:
        probe_doc = Metashape.Document()
        probe_doc.open(psx_path, read_only=True, ignore_lock=True)
        found = any(c.label == label for c in probe_doc.chunks)
        probe_doc = None
        return found
    except Exception as e:
        logging.warning(f"Could not read chunk labels from {psx_path}: {e}")
        return False


def verify_psx_chunk(psx_path, transect_id):
    """Open psx_path in a fresh Document and confirm the chunk is real.

    Returns True only when a chunk with label==transect_id exists with a
    built model and at least one texture. Anything less means the save did
    not actually land. We do this in a throwaway Document so the active one
    is untouched. The DEM lives inside the psx (step 1 exports no raster),
    so it is not checked as a file here.
    """
    if not os.path.exists(psx_path):
        logging.error(f"Verify: PSX file does not exist: {psx_path}")
        return False
    try:
        verify_doc = Metashape.Document()
        try:
            verify_doc.open(psx_path, read_only=True, ignore_lock=True)
        except Exception as e:
            logging.error(f"Verify: could not reopen {psx_path}: {e}")
            return False
        try:
            chunks_by_label = {c.label: c for c in verify_doc.chunks}
            chunk = chunks_by_label.get(transect_id)
            if chunk is None:
                logging.error(
                    f"Verify: no chunk labeled {transect_id} in {psx_path}. "
                    f"Found: {sorted(chunks_by_label.keys())}"
                )
                return False
            if not chunk.model:
                logging.error(f"Verify: chunk {transect_id} has no model in {psx_path}")
                return False
            if not chunk.model.textures:
                logging.error(f"Verify: chunk {transect_id} has model but no textures in {psx_path}")
                return False
            logging.info(
                f"Verify: {transect_id} confirmed in {psx_path} "
                f"({len(chunk.model.faces)} faces, {len(chunk.model.textures)} texture(s))"
            )
            return True
        finally:
            verify_doc = None
    except Exception as e:
        logging.error(f"Verify: unexpected error checking {psx_path} for {transect_id}: {e}")
        return False


def enumerate_gpus():
    """
    Enumerate available GPUs and log their details.

    Returns:
        list: List of available GPU devices
    """
    logging.info("Enumerating available GPU devices...")
    gpu_devices = Metashape.app.enumGPUDevices()

    if not gpu_devices:
        logging.warning("No GPU devices detected by Metashape")
        return []

    for i, device in enumerate(gpu_devices):
        if isinstance(device, dict):
            device_info = []
            for key, value in device.items():
                device_info.append(f"{key}: {value}")
            logging.info(f"GPU {i}: {', '.join(device_info)}")
        else:
            logging.info(f"GPU {i}: {device}")

    return gpu_devices


class GpuAssignmentError(RuntimeError):
    """A card the launcher pinned cannot be found, so Metashape would not stay on it."""


# The Metashape card mask setup_gpu set and the card indexes it enables (None when they could not be matched);
# empty until setup_gpu runs. Every built result of this process records them (time_point_result code_gpu_*).
GPU_USED = {}


def pci_bus_number(bus_id):
    """
    The PCI bus number of one nvidia-smi pci.bus_id.

    Args:
        bus_id (str): "00000000:A1:00.0"; the domain prefix may be absent.

    Returns:
        int: the bus, read as hex (161 for the example).

    Raises:
        ValueError: bus_id is not a string of that shape.
    """
    match = PCI_BUS_ID_PATTERN.match(bus_id.strip()) if isinstance(bus_id, str) else None
    if match is None:
        raise ValueError(f"{bus_id!r} is not a PCI bus id such as 00000000:A1:00.0")
    return int(match.group(1), HEX_BASE)


def assigned_card_buses(visible, run=None):
    """
    The PCI bus number of each card a CUDA_VISIBLE_DEVICES value names.

    Args:
        visible (str): the variable's value, comma separated card UUIDs
            ("GPU-...") or nvidia-smi indexes ("1").
        run: the command runner; None means subprocess.run, read when
            called so a patched one is honoured. Tests pass a stand-in.

    Returns:
        list[int]: one bus number per entry, in the variable's order.

    Raises:
        GpuAssignmentError: nvidia-smi cannot be run or read, or lists no
            card an entry names.
    """
    entries = [entry.strip() for entry in visible.split(",") if entry.strip()]
    bus_of = {}
    for index, uuid, bus in card_table(run):
        bus_of[index] = bus_of[uuid] = bus
    missing = [entry for entry in entries if entry not in bus_of]
    if missing:
        raise GpuAssignmentError(f"{CUDA_VISIBLE_DEVICES_ENV} names {', '.join(missing)}, "
                                 f"which nvidia-smi does not list")
    return [bus_of[entry] for entry in entries]


def card_table(run=None):
    """
    Every card nvidia-smi lists, as (index, uuid, PCI bus number).

    Args:
        run: the command runner; None means subprocess.run, read when
            called so a patched one is honoured. Tests pass a stand-in.

    Returns:
        list[tuple[str, str, int]]: the index and uuid as nvidia-smi prints
            them, and the bus read as hex.

    Raises:
        GpuAssignmentError: nvidia-smi cannot be run or read.
    """
    run = run if run is not None else subprocess.run
    try:
        done = run(list(CARD_BUS_QUERY), capture_output=True, text=True, timeout=CARD_BUS_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        raise GpuAssignmentError(f"nvidia-smi could not be asked for the cards' PCI bus ({e})") from e
    if done.returncode != 0:
        raise GpuAssignmentError(f"nvidia-smi exited {done.returncode} when asked for the cards' PCI bus")
    table = []
    for line in (done.stdout or "").splitlines():
        fields = [field.strip() for field in line.split(",")]
        try:
            if len(fields) != CARD_BUS_FIELDS:
                raise ValueError("not three fields")
            table.append((fields[0], fields[1], pci_bus_number(fields[2])))
        except ValueError as e:
            raise GpuAssignmentError(f"nvidia-smi printed a card line that does not parse ({e}): "
                                     f"{line.strip()[:80]!r}") from e
    return table


def check_granted_cards(gpu_mask, gpu_devices, run=None):
    """
    Compare the cards Metashape is set to use with this run's grant and say it in one line (package V09).

    The grant (CUDA_VISIBLE_DEVICES and the GPU claim of this process or an
    ancestor) is read by the platform's confinement tool through card_check.
    Voyager 1 runs on both cards (Lauren, 2026-12-31: "it must run on both
    cards"), so nothing here stops a build: a claim naming fewer cards than
    the mask is one warning line, and the launcher has already asked VICARIUS
    to widen that claim (both_cards).

    Args:
        gpu_mask (int): the mask setup_gpu is about to give Metashape.
        gpu_devices (list): Metashape.app.enumGPUDevices().
        run: the command runner nvidia-smi is asked through (card_table).

    Returns:
        list[int]: the card indexes the mask enables, as the check matched
        them by PCI bus; [] when the check could not match them. Logs the
        agreement, or a warning when the cards differ, when there is no grant
        to compare, when it cannot be read, or when the check itself raises
        anything; the build goes on in every case.
    """
    def card_lines():
        try:
            return card_table(run)
        except GpuAssignmentError as e:
            raise card_check.CardListUnreadable(str(e)) from e

    try:
        verdict = card_check.before_build(gpu_mask, gpu_devices, card_lines, os.environ, os.getpid())
        word, sentence = verdict["verdict"], str(verdict["sentence"])
        selected = [int(card) for card in verdict.get("selected") or []]
    except Exception as e:  # silent-ok: the card check is never the reason a build does not start; said here
        logging.warning(f"GPU card check: the check itself failed ({type(e).__name__}: {e}); Step 1 builds on the "
                        "cards Metashape is set to use.")
        return []
    if word == card_check.AGREE:
        logging.info(f"GPU card check: {sentence}")
    elif word == card_check.DISAGREE:
        logging.warning(f"GPU card check: {sentence}")
    else:
        logging.warning(f"GPU card check: {sentence} Step 1 builds on the cards Metashape is set to use.")
    return selected


def metashape_gpu_mask(buses, devices):
    """
    The Metashape.app.gpu_mask that enables exactly the devices on `buses`.

    Args:
        buses (list[int]): the PCI bus number of each pinned card.
        devices (list): Metashape.app.enumGPUDevices(), dicts whose
            "pci_bus_id" is the device's bus number; any other entry never
            matches.

    Returns:
        int: bit i set for device i when its bus is one of `buses`.

    Raises:
        GpuAssignmentError: a pinned bus matches no device Metashape lists.
    """
    mask = 0
    found = set()
    for position, device in enumerate(devices):
        bus = device.get("pci_bus_id") if isinstance(device, dict) else None
        if isinstance(bus, int) and not isinstance(bus, bool) and bus in buses:
            mask |= 1 << position
            found.add(bus)
    missing = sorted(set(buses) - found)
    if missing:
        raise GpuAssignmentError(f"Metashape lists no graphics card on PCI bus {', '.join(map(str, missing))}, "
                                 f"which {CUDA_VISIBLE_DEVICES_ENV} pins")
    return mask


def setup_gpu(gpu_devices=None, run=None):
    """
    Configure GPU processing on the cards this run may use.

    Metashape ignores CUDA_VISIBLE_DEVICES, so when a launcher pinned cards
    there, only the devices on those cards' PCI buses are enabled
    (assigned_card_buses, metashape_gpu_mask); with no pin, every device.

    Args:
        gpu_devices (list, optional): List of available GPU devices
        run: the command runner nvidia-smi is asked through; None means
            subprocess.run (assigned_card_buses).

    Returns:
        bool: Whether GPU processing was successfully enabled

    Raises:
        GpuAssignmentError: a pinned card is not one both nvidia-smi and
            Metashape list; the mask is then left as it was.

    Records the mask and its cards in GPU_USED, which every built result of
    this process carries (_record_proven_build).
    """
    if not USE_GPU:
        logging.info("GPU processing disabled in config")
        return False

    # Enumerate GPUs if not provided
    if gpu_devices is None:
        gpu_devices = enumerate_gpus()

    pinned = os.environ.get(CUDA_VISIBLE_DEVICES_ENV, "").strip()
    if pinned:
        gpu_mask = metashape_gpu_mask(assigned_card_buses(pinned, run), gpu_devices)
    elif not gpu_devices:
        logging.warning("GPU processing requested but no devices available")
        return False
    else:
        # Each bit in the mask corresponds to a GPU: every one is enabled.
        gpu_mask = (1 << len(gpu_devices)) - 1

    cards = check_granted_cards(gpu_mask, gpu_devices, run)
    Metashape.app.gpu_mask = gpu_mask
    GPU_USED.clear()
    GPU_USED.update(gpu_mask=int(gpu_mask), gpu_cards=cards or None)

    # Enable GPU for depth maps and mesh generation
    Metashape.app.cpu_enable = False

    where = f" on the cards {CUDA_VISIBLE_DEVICES_ENV} pins ({pinned})" if pinned else ""
    logging.info(f"GPU acceleration enabled with mask: {gpu_mask} (binary: {bin(gpu_mask)}){where}")
    logging.info(f"Using {bin(gpu_mask).count('1')} of {len(gpu_devices)} GPU device(s)")

    return True


# The facts a skipped stage would have produced, which a run that starts later is given.
CARRIED_SCALE_FACTS = ("scale_status", "scale_error_m", "scale_bars")
CARRIED_FACES_FACT = "faces_full"


class StopAfterStage(Exception):
    """A run asked to end after one stage has just ended it; `stage` names it."""

    def __init__(self, stage):
        Exception.__init__(self, f"stopped after the {stage} stage, as asked")
        self.stage = stage


def carried_facts_needed(run):
    """The names of the facts a run needs from stages it skips.

    Parameters:
        run: the stages the run will run (rebuild_stages.stages_from).

    Returns:
        A tuple of fact names: the scale facts when the scaling stage is skipped,
        faces_full when the decimating stage is skipped, otherwise empty.
    """
    needed = ()
    if "scaling" not in run:
        needed += CARRIED_SCALE_FACTS
    if "decimating" not in run:
        needed += (CARRIED_FACES_FACT,)
    return needed


def checked_carried_facts(run, carried):
    """The carried facts for a run, or ValueError naming the first one missing.

    Parameters:
        run: the stages the run will run.
        carried: {fact name: value} or None.

    Returns:
        `carried` itself (an empty dict when the run needs none and got None).

    Raises:
        ValueError: a fact the skipped stages would have produced is missing.
    """
    carried = carried if carried is not None else {}
    for name in carried_facts_needed(run):
        if name not in carried:
            raise ValueError(
                f"A run that starts at {run[0]} needs the fact {name} from the stages it skips, "
                f"and none was given")
    return carried


def run_post_alignment_stages(transect_id, chunk, psx_path, start_time, products_cfg, model_cfg,
                              start_stage=rebuild_stages.FIRST_STAGE, carried=None,
                              removable_marker=None, stop_after=None, deferred_notes=None):
    """
    Run the stages after the photo alignment on a chunk that holds an alignment.

    Reset the region, filter the tie points, rotate the coordinate system,
    build the depth maps, the mesh, the scale, the elevation model, clear the
    depth maps, decimate, smooth and texture the mesh. process_transect calls
    this right after the tie point guard with the defaults, so the stages and
    their order are exactly the ones an ordinary build runs. A rebuild starts
    later (rebuild_stages.START_STAGES) on a chunk that already holds what the
    earlier stages made.

    Args:
        transect_id (str): The timepoint identifier (chunk label)
        chunk (Metashape.Chunk): The chunk that holds the alignment
        psx_path (str): The path the document is saved to (recorded in events)
        start_time (datetime.datetime): when the run of this timepoint began
        products_cfg (dict): processing.step1_products from the parameters
        model_cfg (dict): processing.model_processing from the parameters
        start_stage (str): the stage to start at (rebuild_stages.START_STAGES);
            the default runs every stage
        carried (dict): the facts of the stages a later start skips
            (scale_status, scale_error_m, scale_bars, faces_full); None for a full run
        removable_marker (callable): marker -> bool; None lets the scale stage
            remove every marker it does not list, as before; a function lets it
            remove and prune only the markers it accepts, so markers a person
            placed stay
        stop_after (str): None runs to the end; a stage name ends the run
            right after that stage by raising StopAfterStage (a rebuild's
            careful first pass; the sound stopping points come after the
            depth maps, because a run stopped after tie point filtering and
            started again would filter the points twice)
        deferred_notes (list): None writes the registry notes the stages make
            (the manual scale note) as they happen, as an ordinary build does;
            a list receives the (transect_id, text) pairs instead and writes
            nothing, so a rebuild can write them once it has committed

    Returns:
        dict: the run's facts (timings, scale, counts); raises whatever a
        stage raises, and the caller records the failure.

    Raises:
        ValueError: `start_stage` is not a stage a run may start at, a fact
            the skipped stages would have produced is missing from `carried`,
            or `stop_after` is not one of the stages this run runs.
            Raised before any call is made on the chunk.
        StopAfterStage: the stage named in `stop_after` has just ended.
    """
    run = rebuild_stages.stages_from(start_stage)
    carried = checked_carried_facts(run, carried)
    if stop_after is not None and stop_after not in run:
        raise ValueError(f"stop_after {stop_after!r} is not a stage of a run that starts at {start_stage}; "
                         f"the stages are {', '.join(run)}")

    def stop_if(stage):
        if stop_after == stage:
            raise StopAfterStage(stage)

    if "filtering" in run:
        # Reset the region
        chunk.resetRegion()

        # Filter points and optimize cameras. "legacy" is the original
        # RU -> optimize -> RE -> PA sequence, byte-identical to before.
        # "capped" runs the capped iterative gradual-selection scheme
        # (RU -> PA -> RE, each capped and re-optimized) from
        # selection_utils; it is activated via
        # products_cfg.gradual_selection_mode. The pre-rename config token
        # is also accepted here (same branch), for back-compat with
        # existing analysis_params.yaml files.
        _set_stage(transect_id, "filtering")
        gradual_selection_mode = products_cfg.get("gradual_selection_mode", "legacy")
        if gradual_selection_mode in ("capped", "noaa"):
            logging.info("Filtering points and optimizing cameras (capped iterative selection)")

            def capped_optimize():
                chunk.optimizeCameras(
                    fit_f=True, fit_cx=True, fit_cy=True,
                    fit_b1=False, fit_b2=False,
                    fit_k1=True, fit_k2=True, fit_k3=True, fit_k4=False,
                    fit_p1=True, fit_p2=True,
                    adaptive_fitting=False,
                )

            selection_utils.capped_gradual_selection(
                Metashape, chunk, METASHAPE_DEFAULTS, logging.info, capped_optimize
            )
        else:
            logging.info("Filtering points and optimizing cameras")
            f1 = Metashape.TiePoints.Filter()
            f1.init(chunk, Metashape.TiePoints.Filter.ReconstructionUncertainty)
            f1.removePoints(METASHAPE_DEFAULTS["reconstruction_uncertainty"])

            chunk.optimizeCameras(
                fit_k4=METASHAPE_DEFAULTS["fit_k4"],
                adaptive_fitting=METASHAPE_DEFAULTS["adaptive_fitting"]
            )

            f2 = Metashape.TiePoints.Filter()
            f2.init(chunk, Metashape.TiePoints.Filter.ReprojectionError)
            f2.removePoints(METASHAPE_DEFAULTS["reprojection_error"])

            f3 = Metashape.TiePoints.Filter()
            f3.init(chunk, Metashape.TiePoints.Filter.ProjectionAccuracy)
            f3.removePoints(METASHAPE_DEFAULTS["projection_accuracy"])

    try:
        tie_points = len(chunk.tie_points.points)
    except (AttributeError, TypeError) as exc:
        logging.warning(f"Could not count tie points for {transect_id}: {exc}")
        tie_points = 0

    if "filtering" in run:
        # Rotate coordinate system to bounding box
        logging.info("Rotating coordinate system to bounding box")
        R = chunk.region.rot     # Bounding box rotation matrix
        C = chunk.region.center  # Bounding box center vector

        if chunk.transform.matrix:
            T = chunk.transform.matrix
            s = math.sqrt(T[0, 0] ** 2 + T[0, 1] ** 2 + T[0, 2] ** 2)  # scaling
            S = Metashape.Matrix().Diag([s, s, s, 1])                  # scale matrix
        else:
            S = Metashape.Matrix().Diag([1, 1, 1, 1])

        T = Metashape.Matrix([[R[0, 0], R[0, 1], R[0, 2], C[0]],
                             [R[1, 0], R[1, 1], R[1, 2], C[1]],
                             [R[2, 0], R[2, 1], R[2, 2], C[2]],
                             [     0,      0,      0,    1]])

        chunk.transform.matrix = S * T.inv()  # resulting chunk transformation matrix

    stop_if("filtering")

    if "depth_maps" in run:
        # Build depth maps
        logging.info(f"Building depth maps for model {transect_id}")
        _set_stage(transect_id, "depth_maps")
        chunk.buildDepthMaps(
            downscale=METASHAPE_DEFAULTS["depth_downscale"],
            filter_mode=getattr(Metashape, METASHAPE_DEFAULTS["depth_filter_mode"]),
            reuse_depth=False,
            max_neighbors=METASHAPE_DEFAULTS.get("max_neighbors", 16),
            subdivide_task=SUBDIVIDE_TASK,
            progress=_progress_logger(f"Building depth maps for {transect_id}")
        )

    stop_if("depth_maps")

    if "mesh" in run:
        # Build model
        logging.info(f"Building model for {transect_id}")
        _set_stage(transect_id, "mesh")
        chunk.buildModel(
            source_data=Metashape.DepthMapsData,
            surface_type=getattr(Metashape, METASHAPE_DEFAULTS["surface_type"]),
            face_count=getattr(Metashape, METASHAPE_DEFAULTS["face_count"]),
            interpolation=getattr(Metashape, METASHAPE_DEFAULTS["interpolation"]),
            vertex_colors=METASHAPE_DEFAULTS["vertex_colors"],
            subdivide_task=SUBDIVIDE_TASK,
            progress=_progress_logger(f"Building mesh for {transect_id}")
        )

        # Verify model exists. We raise here (rather than just logging)
        # because the old "log and continue" path let step 1 mark a chunk
        # as complete with no usable mesh. See the 2026-05 FLC T6 incident.
        if not chunk.model:
            raise RuntimeError(
                f"buildModel returned but chunk.model is None for {transect_id}. "
                f"Treating as failed and refusing to advance."
            )
        logging.info(f"Model built successfully with {len(chunk.model.faces)} faces.")

        # Remove small disconnected mesh components (Phase 2 step2 did this
        # before marker work; the validated flow keeps the cleanup in the chain)
        chunk.model.removeComponents(99)
        logging.info("Removed small disconnected mesh components (fewer than 99 faces)")

    stop_if("mesh")

    # Automatic scaling (flow item 5): after the model builds, as in the
    # validated manual KGC T2 workflow. Scale never blocks: MANUAL_NEEDED
    # continues the build with the unscaled branches applied downstream
    # and the timepoint listed at the manual gate.
    scale_status = scale_utils.MANUAL_NEEDED
    scale_error = scale_utils.SENTINEL_ERROR
    scale_bars = 0
    if "scaling" in run:
        if products_cfg.get("scale_in_step1", True):
            logging.info(f"Scaling {transect_id} from coded targets")
            _set_stage(transect_id, "scaling")
            try:
                scale_status, scale_error, scale_bars = scale_utils.apply_scale(
                    Metashape, chunk, model_cfg, logging.info, removable=removable_marker)
            except Exception as exc:
                logging.warning(f"Scaling raised {exc}; continuing without verified scale")
            scale_ppm = scale_utils.ppm(scale_error, mean_bar_length(model_cfg))
            update_tracking(transect_id, {
                "Scale": scale_status,
                "Scale Error (m)": f"{scale_error:.6f}",
                "Scale Error (ppm)": str(scale_ppm),
                "Scale Bars": str(scale_bars),
            })
            if scale_status != scale_utils.PASS:
                bar_word = "bar" if scale_bars == 1 else "bars"
                message = (
                    f"MANUAL SCALE NEEDED for {transect_id}: {scale_bars} {bar_word} found, "
                    f"error {scale_error:.3f}"
                )
                logging.warning(message)
                print_boxed(message)
                if deferred_notes is None:
                    registry_note(transect_id, message)
                else:
                    deferred_notes.append((transect_id, message))
        else:
            scale_ppm = scale_utils.ppm(scale_error, mean_bar_length(model_cfg))
    else:
        scale_status = carried["scale_status"]
        scale_error = carried["scale_error_m"]
        scale_bars = carried["scale_bars"]
        scale_ppm = scale_utils.ppm(scale_error, mean_bar_length(model_cfg))

    stop_if("scaling")

    # DEM (flow item 6), from the EXISTING Ultra High depth maps, before
    # they are deleted. The DEM stays in the psx: no raster export here,
    # and no orthomosaic (that is built later from this DEM, after the
    # manual edits).
    notes_bits = []
    dem_mm_per_pix = ""
    if "dem" in run and products_cfg.get("build_dem", True):
        units_note = "" if scale_status == scale_utils.PASS else " (unscaled units)"
        logging.info("Building DEM from depth maps")
        _set_stage(transect_id, "dem")
        dem_kwargs = {
            "source_data": Metashape.DepthMapsData,
            "interpolation": Metashape.EnabledInterpolation,
            "progress": _progress_logger(f"Building DEM for {transect_id}"),
        }
        dem_resolution = float(products_cfg.get("dem_resolution", 0))
        if dem_resolution > 0:
            dem_kwargs["resolution"] = dem_resolution
        chunk.buildDem(**dem_kwargs)
        if chunk.elevation is None:
            raise RuntimeError(f"DEM build produced no elevation for {transect_id}")
        dem_mm_per_pix = round(chunk.elevation.resolution * 1000, 3)
        logging.info(f"DEM built in the project at {dem_mm_per_pix:.3f} mm/pix{units_note}")
        notes_bits.append(f"DEM {dem_mm_per_pix:.2f} mm/pix{units_note}")
        manifest.append_event(PROJECT_NAME, transect_id, "dem", "created", psx_path,
                              details=f"{dem_mm_per_pix:.3f} mm/pix{units_note}, kept in the project")
    elif products_cfg.get("build_dem", True) and chunk.elevation is not None:
        # The elevation model is already in the project: report its figure as a build would.
        units_note = "" if scale_status == scale_utils.PASS else " (unscaled units)"
        dem_mm_per_pix = round(chunk.elevation.resolution * 1000, 3)
        notes_bits.append(f"DEM {dem_mm_per_pix:.2f} mm/pix{units_note}")

    stop_if("dem")

    # Delete depth maps (flow item 7): ~12 GB per chunk at full res and
    # nothing downstream needs them. Removal attribute per probe_results.
    if "delete_depth_maps" in run and products_cfg.get("delete_depth_maps", True):
        logging.info(f"Deleting depth maps for model {transect_id}")
        _set_stage(transect_id, "delete_depth_maps")
        removed = False
        for attr in ("depth_maps_sets", "depth_maps"):
            assets = getattr(chunk, attr, None)
            if not assets:
                continue
            try:
                chunk.remove(assets if isinstance(assets, list) else [assets])
                removed = True
                break
            except (AttributeError, TypeError) as exc:
                logging.warning(f"Depth-map removal via {attr} failed: {exc}")
        if removed:
            logging.info("Depth maps deleted from the chunk")
        else:
            logging.warning("Could not delete depth maps; PSX keeps them")

    stop_if("delete_depth_maps")

    if "decimating" in run:
        # Flow items 8 to 10: decimate to the delivery mesh, smooth it,
        # texture it. Exactly one mesh asset must remain in the chunk.
        faces_full = chunk.model.statistics().faces
        decimation_factor = int(products_cfg.get("decimation_factor", 10))
        if decimation_factor > 1:
            _set_stage(transect_id, "decimating")
            target_faces = max(1, faces_full // decimation_factor)
            logging.info(f"Decimating mesh {faces_full:,} to {target_faces:,} faces (factor {decimation_factor})")
            chunk.decimateModel(
                face_count=target_faces,
                apply_to_selection=False,
                replace_asset=True,
            )
            logging.info(f"Active mesh now {chunk.model.statistics().faces:,} faces")

        smooth_strength = int(products_cfg.get("smooth_strength", 4))
        logging.info(f"Smoothing delivery mesh at strength {smooth_strength}")
        chunk.smoothModel(
            strength=smooth_strength,
            apply_to_selection=False,
            fix_borders=METASHAPE_DEFAULTS.get("fix_borders", True),
            preserve_edges=METASHAPE_DEFAULTS.get("preserve_edges", False),
            replace_asset=True,
        )

        # Second-mesh guard: remove any non-active mesh assets regardless of
        # what replace_asset did.
        try:
            stale = [m for m in chunk.models if m.key != chunk.model.key]
            if stale:
                chunk.remove(stale)
                logging.info(f"Removed {len(stale)} stale mesh asset(s)")
        except (AttributeError, TypeError) as exc:
            logging.warning(f"Could not check for stale mesh assets: {exc}")
    else:
        faces_full = carried["faces_full"]

    faces_delivery = chunk.model.statistics().faces

    stop_if("decimating")

    # Texture sizing (flow item 10): computed pages at 8192 from mesh
    # area when scaled; fixed pages when the scale needs manual work.
    _set_stage(transect_id, "texturing")
    try:
        area_m2 = float(chunk.model.area())
    except Exception as exc:
        # A zero area is not a neutral default: the texture page count is
        # computed from it, so silence here quietly changes what the run
        # produces. Say so and carry on with the fallback.
        logging.warning("The mesh area of %s could not be read (%s: %s), so the texture page "
                        "count falls back to the fixed figure instead of being computed.",
                        transect_id, type(exc).__name__, exc)
        area_m2 = 0.0
    page_count = scale_utils.compute_texture_pages(
        area_m2,
        float(products_cfg.get("texture_pixel_size", 0.0005)),
        8192,
        scale_status == scale_utils.PASS,
        int(products_cfg.get("unscaled_page_count", 4)),
    )
    logging.info(f"Building UV and texture: {page_count} page(s) of 8192 (area {area_m2:.1f})")
    chunk.buildUV(
        mapping_mode=getattr(Metashape, METASHAPE_DEFAULTS["mapping_mode"]),
        texture_size=8192,
        page_count=page_count,
        progress=_progress_logger(f"Building UV for {transect_id}"),
    )

    # Build texture
    logging.info(f"Building texture for model {transect_id}")

    # Check if we should use GPU for texture generation
    enable_texture_gpu = METASHAPE_DEFAULTS.get("enable_texture_gpu", False)

    if not enable_texture_gpu:
        # Save current GPU state
        saved_gpu_mask = Metashape.app.gpu_mask
        saved_cpu_enable = Metashape.app.cpu_enable

        # Temporarily disable GPU for texture building
        Metashape.app.gpu_mask = 0
        Metashape.app.cpu_enable = True
        logging.info("GPU disabled for texture building (using CPU only)")

    # Build texture without gpu_mask parameter
    chunk.buildTexture(
        texture_size=8192,
        texture_type=getattr(Metashape.Model, METASHAPE_DEFAULTS["texture_type"]),
        blending_mode=getattr(Metashape, METASHAPE_DEFAULTS["blending_mode"]),
        ghosting_filter=METASHAPE_DEFAULTS.get("ghosting_filter", True),
        fill_holes=METASHAPE_DEFAULTS.get("fill_holes", True),
        progress=_progress_logger(f"Building texture for {transect_id}")
    )

    if not enable_texture_gpu:
        # Restore GPU state for subsequent operations
        Metashape.app.gpu_mask = saved_gpu_mask
        Metashape.app.cpu_enable = saved_cpu_enable
        logging.info("GPU re-enabled after texture building")

    # Verify texture exists. Same reasoning as the model check above:
    # a textureless chunk is not a usable Step 1 output. Raise rather
    # than silently marking Step 1 complete.
    if not chunk.model:
        raise RuntimeError(f"Texture build skipped: model missing for {transect_id}")
    if not chunk.model.textures:
        raise RuntimeError(
            f"buildTexture completed but chunk.model.textures is empty for {transect_id}"
        )
    logging.info(f"Texture built successfully with {len(chunk.model.textures)} texture(s).")

    stop_if("texturing")

    end_time = datetime.datetime.now()
    processing_time = (end_time - start_time).total_seconds()

    # Record the build-time facts now, but DO NOT mark Step 1 complete
    # here: that flag flips only after the PSX save is verified on disk
    # (see process_model). The 2026-05 FLC T6 incident wrote complete=True
    # before doc.save() landed, leaving an unrecoverable orphan chunk.
    tracking_data = {
        "Status": "Step 1 build complete (awaiting save verification)",
        "Step 1 start time": start_time.strftime("%Y-%m-%d %H:%M:%S"),
        "Step 1 end time": end_time.strftime("%Y-%m-%d %H:%M:%S"),
        "Step 1 processing time (s)": str(processing_time),
        "Aligned cameras": str(len([c for c in chunk.cameras if c.transform])),
        "Total cameras": str(len(chunk.cameras))
    }
    if notes_bits:
        tracking_data["Notes"] = "; ".join(notes_bits)
    update_tracking(transect_id, tracking_data)

    logging.info(f"Successfully processed model {transect_id} in {processing_time:.1f} seconds")
    Metashape.app.update()  # Added update after model build
    return {
        # started_at stays a datetime: process_model restamps end_time
        # and seconds once the save, the verification and the psx rename
        # are done, so the registry carries the timepoint's wall time
        # rather than the reconstruction time alone.
        "started_at": start_time,
        "start_time": start_time.strftime("%Y-%m-%d %H:%M:%S"),
        "end_time": end_time.strftime("%Y-%m-%d %H:%M:%S"),
        "seconds": round(processing_time, 1),
        "scale_status": scale_status,
        "scale_error_m": scale_error,
        "scale_error_ppm": scale_ppm,
        "scale_bars": scale_bars,
        "tie_points": tie_points,
        "faces_full": faces_full,
        "faces_delivery": faces_delivery,
        "texture_pages": page_count,
        "dem_mm_per_pix": dem_mm_per_pix,
        "params_summary": params_summary(page_count),
        "report_file": "",
    }


def process_transect(transect_id, chunk, doc, psx_path):
    """
    Process a single timepoint through initial 3D reconstruction.

    Args:
        transect_id (str): The timepoint identifier (chunk label)
        chunk (Metashape.Chunk): The chunk to process
        doc (Metashape.Document): The document containing the chunk
        psx_path (str): The path the document is saved to

    Returns:
        dict: the run's facts (timings, scale, counts) on success, None on
        failure, or CHUNK_LEFT_WORSE when a stopped gap fill round left the
        alignment worse and it could not be put back whole (the caller never
        saves that chunk). The tracking row is written either way; "Step 1
        complete" stays False until the caller has verified the save on disk.
    """
    try:
        start_time = datetime.datetime.now()

        registry_client.update(
            transect_id,
            step1_status="running",
            step1_started=start_time.strftime("%Y-%m-%d %H:%M:%S"),
            console_log=step_log_path("step1"),
        )

        # Set up GPU processing
        gpu_devices = enumerate_gpus()
        setup_gpu(gpu_devices)

        # Set chunk label
        chunk.label = transect_id

        products_cfg = PARAMS.get("processing", {}).get("step1_products", {}) or {}
        model_cfg = PARAMS.get("processing", {}).get("model_processing", {}) or {}

        # Add photos from frames directory
        frames_dir = os.path.join(DIRECTORIES["frames"], transect_id)
        if not os.path.exists(frames_dir):
            raise ValueError(f"Frames directory not found: {frames_dir}")

        # Get list of frame files
        frame_files = [f for f in os.listdir(frames_dir) if f.lower().endswith(('.jpg', '.jpeg', '.tif', '.tiff'))]
        if not frame_files:
            raise ValueError(f"No image files found in {frames_dir}")

        # Add photos to chunk
        logging.info(f"Adding {len(frame_files)} photos for model {transect_id}")
        chunk.addPhotos([os.path.join(frames_dir, f) for f in frame_files])

        # Match photos and align cameras
        logging.info(f"Matching photos for model {transect_id}")
        _set_stage(transect_id, "matching")
        chunk.matchPhotos(
            downscale=METASHAPE_DEFAULTS["downscale"],
            keypoint_limit=METASHAPE_DEFAULTS["keypoint_limit"],
            tiepoint_limit=METASHAPE_DEFAULTS["tiepoint_limit"],
            generic_preselection=METASHAPE_DEFAULTS["generic_preselection"],
            reference_preselection=METASHAPE_DEFAULTS["reference_preselection"],
            filter_stationary_points=METASHAPE_DEFAULTS["filter_stationary_points"],
            progress=_progress_logger(f"Matching photos for {transect_id}")
        )
        logging.info(f"Aligning cameras for model {transect_id}")
        _set_stage(transect_id, "aligning")
        chunk.alignCameras(
            adaptive_fitting=METASHAPE_DEFAULTS["adaptive_fitting"],
            progress=_progress_logger(f"Aligning cameras for {transect_id}")
        )

        # Gap fill: the photos that did not align are reset and aligned again,
        # round after round, until a round adds none (gap_fill.py). A gap
        # fill failure is a warning and the run goes on.
        fill_alignment_gaps(transect_id, chunk)

        # Fail clearly, right here, when alignment produced nothing to
        # filter (e.g. a degenerate video whose extracted frames are mostly
        # duplicates, see step0's frames_per_transect clamp). Left
        # unguarded, the legacy path's Filter.removePoints and the capped
        # path's selection_utils.capped_gradual_selection both eventually
        # hit an uninformative TypeError deep inside tie-point filtering
        # instead of naming the actual cause.
        if chunk.tie_points is None or not chunk.tie_points.points:
            raise RuntimeError(
                f"no tie points after alignment for {chunk.label}: alignment "
                "produced nothing to filter; check that the frames are distinct "
                "and the video is longer than frames_per_transect / extraction rate"
            )

        return run_post_alignment_stages(transect_id, chunk, psx_path, start_time, products_cfg, model_cfg)

    except Exception as e:
        if failed_for_room(e):
            pause_for_room(f"in the build of {transect_id}", e, transect_id)
        error_time = now_stamp()
        error_msg = f"Error processing model {transect_id}: {str(e)}"
        logging.error(error_msg)
        traceback.print_exc()
        update_tracking(transect_id, {
            "Status": "Error in Step 1",
            "Step 1 complete": "False",
            "Step 1 error time": error_time,
            "Notes": status_note(transect_id, error_msg),
        })
        registry_failure(transect_id, error_msg)
        if isinstance(e, gap_fill.AlignmentRestoreError):
            return CHUNK_LEFT_WORSE
        return None


def _drop_chunk_left_worse(doc, chunk, transect_id):
    """Take a chunk a stopped gap fill round left worse out of the open project, so no later save carries it.

    The chunk was added in this run and never saved, so taking it out leaves
    the project as its last save had it for this time point; the time point
    is already marked failed. Reopening the project from its last save was
    the other way, and it reloads every chunk of the document under the
    references step 1 still holds, which no stand-in can prove.

    Raises:
        RuntimeError: when the chunk cannot be taken out; step 1 then stops
            for this project without saving anything more.
    """
    try:
        doc.remove([chunk])
    except Exception as exc:
        raise RuntimeError(f"The chunk of {transect_id}, left worse by a stopped gap fill round, could not be taken "
                           f"out of the open project ({type(exc).__name__}: {exc}), so step 1 stops here without "
                           "saving anything more") from exc
    logging.error(f"The chunk of {transect_id} was left worse by a stopped gap fill round and was never saved: it is "
                  "taken out of the open project, so no save carries it, and the project keeps its last saved state "
                  "for this time point")


def _save_built_chunk(doc, chunk, transect_id, facts, psx_path, results):
    """Write the step 1 report of a built time point, save the project, and record the build once the reopened
    project proves the chunk (results[transect_id] = facts), or record the failed proof."""
    update_tracking(transect_id, {"PSX file": psx_path})

    # Create the step 1 report for this timepoint
    logging.info(f"Generating step 1 report for {transect_id}")
    _set_stage(transect_id, "report")
    try:
        reports_dir = DIRECTORIES["reports"]
        os.makedirs(reports_dir, exist_ok=True)

        report_file_path = os.path.join(reports_dir, f"{transect_id}_step1.pdf")
        chunk.exportReport(report_file_path, title=f"Model {transect_id} - Step 1 Report")

        update_tracking(transect_id, {"Report file": report_file_path})
        facts["report_file"] = report_file_path

        logging.info(f"Report generated: {report_file_path}")
        manifest.append_event(PROJECT_NAME, transect_id, "report", "created", report_file_path)
    except Exception as e:
        logging.error(f"Error generating report for {transect_id}: {str(e)}")

    # Save the document after this chunk, then re-open it in a
    # throwaway Document to confirm the chunk is there with model +
    # texture before flipping "Step 1 complete" to True. Without
    # this gate, a doc.save() that fails mid-write (e.g. parallel
    # process, full disk, crash) leaves a tracking row that says
    # "complete" but points at unusable bytes.
    logging.info(f"Saving document to {psx_path} after processing {transect_id}")
    _set_stage(transect_id, "saving")
    Metashape.app.update()
    save_or_pause(doc, psx_path, transect_id)

    logging.info(f"Verifying saved chunk {transect_id} in {os.path.basename(psx_path)}")
    _set_stage(transect_id, "verifying")
    if verify_psx_chunk(psx_path, transect_id):
        update_tracking(transect_id, {
            "Status": "Step 1 complete",
            "Step 1 complete": "True",
        })
        results[transect_id] = facts
        logging.info(f"Step 1 verified for {transect_id} in {psx_path}")
        _record_proven_build(transect_id, psx_path)
        beat = _heartbeat_for(transect_id)
        if beat is not None:
            beat.checkpoint()
        manifest.append_event(PROJECT_NAME, transect_id, "psx", "updated", psx_path,
                              details="step1 complete, verified")
    else:
        error_time = now_stamp()
        note = (
            f"doc.save returned but reopen could not find chunk "
            f"{transect_id} with model+texture in {psx_path}. "
            f"Treat as needs-rerun."
        )
        update_tracking(transect_id, {
            "Status": "Step 1 save verification failed",
            "Step 1 complete": "False",
            "Step 1 error time": error_time,
            "Notes": status_note(transect_id, note),
        })
        registry_failure(transect_id, note)
        logging.error(
            f"Step 1 save verification FAILED for {transect_id} - "
            f"row left as Step 1 complete=False"
        )


def process_model(transect_ids, psx_path, continuation=None):
    """
    Process timepoints into one psx and close it before returning.

    Opens (or creates) the bundle at psx_path, appends and processes each
    pending timepoint, saves and verifies each one, then renames the bundle
    to the year range its chunks now cover and writes the run's numbers back
    to the registry.

    Args:
        transect_ids (list): timepoint ids to process into this psx
        psx_path (str): where the psx lives before any range rename
        continuation: a continuation.Continuation, or None; with one the
            work goes to continue_model, which never quarantines, renames
            or saves anything but a proven new chunk.

    Returns:
        tuple: (psx path after the rename, {transect_id: facts})
    """
    if not transect_ids:
        return psx_path, {}
    if continuation is not None:
        return continue_model(transect_ids, psx_path, continuation)

    os.makedirs(os.path.dirname(psx_path) or ".", exist_ok=True)

    # Create a new document for this psx. If psx_path already exists
    # (a rerun, a resume, or the site/transect's growing bundle), open it
    # instead of overwriting it: a fresh doc.save() here would erase any
    # chunks already completed and verified in an earlier run.
    doc = Metashape.Document()
    if os.path.exists(psx_path):
        try:
            doc.open(psx_path, read_only=False, ignore_lock=True)
            logging.info(f"Opened existing project {psx_path} ({len(doc.chunks)} chunk(s) preserved)")
        except (RuntimeError, OSError) as e:
            # A prior run that crashed mid-save can leave a truncated or
            # zero-byte .psx (Metashape raises RuntimeError: "Empty XML
            # data" on open). Rather than let that exception kill the whole
            # Step 1 run, quarantine the unopenable bundle -- both the .psx
            # and its sibling .files directory, which share ownership of
            # the project -- and start fresh, same as if psx_path never
            # existed.
            logging.error(f"Could not open existing project {psx_path}, quarantining and starting fresh: {e}")
            stem, _ = os.path.splitext(psx_path)
            files_dir = f"{stem}.files"
            quarantined_psx = f"{psx_path}.corrupt_{TIMESTAMP}"
            os.rename(psx_path, quarantined_psx)
            logging.error(f"Quarantined unopenable project file to {quarantined_psx}")
            if os.path.exists(files_dir):
                quarantined_files_dir = f"{files_dir}.corrupt_{TIMESTAMP}"
                os.rename(files_dir, quarantined_files_dir)
                logging.error(f"Quarantined unopenable project data to {quarantined_files_dir}")
            doc = Metashape.Document()
            doc.save(psx_path)
            logging.info(f"Initial project save to {psx_path} (project storage needed for DEM builds)")
    else:
        # Initial save: buildDem() later writes elevation data into PROJECT
        # storage, which only exists once the document has been saved to a
        # .psx path at least once. Without this, the first model in a fresh
        # bundle fails inside chunk.buildDem with Metashape error
        # "Empty frame path". Save the still-empty document now so project
        # storage exists before any model processes.
        doc.save(psx_path)
        logging.info(f"Initial project save to {psx_path} (project storage needed for DEM builds)")

    # Results tracking
    results = {}

    # Bound to Metashape objects inside the loop and cleared before the
    # document is released: a live chunk (or the stale-chunk list) keeps the
    # Document alive through the collector, and a Document that is still
    # open must not be renamed on disk.
    chunk = None
    stale_chunks = None

    for i, transect_id in enumerate(transect_ids):
        # Pause boundary: stop before starting a new model. Prior models
        # were already saved+verified per-timepoint below, so we flush the
        # doc only if it actually holds processed chunks.
        checkpoint_pause(
            f"before model {transect_id} in {os.path.basename(psx_path)}",
            save_fn=(lambda: doc.save(psx_path)) if results else None,
        )
        pause_if_short(f"before the build of {transect_id}", transect_id)

        # Skip if already processed
        status = get_transect_status(transect_id)
        if status.get("Step 1 complete", "False") == "True":
            logging.info(f"Model {transect_id} already processed, skipping...")
            continue

        logging.info(f"Processing model {transect_id} ({i+1}/{len(transect_ids)}) "
                     f"into {os.path.basename(psx_path)}")

        # A chunk already labeled transect_id in an opened-existing document
        # is by definition incomplete or superseded (the complete case was
        # caught by the skip above); drop it before reprocessing so we
        # don't accumulate duplicate labels in the psx. The one exception is
        # a timepoint the registry records as manually edited: that chunk
        # holds work nothing else has a copy of, so it is left alone unless
        # the operator asked for the rebuild with --force.
        stale_chunks = [c for c in doc.chunks if c.label == transect_id]
        if stale_chunks:
            row = registry_client.row(transect_id) or {}
            decision = stale_chunk_decision(
                registry_client.enabled(),
                row.get("manual_edit_status"),
                force_rerun_requested(),
            )
            if decision == "skip":
                stale_chunks = None
                reason = registry_client.manual_edit_rebuild_refusal(
                    row.get("manual_edit_status"), force_rerun_requested())
                logging.warning(
                    f"{transect_id}: {reason}. This psx already holds a chunk with that "
                    f"label; leaving it untouched."
                )
                print_boxed(f"{transect_id} {MANUAL_EDIT_SKIP_NOTE}")
                registry_note(transect_id, MANUAL_EDIT_SKIP_NOTE)
                continue
            doc.remove(stale_chunks)
            logging.info(f"Removed {len(stale_chunks)} stale chunk(s) labeled {transect_id} before reprocessing")

        # Create a new chunk for this timepoint
        chunk = doc.addChunk()

        facts = process_transect(transect_id, chunk, doc, psx_path)

        if facts is CHUNK_LEFT_WORSE:
            _drop_chunk_left_worse(doc, chunk, transect_id)
            continue
        if facts is not None:
            _save_built_chunk(doc, chunk, transect_id, facts, psx_path, results)
        else:
            # process_transect already marked the row (and the registry) as
            # failed; just save the doc so any partial chunk artifacts are
            # persisted for forensic inspection.
            logging.info(f"Saving document to {psx_path} after FAILED processing of {transect_id}")
            Metashape.app.update()
            save_or_pause(doc, psx_path, transect_id)

    # Final save, then read the labels the bundle now holds before the
    # document is released: the range rename below needs them, and so do the
    # rows of timepoints processed in earlier runs whose "PSX file" cell
    # points at the pre-rename name.
    logging.info(f"Final save of {os.path.basename(psx_path)}")
    Metashape.app.update()  # Keep update BEFORE the final save
    doc.save(psx_path)
    chunk_labels = [c.label for c in doc.chunks]
    years = years_in_psx(doc)

    # Clear EVERY reference to the document before the bundle is renamed on
    # disk: chunk and stale_chunks are Metashape objects that own the
    # Document, so dropping doc alone would not release it.
    chunk = None
    stale_chunks = None
    doc = None
    gc.collect()

    # Finalization: rename the bundle to the range it now covers, then write
    # the run's numbers back to the registry. The reconstruction above is
    # already saved and verified on disk, so nothing here may take the run
    # down: a failure is recorded against the timepoint and the caller's
    # completeness sweep still runs.
    final_psx_path = psx_path
    try:
        rename_target = psx_range_target(psx_path, years)
        final_psx_path = rename_psx_range(psx_path, years)

        if rename_target is not None and final_psx_path == psx_path:
            # The rename was refused (a name collision). The bundle keeps its
            # current name, so that is what the registry must record.
            conflict = (
                f"psx name conflict: {os.path.basename(psx_path)} could not become "
                f"{os.path.basename(rename_target)}"
            )
            logging.error(conflict)
            for transect_id in results:
                registry_note(transect_id, conflict)

        if final_psx_path != psx_path:
            for label in chunk_labels:
                if not get_transect_status(label):
                    continue
                update_tracking(label, {"PSX file": final_psx_path})
                registry_client.update(label, psx_file=final_psx_path)
            manifest.append_event(PROJECT_NAME, ", ".join(chunk_labels), "psx", "renamed",
                                  final_psx_path, details=f"was {os.path.basename(psx_path)}")

        # Wall time for the timepoint, measured here so the atlas sees the
        # save, the verification and the rename, not the reconstruction alone.
        _finish_registry(results, final_psx_path)

    except Exception as exc:
        logging.error(
            f"Step 1 finalization failed for {os.path.basename(psx_path)}: {exc}")
        traceback.print_exc()
        _pause_finish_for_room(results, psx_path, exc)
        _fail_registry(results, exc)

    return final_psx_path, results


def _open_continued(psx_path, cont):
    """The continued project opened writable, never past another program's lock, with exactly its expected chunks.

    Raises:
        continuation.ContinuationRefused: when Metashape cannot open it (it
            is never quarantined) or reads its chunks otherwise; nothing is
            saved either way.
    """
    doc = Metashape.Document()
    try:
        doc.open(psx_path, read_only=False, ignore_lock=False)
    except (RuntimeError, OSError) as exc:
        raise continuation.ContinuationRefused(
            f"The project {psx_path} could not be opened ({type(exc).__name__}: {exc}), so it is left exactly as it "
            "is and nothing was built.") from exc
    labels = [chunk.label for chunk in doc.chunks]
    if labels != list(cont.expect):
        raise continuation.ContinuationRefused(
            f"Metashape reads the chunks of {psx_path} as {', '.join(labels) or 'none'}, not as "
            f"{', '.join(cont.expect)}, so nothing was built or saved.")
    return doc


# What a way-back refusal right before the save leaves undone: the chunk was built in memory only.
NOT_SAVED = "the built chunk was not saved and the project is left as its last save had it"


def _check_hold(cont, transect_id):
    """Refuse unless every registry row of the transect still carries this turn's hold, read right now.

    Step 1 holds the folder's project lock here, and this runs right before
    the project is opened, so a hold taken away since the launcher checked
    it stops the build before Metashape touches the project.

    Raises:
        continuation.ContinuationRefused: one sentence; nothing is opened.
    """
    try:
        rows, facts = registry_client.all_rows(), registry_client.all_fact_sections_by_id()
    except Exception as exc:  # silent-ok: the refusal names the error; a hold that cannot be read is not proven
        # Built apart: an expression inside an f-string's braces stays on one line for Metashape's Python 3.9.
        hold = cont.hold_id or "of this turn"
        raise continuation.ContinuationRefused(
            f"The registry could not be read ({type(exc).__name__}: {exc}), so the hold {hold} on the rows of "
            f"{transect_id}'s transect cannot be proven and nothing was built.") from exc
    sentence = continuation.transect_hold_refusal(cont, rows, facts)
    if sentence:
        raise continuation.ContinuationRefused(sentence)
    logging.info(f"Every row of {transect_id}'s transect still carries the hold {cont.hold_id}")


def continue_model(transect_ids, psx_path, cont):
    """Add the one missing time point of a continuation to its project as a new chunk.

    Right before the project is opened, every row of the transect must
    still carry cont.hold_id (_check_hold). The project is opened writable
    and never past another program's lock; a project Metashape cannot open
    is refused, never quarantined. Its chunks must read exactly as
    cont.expect. The new chunk is saved only once it is built and only when
    the driver's saved copies of the files a save rewrites are there and
    equal the before record (continuation.way_back_refusal), since
    Metashape's save is in place and not atomic; the project is then proven
    by reopening it. A failed build is never saved, so the project keeps
    its last save. No chunk is removed or replaced, the project is never
    renamed, and the last save is the one after the proven build.

    Returns:
        (psx_path, {transect_id: facts}) for a proven build, (psx_path, {})
        for a failed one.

    Raises:
        continuation.ContinuationRefused: one sentence, before anything is
            saved.
    """
    if list(transect_ids) != list(cont.new_ids) or os.path.normpath(psx_path) != os.path.normpath(cont.psx):
        raise continuation.ContinuationRefused(
            f"Step 1 was asked to build {', '.join(transect_ids)} into {psx_path}, but the continuation names "
            f"{', '.join(cont.new_ids)} in {cont.psx}, so nothing was built.")
    transect_id = transect_ids[0]
    checkpoint_pause(f"before model {transect_id} in {os.path.basename(psx_path)}")
    pause_if_short(f"before the build of {transect_id}", transect_id)
    if get_transect_status(transect_id).get("Step 1 complete", "False") == "True":
        raise continuation.ContinuationRefused(f"status.csv already reads {transect_id} as built, so nothing was "
                                               "built.")
    _check_hold(cont, transect_id)
    doc = _open_continued(psx_path, cont)
    logging.info(f"Opened {psx_path} to add {transect_id} after its {len(cont.expect)} built chunk(s)")
    results, refusal = {}, ""
    chunk = doc.addChunk()
    facts = process_transect(transect_id, chunk, doc, psx_path)
    if facts is CHUNK_LEFT_WORSE:
        _drop_chunk_left_worse(doc, chunk, transect_id)
    elif facts is None:
        logging.error(f"{transect_id} was not built, and the project {psx_path} is not saved, so its built chunks "
                      "stay exactly as its last save had them")
    else:
        refusal = continuation.way_back_refusal(cont, NOT_SAVED)
        if refusal:
            logging.error(refusal)
        else:
            logging.info(f"The way back is there: the saved copies of {psx_path} in "
                         f"{os.path.dirname(cont.manifest)}/{continuation.SAVED_FOLDER} equal the before record")
            _save_built_chunk(doc, chunk, transect_id, facts, psx_path, results)
    chunk = None
    doc = None
    gc.collect()
    if refusal:
        registry_failure(transect_id, refusal)
        raise continuation.ContinuationRefused(refusal)
    if results:
        try:
            _finish_registry(results, psx_path)
        except Exception as exc:  # silent-ok: recorded against the time point; the build is already proven on disk
            logging.error(f"Step 1 finalization failed for {os.path.basename(psx_path)}: {exc}")
            traceback.print_exc()
            _pause_finish_for_room(results, psx_path, exc)
            _fail_registry(results, exc)
    return psx_path, results


def _build(transect_ids, psx_path, continuation=None):
    """process_model, then the heartbeats' final writes and the timer's stop, whether it returned or raised."""
    try:
        if continuation is None:
            # An ordinary build calls process_model exactly as before the continuation existed.
            return process_model(transect_ids, psx_path)
        return process_model(transect_ids, psx_path, continuation=continuation)
    finally:
        _close_heartbeats()


def preferred_psx(site, transect, readable_id=None):
    """The psx the registry already associates with this site and transect.

    This timepoint's own row comes first, so a forced rerun goes back into
    the bundle its chunk already lives in and the stale-chunk swap can
    replace it; otherwise the most recent sibling row's psx_file wins. Only
    a path that is still on disk is offered. It outranks a scan of
    range-named files in current_psx, so a bundle the name scan cannot
    reconstruct (a numbered collision sibling, a bundle whose rename was
    refused) is still the one appended to. None outside TCRMP mode. In a
    project of its own only a psx inside this folder is offered
    (psx_in_this_folder).
    """
    rows = registry_client.rows_for(site=site, transect=transect) or []
    ordered = list(reversed(rows))
    if readable_id:
        ordered.sort(key=lambda r: 0 if r.get("readable_id") == readable_id else 1)
    for row in ordered:
        candidate = (row.get("psx_file") or "").strip()
        if OWN_PROJECT_PER_JOB and not psx_in_this_folder(candidate):
            continue
        if candidate and os.path.exists(candidate):
            return candidate
    return None


def psx_in_this_folder(candidate):
    """True when `candidate` is a psx directly inside this processing folder.

    In a project of its own (processing.own_project_per_job) the job never
    appends into another season set's psx, so a sibling row's psx_file
    elsewhere (a working copy in server form, an older project on this
    machine) is passed over.
    """
    if not candidate or ":" in candidate.split("/", 1)[0]:
        return False
    folder = os.path.realpath(DIRECTORIES["psx_dir"])
    return os.path.realpath(os.path.dirname(candidate)) == folder


def frame_model_dirs():
    """Every timepoint folder under frames/ (one folder per model)."""
    frames_dir = DIRECTORIES["frames"]
    if not os.path.exists(frames_dir):
        return []
    return [d for d in os.listdir(frames_dir)
            if os.path.isdir(os.path.join(frames_dir, d))]


def non_tcrmp_batches(transect_ids, timestamp):
    """(psx path, [ids]) batches for a non-TCRMP run: the original naming,
    psx_{N}_{date}.psx in the project folder, or {id}_{date}.psx when the cap
    is one chunk per psx."""
    batches = []
    current_batch = []
    for transect_id in transect_ids:
        if len(current_batch) >= MAX_CHUNKS_PER_PSX:
            batches.append(current_batch)
            current_batch = []
        current_batch.append(transect_id)
    if current_batch:
        batches.append(current_batch)

    work = []
    for i, batch in enumerate(batches):
        batch_num = i + 1  # Start with batch 1
        if len(batch) == 1 and MAX_CHUNKS_PER_PSX == 1:
            psx_filename = f"{batch[0]}_{timestamp}.psx"
        else:
            psx_filename = f"psx_{batch_num}_{timestamp}.psx"
        work.append((os.path.join(DIRECTORIES["psx_dir"], psx_filename), batch))
    return work


def print_manual_gate(processed):
    """List every timepoint this run produced, with the folder to open and
    the psx it now lives in, plus the ones whose scale needs manual work."""
    if not processed:
        return
    project_dir = DIRECTORIES["base"]
    print()
    print("=" * 70)
    print(" STEP 1 COMPLETE - MANUAL EDIT GATE")
    print("=" * 70)
    print(f"  Folder: {project_dir}")
    for transect_id, psx_path, facts in processed:
        print(f"    {transect_id}")
        print(f"      psx:   {os.path.basename(psx_path)}")
        print(f"      scale: {facts['scale_status']} "
              f"({facts['scale_bars']} bar(s), {facts['scale_error_ppm']} ppm)")
    manual = [(t, f) for t, _p, f in processed if f["scale_status"] != scale_utils.PASS]
    if manual:
        print()
        print("  MANUAL SCALE:")
        for transect_id, facts in manual:
            print(f"    {transect_id}: {facts['scale_bars']} bar(s), "
                  f"error {facts['scale_error_m']:.3f} m")
    print("=" * 70)
    print()


def _refuse_continuation(sentence):
    """Say why the continuation is refused, in the log and on the console, and exit; nothing was saved."""
    logging.error(f"Step 1 refused the continuation: {sentence}")
    print(f"ERROR: step 1 refused the continuation: {sentence}")
    sys.exit(CONTINUATION_REFUSED_EXIT)


def _saved_chunk_count(psx_path):
    """How many chunks the saved project holds, read from its files without Metashape."""
    return len(time_point_result.psx_chunk_labels(psx_path))


def _continuation_or_exit():
    """The continuation the launcher handed over (continuation.ENV_NAME), None without one; a value that cannot
    be read refuses."""
    try:
        return continuation.from_env()
    except ValueError as exc:
        _refuse_continuation(f"the continuation could not be read ({exc}).")


def _check_continuation_or_exit(cont, tcrmp, unprocessed):
    """Refuse the continuation unless step 1 would build exactly its one time point into a project that still
    reads as the launcher checked it (continuation.check_project, this process holding the folder's lock)."""
    if not tcrmp:
        _refuse_continuation("a continuation runs only in registry mode (processing.tcrmp), so nothing was built.")
    if list(unprocessed) != list(cont.new_ids):
        _refuse_continuation(f"status.csv reads {', '.join(unprocessed) or 'nothing'} as not built, but the "
                             f"continuation adds only {', '.join(cont.new_ids)}, so nothing was built.")
    try:
        continuation.check_project(cont, cap=MAX_CHUNKS_PER_PSX, frames_dir=DIRECTORIES["frames"],
                                   processing_lock=False)
    except continuation.ContinuationRefused as exc:
        _refuse_continuation(str(exc))
    except (OSError, ValueError) as exc:
        _refuse_continuation(f"the check of the project could not finish ({type(exc).__name__}: {exc}), so "
                             "nothing was built.")


def main():
    """Reconstruct every pending timepoint in this processing folder."""
    # Preflight: confirm temp volume has room for Metashape intermediates,
    # then take an exclusive project lock so a second step1/step2 cannot
    # race against this one (the 2026-05 FLC T6 incident root cause).
    # The lock_fp must stay open for the lifetime of main(); we bind it
    # to a local so it is released on return / exception.
    try:
        check_temp_free_space()
    except RuntimeError as exc:
        # A temp disk short of room is a pause for room like any other: the build waits for room, never fails.
        logging.error(str(exc))
        pause_for_room("before step 1 started", folder=os.environ.get("TMPDIR", "/tmp"), floor=MIN_TEMP_FREE_GB)
    lock_fp = acquire_project_lock("step1")  # noqa: F841 -- holds the flock
    # A card the launcher pinned must be one Metashape can be held to, or
    # nothing starts (TODO T20260930-132925).
    try:
        setup_gpu()
    except GpuAssignmentError as e:
        logging.error(f"Step 1 refused to start: {e}")
        print(f"ERROR: step 1 refused to start: {e}")
        sys.exit(1)

    tcrmp = bool(PARAMS.get("processing", {}).get("tcrmp", False))
    registry_client.configure(PARAMS)
    cont = _continuation_or_exit()

    transect_dirs = frame_model_dirs()
    if not transect_dirs:
        logging.error(f"No model directories found in {DIRECTORIES['frames']}")
        print(f"ERROR: no model directories found in {DIRECTORIES['frames']}; nothing to reconstruct.")
        sys.exit(1)

    # Filter for unprocessed timepoints
    unprocessed_transects = []
    for transect_id in transect_dirs:
        status = get_transect_status(transect_id)
        if status.get("Step 1 complete", "False") != "True":
            unprocessed_transects.append(transect_id)

    if cont is not None:
        _check_continuation_or_exit(cont, tcrmp, unprocessed_transects)
    if not unprocessed_transects:
        logging.info("All models have already been processed")
        return

    unprocessed_transects = order_models(unprocessed_transects, tcrmp)
    logging.info(f"Found {len(unprocessed_transects)} model(s) to process: "
                 f"{', '.join(unprocessed_transects)}")

    processed = []

    if tcrmp:
        # One document per timepoint: the site and transect's current psx is
        # resolved fresh each time, so a chunk appended (and a bundle renamed)
        # by the previous timepoint is seen by the next one.
        project_dir = DIRECTORIES["psx_dir"]
        naming = naming3d()
        for transect_id in unprocessed_transects:
            checkpoint_pause(f"before timepoint {transect_id}")
            pause_if_short(f"before the build of {transect_id}", transect_id)
            try:
                parts = naming.id_parts(transect_id)
            except ValueError as e:
                logging.error(f"Skipping {transect_id}: {e}")
                continue
            try:
                if cont is not None:
                    psx_path, is_new = current_psx(project_dir, parts["site"], parts["transect"], parts["year"],
                                                   MAX_CHUNKS_PER_PSX, _saved_chunk_count,
                                                   continuation_psx=cont.psx)
                else:
                    psx_path, is_new = current_psx(
                        project_dir, parts["site"], parts["transect"], parts["year"],
                        MAX_CHUNKS_PER_PSX, count_chunks_in_psx,
                        preferred=preferred_psx(parts["site"], parts["transect"], transect_id),
                        label=transect_id,
                    )
                logging.info(
                    f"{transect_id}: {'starting' if is_new else 'appending to'} "
                    f"{os.path.basename(psx_path)}"
                )
                final_psx_path, results = _build([transect_id], psx_path, continuation=cont)
            except continuation.ContinuationRefused as exc:
                _refuse_continuation(str(exc))
            except Exception as exc:
                # A save or a finishing write out of room stops the run as paused, never as a crash that the
                # launcher would read as a failed time point.
                if failed_for_room(exc):
                    pause_for_room(f"in the build of {transect_id}", exc, transect_id)
                raise
            for done_id, facts in results.items():
                processed.append((done_id, final_psx_path, facts))
    else:
        timestamp = datetime.datetime.now().strftime("%Y%m%d")
        for psx_path, batch in non_tcrmp_batches(unprocessed_transects, timestamp):
            checkpoint_pause(f"before {os.path.basename(psx_path)}")
            pause_if_short(f"before {os.path.basename(psx_path)}")
            logging.info(f"Starting {os.path.basename(psx_path)} with {len(batch)} model(s)")
            try:
                final_psx_path, results = _build(batch, psx_path)
            except Exception as exc:
                if failed_for_room(exc):
                    pause_for_room(f"in {os.path.basename(psx_path)}", exc)
                raise
            for done_id, facts in results.items():
                processed.append((done_id, final_psx_path, facts))

    # Post-run sweep: walk the tracking CSV one more time and re-verify
    # every row that claims Step 1 complete. This catches any drift between
    # the CSV and the PSX files on disk (the 2026-05 FLC T6 mode).
    logging.info("Running Step 1 completeness sweep against tracking CSV...")
    sweep_failures = []
    # A continuation proves only the time point it added: the built ones were proven against their before record.
    for transect_id in (list(cont.new_ids) if cont is not None else transect_dirs):
        status = get_transect_status(transect_id)
        if status.get("Step 1 complete", "False") != "True":
            continue
        psx_path = (status.get("PSX file") or "").strip()
        if not psx_path:
            sweep_failures.append((transect_id, "no PSX file recorded"))
            continue
        if not verify_psx_chunk(psx_path, transect_id):
            note = (
                f"Post-run sweep could not verify {transect_id} in "
                f"{psx_path}; row reset to needs-rerun."
            )
            sweep_failures.append((transect_id, f"verify failed for {psx_path}"))
            update_tracking(transect_id, {
                "Status": "Step 1 sweep failed",
                "Step 1 complete": "False",
                "Notes": status_note(transect_id, note),
            })
            registry_failure(transect_id, note)
    if sweep_failures:
        logging.error(
            f"Step 1 completeness sweep flagged {len(sweep_failures)} model(s); "
            f"their tracking rows were reset:"
        )
        for tid, reason in sweep_failures:
            logging.error(f"  {tid}: {reason}")
    else:
        logging.info("Step 1 completeness sweep: all complete rows verified on disk")

    logging.info("Step 1 processing complete")
    print_manual_gate(processed)

    # Exit code is the only signal run_phase1 (and the VICARIUS runner behind
    # it) reads. Reconstructing nothing that was queued is a failed run, not a
    # quiet success with an empty manual gate; a partial run is reported and
    # still succeeds, because the timepoints that did finish are real work.
    queued = len(unprocessed_transects)
    if queued and not processed:
        logging.error(f"Step 1 completed 0 of {queued} queued model(s); nothing was reconstructed.")
        print(f"ERROR: step 1 completed 0 of {queued} queued model(s). See the errors above.")
        sys.exit(1)
    if len(processed) != queued:
        logging.warning(
            f"Step 1 completed {len(processed)} of {queued} queued model(s); "
            f"the rest failed or were skipped. See the messages above."
        )


def run_main():
    """main(), with a write out of room anywhere in step 1 paused for room (exit 42), never a failed exit.

    The extraction and the build pause for room themselves; this catches a room error raised anywhere else,
    such as a status.csv write, so the driver reads a pause and Resume carries on. Any other failure is
    raised as it was.
    """
    try:
        main()
    except Exception as exc:
        if room.is_room_failure(exc):
            pause_for_room("in step 1", exc)
        raise


if __name__ == "__main__":
    run_main()

"""
Module:  rebuild_timepoint.py
Purpose: Rebuild one timepoint of a transect on the edit bench, in place: run
         Voyager 1's own stages after the photo alignment (step1.run_post_alignment_stages)
         on the existing chunk of an open-able project, from a chosen start stage,
         then save, verify, and record the new figures in the registry. The chunk
         keeps its key and its position; no chunk or project is added, deleted or
         renamed; the other timepoints are not touched. Every refusal is decided
         before the first change to the document; a failed run is not saved.
Inputs:  python3 src/rebuild_timepoint.py <bench folder> --psx <absolute psx> --chunk <readable id>
             --start-stage <filtering|mesh|scaling|texturing> --answer <absolute json> --by <XX>
             [--job <batch id>] [--no-gap-fill] [--stop-after <stage>] [--cpu-only]
         run by Metashape (`metashape -r`), which src/run_rebuild.py starts. The bench
         folder is the first argument because config.py reads it from argv[1].
Outputs: the project saved in place, the rebuilt timepoint's line of status.csv,
         the step 1 report of the timepoint, the registry figures and facts, and the
         answer file (protocol 1). Exit 0: rebuilt, or stopped where asked (partial);
         2: refused before any change; 1: failed.

Runs inside Metashape's Python 3.9: standard library only until step1 is imported.
"""
import argparse
import datetime
import json
import os
import re
import sys
import tempfile
import traceback

PROTOCOL = 1
EXIT_OK, EXIT_FAILED, EXIT_REFUSED = 0, 1, 2
READABLE_ID = re.compile(r"[A-Za-z0-9]+_T[0-9]+_[0-9]{4}(?:_pbl|ann)")
INITIALS = re.compile(r"[A-Z]{2,4}")
JOB_ID = re.compile(r"[A-Za-z0-9_.-]{1,64}")
PARAMS_FILE = "analysis_params.yaml"
PARAMS_MAX_BYTES = 1024 * 1024
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".tif", ".tiff")
AST = datetime.timezone(datetime.timedelta(hours=-4))
REASON_MAX_CHARS = 1900
# The registry figures a rebuild writes: Voyager 1's own build figures (registry.REBUILD_FIGURE_COLUMNS).
FIGURE_COLUMNS = ("tie_points", "faces_full", "faces_delivery", "texture_pages", "dem_mm_per_pix",
                  "scale_status", "scale_error_mm", "scale_error_ppm", "scale_error_pct",
                  "scale_bars", "scale_type", "scale_length_m")
NEED_WORDS = {"tie_points": "tie points", "depth_maps": "depth maps", "model": "a model",
              "elevation": "an elevation model", "no_depth_maps": "no depth maps left",
              "delete_depth_maps": "the setting that clears the depth maps",
              "decimated": "a model already decimated to the delivery size (the texture start skips the decimating "
                           "stage, and the model's face count does not show it was decimated)"}
STAGE_WORDS = ("aligning", "filtering", "depth_maps", "mesh", "scaling", "dem", "delete_depth_maps",
               "decimating", "texturing")


class Refusal(Exception):
    """The run cannot start; the message is the one sentence the answer gives."""


def now_ast():
    """The current time as ISO text with the Atlantic Standard Time offset."""
    return datetime.datetime.now(AST).isoformat(timespec="seconds")


# --- arguments --------------------------------------------------------------


class _Parser(argparse.ArgumentParser):
    """An argument parser that raises Refusal instead of printing usage and exiting."""

    def error(self, message):
        """Refuse with the parser's complaint as a sentence."""
        raise Refusal("The rebuild was started with arguments that do not read: %s." % message.rstrip("."))


def build_parser():
    """The command line of the module docstring."""
    parser = _Parser(prog="rebuild_timepoint.py", allow_abbrev=False, add_help=False)
    parser.add_argument("folder")
    for name in ("--psx", "--chunk", "--start-stage", "--answer", "--by"):
        parser.add_argument(name, required=True)
    parser.add_argument("--job", default="")
    parser.add_argument("--stop-after", default=None)
    parser.add_argument("--no-gap-fill", action="store_true")
    parser.add_argument("--cpu-only", action="store_true")
    return parser


def answer_path_in(argv):
    """The value after --answer when it is an absolute path, else None (so a refusal can still be written)."""
    try:
        value = argv[argv.index("--answer") + 1]
    except (ValueError, IndexError):
        return None
    return value if isinstance(value, str) and os.path.isabs(value) and "\n" not in value else None


def checked_arguments(argv):
    """Parse and validate the command line.

    Parameters:
        argv: the arguments after the script name.

    Returns:
        The parsed namespace, with folder and psx made real paths.

    Raises:
        Refusal: any argument missing, malformed, outside its folder, or naming a stage that cannot be used.
    """
    import rebuild_stages
    args = build_parser().parse_args(list(argv))
    if not os.path.isabs(args.answer) or not os.path.isdir(os.path.dirname(args.answer)) \
            or os.path.isdir(args.answer):
        raise Refusal("The answer file must be an absolute path inside a folder that exists.")
    if not os.path.isabs(args.folder) or not os.path.isdir(args.folder):
        raise Refusal("The bench folder %s is not a folder on this machine." % args.folder[:200])
    args.folder = os.path.realpath(args.folder)
    if not READABLE_ID.fullmatch(args.chunk):
        raise Refusal("The timepoint %r is not a readable id such as BID_T2_2023ann." % args.chunk[:60])
    if not INITIALS.fullmatch(args.by):
        raise Refusal("The initials %r are not two to four capital letters." % args.by[:20])
    if args.job and not JOB_ID.fullmatch(args.job):
        raise Refusal("The job id %r holds characters a job id cannot." % args.job[:70])
    if args.start_stage not in rebuild_stages.START_STAGES:
        raise Refusal("%r is not a stage a rebuild can start at; the choices are %s."
                      % (args.start_stage[:40], ", ".join(rebuild_stages.START_STAGES)))
    stages = rebuild_stages.stages_from(args.start_stage)
    if args.stop_after is not None and args.stop_after not in stages:
        raise Refusal("%r is not a stage a rebuild that starts at %s runs; the stages are %s."
                      % (args.stop_after[:40], args.start_stage, ", ".join(stages)))
    args.psx = checked_psx(args.psx, args.folder)
    return args


def checked_psx(psx, folder):
    """The real path of the project file, which must be a .psx file directly inside `folder`."""
    if not os.path.isabs(psx) or ".." in psx.split(os.sep):
        raise Refusal("The project file must be an absolute path with no .. in it.")
    real = os.path.realpath(psx)
    if os.path.dirname(real) != folder:
        raise Refusal("The project file is not directly inside the bench folder %s." % folder)
    if not real.endswith(".psx") or not os.path.isfile(real):
        raise Refusal("The project file %s is not a .psx file that exists." % os.path.basename(real))
    return real


# --- the answer file --------------------------------------------------------


def write_answer(path, answer):
    """Write the answer file atomically: a temporary file in the same folder, then a rename over `path`.

    A symbolic link at `path` is replaced, never followed. Raises OSError (with the path) when the write fails.
    """
    directory = os.path.dirname(path)
    fd, temp = tempfile.mkstemp(prefix=".answer-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(answer, fh, indent=1, sort_keys=True)
            fh.write("\n")
        os.replace(temp, path)
    except OSError as exc:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise OSError("could not write the answer file %s: %s" % (path, exc))


def blank_answer(args, started_at):
    """The answer with every field present and empty, for the run to fill in."""
    return {"protocol": PROTOCOL, "outcome": "refused", "reason": "", "readable_id": args.chunk, "psx": args.psx,
            "chunk_key": -1, "chunk_index": -1, "start_stage": args.start_stage,
            "gap_fill": {"ran": False, "gained": 0}, "stages_run": [], "failed_stage": "", "figures": {},
            "aligned_cameras": 0, "total_cameras": 0, "report_file": "", "targets_removed": 0,
            "bars_removed": 0, "by": args.by, "started_at": started_at, "finished_at": "",
            "job": getattr(args, "job", ""), "registry_recorded": False}


def sentence(text):
    """`text` as one line of at most REASON_MAX_CHARS characters, ending in a full stop."""
    line = " ".join(str(text).split())[:REASON_MAX_CHARS] or "The rebuild stopped for a reason it did not name"
    return line if line.endswith((".", "!", "?")) else line + "."


# --- loading step 1 ---------------------------------------------------------


def load_step1(folder):
    """Import step1 (and config) against `folder`, once; a module already loaded for this folder is reused.

    Raises:
        Refusal: the parameter file is missing, too large, or does not read, or step 1 cannot be imported.
    """
    import importlib
    params = os.path.join(folder, PARAMS_FILE)
    try:
        size = os.path.getsize(params)
    except OSError as exc:
        raise Refusal("%s in %s cannot be read (%s)." % (PARAMS_FILE, folder, exc.strerror or exc))
    if size > PARAMS_MAX_BYTES:
        raise Refusal("%s in %s is larger than %d MB." % (PARAMS_FILE, folder, PARAMS_MAX_BYTES // 1048576))
    config = sys.modules.get("config")
    reuse = (config is not None and "step1" in sys.modules
             and os.path.realpath(getattr(config, "PROJECT_DIR", "")) == folder)
    saved_argv = sys.argv[:]
    sys.argv = ["rebuild_timepoint", folder]       # config.py reads the folder from argv[1]
    try:
        if not reuse:
            for name in ("config", "step1"):
                if name in sys.modules:
                    importlib.reload(sys.modules[name])
                else:
                    importlib.import_module(name)
        return sys.modules["step1"]
    except Exception as exc:
        raise Refusal("%s in %s does not read, or step 1 cannot start with it (%s: %s)."
                      % (PARAMS_FILE, folder, type(exc).__name__, exc))
    finally:
        sys.argv = saved_argv


# --- what the project holds -------------------------------------------------


def holds_of(chunk):
    """What a chunk holds now, in the terms of rebuild_stages.offered_start_stages."""
    def present(*names):
        """True when the chunk has any of these assets."""
        return any(getattr(chunk, n, None) for n in names)
    model = getattr(chunk, "model", None)
    return {"tie_points": bool(getattr(chunk, "tie_points", None) is not None and chunk.tie_points.points),
            "depth_maps": present("depth_maps_sets", "depth_maps"),
            "model": model is not None,
            "elevation": getattr(chunk, "elevation", None) is not None,
            "texture": bool(model is not None and model.textures)}


def model_decimated(chunk, row, products):
    """rebuild_stages.model_is_decimated for the chunk's model, the registry row's full face count and the factor.

    Returns:
        True, False, or None when the chunk has no model or a figure cannot be read as a whole number.
    """
    import rebuild_stages
    model = getattr(chunk, "model", None)
    if model is None:
        return None
    try:
        faces = int(model.statistics().faces)
        full = int(float(str(row.get("faces_full", "")).strip()))
        factor = int(products.get("decimation_factor", 10))
    except (ValueError, TypeError, AttributeError):
        return None
    return rebuild_stages.model_is_decimated(faces, full, factor)


def is_detected_target(marker):
    """True for a marker Voyager 1's detector named (rebuild_stages.TARGET_LABEL), false for one a person placed."""
    import rebuild_stages
    return bool(re.fullmatch(rebuild_stages.TARGET_LABEL, marker.label or ""))


def clear_products(chunk, start_stage):
    """Remove what the stages from `start_stage` on will make again (rebuild_stages.START_CLEARS).

    Only the detected targets and the bars between two of them are removed from the markers and bars; a
    marker or bar a person placed stays.

    Returns:
        (targets removed, bars removed).
    """
    import rebuild_stages
    clears = rebuild_stages.START_CLEARS[start_stage]
    targets_removed = bars_removed = 0
    if "depth_maps" in clears:
        for attr in ("depth_maps_sets", "depth_maps"):
            assets = getattr(chunk, attr, None)
            if assets:
                chunk.remove(assets if isinstance(assets, list) else [assets])
                break
    if "models" in clears and list(chunk.models):
        chunk.remove(list(chunk.models))
    if "elevations" in clears and getattr(chunk, "elevation", None) is not None:
        chunk.remove([chunk.elevation])
    if "targets" in clears:
        bars = [b for b in chunk.scalebars if is_detected_target(b.point0) and is_detected_target(b.point1)]
        if bars:
            chunk.remove(bars)
        targets = [m for m in chunk.markers if is_detected_target(m)]
        if targets:
            chunk.remove(targets)
        targets_removed, bars_removed = len(targets), len(bars)
    return targets_removed, bars_removed


def frames_photos(folder, label):
    """How many photos frames/<label> holds (0 when the folder is missing)."""
    path = os.path.join(folder, "frames", label)
    try:
        return len([n for n in os.listdir(path) if n.lower().endswith(IMAGE_SUFFIXES)])
    except OSError:
        return 0


def carried_from_row(step1, row, run):
    """The facts of the skipped stages, read from the registry row's cells.

    Raises:
        Refusal: a cell the skipped stages left is empty or does not read.
    """
    needed = step1.carried_facts_needed(run)
    carried = {}
    try:
        if "scale_status" in needed:
            error_mm = str(row.get("scale_error_mm", "")).strip()
            carried["scale_status"] = str(row["scale_status"]).strip()
            carried["scale_error_m"] = float(error_mm) / 1000.0 if error_mm else step1.scale_utils.SENTINEL_ERROR
            carried["scale_bars"] = int(float(row["scale_bars"]))
            if not carried["scale_status"]:
                raise ValueError("scale_status is empty")
        if "faces_full" in needed:
            carried["faces_full"] = int(float(row["faces_full"]))
    except (KeyError, ValueError, TypeError) as exc:
        raise Refusal("The registry row of the timepoint lacks a figure the stages before %s left (%s)."
                      % (run[0], exc))
    return carried


# --- the run ----------------------------------------------------------------


class Plan(object):
    """Everything decided before the first change."""


def plan_run(args, step1):
    """Check every precondition and return the Plan; nothing is changed.

    Raises:
        Refusal: the first precondition that does not hold, as one sentence.
    """
    import rebuild_stages
    params = step1.PARAMS
    if not bool((params.get("processing") or {}).get("tcrmp", False)):
        raise Refusal("These parameters turn the registry off, and a rebuild is recorded in the registry.")
    step1.registry_client.configure(params)
    if not step1.registry_client.enabled():
        raise Refusal("The registry library could not be read, so a rebuild cannot be recorded.")
    plan = Plan()
    plan.row = check_row(step1, args)
    plan.doc, plan.chunk, plan.index = open_chunk(step1, args)
    products = (params.get("processing") or {}).get("step1_products") or {}
    plan.products_cfg = products
    plan.model_cfg = (params.get("processing") or {}).get("model_processing") or {}
    offered = rebuild_stages.offered_start_stages(
        holds_of(plan.chunk), bool(products.get("build_dem", True)), bool(products.get("delete_depth_maps", True)),
        decimated=model_decimated(plan.chunk, plan.row, products))
    mine = [o for o in offered if o["stage"] == args.start_stage][0]
    if not mine["offered"]:
        missing = ", ".join(NEED_WORDS.get(m, m) for m in mine["missing"])
        raise Refusal("The project cannot be rebuilt from %s: it lacks %s." % (args.start_stage, missing))
    cameras = len(plan.chunk.cameras)
    photos = frames_photos(args.folder, args.chunk)
    if not photos:
        raise Refusal("The frames folder of %s is missing or holds no photos." % args.chunk)
    if photos < cameras:
        raise Refusal("frames/%s holds %d photos but the chunk has %d cameras." % (args.chunk, photos, cameras))
    plan.run = rebuild_stages.stages_from(args.start_stage)
    plan.notes = []        # registry notes the stages make; written only after the commit point
    plan.carried = carried_from_row(step1, plan.row, plan.run)
    return plan


def check_row(step1, args):
    """The registry row of the timepoint, after checking it is in admin review and sits in this folder."""
    row = step1.registry_client.row(args.chunk)
    if not row:
        raise Refusal("The registry has no row for %s." % args.chunk)
    status = str(row.get("manual_edit_status", "")).strip()
    if status != "review":
        raise Refusal("%s is not in admin review (its manual edit status is %s)." % (args.chunk, status or "blank"))
    location = str(row.get("processing_location", "")).strip()
    if not location or os.path.realpath(location) != args.folder:
        raise Refusal("The registry places the processing location of %s at %s, not in the bench folder %s, "
                      "so the atlas would show the rebuild as interrupted."
                      % (args.chunk, location or "nowhere", args.folder))
    return row


def open_chunk(step1, args):
    """Open the project for writing and find the one chunk with the label; returns (document, chunk, index).

    Raises:
        Refusal: the project will not open, is held read only by a window, or has no chunk (or two) with the label.
    """
    doc = step1.Metashape.Document()
    try:
        doc.open(args.psx, read_only=False, ignore_lock=False)
    except (RuntimeError, OSError) as exc:
        raise Refusal("The project %s will not open for writing (%s); close any Metashape window on it."
                      % (os.path.basename(args.psx), exc))
    if getattr(doc, "read_only", False):
        raise Refusal("The project %s opened read only because a Metashape window holds it; save and close the "
                      "window, then run again." % os.path.basename(args.psx))
    found = [(i, c) for i, c in enumerate(doc.chunks) if c.label == args.chunk]
    if not found:
        raise Refusal("The project holds no chunk labelled %s." % args.chunk)
    if len(found) > 1:
        raise Refusal("The project holds more than one chunk labelled %s." % args.chunk)
    return doc, found[0][1], found[0][0]


class StageTracker(object):
    """Remembers the last stage word the registry client was told, so a failure can name its stage."""

    def __init__(self, client):
        """Watch `client` (the registry client module)."""
        self.client, self.last, self._original = client, "", client.stage

    def __enter__(self):
        """Replace client.stage with a spy that calls the original and notes the stage word."""
        def spy(readable_id, step, stage):
            """Note the stage, then do what the client does."""
            if stage in STAGE_WORDS:
                self.last = stage
            return self._original(readable_id, step, stage)
        self.client.stage = spy
        return self

    def __exit__(self, *exc):
        """Put the client's own stage function back."""
        self.client.stage = self._original
        return False


def read_status_file():
    """The bytes of status.csv of the loaded folder (None when the file is not there)."""
    try:
        with open(sys.modules["config"].TRACKING_FILE, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def restore_status_file(saved):
    """Put status.csv back to `saved` bytes when it differs (a failed run leaves the tracking file as it was)."""
    path = sys.modules["config"].TRACKING_FILE
    if saved is None or read_status_file() == saved:
        return
    fd, temp = tempfile.mkstemp(prefix=".status-", suffix=".tmp", dir=os.path.dirname(path))
    with os.fdopen(fd, "wb") as fh:
        fh.write(saved)
    os.replace(temp, path)


def export_report(step1, chunk, label, facts):
    """Write the step 1 report of the timepoint beside the others; a failure is logged and the run goes on."""
    step1.registry_client.stage(label, 1, "report")
    try:
        reports_dir = step1.DIRECTORIES["reports"]
        os.makedirs(reports_dir, exist_ok=True)
        path = os.path.join(reports_dir, "%s_step1.pdf" % label)
        chunk.exportReport(path, title="Model %s - Step 1 Report" % label)
        step1.update_tracking(label, {"Report file": path})
        facts["report_file"] = path
        step1.manifest.append_event(step1.PROJECT_NAME, label, "report", "created", path)
    except Exception as exc:
        step1.logging.error("Error generating report for %s: %s" % (label, exc))


def verify_position(step1, args, plan):
    """Reopen the saved project and check the chunk is there with the same key and position.

    Raises:
        RuntimeError: the reopened project does not hold the chunk where it was.
    """
    check = step1.Metashape.Document()
    check.open(args.psx, read_only=True, ignore_lock=True)
    chunks = list(check.chunks)
    if plan.index >= len(chunks) or chunks[plan.index].label != args.chunk or chunks[plan.index].key != plan.key:
        raise RuntimeError("the saved project does not hold %s with key %s at position %d" %
                           (args.chunk, plan.key, plan.index))
    if len(chunks) != plan.count:
        raise RuntimeError("the saved project holds %d chunks, it held %d" % (len(chunks), plan.count))


def figures_of(step1, facts):
    """The registry figures of a finished rebuild: the build counts and the seven scale cells.

    Raises:
        RuntimeError: the figures do not match FIGURE_COLUMNS exactly.
    """
    figures = {"tie_points": facts["tie_points"], "faces_full": facts["faces_full"],
               "faces_delivery": facts["faces_delivery"], "texture_pages": facts["texture_pages"],
               "dem_mm_per_pix": facts["dem_mm_per_pix"]}
    figures.update(step1.registry_scale_fields(facts["scale_status"], facts["scale_error_m"], facts["scale_bars"]))
    if sorted(figures) != sorted(FIGURE_COLUMNS):
        raise RuntimeError("the rebuild's figures %s are not the registry's %s" % (sorted(figures), sorted(FIGURE_COLUMNS)))
    return figures


def note_cameras(answer, chunk):
    """Put the aligned and total photo counts of the chunk into the answer."""
    answer["total_cameras"] = len(chunk.cameras)
    answer["aligned_cameras"] = len([c for c in chunk.cameras if c.transform])


def prepare_gpu(args, step1):
    """Pin the run to the processor (--cpu-only) or set up the cards the launcher pinned.

    Raises:
        Refusal: a card the launcher pinned cannot be held.
    """
    if args.cpu_only:
        step1.Metashape.app.gpu_mask = 0
        return
    try:
        step1.setup_gpu()
    except step1.GpuAssignmentError as exc:
        raise Refusal("A graphics card the launcher pinned cannot be held (%s)." % exc)


def take_lock(step1):
    """Take the processing lock of the folder; Refusal with the first line of the holder message otherwise."""
    try:
        return step1.acquire_project_lock("rebuild")
    except (RuntimeError, OSError) as exc:
        raise Refusal(str(exc).splitlines()[0] if str(exc) else "Another step holds this folder's lock.")


def realign_and_clear(args, step1, plan, answer):
    """The first changes to the project: the gap fill (a filtering start only), the tie point guard, the clears."""
    label, chunk = args.chunk, plan.chunk
    if args.start_stage == "filtering" and not args.no_gap_fill:
        step1.registry_client.stage(label, 1, "aligning")
        result = step1.fill_alignment_gaps(label, chunk)
        answer["gap_fill"] = {"ran": True, "gained": int((result or {}).get("gained", 0))}
    if chunk.tie_points is None or not chunk.tie_points.points:
        raise RuntimeError("no tie points for %s after the gap fill; there is nothing to filter" % label)
    answer["targets_removed"], answer["bars_removed"] = clear_products(chunk, args.start_stage)


def save_and_verify(args, step1, plan, partial):
    """Save the project in place and check the chunk is there; a finished build is also checked for its model and texture."""
    label = args.chunk
    if not partial:
        step1.registry_client.stage(label, 1, "saving")
        step1.Metashape.app.update()
    plan.doc.save(args.psx)
    if not partial:
        step1.registry_client.stage(label, 1, "verifying")
        if not step1.verify_psx_chunk(args.psx, label):
            raise RuntimeError("the saved project does not hold %s with a model and a texture" % label)
    verify_position(step1, args, plan)


def record_rebuilt_in_registry(client, answer):
    """Write the rebuilt timepoint's figures, facts and snapshot to the registry from an answer file's fields.

    Used by the script after it has written the answer (the commit point) and by record_answer, so the
    write made late from the file is the same call. Writing it twice changes no cell the second time.

    Parameters:
        client: the registry client module (registry_client).
        answer: an answer dict whose outcome is rebuilt (checked_answer_to_record has passed it).
    """
    folder = os.path.dirname(answer["psx"])
    client.record_rebuild(
        answer["readable_id"], "rebuilt", by=answer["by"], start_stage=answer["start_stage"], job=answer["job"],
        figures=answer["figures"], snapshot_folder=folder, report_pdf=answer.get("report_file") or None,
        params_yaml=os.path.join(folder, PARAMS_FILE))


def write_deferred_notes(step1, plan):
    """Write the registry notes the stages held back (the manual scale note) now that the rebuild is committed.

    A note that cannot be written is reported and does not undo the rebuild: the figures it describes are
    already in the registry (scale_status shows it too).
    """
    for transect_id, text in plan.notes:
        try:
            step1.registry_note(transect_id, text)
        except Exception as exc:
            print("ERROR: the note for %s could not be written to the registry: %s" % (transect_id, exc), file=sys.stderr)


def finish_build(args, step1, plan, answer, facts):
    """A build that ran to the end: report, save, verify, commit the answer file, then record in the registry.

    The answer file is the commit point. The project is saved and verified first; the answer, holding the
    figures and registry_recorded false, is then written atomically; only then do the registry's cells,
    facts and snapshot change. A stop or a kill before the answer exists writes no figure; one after it
    leaves an answer that record_answer can finish. A registry write that raises is a failed run.
    """
    label = args.chunk
    export_report(step1, plan.chunk, label, facts)
    save_and_verify(args, step1, plan, partial=False)
    step1.update_tracking(label, {"Status": "Step 1 complete", "Step 1 complete": "True"})
    step1.manifest.append_event(step1.PROJECT_NAME, label, "psx", "updated", args.psx,
                                details="rebuilt from %s, verified" % args.start_stage)
    figures = figures_of(step1, facts)
    answer.update(outcome="rebuilt", reason="", figures=figures, stages_run=list(plan.run),
                  report_file=facts.get("report_file", ""), registry_recorded=False, finished_at=now_ast())
    note_cameras(answer, plan.chunk)
    write_answer(args.answer, answer)                      # the commit point
    record_rebuilt_in_registry(step1.registry_client, answer)
    answer["registry_recorded"] = True
    try:
        write_answer(args.answer, answer)
    except OSError as exc:
        # The registry holds the figures; the answer file still says they are not. record_answer repeats the write.
        print("ERROR: %s; the registry write is done, and --record-answer on this file marks it" % exc, file=sys.stderr)
    write_deferred_notes(step1, plan)
    return EXIT_OK


def finish_partial(args, step1, plan, answer, stage, saved_status):
    """A run stopped on request: save, check the chunk's place, record the partial run, write no figure.

    status.csv is put back as it was: the scale stage writes the timepoint's scale cells there, and a
    timepoint that is not built yet has no scale to show.
    """
    save_and_verify(args, step1, plan, partial=True)
    restore_status_file(saved_status)
    reason = "The run stopped after the %s stage, as asked; the timepoint is not rebuilt yet." % stage
    step1.registry_client.record_rebuild(args.chunk, "partial", by=args.by, start_stage=args.start_stage,
                                         job=args.job, reason=reason)
    answer.update(outcome="partial", reason=reason, figures={},
                  stages_run=list(plan.run[:plan.run.index(stage) + 1]))
    note_cameras(answer, plan.chunk)
    return EXIT_OK


def finish_failed(args, step1, plan, answer, tracker, exc, saved_status):
    """A run that raised: put status.csv back, record the failure, leave every figure and the project alone."""
    failed_stage = tracker.last if tracker.last in plan.run else ""
    reason = sentence("%s" % exc)
    try:
        restore_status_file(saved_status)
    except OSError as err:
        reason = sentence("%s Also, status.csv could not be put back: %s" % (reason, err))
    try:
        step1.registry_client.record_rebuild(args.chunk, "failed", by=args.by, start_stage=args.start_stage,
                                             job=args.job, reason=reason[:REASON_MAX_CHARS])
    except Exception as err:
        print("ERROR: the failure of %s could not be recorded in the registry: %s" % (args.chunk, err), file=sys.stderr)
        reason = sentence("%s Also, the failure could not be recorded in the registry: %s" % (reason, err))
    stages = list(plan.run[:plan.run.index(failed_stage)]) if failed_stage else []
    answer.update(outcome="failed", reason=reason, failed_stage=failed_stage, stages_run=stages, figures={},
                  report_file="", registry_recorded=False)
    return EXIT_FAILED


def run_changes(args, step1, plan, answer):
    """Make the changes (the first is the registry's running record) and finish as rebuilt, partial or failed."""
    plan.key, plan.count = plan.chunk.key, len(plan.doc.chunks)
    answer.update(chunk_key=plan.key, chunk_index=plan.index)
    saved_status = read_status_file()
    try:
        step1.registry_client.record_rebuild(args.chunk, "running", by=args.by, start_stage=args.start_stage,
                                             job=args.job)
    except Exception as exc:
        raise Refusal("The rebuild could not be recorded in the registry (%s: %s)." % (type(exc).__name__, exc))
    with StageTracker(step1.registry_client) as tracker:
        try:
            realign_and_clear(args, step1, plan, answer)
            facts = step1.run_post_alignment_stages(
                args.chunk, plan.chunk, args.psx, datetime.datetime.now(), plan.products_cfg, plan.model_cfg,
                start_stage=args.start_stage, carried=plan.carried or None, removable_marker=is_detected_target,
                stop_after=args.stop_after, deferred_notes=plan.notes)
            return finish_build(args, step1, plan, answer, facts)
        except step1.StopAfterStage as stop:
            return finish_partial_safely(args, step1, plan, answer, stop.stage, tracker, saved_status)
        except Exception as exc:
            traceback.print_exc()
            return finish_failed(args, step1, plan, answer, tracker, exc, saved_status)


def finish_partial_safely(args, step1, plan, answer, stage, tracker, saved_status):
    """finish_partial, where a save or a record that fails is a failed run like any other."""
    try:
        return finish_partial(args, step1, plan, answer, stage, saved_status)
    except Exception as exc:
        traceback.print_exc()
        return finish_failed(args, step1, plan, answer, tracker, exc, saved_status)


def run(args, answer):
    """Everything after the arguments: load step 1, take the lock, plan, change; returns the exit code.

    Raises:
        Refusal: any precondition that does not hold, before the first change.
    """
    step1 = load_step1(args.folder)
    try:
        step1.check_temp_free_space()
    except RuntimeError as exc:
        raise Refusal(str(exc).splitlines()[0])
    lock = take_lock(step1)
    try:
        prepare_gpu(args, step1)
        try:
            plan = plan_run(args, step1)
        except Refusal:
            raise
        except Exception as exc:
            raise Refusal("The rebuild could not be prepared (%s: %s)." % (type(exc).__name__, exc))
        return run_changes(args, step1, plan, answer)
    finally:
        lock.close()


# --- finishing a registry write from the answer file ------------------------

ANSWER_MAX_BYTES = 1024 * 1024


def checked_answer_to_record(path):
    """Read an answer file and check it is one record_answer may write to the registry from.

    Returns:
        The answer dict.

    Raises:
        Refusal: the path is not an absolute regular file, the file is too large or does not read, or the
            answer is not a protocol 1 answer that rebuilt a timepoint with exactly the registry figures.
    """
    import rebuild_stages
    if not isinstance(path, str) or not os.path.isabs(path) or os.path.islink(path) or not os.path.isfile(path):
        raise Refusal("The answer file must be an absolute path to a file that exists, not a link.")
    try:
        if os.path.getsize(path) > ANSWER_MAX_BYTES:
            raise Refusal("The answer file %s is larger than %d MB." % (os.path.basename(path), ANSWER_MAX_BYTES // 1048576))
        with open(path, encoding="utf-8") as fh:
            answer = json.load(fh)
    except (OSError, ValueError) as exc:
        raise Refusal("The answer file %s does not read (%s)." % (os.path.basename(path), exc))
    if not isinstance(answer, dict) or answer.get("protocol") != PROTOCOL or answer.get("outcome") != "rebuilt":
        raise Refusal("The answer file does not say a timepoint was rebuilt (its outcome is %r), so nothing is "
                      "written to the registry." % (answer.get("outcome") if isinstance(answer, dict) else None))
    checks = (("readable_id", READABLE_ID), ("by", INITIALS), ("job", JOB_ID))
    for key, pattern in checks:
        value = answer.get(key)
        if not isinstance(value, str) or not (pattern.fullmatch(value) or (key == "job" and value == "")):
            raise Refusal("The answer file's %s %r does not read." % (key, str(value)[:60]))
    psx = answer.get("psx")
    if not isinstance(psx, str) or not os.path.isabs(psx) or not psx.endswith(".psx"):
        raise Refusal("The answer file's project %r is not an absolute .psx path." % str(psx)[:100])
    if answer.get("start_stage") not in rebuild_stages.START_STAGES:
        raise Refusal("The answer file's start stage %r is not one a rebuild starts at." % str(answer.get("start_stage"))[:40])
    figures = answer.get("figures")
    if not isinstance(figures, dict) or sorted(figures) != sorted(FIGURE_COLUMNS):
        raise Refusal("The answer file's figures are not exactly the registry's %d columns." % len(FIGURE_COLUMNS))
    return answer


def record_answer(path):
    """Finish the registry write of a rebuilt timepoint from its answer file, then mark the file recorded.

    This is what a caller runs when a rebuild's answer says rebuilt with registry_recorded false (the script
    stopped between the answer and the registry) and the caller keeps the rebuilt project. It can be run
    again: the same values change no cell. It needs the registry library only, not Metashape.

    Parameters:
        path: the absolute path of the answer file.

    Returns:
        (0, sentence) written; (2, sentence) refused with nothing written; (1, sentence) the registry raised.
    """
    import registry_client
    try:
        answer = checked_answer_to_record(path)
        registry_client.configure({"processing": {"tcrmp": True}})
        if not registry_client.enabled():
            raise Refusal(registry_client.unavailable_reason() or "The registry library could not be read.")
    except Refusal as refusal:
        return EXIT_REFUSED, sentence(refusal)
    try:
        record_rebuilt_in_registry(registry_client, answer)
    except Exception as exc:
        failure = sentence("The registry write for %s failed (%s: %s)" % (answer["readable_id"], type(exc).__name__, exc))
        print("record_answer: %s [answer file %s]" % (failure, path), file=sys.stderr)
        return EXIT_FAILED, failure
    answer["registry_recorded"] = True
    try:
        write_answer(path, answer)
    except OSError as exc:
        return EXIT_FAILED, sentence("The registry was written but the answer file could not be marked: %s" % exc)
    return EXIT_OK, "The registry now holds the figures of %s." % answer["readable_id"]


def main(argv=None):
    """Run the rebuild; write the answer file; return the exit code (0 rebuilt or partial, 2 refused, 1 failed).

    `--record-answer <answer file>` instead finishes the registry write of a rebuilt answer (record_answer).
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["--record-answer"]:
        code, message = record_answer(argv[1] if len(argv) == 2 else "")
        print(message)
        return code
    started = now_ast()
    try:
        args = checked_arguments(argv)
    except Refusal as refusal:
        return refuse_unparsed(argv, refusal, started)
    answer = blank_answer(args, started)
    try:
        code = run(args, answer)
    except Refusal as refusal:
        answer.update(outcome="refused", reason=sentence(refusal))
        code = EXIT_REFUSED
    answer["finished_at"] = now_ast()
    print("%s: %s" % (answer["outcome"], answer["reason"] or "done"))
    try:
        write_answer(args.answer, answer)
    except OSError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
    return code


def refuse_unparsed(argv, refusal, started):
    """A refusal before the arguments were understood: write the answer when its path is known, return 2."""
    reason = sentence(refusal)
    print("refused: %s" % reason)
    path = answer_path_in(argv)
    if path and os.path.isdir(os.path.dirname(path)) and not os.path.isdir(path):
        stub = argparse.Namespace(chunk="", psx="", start_stage="", by="")
        answer = blank_answer(stub, started)
        answer.update(reason=reason, finished_at=now_ast())
        try:
            write_answer(path, answer)
        except OSError as exc:
            print("ERROR: %s" % exc, file=sys.stderr)
    return EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())

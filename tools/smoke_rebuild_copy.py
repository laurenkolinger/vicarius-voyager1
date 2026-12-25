#!/usr/bin/env python3
"""
Module:  tools/smoke_rebuild_copy.py
Purpose: A cheap smoke test of the rebuild script on a COPY of a real edit-bench project. It copies
         the project file and its .files folder (about 28 GB for BID_T2) to a work folder, links the
         frames instead of copying them, seeds a scratch registry from the transect's live rows, and
         runs src/rebuild_timepoint.py in a real offscreen Metashape on the copy with
         `--start-stage filtering --stop-after filtering --no-gap-fill --cpu-only`: tie point
         filtering and the camera optimisation use no card and read no photo. It then proves the
         chunk kept its key and place, the other chunks are equal, no depth map, mesh or texture step
         ran, the scratch registry gained no figure, and the bench folder is exactly as it was. It
         removes its copy at the end. It never starts the long stages.
Inputs:  --bench-folder  the transect's folder on the edit bench (read only)
         --psx           the project file's name inside it (no path)
         --chunk         the readable id of the timepoint (a chunk of that project)
         --work          a folder inside SMOKE_ROOT, the module's scratch home, to make the copy in
                         (inside a scratch item made with drive_layout.py new-scratch, which writes its card)
         --vicarius-root a VICARIUS root whose registry library has record_timepoint_rebuild (the
                         library is only imported; the registry is the scratch one)
         optional: --live-registry (default: the live registry CSV, read only), --summary (default:
         <work>/smoke.json), --metashape (default: METASHAPE_PATH or the usual place).
Outputs: <work>/BID_T2_3D copy and <work>/registry (removed at the end), console logs under
         <work>/runs, the summary JSON, a verdict on stdout, exit 0 only when every claim held.

Nothing under the bench folder is ever opened for writing. Run it by hand after the GPU right-of-way
reading, with every card hidden (CUDA_VISIBLE_DEVICES empty is set for Metashape here).
"""
import argparse
import csv
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import time
from typing import Callable, NamedTuple

# The module's scratch home (location platform/scratch of the platform locations list, then the
# module id): every work folder sits inside it.
SMOKE_ROOT = "/mnt/rip/vicarius_scratch/3D_phase_1"
# The summary's file name inside the work folder when --summary is not given.
SUMMARY_NAME = "smoke.json"
LIVE_REGISTRY_CSV = "/mnt/rip/vicarius_drive/vicarius/_METADATA/3d/tcrmp_3d_registry.csv"
METASHAPE_DEFAULT = "/home/bizon/applications/metashape-pro_2_2_2_amd64/metashape-pro/metashape"
CLONE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REBUILD_SCRIPT = os.path.join(CLONE, "src", "rebuild_timepoint.py")
READ_SCRIPT = os.path.join(CLONE, "tests", "headless", "read_chunks.py")
GB = 1024 ** 3
DISK_MARGIN_BYTES = 50 * GB
MIN_MEMORY_BYTES = 64 * GB
READ_TIMEOUT_S = 1800
REBUILD_TIMEOUT_S = 3 * 3600
END_TIMEOUT_S = 10
LOCK_NAMES = ("lock", "lock.mutex")
READABLE_ID = re.compile(r"([A-Za-z0-9]+)_(T[0-9]+)_[0-9]{4}(?:_pbl|ann)")
FIGURE_CELLS = ("tie_points", "faces_full", "faces_delivery", "texture_pages", "dem_mm_per_pix", "scale_status",
                "scale_error_mm", "scale_error_ppm", "scale_error_pct", "scale_bars", "scale_type", "scale_length_m",
                "psx_file", "step1_status", "manual_edit_status")
FORBIDDEN_CONSOLE = ("buildDepthMaps", "BuildDepthMaps", "Building depth maps", "Building model", "BuildModel",
                     "buildModel", "Building texture", "BuildTexture", "buildTexture", "Building UV", "buildUV")
SETTINGS_FILE = ("xdg", "config", "Agisoft", "Metashape Pro.conf")
SETTINGS_SEED = "[main]\ngpu_mask=0\n"
GPU_OFF_LINE = "gpu_mask=0"
BENCH_CHANGED_SENTENCE = "the bench project changed while the copy was made; run again"
EXIT_BENCH_CHANGED = 3
COMPARED = ("key", "label", "cameras", "aligned", "faces", "models", "textures", "transform", "region",
            "markers", "scale_bars")
AST = datetime.timezone(datetime.timedelta(hours=-4))


class SmokeRefusal(Exception):
    """The smoke test cannot start or cannot go on; the message says why in one sentence."""


class Deps(NamedTuple):
    """The outside effects of the run, replaceable in tests."""
    free_bytes_fn: Callable
    memory_bytes_fn: Callable
    metashape_fn: Callable      # (label, script, args, env, work) -> (exit code, console text)
    sleep_fn: Callable = time.sleep


def now_ast():
    """The current time as ISO text with the Atlantic Standard Time offset."""
    return datetime.datetime.now(AST).isoformat(timespec="seconds")


def parse_args(argv):
    """The command line of the module docstring."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1], allow_abbrev=False)
    parser.add_argument("--bench-folder", required=True)
    parser.add_argument("--psx", required=True)
    parser.add_argument("--chunk", required=True)
    parser.add_argument("--work", required=True)
    parser.add_argument("--vicarius-root", required=True)
    parser.add_argument("--live-registry", default=LIVE_REGISTRY_CSV)
    parser.add_argument("--summary", default=None)
    parser.add_argument("--metashape", default=os.environ.get("METASHAPE_PATH", METASHAPE_DEFAULT))
    return parser.parse_args(argv)


# --- guards -------------------------------------------------------------------


def tree_bytes(path):
    """The total size of the files under `path`, read through os.scandir only."""
    total = 0
    stack = [path]
    while stack:
        with os.scandir(stack.pop()) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
    return total


def project_bytes(bench, psx):
    """The size of the project file plus its .files folder."""
    files = os.path.join(bench, files_name(psx))
    return os.path.getsize(os.path.join(bench, psx)) + (tree_bytes(files) if os.path.isdir(files) else 0)


def files_name(psx):
    """The name of the .files folder of a project file name."""
    return psx[:-len(".psx")] + ".files"


def checked_arguments(args, smoke_root=SMOKE_ROOT):
    """Check the arguments before anything is copied.

    Returns:
        (bench folder, work folder) as real paths.

    Raises:
        SmokeRefusal: the bench folder is not a folder, the psx is not a plain .psx file name of a file in
            it, the chunk is not a readable id, or the work folder is not inside the smoke folder (or is a link).
    """
    bench = os.path.realpath(args.bench_folder)
    if not os.path.isdir(bench):
        raise SmokeRefusal("The bench folder %s is not a folder." % args.bench_folder)
    if os.path.basename(args.psx) != args.psx or not args.psx.endswith(".psx") or args.psx.startswith("."):
        raise SmokeRefusal("The project must be a plain .psx file name, not a path: %r." % args.psx[:80])
    if not os.path.isfile(os.path.join(bench, args.psx)):
        raise SmokeRefusal("The bench folder holds no %s." % args.psx)
    if not READABLE_ID.fullmatch(args.chunk):
        raise SmokeRefusal("The timepoint %r is not a readable id." % args.chunk[:60])
    if os.path.islink(args.work):
        raise SmokeRefusal("The work folder %s is a link; the smoke test makes its own folder." % args.work)
    work = os.path.realpath(args.work)
    root = os.path.realpath(smoke_root)
    if work == root or not work.startswith(root + os.sep):
        raise SmokeRefusal("The work folder %s is not inside %s." % (args.work, smoke_root))
    return bench, work


def check_room(bench, psx, work, deps):
    """Refuse unless the disk has room for the copy plus the margin and the machine has memory to spare.

    Returns:
        The bytes the copy will take.
    """
    need = project_bytes(bench, psx)
    parent = work
    while not os.path.exists(parent):
        parent = os.path.dirname(parent)
    free = deps.free_bytes_fn(parent)
    if free < need + DISK_MARGIN_BYTES:
        raise SmokeRefusal("The disk has %.0f GB free; the copy needs %.0f GB plus %.0f GB spare."
                           % (free / GB, need / GB, DISK_MARGIN_BYTES / GB))
    memory = deps.memory_bytes_fn()
    if memory < MIN_MEMORY_BYTES:
        raise SmokeRefusal("Only %.0f GB of memory is available; the run needs %.0f GB." % (memory / GB, MIN_MEMORY_BYTES / GB))
    return need


def check_library(vicarius_root):
    """Refuse unless the registry library under `vicarius_root` has record_timepoint_rebuild.

    Raises:
        SmokeRefusal: the library file is missing or has no such function.
    """
    path = os.path.join(vicarius_root, "_METADATA", "3d", "registry.py")
    try:
        with open(path, encoding="utf-8") as fh:
            has = "def record_timepoint_rebuild" in fh.read()
    except OSError as exc:
        raise SmokeRefusal("The registry library %s cannot be read (%s)." % (path, exc.strerror or exc))
    if not has:
        raise SmokeRefusal("The registry library %s has no record_timepoint_rebuild; use --vicarius-root." % path)


def free_bytes(path):
    """Free bytes on the volume holding `path`."""
    return shutil.disk_usage(path).free


def available_memory_bytes():
    """MemAvailable from /proc/meminfo, in bytes."""
    with open("/proc/meminfo", encoding="ascii") as fh:
        for line in fh:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    raise SmokeRefusal("/proc/meminfo does not say how much memory is available.")


# --- reading the bench ----------------------------------------------------------


def stat_pair(path):
    """(size, mtime_ns) of a file."""
    stat = os.stat(path)
    return [stat.st_size, stat.st_mtime_ns]


def bench_listing(bench, psx, chunk):
    """Names, sizes and times of the bench folder's project file, status.csv, top level and frames of the chunk.

    Every call here is a read (stat, listdir); nothing is opened for writing.
    """
    listing = {"psx": stat_pair(os.path.join(bench, psx)), "top": {}, "frames": {}}
    status = os.path.join(bench, "status.csv")
    listing["status.csv"] = stat_pair(status) if os.path.exists(status) else None
    for name in sorted(os.listdir(bench)):
        listing["top"][name] = stat_pair(os.path.join(bench, name))
    frames = os.path.join(bench, "frames", chunk)
    if os.path.isdir(frames):
        for name in sorted(os.listdir(frames)):
            listing["frames"][name] = stat_pair(os.path.join(frames, name))
    return listing


# --- the copy -------------------------------------------------------------------


def copy_once(bench, psx, dest):
    """Copy the project file, its .files folder, analysis_params.yaml and status.csv to `dest`."""
    os.makedirs(dest, exist_ok=True)
    files = files_name(psx)
    if os.path.isdir(os.path.join(bench, files)):
        shutil.copytree(os.path.join(bench, files), os.path.join(dest, files), symlinks=True,
                        copy_function=shutil.copy2, dirs_exist_ok=True)
    shutil.copy2(os.path.join(bench, psx), os.path.join(dest, psx))
    for small in ("analysis_params.yaml", "status.csv"):
        if os.path.exists(os.path.join(bench, small)):
            shutil.copy2(os.path.join(bench, small), os.path.join(dest, small))


def copy_project(bench, psx, dest, copy_fn=copy_once):
    """Copy the project; if the project file changed meanwhile (a window saved), copy once more.

    Raises:
        SmokeRefusal: the project file changed again during the second copy.
    """
    for attempt in (1, 2):
        before = stat_pair(os.path.join(bench, psx))
        copy_fn(bench, psx, dest)
        if stat_pair(os.path.join(bench, psx)) == before:
            return attempt
    raise SmokeRefusal("%s changed while it was copied, twice; close the window that saves it and run again." % psx)


def link_frames(bench, dest):
    """Make dest/frames a link to the bench frames folder; the frames are never copied."""
    source = os.path.join(bench, "frames")
    target = os.path.join(dest, "frames")
    if not os.path.isdir(source):
        raise SmokeRefusal("The bench folder has no frames folder to link.")
    os.symlink(source, target)


def remove_copied_locks(dest, psx):
    """Remove Metashape's own lock files from the COPY's .files folder (the bench's are never touched).

    Returns:
        The names removed.
    """
    removed = []
    files = os.path.join(dest, files_name(psx))
    for name in LOCK_NAMES:
        path = os.path.join(files, name)
        if os.path.isfile(path) and not os.path.islink(path):
            os.unlink(path)
            removed.append(name)
    return removed


def seed_registry(live_csv, scratch_dir, chunk, copy_folder):
    """Write a scratch registry holding the transect's live rows, processing_location set to the copy.

    The live CSV is only read. The scratch folder is where the rebuild's registry library reads and writes
    (VICARIUS_3D_REGISTRY_ROOT).

    Returns:
        The seeded row of `chunk`.

    Raises:
        SmokeRefusal: the registry has no row for the chunk, or the row is not in admin review.
    """
    site, transect = READABLE_ID.fullmatch(chunk).groups()
    with open(live_csv, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        header = reader.fieldnames
        rows = [dict(r) for r in reader if r.get("site") == site and r.get("transect") == transect]
    mine = [r for r in rows if r["readable_id"] == chunk]
    if not mine:
        raise SmokeRefusal("The live registry has no row for %s." % chunk)
    if mine[0].get("manual_edit_status") != "review":
        raise SmokeRefusal("%s is not in admin review in the registry (it is %r)." % (chunk, mine[0].get("manual_edit_status")))
    for row in rows:
        row["processing_location"] = copy_folder
    os.makedirs(scratch_dir, exist_ok=True)
    with open(os.path.join(scratch_dir, "tcrmp_3d_registry.csv"), "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=header)
        writer.writeheader()
        writer.writerows(rows)
    return mine[0]


def scratch_row(scratch_dir, chunk):
    """The scratch registry's row of `chunk`, figure cells only."""
    with open(os.path.join(scratch_dir, "tcrmp_3d_registry.csv"), newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            if row["readable_id"] == chunk:
                return {k: row.get(k, "") for k in FIGURE_CELLS}
    return {}


# --- Metashape ------------------------------------------------------------------


def settings_path(work):
    """The settings file of the Metashape this tool starts, inside its own work folder."""
    return os.path.join(work, *SETTINGS_FILE)


def seed_settings(work):
    """Write the tool's own Metashape settings with gpu_mask 0, so no start can take a card."""
    path = settings_path(work)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(SETTINGS_SEED)


def check_settings(work):
    """Refuse unless the tool's own settings file still holds gpu_mask=0 (read again after the first Metashape run).

    Raises:
        SmokeRefusal: the file is missing, unreadable, or does not hold gpu_mask=0.
    """
    path = settings_path(work)
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        raise SmokeRefusal("The settings file %s cannot be read (%s), so the rebuild is not started." % (path, exc.strerror or exc))
    if GPU_OFF_LINE not in text:
        raise SmokeRefusal("%s does not hold %s, so the rebuild is not started." % (path, GPU_OFF_LINE))


def metashape_env(args, work):
    """The environment of every Metashape start: no card, no display, its own settings, the scratch registry."""
    env = {k: v for k, v in os.environ.items() if k != "DISPLAY"}
    env.update(CUDA_VISIBLE_DEVICES="", QT_QPA_PLATFORM="offscreen", XDG_CONFIG_HOME=os.path.join(work, "xdg", "config"),
               XDG_DATA_HOME=os.path.join(work, "xdg", "data"), VICARIUS_ROOT=args.vicarius_root,
               VICARIUS_3D_REGISTRY_ROOT=os.path.join(work, "registry"))
    return env


def run_metashape_process(metashape):
    """A function that runs `metashape -r <script> -platform offscreen <args>` and returns (exit code, console text).

    Metashape reads its own `-platform offscreen` only straight after the script name; after the script's
    arguments it would reach the script instead (the Voyager 2 export is started the same way).

    The process is started by this tool, waited for, and killed through its own handle if it overruns.
    """
    def run(label, script, script_args, env, work):
        runs = os.path.join(work, "runs")
        os.makedirs(runs, exist_ok=True)
        console = os.path.join(runs, label + ".console.log")
        timeout = REBUILD_TIMEOUT_S if label == "rebuild" else READ_TIMEOUT_S
        with open(console, "w", encoding="utf-8") as out:
            process = subprocess.Popen([metashape, "-r", script, "-platform", "offscreen", *map(str, script_args)],
                                       env=env, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                code = process.wait(timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(END_TIMEOUT_S)
                raise SmokeRefusal("%s did not end within %d s; see %s" % (label, timeout, console))
        with open(console, encoding="utf-8", errors="replace") as fh:
            return code, fh.read()
    return run


def read_chunks(deps, label, psx, env, work):
    """Read every chunk of the copy through read_chunks.py; returns the list of chunk dicts."""
    out = os.path.join(work, "chunks_%s.json" % label)
    code, _console = deps.metashape_fn("read_" + label, READ_SCRIPT, [psx, out], env, work)
    if code != 0 or not os.path.exists(out):
        raise SmokeRefusal("Reading the chunks (%s) failed with exit %s; see %s/runs." % (label, code, work))
    with open(out, encoding="utf-8") as fh:
        return json.load(fh)["chunks"]


def run_rebuild(deps, args, psx, folder, env, work):
    """Run the rebuild script on the copy up to the end of tie point filtering; returns (exit code, console, answer)."""
    answer_path = os.path.join(work, "rebuild_answer.json")
    script_args = [folder, "--psx", psx, "--chunk", args.chunk, "--start-stage", "filtering", "--stop-after",
                   "filtering", "--no-gap-fill", "--cpu-only", "--answer", answer_path, "--by", "LO"]
    code, console = deps.metashape_fn("rebuild", REBUILD_SCRIPT, script_args, env, work)
    answer = None
    if os.path.exists(answer_path):
        with open(answer_path, encoding="utf-8") as fh:
            answer = json.load(fh)
    return code, console, answer


# --- the claims -----------------------------------------------------------------


def bench_project_changed(bench_before, bench_after):
    """True when the bench project file's size or time differs between two listings (her open window saved)."""
    return bench_before["psx"] != bench_after["psx"]


def verdicts(chunk, before, after, code, console, answer, registry_before, registry_after,
             bench_before, bench_after):
    """Every claim of the smoke test as {sentence: bool}.

    The claim that the bench folder is as it was is left out when the bench project itself changed: an open
    window saving is not something this tool did, and it says nothing about the rebuild.
    """
    index = next(i for i, c in enumerate(before) if c["label"] == chunk)
    claims = {
        "the script exited 0 and answered partial": code == 0 and bool(answer) and answer.get("outcome") == "partial",
        "only the filtering stage ran": bool(answer) and answer.get("stages_run") == ["filtering"],
        "the console holds no depth map, mesh or texture step": not [w for w in FORBIDDEN_CONSOLE if w in console],
        "the chunk kept its key and place": len(after) == len(before) and after[index]["key"] == before[index]["key"]
                                             and after[index]["label"] == chunk,
        "the aligned photo count is the one the window saved": after[index]["aligned"] == before[index]["aligned"],
        "the scratch registry gained no figure": registry_before == registry_after,
    }
    if not bench_project_changed(bench_before, bench_after):
        claims["the bench folder is exactly as it was"] = bench_before == bench_after
    for i, (b, a) in enumerate(zip(before, after)):
        if i != index:
            claims["chunk %s is equal before and after" % b["label"]] = all(a[f] == b[f] for f in COMPARED)
    return claims


def cleanup(work, folder_name, deps_made):
    """Remove only what this tool made: the copy folder (its frames link first) and the scratch registry.

    Returns:
        GB removed.

    Raises:
        SmokeRefusal: `work` is a link, or something this tool did not make would be removed.
    """
    if os.path.islink(work):
        raise SmokeRefusal("The work folder %s is a link; nothing is removed." % work)
    removed = 0
    for name in deps_made:
        path = os.path.join(work, name)
        if not os.path.exists(path) and not os.path.islink(path):
            continue
        link = os.path.join(path, "frames")
        if os.path.islink(link):
            os.unlink(link)      # the frames belong to the bench; only the link is ours
        removed += tree_bytes(path)
        shutil.rmtree(path)
    return removed / GB


def run_smoke(args, deps, smoke_root=SMOKE_ROOT):
    """The whole smoke test; returns the summary dict (claims, timings, what was removed)."""
    bench, work = checked_arguments(args, smoke_root)
    check_library(args.vicarius_root)
    need = check_room(bench, args.psx, work, deps)
    folder_name = os.path.basename(bench)
    folder = os.path.join(work, folder_name)
    summary = {"started_at": now_ast(), "bench": bench, "psx": args.psx, "chunk": args.chunk, "work": work,
               "copy_gb": round(need / GB, 2), "claims": {}, "removed_gb": 0.0}
    bench_before = bench_listing(bench, args.psx, args.chunk)
    os.makedirs(work, exist_ok=True)
    made = [folder_name, "registry", "xdg"]
    try:
        scratch = os.path.join(work, "registry")
        seed_registry(args.live_registry, scratch, args.chunk, folder)
        summary["copy_attempts"] = copy_project(bench, args.psx, folder)
        link_frames(bench, folder)
        summary["locks_removed"] = remove_copied_locks(folder, args.psx)
        seed_settings(work)
        env = metashape_env(args, work)
        psx = os.path.join(folder, args.psx)
        before = read_chunks(deps, "before", psx, env, work)
        check_settings(work)
        reg_before = scratch_row(scratch, args.chunk)
        code, console, answer = run_rebuild(deps, args, psx, folder, env, work)
        after = read_chunks(deps, "after", psx, env, work)
        bench_after = bench_listing(bench, args.psx, args.chunk)
        summary["bench_changed"] = bench_project_changed(bench_before, bench_after)
        summary["claims"] = verdicts(args.chunk, before, after, code, console, answer, reg_before,
                                     scratch_row(scratch, args.chunk), bench_before, bench_after)
        summary["answer"] = answer
    finally:
        summary["removed_gb"] = round(cleanup(work, folder_name, made), 2)
        summary["finished_at"] = now_ast()
        summary["removed_checked"] = not any(os.path.exists(os.path.join(work, n)) for n in made)
    return summary


def write_summary(path, summary):
    """Write the summary JSON (the folder is made if needed)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=1, sort_keys=True)
        fh.write("\n")


def main(argv=None, deps=None, smoke_root=SMOKE_ROOT):
    """Run the smoke test; print each claim; return 0 only when every claim held and the copy is gone."""
    args = parse_args(sys.argv[1:] if argv is None else argv)
    deps = deps or Deps(free_bytes, available_memory_bytes, run_metashape_process(args.metashape))
    try:
        summary = run_smoke(args, deps, smoke_root)
    except SmokeRefusal as refusal:
        print("refused: %s" % refusal)
        return 2
    args.summary = args.summary or os.path.join(summary["work"], SUMMARY_NAME)
    write_summary(args.summary, summary)
    for sentence, held in sorted(summary["claims"].items()):
        print("%s  %s" % ("held  " if held else "FAILED", sentence))
    print("copy removed: %s (%.1f GB); summary: %s" % (summary["removed_checked"], summary["removed_gb"], args.summary))
    if summary.get("bench_changed"):
        print("%s." % BENCH_CHANGED_SENTENCE)
        return EXIT_BENCH_CHANGED if all(summary["claims"].values()) else 1
    return 0 if summary["claims"] and all(summary["claims"].values()) and summary["removed_checked"] else 1


if __name__ == "__main__":
    sys.exit(main())

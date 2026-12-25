#!/usr/bin/env python3
"""
Module:  tests/headless/test_rebuild_real.py
Purpose: Run the rebuild script (src/rebuild_timepoint.py) in a real Metashape on a small scratch
         project, from the filtering stage through every stage, and prove that it replaces the
         middle timepoint in place: the same three chunks in the same order with the same keys, the
         two outer chunks' content (faces, transform, region, markers, scale bars) equal before and
         after, the middle chunk holding one model with a texture, one elevation model and no depth
         maps, and the scratch registry holding the new figures with its psx_file cell unchanged. It
         also prints whether the files of the untouched chunks changed on disk (sizes and times),
         which answers the manual edit comparison's open question.
Inputs:  VOYAGER1_REBUILD_REAL=1 to run at all (skipped otherwise);
         REBUILD_REAL_FRAMES, a folder of 40 to 80 quarter size jpg photos;
         REBUILD_REAL_WORK for the scratch folder (default: a new dated folder in the module's
         scratch home /mnt/rip/vicarius_scratch/3D_phase_1); METASHAPE_PATH for the binary;
         REBUILD_REAL_VICARIUS_ROOT for a VICARIUS root whose registry library has
         record_timepoint_rebuild (default: /mnt/rip/vicarius_drive/vicarius; the library is only
         imported, the registry root is the scratch one);
         REBUILD_REAL_BESIDE_A_BUILD=1 to run beside a live Voyager run or another Metashape;
         REBUILD_REAL_MEMORY_FLOOR_GB for the rebuild launcher's memory floor (default 60);
         REBUILD_REAL_USE_CARDS=1 to use the graphics cards the way manual edit does (see below);
         REBUILD_REAL_BY for the initials the claim carries (default LO).
Outputs: unittest results; every start's GPU and memory reading in <work>/starts.log; each
         Metashape's console in <work>/runs; the answer file <work>/rebuild_answer.json; the
         rebuild's graphics-card samples (every 10 s) in <work>/gpu_samples.log, its priority
         in <work>/priority.json and, with cards, every claim and release in <work>/claims.log. The scratch folder is removed at the end unless
         REBUILD_REAL_WORK names it.

Every Metashape here starts only after the GPU right-of-way reading. Without
REBUILD_REAL_BESIDE_A_BUILD=1 it never starts while a Voyager run or another Metashape (not started
by this test) is live; with it the reading is still taken and logged but the live run does not stop
the test.

Without REBUILD_REAL_USE_CARDS=1 every Metashape runs on the processor only (CUDA_VISIBLE_DEVICES
empty, gpu_mask 0) and the rebuild starts with --cpu-only --give-way --memory-floor-gb.

With REBUILD_REAL_USE_CARDS=1 every Metashape this check starts (the scratch maker, the readers, the
rebuild) first asks the platform's claim gate (manualedit/gpu_gate.py of the live manual edit clone,
read only) for the editor tier exactly as a manual edit window does, starts with the card pin the
gate's answer names, holds the claim while it runs and releases it after. The claim names this
check's own process, an ancestor of every Metashape it starts, which is how the desktop's watcher
attributes a card holder to a claim. A refused or waiting gate fails the check with its sentence and
starts nothing. The rebuild starts without --cpu-only, with --give-way --memory-floor-gb, and every
pid nvidia-smi lists for its tree must be covered by the claim.

Every Metashape runs offscreen at oom_score_adj 1000 and a normal processor share, with its own
XDG_CONFIG_HOME and XDG_DATA_HOME, and never on a live, bench, Workbench or network path. Only a
process this test started is ever ended by it, through its own handle. The registry is a scratch
registry root.

Run it from the clone root; tests/headless/README.md has the full command.
"""
import contextlib
import datetime
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = pathlib.Path(__file__).resolve().parent
CLONE = HERE.parent.parent
TESTS = HERE.parent
sys.path.insert(0, str(TESTS))
sys.path.insert(0, str(HERE))

import real_gpu  # noqa: E402
from make_scratch_frames import REFUSED_ROOTS  # noqa: E402

ENABLE_ENV = "VOYAGER1_REBUILD_REAL"
FRAMES_ENV = "REBUILD_REAL_FRAMES"
WORK_ENV = "REBUILD_REAL_WORK"
VICARIUS_ROOT_ENV = "REBUILD_REAL_VICARIUS_ROOT"
DEFAULT_ROOT = "/mnt/rip/vicarius_drive/vicarius"
BESIDE_ENV = "REBUILD_REAL_BESIDE_A_BUILD"
FLOOR_ENV = "REBUILD_REAL_MEMORY_FLOOR_GB"
USE_CARDS_ENV = "REBUILD_REAL_USE_CARDS"
BY_ENV = "REBUILD_REAL_BY"
DEFAULT_BY = "LO"
CLAIM_JOB_ID = "rebuild-real"
DEFAULT_FLOOR_GB = "60"
SAMPLE_INTERVAL_S = 10
FIND_INTERVAL_S = 1
GIVE_WAY_OOM = 1000
NVIDIA_PIDS = ["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader"]
# The module's scratch home; a default work folder in it is named YYYYMMDD-rebuild-real-<random>.
SCRATCH_PARENT = "/mnt/rip/vicarius_scratch/3D_phase_1"
SCRATCH_PREFIX = "-rebuild-real-"
AST = datetime.timezone(datetime.timedelta(hours=-4))
METASHAPE_DEFAULT = "/home/bizon/applications/metashape-pro_2_2_2_amd64/metashape-pro/metashape"
NETWORK_FS = ("nfs", "nfs4", "cifs", "smb", "smb2", "smb3", "fuse.sshfs", "fuse.cifs", "ceph")
LABELS = ("TST_T1_2023ann", "TST_T1_2024ann", "TST_T1_2025ann")
MIDDLE = LABELS[1]
FOLDER_NAME = "TST_T1_3D"
PSX_NAME = "TST_T1_2023_2025.psx"
MAKE_TIMEOUT_S = 3600
READ_TIMEOUT_S = 600
REBUILD_TIMEOUT_S = 4 * 3600
END_TIMEOUT_S = 10
LAUNCHER_END_S = 40
NVIDIA_APPS = ["nvidia-smi", "--query-compute-apps=pid,gpu_uuid,used_memory", "--format=csv,noheader"]
LIVE_PATTERN = "metashape|run_phase1"
COMPARED = ("key", "label", "cameras", "aligned", "faces", "models", "textures", "transform", "region",
            "markers", "scale_bars")
NEW_FIGURE_CELLS = ("tie_points", "faces_full", "faces_delivery", "texture_pages", "dem_mm_per_pix",
                    "scale_status", "scale_bars", "scale_type")


def fs_type(path):
    """The file system type name of the folder holding `path` (stat -f), or "" when unknown."""
    done = subprocess.run(["stat", "-f", "-c", "%T", str(path)], capture_output=True, text=True)
    return done.stdout.strip()


def nice_and_oom(pid):
    """(nice value, oom_score_adj) of process `pid` read from /proc, or None when it is gone."""
    try:
        with open("/proc/%d/stat" % pid) as fh:
            nice = int(fh.read().rsplit(")", 1)[1].split()[16])
        with open("/proc/%d/oom_score_adj" % pid) as fh:
            return nice, int(fh.read())
    except (OSError, ValueError, IndexError):
        return None


def descendants(root_pid):
    """The pids of every process below `root_pid` (children, their children, and so on)."""
    parents = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % name) as fh:
                parents[int(name)] = int(fh.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
    found, frontier = set(), {root_pid}
    while frontier:
        frontier = {pid for pid, ppid in parents.items() if ppid in frontier and pid not in found}
        found |= frontier
    return found


def memory_available_gb():
    """MemAvailable from /proc/meminfo in GiB, or None."""
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return round(int(line.split()[1]) / 1048576, 1)
    except (OSError, ValueError, IndexError):
        pass
    return None


def give_way_in_child():
    """Between fork and exec: oom_score_adj 1000 for a Metashape this test starts (a normal processor share)."""
    with open("/proc/self/oom_score_adj", "w") as fh:
        fh.write(str(GIVE_WAY_OOM))


class RebuildWatch(threading.Thread):
    """While the rebuild runs: record its Metashape's priority and sample the cards every SAMPLE_INTERVAL_S.

    Without a claim pid any pid nvidia-smi lists for the rebuild's tree is a violation. With one, a listed
    pid is a violation only when the claim does not cover it (real_gpu.claim_covers).
    """

    def __init__(self, launcher_pid, work, claim_pid=None):
        """Watch the process tree below `launcher_pid`, writing into folder `work`; `claim_pid` is the claim's pid."""
        super().__init__(daemon=True)
        self.launcher_pid, self.work, self.claim_pid = launcher_pid, pathlib.Path(work), claim_pid
        self.stop_event, self.priority, self.violations, self.samples = threading.Event(), None, [], 0
        self.held = set()

    def metashape_pid(self):
        """The pid of the rebuild's Metashape (a descendant whose command is named metashape), or None."""
        for pid in sorted(descendants(self.launcher_pid)):
            try:
                with open("/proc/%d/cmdline" % pid, "rb") as fh:
                    first = fh.read().split(b"\0")[0].decode(errors="replace")
            except OSError:
                continue
            if os.path.basename(first).lower().startswith("metashape"):
                return pid
        return None

    def sample(self):
        """One card sample: the pids nvidia-smi lists against the launcher's descendants; log it."""
        done = subprocess.run(NVIDIA_PIDS, capture_output=True, text=True, timeout=30)
        listed = {int(x) for x in done.stdout.split() if x.strip().isdigit()}
        mine = descendants(self.launcher_pid) | {self.launcher_pid}
        held = sorted(listed & mine)
        self.held.update(held)
        if self.claim_pid is None:
            clash, depths = held, {}
        else:
            depths = {p: real_gpu.claim_covers(p, self.claim_pid, real_gpu.parent_pid) for p in held}
            clash = [p for p in held if depths[p] is None]
        if clash:
            self.violations.append(clash)
        self.samples += 1
        with open(self.work / "gpu_samples.log", "a", encoding="utf-8") as log:
            log.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "listed": sorted(listed),
                                  "rebuild_pids": sorted(mine), "held": held, "claim_pid": self.claim_pid,
                                  "claim_depth": {str(k): v for k, v in depths.items()}, "clash": clash,
                                  "rc": done.returncode}) + "\n")

    def run(self):
        """Find the Metashape and read its priorities once, then sample the cards until stopped."""
        while not self.stop_event.is_set():
            pid = self.metashape_pid() if self.priority is None else None
            if pid is not None:
                values = nice_and_oom(pid)
                if values:
                    self.priority = {"pid": pid, "nice": values[0], "oom_score_adj": values[1]}
                    (self.work / "priority.json").write_text(json.dumps(self.priority), encoding="utf-8")
            try:
                self.sample()
            except (OSError, subprocess.SubprocessError) as exc:
                with open(self.work / "gpu_samples.log", "a", encoding="utf-8") as log:
                    log.write(json.dumps({"error": str(exc)}) + "\n")
            self.stop_event.wait(FIND_INTERVAL_S if self.priority is None else SAMPLE_INTERVAL_S)


def files_listing(folder):
    """{relative path: (size, mtime_ns)} of every file under `folder`."""
    listing = {}
    for root, _dirs, names in os.walk(folder):
        for name in names:
            path = os.path.join(root, name)
            stat = os.stat(path)
            listing[os.path.relpath(path, folder)] = (stat.st_size, stat.st_mtime_ns)
    return listing


@unittest.skipUnless(os.environ.get(ENABLE_ENV) == "1", "set %s=1 to start a real Metashape" % ENABLE_ENV)
class RebuildRealRun(unittest.TestCase):
    """The rebuild script in a real offscreen Metashape on a scratch project."""

    @classmethod
    def setUpClass(cls):
        """Check every guard, make the scratch project, read it, seed the scratch registry, run, read again."""
        named = os.environ.get(WORK_ENV)
        cls.keep = bool(named)
        if not named:
            prefix = datetime.datetime.now(AST).strftime("%Y%m%d") + SCRATCH_PREFIX
            named = tempfile.mkdtemp(prefix=prefix, dir=cls._scratch_parent())
        cls.work = pathlib.Path(named)
        cls.work.mkdir(parents=True, exist_ok=True)
        cls.started = []
        cls.metashape = os.environ.get("METASHAPE_PATH", METASHAPE_DEFAULT)
        cls.frames = pathlib.Path(os.environ.get(FRAMES_ENV, ""))
        cls.root = pathlib.Path(os.environ.get(VICARIUS_ROOT_ENV, DEFAULT_ROOT))
        cls.beside = os.environ.get(BESIDE_ENV) == "1"
        cls.use_cards = os.environ.get(USE_CARDS_ENV) == "1"
        cls.by = os.environ.get(BY_ENV, DEFAULT_BY)
        # The scratch registry root is set before anything imports the registry library: loading the
        # manual edit gate imports it, and registry.py reads its root once, at import.
        os.environ["VICARIUS_3D_REGISTRY_ROOT"] = str(cls.work / "registry")
        cls.gate = real_gpu.load_gate() if cls.use_cards else None
        cls.watch = None
        cls.guard()
        cls.live_registry_before = cls.live_registry_listing()
        cls.project = cls.work / FOLDER_NAME
        cls.psx = cls.project / PSX_NAME
        cls.run_make()
        cls.before = cls.read_chunks("before")
        cls.listing_before = files_listing(str(cls.psx.with_suffix(".files")))
        cls.seed_registry()
        cls.exit_code = cls.run_rebuild()
        cls.live_registry_after = cls.live_registry_listing()
        cls.after = cls.read_chunks("after")
        cls.listing_after = files_listing(str(cls.psx.with_suffix(".files")))

    @classmethod
    def tearDownClass(cls):
        """End anything this test started that still runs (by its own handle) and remove the scratch folder."""
        if cls.watch is not None:
            cls.watch.stop_event.set()
        for process in cls.started:
            if process.poll() is None:
                process.terminate()          # a launcher ends its own Metashape group on SIGTERM
                try:
                    process.wait(LAUNCHER_END_S)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(END_TIMEOUT_S)
        if not cls.keep:
            shutil.rmtree(cls.work, ignore_errors=True)
            print("scratch folder removed: %s (exists: %s)" % (cls.work, cls.work.exists()))

    @staticmethod
    def _scratch_parent():
        """The module's scratch home, which drive_layout.py new-scratch makes; this test never makes it."""
        if not os.path.isdir(SCRATCH_PARENT):
            raise RuntimeError("%s is missing; make a scratch item for 3D_phase_1 with drive_layout.py "
                               "new-scratch, or set %s" % (SCRATCH_PARENT, WORK_ENV))
        return SCRATCH_PARENT

    # -- guards and starting Metashape ---------------------------------------------

    @classmethod
    def guard(cls):
        """Refuse a work folder on a live, bench, Workbench or network path, a missing input, or (unless beside a build) a live run."""
        work = str(cls.work.resolve())
        if work.startswith(REFUSED_ROOTS) or fs_type(work) in NETWORK_FS:
            raise RuntimeError("%s is a live, bench, Workbench or network path; the real run is scratch only" % work)
        if not cls.frames.is_dir():
            raise RuntimeError("set %s to a folder of 40 to 80 quarter size jpg photos" % FRAMES_ENV)
        if not os.access(cls.metashape, os.X_OK):
            raise RuntimeError("no Metashape at %s; set METASHAPE_PATH" % cls.metashape)
        lib = cls.root / "_METADATA" / "3d" / "registry.py"
        if "def record_timepoint_rebuild" not in lib.read_text(encoding="utf-8"):
            raise RuntimeError("%s has no record_timepoint_rebuild; set %s to a root that has" % (lib, VICARIUS_ROOT_ENV))
        cls.reading("guard")

    @classmethod
    def live_processes(cls):
        """Lines of pgrep for Metashape or Voyager 1 runs this test did not start."""
        done = subprocess.run(["pgrep", "-af", LIVE_PATTERN], capture_output=True, text=True)
        mine = {str(p.pid) for p in cls.started} | {str(os.getpid())}
        return [line for line in done.stdout.splitlines()
                if line.split(" ", 1)[0] not in mine and str(cls.work) not in line]

    @classmethod
    def reading(cls, label):
        """Write the GPU and memory reading for one start; refuse a live run that is not ours unless beside a build."""
        apps = subprocess.run(NVIDIA_APPS, capture_output=True, text=True, timeout=30).stdout.strip().splitlines()
        live = cls.live_processes()
        with open(cls.work / "starts.log", "a", encoding="utf-8") as log:
            log.write(json.dumps({"label": label, "compute_apps": apps, "live": live,
                                  "beside_a_build": cls.beside, "mem_available_gb": memory_available_gb()}) + "\n")
        if live and not cls.beside:
            raise RuntimeError("a Metashape or Voyager 1 run is live (%s); this test stands aside" % live[0][:120])

    @classmethod
    def environment(cls, extra=None):
        """The environment of every start: no display, its own settings folders, the scratch registry, and
        no card unless REBUILD_REAL_USE_CARDS=1 (then the card pin the claim's answer names is in `extra`)."""
        env = {k: v for k, v in os.environ.items() if k != "DISPLAY"}
        if not cls.use_cards:
            env["CUDA_VISIBLE_DEVICES"] = ""
        env.update(QT_QPA_PLATFORM="offscreen", XDG_CONFIG_HOME=str(cls.work / "xdg" / "config"),
                   XDG_DATA_HOME=str(cls.work / "xdg" / "data"), VICARIUS_ROOT=str(cls.root),
                   VICARIUS_3D_REGISTRY_ROOT=str(cls.work / "registry"))
        env.update(extra or {})
        return env

    @classmethod
    def claim_log(cls, line):
        """Append one claim or release line to <work>/claims.log."""
        with open(cls.work / "claims.log", "a", encoding="utf-8") as log:
            log.write(line + "\n")

    @classmethod
    def claim(cls, label):
        """The editor tier claim for one start (a context manager), or a no-op without REBUILD_REAL_USE_CARDS=1.

        Raises (on entry):
            real_gpu.ClaimRefused: the gate or the claims table said no; nothing has been started.
        """
        if not cls.use_cards:
            return contextlib.nullcontext(None)
        return real_gpu.CardClaim(cls.gate, CLAIM_JOB_ID, PSX_NAME, "scratch check: " + label, cls.by,
                                  str(cls.work), log=cls.claim_log)

    @classmethod
    def run_command(cls, label, command, timeout, extra_env=None, watch=False):
        """Start one process after the reading and, with cards, under the editor claim; wait; return its exit code."""
        cls.reading(label)
        with cls.claim(label) as held:
            env = dict(held.env) if held else {}
            env.update(extra_env or {})
            return cls.run_started(label, command, timeout, env, watch, held.pid if held else None)

    @classmethod
    def run_started(cls, label, command, timeout, extra_env, watch, claim_pid):
        """Start one process at oom_score_adj 1000, wait for it, return its exit code (the claim is held by the caller)."""
        runs = cls.work / "runs"
        runs.mkdir(exist_ok=True)
        with open(runs / (label + ".console.log"), "w", encoding="utf-8") as console:
            process = subprocess.Popen(command, env=cls.environment(extra_env), stdout=console,
                                       stderr=subprocess.STDOUT, start_new_session=True,
                                       preexec_fn=give_way_in_child)
            cls.started.append(process)
            if watch:
                cls.watch = RebuildWatch(process.pid, cls.work, claim_pid)
                cls.watch.start()
            try:
                return process.wait(timeout)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(LAUNCHER_END_S)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(END_TIMEOUT_S)
                raise RuntimeError("%s did not end within %d s; see %s" % (label, timeout, runs))
            finally:
                if cls.watch is not None:
                    cls.watch.stop_event.set()
                    cls.watch.join(60)

    @classmethod
    def run_metashape(cls, label, arguments, timeout):
        """Start one Metashape (scratch maker or reader), wait for it, return its exit code."""
        return cls.run_command(label, [cls.metashape, *map(str, arguments), "-platform", "offscreen"], timeout)

    @classmethod
    def live_registry_listing(cls):
        """{file name: lines naming a scratch label} in the live registry library folder's data files.

        A Voyager build running beside the check writes these files too, so their sizes and times change; only
        a line naming one of the check's own labels would be this check's write.
        """
        folder = cls.root / "_METADATA" / "3d"
        listing = {}
        for path in sorted(folder.glob("*.csv")):
            with open(path, encoding="utf-8", errors="replace") as fh:
                listing[path.name] = [line for line in fh if any(label in line for label in LABELS)]
        return listing

    @classmethod
    def run_make(cls):
        """Make the scratch project."""
        code = cls.run_metashape("make", ["-r", HERE / "make_rebuild_scratch.py", cls.work, cls.frames],
                                 MAKE_TIMEOUT_S)
        if code != 0 or not cls.psx.exists():
            raise RuntimeError("the scratch project was not made (exit %s); see %s/runs" % (code, cls.work))
        own = cls.work / "xdg" / "config" / "Agisoft" / "Metashape Pro.conf"
        text = own.read_text(errors="replace") if own.is_file() else ""
        if not cls.use_cards and "gpu_mask=0" not in text:
            raise RuntimeError("%s does not hold gpu_mask=0, so the rebuild is not started" % own)

    @classmethod
    def read_chunks(cls, label):
        """What every chunk of the project holds, read by a real Metashape."""
        out = cls.work / ("chunks_%s.json" % label)
        code = cls.run_metashape("read_" + label, ["-r", HERE / "read_chunks.py", cls.psx, out], READ_TIMEOUT_S)
        if code != 0 or not out.exists():
            raise RuntimeError("reading the chunks failed (exit %s); see %s/runs" % (code, cls.work))
        return json.loads(out.read_text(encoding="utf-8"))["chunks"]

    @classmethod
    def seed_registry(cls):
        """Three rows in review in a scratch registry root, their processing location the scratch folder."""
        scratch_root = (cls.work / "registry").resolve()
        os.environ["VICARIUS_3D_REGISTRY_ROOT"] = str(scratch_root)
        sys.path.insert(0, str(cls.root / "_METADATA" / "3d"))
        import importlib
        import registry
        registry = importlib.reload(registry)
        if pathlib.Path(registry.ROOT).resolve() != scratch_root:
            raise RuntimeError("the registry library points at %s, not the scratch root %s, so nothing is "
                               "seeded" % (registry.ROOT, scratch_root))
        from status_seed import seed_status
        cls.registry = registry
        for label in LABELS:
            site, transect, year, token = "TST", "T1", label.split("_")[2][:4], "ann"
            registry.upsert(label, {"site": site, "transect": transect, "year": year, "season_token": token,
                                    "process": "true", "original_videos": "TCRMP%s0101_3D_TST_T1.MOV" % year,
                                    "processing_location": str(cls.project), "psx_file": str(cls.psx),
                                    "step1_status": "complete", "scale_status": "PASS", "scale_error_mm": "1.0",
                                    "scale_bars": "2", "faces_full": "5000"}, "seed")
            seed_status(registry, label, "review")

    @classmethod
    def run_rebuild(cls):
        """The rebuild through src/run_rebuild.py, as manual edit starts it, from filtering through every stage."""
        answer = cls.work / "rebuild_answer.json"
        tmp = cls.work / "tmp"
        floor = os.environ.get(FLOOR_ENV, DEFAULT_FLOOR_GB)
        command = ["/usr/bin/python3", CLONE / "src" / "run_rebuild.py", cls.project, "--psx", cls.psx,
                   "--chunk", MIDDLE, "--start-stage", "filtering", "--answer", answer, "--by", cls.by]
        command += [] if cls.use_cards else ["--cpu-only"]
        command += ["--give-way", "--memory-floor-gb", floor]
        extra = {"METASHAPE_PATH": cls.metashape, "TMPDIR": str(tmp)}
        return cls.run_command("rebuild", [str(c) for c in command], REBUILD_TIMEOUT_S, extra, watch=True)

    # -- the claims ---------------------------------------------------------------

    def answer(self):
        """The script's answer file."""
        return json.loads((self.work / "rebuild_answer.json").read_text(encoding="utf-8"))

    def test_the_script_rebuilt_the_middle_timepoint(self):
        self.assertEqual(self.exit_code, 0, self.answer())
        self.assertEqual(self.answer()["outcome"], "rebuilt")

    def test_the_rebuild_never_held_a_graphics_card_on_the_processor_run(self):
        """Without cards, nvidia-smi never listed the rebuild's Metashape or any descendant of its launcher."""
        if self.use_cards:
            self.skipTest("cards were asked for; see the claim test")
        self.assertIsNotNone(self.watch, "the rebuild was not watched")
        self.assertGreaterEqual(self.watch.samples, 1)
        self.assertEqual(self.watch.violations, [])

    def test_every_card_holder_of_the_rebuild_is_covered_by_the_claim(self):
        """With cards, every pid nvidia-smi lists for the rebuild's tree sits below this check's claim pid."""
        if not self.use_cards:
            self.skipTest("set %s=1 to use the cards" % USE_CARDS_ENV)
        self.assertIsNotNone(self.watch, "the rebuild was not watched")
        self.assertGreaterEqual(self.watch.samples, 1)
        self.assertEqual(self.watch.violations, [], "a card holder of the rebuild was not covered by the claim")
        print("\nrebuild pids that held a card (all covered by the claim): %s; samples %d"
              % (sorted(self.watch.held), self.watch.samples))

    def test_the_claims_were_granted_and_released(self):
        """Every claim line has a matching release line, so the batch never saw a claim left behind."""
        if not self.use_cards:
            self.skipTest("set %s=1 to use the cards" % USE_CARDS_ENV)
        lines = (self.work / "claims.log").read_text(encoding="utf-8").splitlines()
        claims = [x for x in lines if x.startswith("claim for")]
        releases = [x for x in lines if x.startswith("release for")]
        self.assertEqual(len(claims), len(releases))
        self.assertGreaterEqual(len(claims), 4)    # make, read_before, rebuild, read_after
        self.assertTrue(all("'released': True" in x or "'absent': True" in x for x in releases), releases)

    def test_the_rebuilds_metashape_ran_at_oom_1000(self):
        priority = self.watch.priority if self.watch else None
        self.assertIsNotNone(priority, "the rebuild's Metashape was never seen running")
        self.assertEqual(priority["oom_score_adj"], GIVE_WAY_OOM)

    def test_the_registry_was_the_scratch_one_and_the_live_one_did_not_change(self):
        self.assertEqual(os.path.realpath(self.registry.ROOT), os.path.realpath(self.work / "registry"))
        self.assertEqual(self.live_registry_after, self.live_registry_before)
        self.assertTrue((self.work / "registry").is_dir())

    def test_three_chunks_with_the_same_keys_in_the_same_order(self):
        self.assertEqual([(c["key"], c["label"]) for c in self.after], [(c["key"], c["label"]) for c in self.before])
        self.assertEqual(len(self.after), 3)

    def test_the_outer_chunks_are_equal_before_and_after(self):
        for index in (0, 2):
            for field in COMPARED:
                with self.subTest(chunk=self.before[index]["label"], field=field):
                    self.assertEqual(self.after[index][field], self.before[index][field])

    def test_the_middle_chunk_holds_one_model_one_elevation_model_and_no_depth_maps(self):
        middle = self.after[1]
        self.assertEqual(middle["label"], MIDDLE)
        self.assertEqual(middle["models"], 1)
        self.assertGreaterEqual(middle["textures"], 1)
        self.assertTrue(middle["elevation"])
        self.assertFalse(middle["depth_maps"])

    def test_the_scratch_registry_holds_the_new_figures_and_the_same_psx_file(self):
        row = self.registry.get(MIDDLE)
        for cell in NEW_FIGURE_CELLS:
            self.assertNotEqual(str(row[cell]).strip(), "", cell)
        self.assertEqual(row["psx_file"], str(self.psx))
        self.assertEqual(row["step1_status"], "complete")
        self.assertEqual(row["manual_edit_status"], "review")
        self.assertEqual(row["processing_location"], str(self.project))

    def test_report_which_project_files_of_the_untouched_chunks_changed(self):
        """Print, for the manual edit comparison's open question, which files under .files changed."""
        before, after = self.listing_before, self.listing_after
        changed = sorted(p for p in before if p in after and before[p] != after[p])
        removed = sorted(p for p in before if p not in after)
        added = sorted(p for p in after if p not in before)
        outer = [c["key"] for c in (self.before[0], self.before[2])]
        print("\n.files entries: %d before, %d after; changed %d, removed %d, added %d"
              % (len(before), len(after), len(changed), len(removed), len(added)))
        for name in changed[:40]:
            print("  changed:", name, before[name], "->", after[name])
        print("outer chunk keys (compare with the folder names above):", outer)
        self.assertTrue(after)


if __name__ == "__main__":
    unittest.main()

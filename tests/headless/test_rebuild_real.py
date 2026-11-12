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
         REBUILD_REAL_WORK for the scratch folder (default: a new folder under
         /mnt/rip/chain_build/rebuild-20261112/scratch); METASHAPE_PATH for the binary;
         REBUILD_REAL_VICARIUS_ROOT for a VICARIUS root whose registry library has
         record_timepoint_rebuild (default: the build root's harness worktree).
Outputs: unittest results; every start's GPU reading in <work>/starts.log; each Metashape's console
         in <work>/runs; the answer file <work>/rebuild_answer.json. The scratch folder is removed
         at the end unless REBUILD_REAL_WORK names it.

Every Metashape here starts only after the GPU right-of-way reading, and never while a Voyager run
or another Metashape (not started by this test) is live. It runs on the processor only
(CUDA_VISIBLE_DEVICES empty, gpu_mask 0, --cpu-only), offscreen, with its own XDG_CONFIG_HOME and
XDG_DATA_HOME, and never on a live, bench, Workbench or network path. Only a process this test
started is ever ended by it, through its own handle. The registry is a scratch registry root.

Run it from the clone root (the lead runs it after the GPU reading):
    VOYAGER1_REBUILD_REAL=1 REBUILD_REAL_FRAMES=/path/to/frames /usr/bin/python3 tests/headless/test_rebuild_real.py
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = pathlib.Path(__file__).resolve().parent
CLONE = HERE.parent.parent
TESTS = HERE.parent
sys.path.insert(0, str(TESTS))

ENABLE_ENV = "VOYAGER1_REBUILD_REAL"
FRAMES_ENV = "REBUILD_REAL_FRAMES"
WORK_ENV = "REBUILD_REAL_WORK"
VICARIUS_ROOT_ENV = "REBUILD_REAL_VICARIUS_ROOT"
DEFAULT_ROOT = "/mnt/rip/chain_build/rebuild-20261112/harness/vicarius"
SCRATCH_PARENT = "/mnt/rip/chain_build/rebuild-20261112/scratch"
METASHAPE_DEFAULT = "/home/bizon/applications/metashape-pro_2_2_2_amd64/metashape-pro/metashape"
REFUSED_ROOTS = ("/mnt/rip/driver_staging", "/mnt/rip/vicarius_drive", "/mnt/tear", "/volume")
NETWORK_FS = ("nfs", "nfs4", "cifs", "smb", "smb2", "smb3", "fuse.sshfs", "fuse.cifs", "ceph")
LABELS = ("TST_T1_2023ann", "TST_T1_2024ann", "TST_T1_2025ann")
MIDDLE = LABELS[1]
FOLDER_NAME = "TST_T1_3D"
PSX_NAME = "TST_T1_2023_2025.psx"
MAKE_TIMEOUT_S = 3600
READ_TIMEOUT_S = 600
REBUILD_TIMEOUT_S = 4 * 3600
END_TIMEOUT_S = 10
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
        cls.work = pathlib.Path(named or tempfile.mkdtemp(prefix="real_", dir=cls._scratch_parent()))
        cls.work.mkdir(parents=True, exist_ok=True)
        cls.started = []
        cls.metashape = os.environ.get("METASHAPE_PATH", METASHAPE_DEFAULT)
        cls.frames = pathlib.Path(os.environ.get(FRAMES_ENV, ""))
        cls.root = pathlib.Path(os.environ.get(VICARIUS_ROOT_ENV, DEFAULT_ROOT))
        cls.guard()
        cls.project = cls.work / FOLDER_NAME
        cls.psx = cls.project / PSX_NAME
        cls.run_make()
        cls.before = cls.read_chunks("before")
        cls.listing_before = files_listing(str(cls.psx.with_suffix(".files")))
        cls.seed_registry()
        cls.exit_code = cls.run_rebuild()
        cls.after = cls.read_chunks("after")
        cls.listing_after = files_listing(str(cls.psx.with_suffix(".files")))

    @classmethod
    def tearDownClass(cls):
        """End anything this test started that still runs (by its own handle) and remove the scratch folder."""
        for process in cls.started:
            if process.poll() is None:
                process.kill()
                process.wait(END_TIMEOUT_S)
        if not cls.keep:
            shutil.rmtree(cls.work, ignore_errors=True)
            print("scratch folder removed: %s (exists: %s)" % (cls.work, cls.work.exists()))

    @staticmethod
    def _scratch_parent():
        os.makedirs(SCRATCH_PARENT, exist_ok=True)
        return SCRATCH_PARENT

    # -- guards and starting Metashape ---------------------------------------------

    @classmethod
    def guard(cls):
        """Refuse a work folder on a live, bench, Workbench or network path, a missing input, or a live run."""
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
        """Write the GPU right-of-way reading for one start; refuse when a run that is not ours is live."""
        apps = subprocess.run(NVIDIA_APPS, capture_output=True, text=True, timeout=30).stdout.strip().splitlines()
        live = cls.live_processes()
        with open(cls.work / "starts.log", "a", encoding="utf-8") as log:
            log.write(json.dumps({"label": label, "compute_apps": apps, "live": live}) + "\n")
        if live:
            raise RuntimeError("a Metashape or Voyager 1 run is live (%s); this test stands aside" % live[0][:120])

    @classmethod
    def environment(cls, extra=None):
        """The environment of every start: no card, no display, its own settings folders, the scratch registry."""
        env = {k: v for k, v in os.environ.items() if k != "DISPLAY"}
        env.update(CUDA_VISIBLE_DEVICES="", XDG_CONFIG_HOME=str(cls.work / "xdg" / "config"),
                   XDG_DATA_HOME=str(cls.work / "xdg" / "data"), VICARIUS_ROOT=str(cls.root),
                   VICARIUS_3D_REGISTRY_ROOT=str(cls.work / "registry"))
        env.update(extra or {})
        return env

    @classmethod
    def run_metashape(cls, label, arguments, timeout):
        """Start one Metashape after the reading, wait for it, return its exit code."""
        cls.reading(label)
        runs = cls.work / "runs"
        runs.mkdir(exist_ok=True)
        with open(runs / (label + ".console.log"), "w", encoding="utf-8") as console:
            process = subprocess.Popen([cls.metashape, *map(str, arguments), "-platform", "offscreen"],
                                       env=cls.environment(), stdout=console, stderr=subprocess.STDOUT,
                                       start_new_session=True)
            cls.started.append(process)
            try:
                return process.wait(timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(END_TIMEOUT_S)
                raise RuntimeError("%s did not end within %d s; see %s" % (label, timeout, runs))

    @classmethod
    def run_make(cls):
        """Make the scratch project."""
        code = cls.run_metashape("make", ["-r", HERE / "make_rebuild_scratch.py", cls.work, cls.frames],
                                 MAKE_TIMEOUT_S)
        if code != 0 or not cls.psx.exists():
            raise RuntimeError("the scratch project was not made (exit %s); see %s/runs" % (code, cls.work))
        own = cls.work / "xdg" / "config" / "Agisoft" / "Metashape Pro.conf"
        text = own.read_text(errors="replace") if own.is_file() else ""
        if "gpu_mask=0" not in text:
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
        os.environ["VICARIUS_3D_REGISTRY_ROOT"] = str(cls.work / "registry")
        sys.path.insert(0, str(cls.root / "_METADATA" / "3d"))
        import registry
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
        """The rebuild script on the middle chunk from filtering, through every stage, on the processor."""
        answer = cls.work / "rebuild_answer.json"
        arguments = ["-r", CLONE / "src" / "rebuild_timepoint.py", cls.project, "--psx", cls.psx, "--chunk", MIDDLE,
                     "--start-stage", "filtering", "--answer", answer, "--by", "LO", "--cpu-only"]
        return cls.run_metashape("rebuild", arguments, REBUILD_TIMEOUT_S)

    # -- the claims ---------------------------------------------------------------

    def answer(self):
        """The script's answer file."""
        return json.loads((self.work / "rebuild_answer.json").read_text(encoding="utf-8"))

    def test_the_script_rebuilt_the_middle_timepoint(self):
        self.assertEqual(self.exit_code, 0, self.answer())
        self.assertEqual(self.answer()["outcome"], "rebuilt")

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

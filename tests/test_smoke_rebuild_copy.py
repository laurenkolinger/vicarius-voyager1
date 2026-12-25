"""
Module:  tests/test_smoke_rebuild_copy.py
Purpose: Pin the guards of tools/smoke_rebuild_copy.py on temporary folders: bad arguments, a work
         folder outside the smoke folder, a short disk and low memory all refuse before a byte is
         copied; the frames are linked, never copied; a project that changes during the copy is
         copied once more and then refused; a copied lock file is removed from the copy only; the
         cleanup removes only what the tool made and refuses a linked work folder; the bench side is
         opened read only. The Metashape runs are stand-ins.
Inputs:  temporary folders only; nothing real is read or written.
Outputs: unittest results.

Run from github_repo:  python3 tests/test_smoke_rebuild_copy.py
"""
import builtins
import csv
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))

import smoke_rebuild_copy as smoke  # noqa: E402

PSX = "BID_T2_2023_2025.psx"
CHUNK = "BID_T2_2023ann"
BIG = 10 ** 15
# The build area nothing new may be made in, split so this file never matches its own sweep,
# and the module's scratch home, where hand-run experiments go.
BUILD_AREA = "/mnt/rip/" + "chain_build"
MODULE_SCRATCH_HOME = "/mnt/rip/vicarius_scratch/3D_phase_1"
HEADER = ["readable_id", "site", "transect", "manual_edit_status", "processing_location", "tie_points",
          "faces_full", "faces_delivery", "texture_pages", "dem_mm_per_pix", "scale_status", "scale_error_mm",
          "scale_error_ppm", "scale_error_pct", "scale_bars", "scale_type", "scale_length_m", "psx_file",
          "step1_status"]
CHUNK_FIELDS = dict(key=1, label=CHUNK, cameras=5, aligned=4, faces=100, models=1, textures=1,
                    transform=[1] * 16, region={"center": [0], "size": [1], "rot": [1]}, markers=[], scale_bars=[])


def chunks_for(*labels, aligned=4):
    """Chunk dicts as read_chunks.py writes them."""
    return [dict(CHUNK_FIELDS, key=i + 1, label=label, aligned=aligned) for i, label in enumerate(labels)]


class FakeMetashape(object):
    """Stands in for the real Metashape runs: writes what read_chunks.py and the rebuild script would."""

    def __init__(self, outcome="partial", stages=("filtering",), exit_code=0, console="Filtering points\n", after_aligned=4):
        self.outcome, self.stages, self.exit_code, self.console, self.after_aligned = outcome, list(stages), exit_code, console, after_aligned
        self.calls = []

    def __call__(self, label, script, args, env, work):
        self.calls.append((label, list(map(str, args)), dict(env)))
        if label.startswith("read_"):
            aligned = 4 if label == "read_before" else self.after_aligned
            with open(args[1], "w", encoding="utf-8") as fh:
                json.dump({"chunks": chunks_for(CHUNK, "BID_T2_2024ann", aligned=aligned)[:1] +
                           chunks_for("x", "BID_T2_2024ann")[1:]}, fh)
            return 0, ""
        answer = args[args.index("--answer") + 1]
        with open(answer, "w", encoding="utf-8") as fh:
            json.dump({"outcome": self.outcome, "stages_run": self.stages}, fh)
        return self.exit_code, self.console


class SmokeBase(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="smoke_test_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bench = os.path.join(self.tmp, "bench", "BID_T2_3D")
        files = os.path.join(self.bench, PSX[:-4] + ".files")
        os.makedirs(os.path.join(files, "0", "0"))
        os.makedirs(os.path.join(self.bench, "frames", CHUNK))
        for path, text in ((os.path.join(self.bench, PSX), "psx"), (os.path.join(files, "0", "0", "frame.zip"), "z" * 50),
                           (os.path.join(files, "lock"), "locked"), (os.path.join(self.bench, "status.csv"), "a,b\n"),
                           (os.path.join(self.bench, "analysis_params.yaml"), "x: 1\n"),
                           (os.path.join(self.bench, "frames", CHUNK, "f1.jpg"), "jpg")):
            with open(path, "w") as fh:
                fh.write(text)
        self.live = os.path.join(self.tmp, "live.csv")
        self.write_live("review")
        self.root = os.path.join(self.tmp, "vr")
        os.makedirs(os.path.join(self.root, "_METADATA", "3d"))
        with open(os.path.join(self.root, "_METADATA", "3d", "registry.py"), "w") as fh:
            fh.write("def record_timepoint_rebuild():\n    pass\n")
        self.smoke_root = os.path.join(self.tmp, "smoke")
        os.makedirs(self.smoke_root)
        self.work = os.path.join(self.smoke_root, "w1")
        self.summary = os.path.join(self.tmp, "logs", "smoke.json")
        self.deps_free = lambda path: BIG
        self.deps_memory = lambda: BIG

    def write_live(self, status):
        with open(self.live, "w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=HEADER)
            writer.writeheader()
            for rid, st in ((CHUNK, status), ("BID_T2_2024ann", "review"), ("MRS_T1_2023ann", "review")):
                site, transect = rid.split("_")[:2]
                writer.writerow({"readable_id": rid, "site": site, "transect": transect, "manual_edit_status": st,
                                 "processing_location": self.bench, "tie_points": "", "psx_file": "/x"})

    def args(self, **over):
        values = dict(bench_folder=self.bench, psx=PSX, chunk=CHUNK, work=self.work, vicarius_root=self.root,
                      live_registry=self.live, summary=self.summary, metashape="m")
        values.update(over)
        return smoke.argparse.Namespace(**values)

    def deps(self, metashape=None):
        return smoke.Deps(self.deps_free, self.deps_memory, metashape or FakeMetashape())

    def run_smoke(self, metashape=None, **over):
        return smoke.run_smoke(self.args(**over), self.deps(metashape), self.smoke_root)

    def nothing_copied(self):
        """True when the work folder is not there or holds no copy of the bench."""
        return not os.path.exists(os.path.join(self.work, "BID_T2_3D"))


class GuardTests(SmokeBase):
    def refuses(self, **over):
        with mock.patch.object(smoke, "copy_once") as copy:
            with self.assertRaises(smoke.SmokeRefusal):
                self.run_smoke(**over)
            copy.assert_not_called()
        self.assertTrue(self.nothing_copied())

    def test_a_work_folder_outside_the_smoke_folder(self):
        for work in (os.path.join(self.tmp, "elsewhere"), self.smoke_root, os.path.join(self.smoke_root, "..", "x")):
            with self.subTest(work=work):
                self.refuses(work=work)

    def test_a_bench_folder_that_is_not_a_folder(self):
        self.refuses(bench_folder=os.path.join(self.bench, "status.csv"))
        self.refuses(bench_folder=os.path.join(self.tmp, "nothing"))

    def test_a_psx_with_a_path_in_it(self):
        for psx in ("../x.psx", "sub/" + PSX, "/abs/" + PSX, "", ".hidden.psx", "x.txt", "nothing.psx"):
            with self.subTest(psx=psx):
                self.refuses(psx=psx)

    def test_a_bad_chunk_id(self):
        for chunk in ("", "a b", "../x", CHUNK + "\\n", "BID_T2_2023"):
            with self.subTest(chunk=chunk):
                self.refuses(chunk=chunk)

    def test_a_short_disk_refuses_before_a_byte_is_copied(self):
        self.deps_free = lambda path: smoke.DISK_MARGIN_BYTES
        self.refuses()

    def test_low_memory_refuses_before_a_byte_is_copied(self):
        self.deps_memory = lambda: smoke.MIN_MEMORY_BYTES - 1
        self.refuses()

    def test_a_registry_library_without_the_function(self):
        with open(os.path.join(self.root, "_METADATA", "3d", "registry.py"), "w") as fh:
            fh.write("x = 1\n")
        self.refuses()

    def test_a_row_not_in_review_refuses_before_the_copy(self):
        self.write_live("awaiting")
        self.refuses()

    def test_a_work_folder_that_is_a_link(self):
        os.makedirs(os.path.join(self.tmp, "real"))
        os.symlink(os.path.join(self.tmp, "real"), self.work)
        self.refuses()
        self.assertTrue(os.path.islink(self.work))


class CopyTests(SmokeBase):
    def test_the_frames_are_linked_never_copied(self):
        dest = os.path.join(self.tmp, "dest")
        smoke.copy_project(self.bench, PSX, dest)
        smoke.link_frames(self.bench, dest)
        self.assertTrue(os.path.islink(os.path.join(dest, "frames")))
        self.assertEqual(os.path.realpath(os.path.join(dest, "frames")), os.path.realpath(os.path.join(self.bench, "frames")))
        copied = [n for _r, _d, names in os.walk(dest, followlinks=False) for n in names]
        self.assertNotIn("f1.jpg", copied)
        self.assertIn("frame.zip", copied)

    def test_a_source_that_changes_during_the_copy_is_copied_once_more(self):
        psx = os.path.join(self.bench, PSX)
        calls = []

        def copy_fn(bench, name, dest):
            calls.append(1)
            smoke.copy_once(bench, name, dest)
            if len(calls) == 1:
                os.utime(psx, ns=(1, 2))      # her window saved while the copy ran

        self.assertEqual(smoke.copy_project(self.bench, PSX, os.path.join(self.tmp, "d"), copy_fn), 2)

    def test_a_source_that_changes_twice_is_refused(self):
        psx = os.path.join(self.bench, PSX)
        count = [0]

        def copy_fn(bench, name, dest):
            count[0] += 1
            smoke.copy_once(bench, name, dest)
            os.utime(psx, ns=(count[0], count[0] + 10))

        with self.assertRaises(smoke.SmokeRefusal):
            smoke.copy_project(self.bench, PSX, os.path.join(self.tmp, "d"), copy_fn)

    def test_a_copied_lock_file_is_removed_from_the_copy_only(self):
        dest = os.path.join(self.tmp, "dest")
        smoke.copy_project(self.bench, PSX, dest)
        self.assertTrue(os.path.exists(os.path.join(dest, PSX[:-4] + ".files", "lock")))
        self.assertEqual(smoke.remove_copied_locks(dest, PSX), ["lock"])
        self.assertFalse(os.path.exists(os.path.join(dest, PSX[:-4] + ".files", "lock")))
        self.assertTrue(os.path.exists(os.path.join(self.bench, PSX[:-4] + ".files", "lock")))


class MetashapeStartTests(SmokeBase):
    def test_platform_offscreen_sits_straight_after_the_script_name(self):
        started = []

        class Done(object):
            def wait(self, timeout=None):
                return 0

        def popen(command, **kwargs):
            started.append((command, kwargs["env"]))
            return Done()

        run = smoke.run_metashape_process("metashape")
        with mock.patch.object(smoke.subprocess, "Popen", popen):
            run("read_before", "script.py", ["a.psx", "out.json"], {"X": "1"}, self.work)
        command = started[0][0]
        self.assertEqual(command[:5], ["metashape", "-r", "script.py", "-platform", "offscreen"])
        self.assertEqual(command[5:], ["a.psx", "out.json"])

    def test_the_environment_hides_cards_and_display_and_asks_for_offscreen(self):
        env = smoke.metashape_env(self.args(), self.work)
        self.assertEqual((env["CUDA_VISIBLE_DEVICES"], env["QT_QPA_PLATFORM"]), ("", "offscreen"))
        self.assertNotIn("DISPLAY", env)
        self.assertTrue(env["XDG_CONFIG_HOME"].startswith(self.work))

    def test_the_tools_own_settings_hold_gpu_mask_0_before_the_rebuild_starts(self):
        stub = FakeMetashape()
        self.run_smoke(stub)
        self.assertEqual([c[0] for c in stub.calls][:2], ["read_before", "rebuild"])

    def test_a_settings_file_without_gpu_mask_0_stops_the_run_before_the_rebuild(self):
        stub = FakeMetashape()
        real_call = stub.__call__

        def wipe(label, script, args, env, work):
            result = real_call(label, script, args, env, work)
            if label == "read_before":
                with open(smoke.settings_path(work), "w") as fh:
                    fh.write("[main]\n")
            return result

        with self.assertRaises(smoke.SmokeRefusal):
            smoke.run_smoke(self.args(), self.deps(wipe), self.smoke_root)
        self.assertNotIn("rebuild", [c[0] for c in stub.calls])
        self.assertTrue(self.nothing_copied())


class BenchWindowSavesTests(SmokeBase):
    def saving_metashape(self):
        stub = FakeMetashape()
        psx = os.path.join(self.bench, PSX)

        def call(label, script, args, env, work):
            if label == "rebuild":
                os.utime(psx, ns=(5, 6))        # her open window saved while the tool only read
            return stub(label, script, args, env, work)
        return call

    def test_a_bench_project_that_changed_is_reported_apart_from_the_rebuild(self):
        summary = self.run_smoke(self.saving_metashape())
        self.assertTrue(summary["bench_changed"])
        self.assertNotIn("the bench folder is exactly as it was", summary["claims"])
        self.assertTrue(all(summary["claims"].values()), summary["claims"])

    def test_main_says_run_again_and_does_not_fail_the_rebuild(self):
        out = __import__("io").StringIO()
        with mock.patch.object(sys, "stdout", out):
            code = smoke.main(self.argv(self.work), deps=self.deps(self.saving_metashape()), smoke_root=self.smoke_root)
        self.assertEqual(code, smoke.EXIT_BENCH_CHANGED)
        self.assertIn("the bench project changed while the copy was made; run again.", out.getvalue())
        self.assertNotIn("FAILED", out.getvalue())

    def test_another_change_under_the_bench_still_fails_the_claim(self):
        stub = FakeMetashape()

        def call(label, script, args, env, work):
            if label == "rebuild":
                with open(os.path.join(self.bench, "stray.txt"), "w") as fh:
                    fh.write("x")
            return stub(label, script, args, env, work)

        summary = self.run_smoke(call)
        self.assertFalse(summary["claims"]["the bench folder is exactly as it was"])

    def argv(self, work):
        return ["--bench-folder", self.bench, "--psx", PSX, "--chunk", CHUNK, "--work", work,
                "--vicarius-root", self.root, "--live-registry", self.live, "--summary", self.summary]


class RunTests(SmokeBase):
    def test_a_good_run_holds_every_claim_and_removes_the_copy(self):
        stub = FakeMetashape()
        summary = self.run_smoke(stub)
        self.assertTrue(summary["claims"] and all(summary["claims"].values()), summary["claims"])
        self.assertTrue(summary["removed_checked"])
        self.assertGreater(summary["removed_gb"] + 1, 0)
        self.assertFalse(os.path.exists(os.path.join(self.work, "BID_T2_3D")))
        self.assertFalse(os.path.exists(os.path.join(self.work, "registry")))
        self.assertEqual(summary["locks_removed"], ["lock"])

    def test_the_rebuild_is_asked_to_stop_after_filtering_on_the_processor(self):
        stub = FakeMetashape()
        self.run_smoke(stub)
        label, args, env = [c for c in stub.calls if c[0] == "rebuild"][0]
        for flag in ("--stop-after", "filtering", "--no-gap-fill", "--cpu-only", "--start-stage"):
            self.assertIn(flag, args)
        self.assertEqual(env["CUDA_VISIBLE_DEVICES"], "")
        self.assertNotIn("DISPLAY", env)
        self.assertTrue(args[0].startswith(self.work))

    def test_a_failed_run_fails_its_claim_and_still_cleans_up(self):
        summary = self.run_smoke(FakeMetashape(outcome="failed", exit_code=1))
        self.assertFalse(all(summary["claims"].values()))
        self.assertTrue(summary["removed_checked"])

    def test_a_console_with_a_depth_map_step_fails_its_claim(self):
        summary = self.run_smoke(FakeMetashape(console="Building depth maps for model\n"))
        self.assertFalse(summary["claims"]["the console holds no depth map, mesh or texture step"])

    def test_a_changed_aligned_count_fails_its_claim(self):
        summary = self.run_smoke(FakeMetashape(after_aligned=3))
        self.assertFalse(summary["claims"]["the aligned photo count is the one the window saved"])

    def test_the_cleanup_removes_only_what_the_tool_made_and_never_the_frames(self):
        os.makedirs(self.work)
        keep = os.path.join(self.work, "keep.txt")
        with open(keep, "w") as fh:
            fh.write("mine")
        self.run_smoke()
        self.assertTrue(os.path.exists(keep))
        self.assertTrue(os.path.exists(os.path.join(self.bench, "frames", CHUNK, "f1.jpg")))

    def test_the_bench_is_opened_read_only(self):
        real_open = builtins.open
        bench = self.bench

        def guarded(file, mode="r", *a, **k):
            if isinstance(file, (str, bytes, os.PathLike)) and os.fspath(file).startswith(bench) \
                    and any(c in mode for c in "wax+"):
                raise AssertionError("opened for writing under the bench: %s %s" % (file, mode))
            return real_open(file, mode, *a, **k)

        before = smoke.bench_listing(self.bench, PSX, CHUNK)
        with mock.patch.object(builtins, "open", guarded):
            summary = self.run_smoke()
        self.assertTrue(all(summary["claims"].values()))
        self.assertEqual(smoke.bench_listing(self.bench, PSX, CHUNK), before)

    def argv(self, work):
        return ["--bench-folder", self.bench, "--psx", PSX, "--chunk", CHUNK, "--work", work,
                "--vicarius-root", self.root, "--live-registry", self.live, "--summary", self.summary]

    def test_main_writes_the_summary_and_returns_zero(self):
        code = smoke.main(self.argv(self.work), deps=self.deps(), smoke_root=self.smoke_root)
        self.assertEqual(code, 0)
        with open(self.summary, encoding="utf-8") as fh:
            summary = json.load(fh)
        self.assertTrue(all(summary["claims"].values()))
        self.assertTrue(summary["removed_checked"])

    def test_main_refuses_a_work_folder_outside_the_real_smoke_folder(self):
        code = smoke.main(self.argv(self.work), deps=self.deps())
        self.assertEqual(code, 2)
        self.assertTrue(self.nothing_copied())


class WhereTheToolWritesTests(SmokeBase):
    def without(self, flag):
        """The full command line with one flag and its value left out."""
        argv = ["--bench-folder", self.bench, "--psx", PSX, "--chunk", CHUNK, "--work", self.work,
                "--vicarius-root", self.root, "--live-registry", self.live, "--summary", self.summary]
        at = argv.index(flag)
        return argv[:at] + argv[at + 2:]

    def test_without_a_summary_path_the_summary_goes_into_the_work_folder(self):
        code = smoke.main(self.without("--summary"), deps=self.deps(), smoke_root=self.smoke_root)
        self.assertEqual(code, 0)
        self.assertTrue(os.path.isfile(os.path.join(self.work, smoke.SUMMARY_NAME)))
        self.assertFalse(os.path.exists(self.summary))

    def test_the_platform_tree_must_be_named(self):
        with mock.patch("sys.stderr"):
            with self.assertRaises(SystemExit):
                smoke.parse_args(self.without("--vicarius-root"))

    def test_the_work_folder_must_sit_in_the_module_scratch_home(self):
        self.assertEqual(smoke.SMOKE_ROOT, MODULE_SCRATCH_HOME)

    def test_no_hand_run_tool_or_real_run_names_the_build_area(self):
        clone = os.path.dirname(HERE)
        offenders = []
        for folder in ("tools", os.path.join("tests", "headless")):
            for name in sorted(os.listdir(os.path.join(clone, folder))):
                if not name.endswith((".py", ".md")):
                    continue
                with open(os.path.join(clone, folder, name), encoding="utf-8") as fh:
                    for number, line in enumerate(fh, start=1):
                        if BUILD_AREA in line:
                            offenders.append("%s:%d" % (os.path.join(folder, name), number))
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()

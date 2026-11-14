"""
Module:  tests/test_run_rebuild_supervision.py
Purpose: Pin the launcher's supervision of its child: --memory-floor-gb, --give-way, --cpu-only's hidden
         cards, the TMPDIR refusal, a stop by signal, the answer file after each, and a launcher run from a
         copy of the tree at another path. The child is tests/standin_metashape.py; no real Metashape starts.
Inputs:  none beyond temporary folders. Outputs: unittest results.

Run from github_repo:  python3 tests/test_run_rebuild_supervision.py
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import run_rebuild  # noqa: E402

STANDIN = os.path.join(HERE, "standin_metashape.py")
LOW_MEMINFO = "MemTotal: 100000000 kB\nMemAvailable: 1000000 kB\n"
HIGH_MEMINFO = "MemTotal: 100000000 kB\nMemAvailable: 90000000 kB\n"
FAST = 0.05


def wait_for(path, seconds=15):
    """Wait until `path` exists; return its text."""
    end = time.time() + seconds
    while time.time() < end:
        if os.path.exists(path):
            with open(path) as fh:
                text = fh.read()
            if text:
                return text
        time.sleep(0.02)
    raise AssertionError("never appeared: " + path)


def alive(pid):
    """True while process `pid` exists and is not a zombie."""
    try:
        with open("/proc/%d/stat" % pid) as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="runrebuild-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.answer = os.path.join(self.dir, "answer.json")
        self.env = dict(os.environ, STANDIN_DIR=self.dir, STANDIN_MODE="ok", METASHAPE_PATH=STANDIN)
        self.env.pop("TMPDIR", None)
        patch = unittest.mock.patch.dict(os.environ, self.env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def argv(self, *extra):
        return ["/bench", "--psx", "/bench/x.psx", "--chunk", "BID_T2_2023ann", "--start-stage", "filtering",
                "--answer", self.answer, "--by", "LO"] + list(extra)

    def meminfo(self, text):
        path = os.path.join(self.dir, "meminfo")
        with open(path, "w") as fh:
            fh.write(text)
        return path

    def answer_data(self):
        with open(self.answer, encoding="utf-8") as fh:
            return json.load(fh)

    def run_main(self, *extra, **kwargs):
        kwargs.setdefault("poll_interval", FAST)
        kwargs.setdefault("term_grace", 1.0)
        return run_rebuild.main(self.argv(*extra), **kwargs)


import unittest.mock  # noqa: E402


class FloorTests(Base):
    def test_below_the_floor_ends_the_group_and_answers_stopped(self):
        os.environ["STANDIN_MODE"] = "grandchild"
        code = self.run_main("--memory-floor-gb", "16", meminfo_path=self.meminfo(LOW_MEMINFO), poll_interval=1.0)
        self.assertEqual(code, 0)
        data = self.answer_data()
        self.assertEqual((data["outcome"], data["reason_code"]), ("stopped", "memory_floor"))
        self.assertEqual(data["reason"], "The machine ran short of memory (1.0 GB available, floor 16 GB), so the "
                         "rebuild of BID_T2_2023ann was ended to leave the memory to the other build.")
        self.assertEqual((data["protocol"], data["readable_id"], data["by"]), (1, "BID_T2_2023ann", "LO"))
        self.assertTrue(data["finished_at"])
        for name in ("pid", "grandchild_pid"):
            with open(os.path.join(self.dir, name)) as fh:
                self.assertFalse(alive(int(fh.read())), name)

    def test_the_flag_is_not_passed_to_metashape(self):
        seen = {}

        def popen(command, **kwargs):
            seen["command"] = command
            return unittest.mock.Mock(pid=0, returncode=0, poll=lambda: 0)

        run_rebuild.main(self.argv("--memory-floor-gb", "16", "--give-way"), popen=popen)
        for banned in ("--memory-floor-gb", "16", "--give-way"):
            self.assertNotIn(banned, seen["command"])

    def test_enough_memory_lets_the_child_finish(self):
        code = self.run_main("--memory-floor-gb", "16", meminfo_path=self.meminfo(HIGH_MEMINFO))
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(self.answer))

    def test_unreadable_meminfo_three_times_counts_as_below(self):
        os.environ["STANDIN_MODE"] = "hang"
        code = self.run_main("--memory-floor-gb", "16", meminfo_path=os.path.join(self.dir, "missing"))
        self.assertEqual(code, 0)
        data = self.answer_data()
        self.assertEqual(data["reason_code"], "memory_floor")
        self.assertIn("could not be read", data["reason"])

    def test_garbage_meminfo_is_unreadable(self):
        os.environ["STANDIN_MODE"] = "hang"
        self.run_main("--memory-floor-gb", "16", meminfo_path=self.meminfo("nonsense\n"))
        self.assertEqual(self.answer_data()["reason_code"], "memory_floor")

    def test_a_child_that_ignores_term_is_killed_after_the_grace(self):
        os.environ["STANDIN_MODE"] = "ignore_term"
        started = time.time()
        self.run_main("--memory-floor-gb", "16", meminfo_path=self.meminfo(LOW_MEMINFO), poll_interval=0.5)
        self.assertGreaterEqual(time.time() - started, 1.4)
        with open(os.path.join(self.dir, "pid")) as fh:
            self.assertFalse(alive(int(fh.read())))
        self.assertEqual(self.answer_data()["reason_code"], "memory_floor")

    def test_a_finished_answer_from_the_child_is_not_overwritten(self):
        os.environ["STANDIN_MODE"] = "answer_hang"
        code = self.run_main("--memory-floor-gb", "16", meminfo_path=self.meminfo(LOW_MEMINFO), poll_interval=1.0)
        self.assertEqual(code, 0)
        self.assertEqual(self.answer_data()["outcome"], "rebuilt")

    def test_the_childs_finished_answer_decides_the_exit_code(self):
        """Metashape ended with 1 after the script answered rebuilt: the launcher exits 0, as the answer says."""
        os.environ["STANDIN_MODE"] = "answer_exit1"
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.answer_data()["outcome"], "rebuilt")

    def test_a_child_that_answered_and_keeps_running_is_ended_after_the_grace(self):
        """Real Metashape can stay busy after the script answered; the launcher ends it and keeps the answer."""
        os.environ["STANDIN_MODE"] = "answer_hang"
        started = time.monotonic()
        code = self.run_main(exit_grace=0.5)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(code, 0)
        self.assertEqual(self.answer_data()["outcome"], "rebuilt")
        pid = int(open(os.path.join(self.dir, "pid")).read())
        self.assertFalse(os.path.exists("/proc/%d" % pid) and open("/proc/%d/stat" % pid).read().split()[2] != "Z")

    def test_no_answer_keeps_the_childs_exit_code(self):
        """With no finished answer the child's own exit code stands."""
        os.environ["STANDIN_MODE"] = "ok"
        self.assertEqual(self.run_main(), 0)

    def test_a_bad_floor_is_a_refusal(self):
        for value in ("abc", "-1", "0", "nan", "inf"):
            with self.subTest(value=value):
                self.assertEqual(self.run_main("--memory-floor-gb", value), 2)
                self.assertEqual(self.answer_data()["outcome"], "refused")


class GiveWayTests(Base):
    def test_oom_is_set_nice_is_untouched_and_the_group_is_its_own(self):
        os.environ["STANDIN_MODE"] = "wait"
        seen = {}

        def look():
            pid = int(wait_for(os.path.join(self.dir, "pid")))
            time.sleep(0.2)
            with open("/proc/%d/stat" % pid) as fh:
                seen["nice"] = int(fh.read().rsplit(")", 1)[1].split()[16])
            with open("/proc/%d/oom_score_adj" % pid) as fh:
                seen["oom"] = int(fh.read())
            seen["pgid"], seen["pid"] = os.getpgid(pid), pid
            with open(os.path.join(self.dir, "go"), "w") as fh:
                fh.write("go")

        thread = threading.Thread(target=look)
        thread.start()
        self.assertEqual(self.run_main("--give-way"), 0)
        thread.join()
        self.assertEqual((seen["nice"], seen["oom"]), (os.nice(0), 1000))
        self.assertEqual(seen["pgid"], seen["pid"])

    def test_without_the_flag_the_child_is_unchanged(self):
        os.environ["STANDIN_MODE"] = "wait"
        seen = {}

        def look():
            pid = int(wait_for(os.path.join(self.dir, "pid")))
            time.sleep(0.2)
            with open("/proc/%d/oom_score_adj" % pid) as fh:
                seen["oom"] = int(fh.read())
            with open(os.path.join(self.dir, "go"), "w") as fh:
                fh.write("go")

        thread = threading.Thread(target=look)
        thread.start()
        self.run_main()
        thread.join()
        self.assertNotEqual(seen["oom"], 1000)

    def test_the_environment_reaches_metashape_unchanged_with_give_way(self):
        os.environ["CUDA_VISIBLE_DEVICES"] = "1"
        os.environ["STANDIN_MARK"] = "kept"
        self.run_main("--give-way", "--memory-floor-gb", "1", meminfo_path=self.meminfo(HIGH_MEMINFO))
        with open(os.path.join(self.dir, "env.json")) as fh:
            env = json.load(fh)
        self.assertEqual((env["CUDA_VISIBLE_DEVICES"], env["STANDIN_MARK"]), ("1", "kept"))

    def test_no_ionice_wraps_the_command(self):
        seen = {}

        def popen(command, **kwargs):
            seen["command"] = command
            return unittest.mock.Mock(pid=0, returncode=0, poll=lambda: 0)

        run_rebuild.main(self.argv("--give-way"), popen=popen)
        self.assertNotIn("ionice", os.path.basename(seen["command"][0]))
        self.assertFalse(hasattr(run_rebuild, "with_idle_io"))

    def test_a_refused_oom_write_is_logged_and_the_run_goes_on(self):
        with unittest.mock.patch.object(run_rebuild, "write_oom_score", side_effect=OSError("denied")):
            with unittest.mock.patch("sys.stderr") as err:
                self.assertEqual(self.run_main("--give-way"), 0)
        self.assertIn("oom_score_adj", "".join(str(c) for c in err.write.call_args_list))


class FrozenTreeTests(Base):
    def stop_then_cross_floor(self, mode, **kwargs):
        """Start the launcher, SIGSTOP the stand-in child, then drop memory under the floor."""
        os.environ["STANDIN_MODE"] = mode
        meminfo = self.meminfo(HIGH_MEMINFO)
        seen = {}

        def freeze():
            seen["pid"] = int(wait_for(os.path.join(self.dir, "pid")))
            if mode == "grandchild":
                seen["grand"] = int(wait_for(os.path.join(self.dir, "grandchild_pid")))
            os.kill(seen["pid"], signal.SIGSTOP)
            if "grand" in seen:
                os.kill(seen["grand"], signal.SIGSTOP)
            time.sleep(0.3)
            with open(meminfo, "w") as fh:
                fh.write(LOW_MEMINFO)
            seen["crossed"] = time.time()

        thread = threading.Thread(target=freeze)
        thread.start()
        code = self.run_main("--memory-floor-gb", "16", meminfo_path=meminfo, poll_interval=0.2, **kwargs)
        seen["ended"] = time.time()
        thread.join()
        return code, seen

    def test_a_stopped_child_ends_within_the_grace_when_the_floor_is_crossed(self):
        code, seen = self.stop_then_cross_floor("hang", term_grace=5.0)
        self.assertEqual(code, 0)
        self.assertLess(seen["ended"] - seen["crossed"], 4.0)
        self.assertFalse(alive(seen["pid"]))
        self.assertEqual(self.answer_data()["reason_code"], "memory_floor")

    def test_a_stopped_tree_with_a_grandchild_ends_too(self):
        code, seen = self.stop_then_cross_floor("grandchild", term_grace=5.0)
        self.assertEqual(code, 0)
        self.assertLess(seen["ended"] - seen["crossed"], 4.0)
        self.assertFalse(alive(seen["pid"]))
        self.assertFalse(alive(seen["grand"]))

    def test_a_stop_signal_ends_a_stopped_tree(self):
        env = dict(os.environ, STANDIN_MODE="hang")
        proc = subprocess.Popen([sys.executable, os.path.join(SRC, "run_rebuild.py")] + self.argv(), env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        child = int(wait_for(os.path.join(self.dir, "pid")))
        os.kill(child, signal.SIGSTOP)
        time.sleep(0.3)
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(30), 0)
        self.assertFalse(alive(child))
        self.assertEqual(self.answer_data()["reason_code"], "stopped_by_signal")


class CpuOnlyTests(Base):
    def child_env(self, *extra):
        self.run_main(*extra)
        with open(os.path.join(self.dir, "env.json")) as fh:
            return json.load(fh)

    def test_cpu_only_hides_the_cards(self):
        os.environ["CUDA_VISIBLE_DEVICES"] = "0,1"
        self.assertEqual(self.child_env("--cpu-only")["CUDA_VISIBLE_DEVICES"], "")

    def test_without_the_flag_the_environment_is_unchanged(self):
        os.environ["CUDA_VISIBLE_DEVICES"] = "0,1"
        self.assertEqual(self.child_env()["CUDA_VISIBLE_DEVICES"], "0,1")
        del os.environ["CUDA_VISIBLE_DEVICES"]
        self.assertNotIn("CUDA_VISIBLE_DEVICES", self.child_env())

    def test_the_flag_still_goes_on_to_the_script(self):
        seen = {}

        def popen(command, **kwargs):
            seen["command"] = command
            return unittest.mock.Mock(pid=0, returncode=0, poll=lambda: 0)

        run_rebuild.main(self.argv("--cpu-only"), popen=popen)
        self.assertIn("--cpu-only", seen["command"])


class TmpdirTests(Base):
    def test_a_missing_folder_is_made(self):
        target = os.path.join(self.dir, "a", "b")
        os.environ["TMPDIR"] = target
        self.assertEqual(self.run_main(), 0)
        self.assertTrue(os.path.isdir(target))
        with open(os.path.join(self.dir, "env.json")) as fh:
            self.assertEqual(json.load(fh)["TMPDIR"], target)

    def test_a_folder_on_the_synced_drive_is_refused(self):
        root = os.path.join(self.dir, "drive")
        os.makedirs(os.path.join(root, "vicarius"))
        os.environ["VICARIUS_ROOT"] = os.path.join(root, "vicarius")
        for tmp in (os.path.join(root, "t"), os.path.join(root, "vicarius", "..", "x", "y")):
            with self.subTest(tmp=tmp):
                os.environ["TMPDIR"] = tmp
                self.assertEqual(self.run_main(), 2)
                data = self.answer_data()
                self.assertEqual(data["outcome"], "refused")
                self.assertIn("synced drive", data["reason"])
                self.assertFalse(os.path.exists(os.path.join(root, "t")))

    def test_a_link_into_the_synced_drive_is_refused(self):
        root = os.path.join(self.dir, "drive")
        os.makedirs(os.path.join(root, "vicarius"))
        os.environ["VICARIUS_ROOT"] = os.path.join(root, "vicarius")
        os.symlink(root, os.path.join(self.dir, "link"))
        os.environ["TMPDIR"] = os.path.join(self.dir, "link", "t")
        self.assertEqual(self.run_main(), 2)

    def test_no_tmpdir_is_left_alone(self):
        self.assertEqual(self.run_main(), 0)
        with open(os.path.join(self.dir, "env.json")) as fh:
            self.assertNotIn("TMPDIR", json.load(fh))


class SignalTests(Base):
    def launch(self, mode, script=None):
        env = dict(os.environ, STANDIN_MODE=mode)
        return subprocess.Popen([sys.executable, script or os.path.join(SRC, "run_rebuild.py")] + self.argv(),
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def test_sigterm_and_sigint_end_the_group_and_answer(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(sig=sig):
                for name in ("answer.json", "pid", "grandchild_pid"):
                    if os.path.exists(os.path.join(self.dir, name)):
                        os.unlink(os.path.join(self.dir, name))
                proc = self.launch("grandchild")
                child, grand = (int(wait_for(os.path.join(self.dir, n))) for n in ("pid", "grandchild_pid"))
                proc.send_signal(sig)
                self.assertEqual(proc.wait(30), 0)
                data = self.answer_data()
                self.assertEqual((data["outcome"], data["reason_code"]), ("stopped", "stopped_by_signal"))
                self.assertIn("BID_T2_2023ann", data["reason"])
                self.assertFalse(alive(child))
                self.assertFalse(alive(grand))

    def test_a_signal_leaves_a_finished_child_answer(self):
        proc = self.launch("ignore_term")
        wait_for(os.path.join(self.dir, "pid"))
        with open(self.answer, "w") as fh:
            json.dump({"protocol": 1, "outcome": "failed", "finished_at": "x"}, fh)
        proc.send_signal(signal.SIGTERM)
        proc.wait(30)
        self.assertEqual(self.answer_data()["outcome"], "failed")


class CopiedTreeTests(unittest.TestCase):
    def test_the_launcher_tests_pass_from_a_copy_at_another_path(self):
        with tempfile.TemporaryDirectory(prefix="clone-") as folder:
            clone = os.path.join(folder, "deep", "elsewhere", "3D_phase_1")
            os.makedirs(clone)
            shutil.copytree(SRC, os.path.join(clone, "src"), ignore=shutil.ignore_patterns("__pycache__"))
            tests = os.path.join(clone, "tests")
            os.makedirs(tests)
            for name in ("standin_metashape.py", "test_run_rebuild.py", "test_run_rebuild_supervision.py"):
                shutil.copy(os.path.join(HERE, name), tests)
            env = dict(os.environ, RUN_REBUILD_COPY_TEST="1")
            for name in ("test_run_rebuild.py", "test_run_rebuild_supervision.py"):
                done = subprocess.run([sys.executable, os.path.join(tests, name)], env=env, cwd=clone,
                                      capture_output=True, text=True, timeout=300)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


if __name__ == "__main__":
    if os.environ.get("RUN_REBUILD_COPY_TEST"):
        del CopiedTreeTests
    unittest.main()

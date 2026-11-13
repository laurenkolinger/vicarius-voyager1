"""
Module:  tests/test_run_rebuild.py
Purpose: Pin the launcher src/run_rebuild.py: the Metashape command is the exact list
         of the interface, the script's exit code is passed through, a missing
         Metashape is a refusal with a sentence, and no argument reaches a shell.
Inputs:  stand-ins for the Metashape finder and the process runner. Nothing is started.
Outputs: unittest results.

Run from github_repo:  python3 tests/test_run_rebuild.py
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import run_rebuild  # noqa: E402

ARGV = ["/bench/BID_T2_3D", "--psx", "/bench/BID_T2_3D/x.psx", "--chunk", "BID_T2_2023ann",
        "--start-stage", "filtering", "--answer", "/runs/a.json", "--by", "LO"]


class Done(object):
    """A process stand-in that has already ended."""

    pid = 0

    def __init__(self, returncode):
        self.returncode = returncode

    def poll(self):
        return self.returncode


class RunnerSpy(object):
    def __init__(self, returncode=0, error=None):
        self.calls, self.returncode, self.error = [], returncode, error

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        if self.error:
            raise self.error
        return Done(self.returncode)


class LauncherTests(unittest.TestCase):
    def test_the_metashape_command_is_the_exact_list(self):
        spy = RunnerSpy()
        run_rebuild.main(ARGV, finder=lambda: "/opt/ms/metashape", popen=spy)
        command, kwargs = spy.calls[0]
        self.assertEqual(command, ["/opt/ms/metashape", "-r", str(run_rebuild.REBUILD_SCRIPT)] + ARGV)
        self.assertTrue(str(run_rebuild.REBUILD_SCRIPT).endswith("src/rebuild_timepoint.py"))
        self.assertIs(kwargs["shell"], False)
        self.assertEqual(kwargs["cwd"], str(run_rebuild.GITHUB_REPO_DIR))

    def test_the_exit_code_is_passed_through(self):
        for code in (0, 1, 2, 42):
            with self.subTest(code=code):
                self.assertEqual(run_rebuild.main(ARGV, finder=lambda: "m", popen=RunnerSpy(code)), code)

    def test_a_process_ended_by_a_signal_is_a_failure(self):
        self.assertEqual(run_rebuild.main(ARGV, finder=lambda: "m", popen=RunnerSpy(-9)), 1)

    def test_hostile_arguments_stay_single_list_items(self):
        hostile = ARGV + ["--job", "a b; rm -rf /; $(x) `y` \n'\""]
        spy = RunnerSpy()
        run_rebuild.main(hostile, finder=lambda: "m", popen=spy)
        self.assertEqual(spy.calls[0][0][-1], "a b; rm -rf /; $(x) `y` \n'\"")
        self.assertIsInstance(spy.calls[0][0], list)

    def test_a_missing_metashape_is_a_refusal_with_a_sentence_and_an_answer(self):
        with tempfile.TemporaryDirectory() as folder:
            answer = os.path.join(folder, "a.json")
            argv = ARGV[:7] + ["--answer", answer, "--by", "LO"]

            def missing():
                raise RuntimeError("Metashape Pro not found")

            spy = RunnerSpy()
            self.assertEqual(run_rebuild.main(argv, finder=missing, popen=spy), 2)
            self.assertEqual(spy.calls, [])
            with open(answer, encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertEqual(data["outcome"], "refused")
            self.assertIn("Metashape was not found", data["reason"])
            self.assertNotIn("\n", data["reason"])

    def test_a_metashape_that_cannot_start_is_a_refusal(self):
        spy = RunnerSpy(error=OSError(13, "Permission denied"))
        self.assertEqual(run_rebuild.main(ARGV, finder=lambda: "m", popen=spy), 2)

    def test_no_arguments_is_a_refusal(self):
        spy = RunnerSpy()
        self.assertEqual(run_rebuild.main([], finder=lambda: "m", popen=spy), 2)
        self.assertEqual(spy.calls, [])

    def test_the_source_never_uses_a_shell(self):
        with open(os.path.join(SRC, "run_rebuild.py"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertNotIn("shell=True", text)
        self.assertNotIn("os.system", text)


if __name__ == "__main__":
    unittest.main()

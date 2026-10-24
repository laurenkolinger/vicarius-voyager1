"""Tests for run_phase1.py skipping its own GPU right-of-way check when a
desktop launcher already made and was granted one (spec docs/superpowers/
specs/2026-09-28-gpu-traffic-design.md; T3/T4's "Run in terminal"
self-refusal fix, 2026-09-28).

A "Run in terminal" launch runs bash inside the spawned terminal window,
which is not the pid the launcher claimed (nor a child of it), so
run_phase1.py's own startup check() would otherwise be refused by the very
claim the launcher made and was granted for it -- a second self-refusal,
distinct from the same-process one the pid= fix closes. A launcher that has
already checked, been granted, and set the card environment sets
VICARIUS_GPU_LAUNCHER_CLAIM=1 (and VICARIUS_GPU_NOTICE=<notice> when there
is one) before spawning this script; _check_gpu_right_of_way() then prints
that notice, if any, and returns without calling gpu_claim.check() at all.
Any other value or an unset variable keeps today's check.

CRITICAL TEST SAFETY: same as tests/test_gpu_gate.py -- subprocess.Popen and
subprocess.run are stubbed at module level before run_phase1 is imported,
and this file runs as its own separate python3 process under
tests/run_all_tests.sh. No test here makes a real HTTP call to port 5090.
"""
import io
import os
import sys
import unittest
from unittest import mock

import subprocess

subprocess.Popen = mock.MagicMock(name="subprocess.Popen (stubbed for GPU launcher-claim tests)")
subprocess.run = mock.MagicMock(name="subprocess.run (stubbed for GPU launcher-claim tests)")

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
sys.path.insert(0, SRC)

import run_phase1  # noqa: E402


class GpuLauncherClaimTestCase(unittest.TestCase):
    def setUp(self):
        self._orig_environ = dict(os.environ)
        run_phase1._GPU_TRAFFIC_NOTICE = None

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._orig_environ)
        run_phase1._GPU_TRAFFIC_NOTICE = None


class SkipsTheCheckWhenClaimed(GpuLauncherClaimTestCase):
    def test_the_check_is_never_called_when_the_launcher_variable_is_1(self):
        os.environ[run_phase1.VICARIUS_GPU_LAUNCHER_CLAIM_ENV] = "1"
        with mock.patch.object(run_phase1.gpu_claim, "check") as check:
            run_phase1._check_gpu_right_of_way()  # must not raise, must not exit
        check.assert_not_called()

    def test_the_notice_is_printed_once_when_the_launcher_set_one(self):
        os.environ[run_phase1.VICARIUS_GPU_LAUNCHER_CLAIM_ENV] = "1"
        notice = "GPU traffic: VOYAGER 1 runs on card 1 only (set 2026-09-28 19:20 AST by LO)."
        os.environ[run_phase1.VICARIUS_GPU_NOTICE_ENV] = notice
        with mock.patch.object(run_phase1.gpu_claim, "check") as check:
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                run_phase1._check_gpu_right_of_way()
        check.assert_not_called()
        lines = [l for l in out.getvalue().splitlines() if l]
        self.assertEqual(lines, [notice])
        self.assertEqual(run_phase1._gpu_traffic_notes(), notice)

    def test_a_hostile_notice_from_the_launcher_still_prints_as_one_safe_line(self):
        os.environ[run_phase1.VICARIUS_GPU_LAUNCHER_CLAIM_ENV] = "1"
        os.environ[run_phase1.VICARIUS_GPU_NOTICE_ENV] = "card 1 only\r\nsecond line\x07"
        with mock.patch.object(run_phase1.gpu_claim, "check"):
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                run_phase1._check_gpu_right_of_way()
        lines = [l for l in out.getvalue().splitlines() if l]
        self.assertEqual(len(lines), 1, lines)
        self.assertNotIn("\r", out.getvalue())

    def test_no_notice_variable_set_prints_nothing(self):
        os.environ[run_phase1.VICARIUS_GPU_LAUNCHER_CLAIM_ENV] = "1"
        os.environ.pop(run_phase1.VICARIUS_GPU_NOTICE_ENV, None)
        with mock.patch.object(run_phase1.gpu_claim, "check") as check:
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                run_phase1._check_gpu_right_of_way()
        check.assert_not_called()
        self.assertEqual(out.getvalue(), "")


class KeepsTheCheckWhenNotClaimed(GpuLauncherClaimTestCase):
    def test_unset_still_runs_the_check(self):
        os.environ.pop(run_phase1.VICARIUS_GPU_LAUNCHER_CLAIM_ENV, None)
        with mock.patch.object(run_phase1.gpu_claim, "check",
                                return_value={"decision": "granted"}) as check:
            run_phase1._check_gpu_right_of_way()
        check.assert_called_once()

    def test_the_value_0_still_runs_the_check(self):
        os.environ[run_phase1.VICARIUS_GPU_LAUNCHER_CLAIM_ENV] = "0"
        with mock.patch.object(run_phase1.gpu_claim, "check",
                                return_value={"decision": "granted"}) as check:
            run_phase1._check_gpu_right_of_way()
        check.assert_called_once()

    def test_any_other_value_still_runs_the_check(self):
        os.environ[run_phase1.VICARIUS_GPU_LAUNCHER_CLAIM_ENV] = "true"
        with mock.patch.object(run_phase1.gpu_claim, "check",
                                return_value={"decision": "granted"}) as check:
            run_phase1._check_gpu_right_of_way()
        check.assert_called_once()


if __name__ == "__main__":
    unittest.main()

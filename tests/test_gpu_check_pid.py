"""Tests for run_phase1.py's GPU right-of-way check sending its own pid
(spec docs/superpowers/specs/2026-09-28-gpu-traffic-design.md; T1's
self-refusal fix, 2026-09-28).

The desktop runner's start_job() claims a VOYAGER run with the child
process's own pid before spawning it. run_phase1.py's own
_check_gpu_right_of_way() then calls gpu_claim.check() at startup to ask
whether it may proceed -- and without telling the server which pid is
asking, that check was being refused by the very claim start_job() made for
it (a self-refusal, "model over model"). gpu_claim.check() now takes an
optional pid=, and the server leaves out a claim whose pid is the caller's
own or its immediate parent's, so _check_gpu_right_of_way() sends
os.getpid(). A gpu_claim.py copy from before that keyword existed raises
TypeError on it; the call falls back to the old signature, logged once, so
the run is never refused by a stale local copy of the helper file.

CRITICAL TEST SAFETY: same as tests/test_gpu_gate.py -- subprocess.Popen and
subprocess.run are stubbed at module level before run_phase1 is imported,
and this file runs as its own separate python3 process under
tests/run_all_tests.sh. Every scenario mocks or replaces
run_phase1.gpu_claim.check directly; nothing here makes a real HTTP call to
port 5090 or touches a real card.
"""
import io
import os
import sys
import unittest
from unittest import mock

import subprocess

subprocess.Popen = mock.MagicMock(name="subprocess.Popen (stubbed for GPU pid tests)")
subprocess.run = mock.MagicMock(name="subprocess.run (stubbed for GPU pid tests)")

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
sys.path.insert(0, SRC)

import run_phase1  # noqa: E402


class GpuCheckPidTestCase(unittest.TestCase):
    def setUp(self):
        run_phase1._gpu_check_pid_kwarg_unsupported_logged = False

    def tearDown(self):
        run_phase1._gpu_check_pid_kwarg_unsupported_logged = False


class SendsItsOwnPid(GpuCheckPidTestCase):
    def test_check_is_called_with_this_process_s_own_pid(self):
        with mock.patch.object(run_phase1.gpu_claim, "check",
                                return_value={"decision": "granted"}) as check:
            run_phase1._check_gpu_right_of_way()
        check.assert_called_once_with(module="3D_phase_1", by="LO", pid=os.getpid())


class OldHelperFallback(GpuCheckPidTestCase):
    def test_an_old_gpu_claim_copy_without_pid_falls_back_and_still_proceeds(self):
        calls = []

        def old_check(module, tier=None, by="LO"):  # the pre-pid signature
            calls.append({"module": module, "tier": tier, "by": by})
            return {"decision": "granted"}

        with mock.patch.object(run_phase1.gpu_claim, "check", side_effect=old_check):
            with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                run_phase1._check_gpu_right_of_way()  # must not raise
                run_phase1._check_gpu_right_of_way()  # a second call: no second warning
        self.assertEqual(calls, [{"module": "3D_phase_1", "tier": None, "by": "LO"}] * 2)
        warning = err.getvalue()
        self.assertEqual(warning.count("does not accept pid="), 1, warning)

    def test_a_refusal_from_an_old_helper_still_stops_the_run(self):
        """The fallback must carry the real decision through, not paper over
        a genuine refusal with a silent proceed."""
        message = "GPU right of way: VEGA holds the cards."

        def old_check(module, tier=None, by="LO"):
            return {"decision": "refused", "message": message}

        with mock.patch.object(run_phase1.gpu_claim, "check", side_effect=old_check):
            with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                with self.assertRaises(SystemExit) as ctx:
                    run_phase1._check_gpu_right_of_way()
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn(message, err.getvalue())

    def test_a_helper_that_raises_a_different_typeerror_is_treated_as_a_failed_check(self):
        """A TypeError from inside check() itself (not the unexpected
        keyword) must still fail open to unregistered, exactly like any
        other exception the helper is contracted never to raise."""
        def broken_check(*_a, **_k):
            raise TypeError("some other bug entirely")

        with mock.patch.object(run_phase1.gpu_claim, "check", side_effect=broken_check):
            with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                run_phase1._check_gpu_right_of_way()  # must not raise, must not exit
        self.assertIn("proceeding unregistered", err.getvalue())


if __name__ == "__main__":
    unittest.main()

"""Tests for run_phase1.py's GPU traffic per-card environment and notice
(spec docs/superpowers/specs/2026-09-28-gpu-traffic-design.md, sections 7 and
12; plan docs/superpowers/plans/2026-09-28-gpu-traffic.md, task T4).

On a "granted" decision, _check_gpu_right_of_way() now also applies the
answer's per-card environment (_apply_gpu_env()) to os.environ, unless a
launcher already set CUDA_VISIBLE_DEVICES, so run_step1()'s Metashape
subprocess and ffmpeg inherit the pinned card. Whenever the answer carries a
"notice" (VOYAGER 1 is allowed on fewer than every card), it is printed once
on its own stdout line and folded into the run's process_start notes.
Nothing changes on "unregistered" (backward compatible: a caller that sends
none of the new fields behaves exactly as before).

Every scenario below stubs run_phase1.gpu_claim.launch_env directly (a plain
function assigned onto the module, restored in tearDown), so these tests pin
_apply_gpu_env()'s own behaviour and its fallbacks rather than the helper:
the granted path never crashes the run when launch_env() is missing, returns
a non-mapping, or carries entries of the wrong type.

Metashape ignores CUDA_VISIBLE_DEVICES (TODO T20260930-132925), so step 1
turns the cards pinned there into Metashape.app.gpu_mask by PCI bus and
refuses to start when a pinned card is missing; the last part of this file
pins that against a stand-in Metashape (loaded as tests/test_progress_logging.py
loads step 1) and a stand-in nvidia-smi.

CRITICAL TEST SAFETY: same as tests/test_gpu_gate.py -- subprocess.Popen and
subprocess.run are stubbed at module level before run_phase1 is imported, and
this file runs as its own separate python3 process under
tests/run_all_tests.sh, so the module-level stub cannot leak into another
test file. No test here starts Metashape, touches a card, or calls
gpu_claim.check() for real: gpu_claim.check and gpu_claim.launch_env are
mocked in every scenario.
"""
import io
import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

import subprocess

subprocess.Popen = mock.MagicMock(name="subprocess.Popen (stubbed for GPU traffic tests)")
subprocess.run = mock.MagicMock(name="subprocess.run (stubbed for GPU traffic tests)")

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
sys.path.insert(0, SRC)

import run_phase1  # noqa: E402
from test_progress_logging import MINIMAL_PARAMS, load_module  # noqa: E402  (step 1's stand-in loader)

GRANTED_WITH_ENV = {
    "decision": "granted",
    "row": "voyager1",
    "cards": [{"index": 1, "uuid": "GPU-b", "bus": "00000000:a1:00.0"}],
    "env": {"CUDA_VISIBLE_DEVICES": "GPU-b", "CUDA_DEVICE_ORDER": "PCI_BUS_ID"},
    "device": "1",
    "notice": "GPU traffic: VOYAGER 1 runs on card 1 only (set 2026-09-28 19:20 AST by LO).",
}


class GpuEnvAndNoticeTestCase(unittest.TestCase):
    """Base: resets the module-level env vars and _GPU_TRAFFIC_NOTICE this
    file's own scenarios set, and always restores the real gpu_claim.launch_env
    afterwards even when a test replaced it with a stub."""

    def setUp(self):
        self._orig_launch_env = run_phase1.gpu_claim.__dict__.get("launch_env")
        self._orig_environ = dict(os.environ)
        run_phase1._GPU_TRAFFIC_NOTICE = None

    def tearDown(self):
        if self._orig_launch_env is not None:
            run_phase1.gpu_claim.launch_env = self._orig_launch_env
        elif hasattr(run_phase1.gpu_claim, "launch_env"):
            del run_phase1.gpu_claim.launch_env
        os.environ.clear()
        os.environ.update(self._orig_environ)
        run_phase1._GPU_TRAFFIC_NOTICE = None


class AppliesEnvOnGranted(GpuEnvAndNoticeTestCase):
    def test_granted_applies_env_when_cvd_is_unset(self):
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        run_phase1.gpu_claim.launch_env = lambda answer: dict(answer["env"])
        with mock.patch.object(run_phase1.gpu_claim, "check", return_value=GRANTED_WITH_ENV):
            run_phase1._check_gpu_right_of_way()
        self.assertEqual(os.environ.get("CUDA_VISIBLE_DEVICES"), "GPU-b")
        self.assertEqual(os.environ.get("CUDA_DEVICE_ORDER"), "PCI_BUS_ID")

    def test_granted_leaves_an_already_set_cvd_alone(self):
        """A launcher (vicarius_ui_os/runner.py, the driver, the queue) that
        already pinned a card must never be overridden by this script."""
        os.environ["CUDA_VISIBLE_DEVICES"] = "GPU-already-pinned"
        run_phase1.gpu_claim.launch_env = mock.MagicMock(
            side_effect=AssertionError("launch_env must never be called when CVD is already set"))
        with mock.patch.object(run_phase1.gpu_claim, "check", return_value=GRANTED_WITH_ENV):
            run_phase1._check_gpu_right_of_way()  # must not raise
        self.assertEqual(os.environ["CUDA_VISIBLE_DEVICES"], "GPU-already-pinned")

    def test_unregistered_applies_no_env_even_if_one_were_present(self):
        """Backward compatible: only "granted" applies the environment."""
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        answer = dict(GRANTED_WITH_ENV, decision="unregistered")
        run_phase1.gpu_claim.launch_env = mock.MagicMock(
            side_effect=AssertionError("launch_env must never be called on unregistered"))
        with mock.patch.object(run_phase1.gpu_claim, "check", return_value=answer):
            run_phase1._check_gpu_right_of_way()
        self.assertNotIn("CUDA_VISIBLE_DEVICES", os.environ)

    def test_refused_applies_no_env(self):
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        answer = dict(GRANTED_WITH_ENV, decision="refused", message="held")
        run_phase1.gpu_claim.launch_env = mock.MagicMock(
            side_effect=AssertionError("launch_env must never be called on refused"))
        with mock.patch.object(run_phase1.gpu_claim, "check", return_value=answer):
            with mock.patch("sys.stderr", new_callable=io.StringIO):
                with self.assertRaises(SystemExit):
                    run_phase1._check_gpu_right_of_way()
        self.assertNotIn("CUDA_VISIBLE_DEVICES", os.environ)


class NoticePrinting(GpuEnvAndNoticeTestCase):
    def test_notice_is_printed_once_on_its_own_line(self):
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        run_phase1.gpu_claim.launch_env = lambda answer: dict(answer["env"])
        with mock.patch.object(run_phase1.gpu_claim, "check", return_value=GRANTED_WITH_ENV):
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                run_phase1._check_gpu_right_of_way()
        lines = [l for l in out.getvalue().splitlines() if l]
        self.assertIn(GRANTED_WITH_ENV["notice"], lines)
        self.assertEqual(lines.count(GRANTED_WITH_ENV["notice"]), 1)

    def test_notice_is_recorded_for_process_start_notes(self):
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        run_phase1.gpu_claim.launch_env = lambda answer: dict(answer["env"])
        with mock.patch.object(run_phase1.gpu_claim, "check", return_value=GRANTED_WITH_ENV):
            with mock.patch("sys.stdout", new_callable=io.StringIO):
                run_phase1._check_gpu_right_of_way()
        self.assertEqual(run_phase1._gpu_traffic_notes(), GRANTED_WITH_ENV["notice"])

    def test_no_notice_key_leaves_notes_none(self):
        with mock.patch.object(run_phase1.gpu_claim, "check", return_value={"decision": "granted"}):
            run_phase1._check_gpu_right_of_way()
        self.assertIsNone(run_phase1._gpu_traffic_notes())

    def test_unregistered_never_carries_a_notice_under_the_contract_but_would_still_print_one(self):
        """The shared contract says "unregistered" carries none of the new
        fields; this only proves the print path is keyed on the field's
        presence, not on the decision word, so a future contract violation
        would still be visible rather than silently swallowed."""
        answer = {"decision": "unregistered", "reason": "no route",
                  "notice": "GPU traffic: a stray notice on an unregistered answer."}
        with mock.patch.object(run_phase1.gpu_claim, "check", return_value=answer):
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                run_phase1._check_gpu_right_of_way()
        self.assertIn(answer["notice"], out.getvalue())

    def test_control_characters_in_the_notice_print_as_one_safe_line(self):
        hostile = "GPU traffic: VOYAGER 1\r\nruns on\tcard 1 only.\x07"
        answer = dict(GRANTED_WITH_ENV, notice=hostile)
        run_phase1.gpu_claim.launch_env = lambda ans: dict(ans["env"])
        with mock.patch.object(run_phase1.gpu_claim, "check", return_value=answer):
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                run_phase1._check_gpu_right_of_way()
        printed = out.getvalue()
        lines = [l for l in printed.splitlines() if l]
        self.assertEqual(len(lines), 1, lines)
        self.assertNotIn("\r", printed)
        self.assertNotIn("\x07", printed)
        self.assertIn("VOYAGER 1", lines[0])
        self.assertIn("runs on", lines[0])
        self.assertIn("card 1 only.", lines[0])

    def test_a_notice_that_is_only_control_characters_prints_nothing(self):
        answer = dict(GRANTED_WITH_ENV, notice="\r\n\t\x00")
        run_phase1.gpu_claim.launch_env = lambda ans: dict(ans["env"])
        with mock.patch.object(run_phase1.gpu_claim, "check", return_value=answer):
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                run_phase1._check_gpu_right_of_way()
        self.assertEqual(out.getvalue(), "")

    def test_a_non_string_notice_is_ignored_not_crashed_on(self):
        answer = dict(GRANTED_WITH_ENV, notice=12345)
        run_phase1.gpu_claim.launch_env = lambda ans: dict(ans["env"])
        with mock.patch.object(run_phase1.gpu_claim, "check", return_value=answer):
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                run_phase1._check_gpu_right_of_way()  # must not raise
        self.assertEqual(out.getvalue(), "")


class AdversarialEnvTests(GpuEnvAndNoticeTestCase):
    def test_env_of_the_wrong_type_is_ignored_and_warned(self):
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        answer = dict(GRANTED_WITH_ENV, env="not-a-mapping")
        run_phase1.gpu_claim.launch_env = lambda ans: {}  # the real helper's own contract: {} for a bad env
        with mock.patch.object(run_phase1.gpu_claim, "check", return_value=answer):
            with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                run_phase1._check_gpu_right_of_way()  # must not raise
        self.assertNotIn("CUDA_VISIBLE_DEVICES", os.environ)
        self.assertIn("not a mapping", err.getvalue())

    def test_launch_env_raising_is_caught_and_warned(self):
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        run_phase1.gpu_claim.launch_env = mock.MagicMock(side_effect=RuntimeError("helper blew up"))
        with mock.patch.object(run_phase1.gpu_claim, "check", return_value=GRANTED_WITH_ENV):
            with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                run_phase1._check_gpu_right_of_way()  # must not raise
        self.assertNotIn("CUDA_VISIBLE_DEVICES", os.environ)
        self.assertIn("launch_env failed", err.getvalue())

    def test_launch_env_returning_a_non_dict_is_ignored_and_warned(self):
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        run_phase1.gpu_claim.launch_env = lambda ans: "GPU-b"
        with mock.patch.object(run_phase1.gpu_claim, "check", return_value=GRANTED_WITH_ENV):
            with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                run_phase1._check_gpu_right_of_way()  # must not raise
        self.assertNotIn("CUDA_VISIBLE_DEVICES", os.environ)
        self.assertIn("did not return a mapping", err.getvalue())

    def test_launch_env_missing_entirely_is_caught_as_an_attribute_error(self):
        """A gpu_claim module with no launch_env attribute at all (an older
        copy of the client) must not crash the granted path; this pins that
        fallback."""
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        if hasattr(run_phase1.gpu_claim, "launch_env"):
            del run_phase1.gpu_claim.launch_env
        with mock.patch.object(run_phase1.gpu_claim, "check", return_value=GRANTED_WITH_ENV):
            with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                run_phase1._check_gpu_right_of_way()  # must not raise
        self.assertNotIn("CUDA_VISIBLE_DEVICES", os.environ)
        self.assertIn("launch_env failed", err.getvalue())

    def test_env_keys_or_values_of_the_wrong_type_inside_a_dict_are_skipped_one_by_one(self):
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        os.environ.pop("CUDA_DEVICE_ORDER", None)
        run_phase1.gpu_claim.launch_env = lambda ans: {
            "CUDA_VISIBLE_DEVICES": "GPU-b", "CUDA_DEVICE_ORDER": 12345, 7: "bad-key"}
        with mock.patch.object(run_phase1.gpu_claim, "check", return_value=GRANTED_WITH_ENV):
            run_phase1._check_gpu_right_of_way()
        self.assertEqual(os.environ.get("CUDA_VISIBLE_DEVICES"), "GPU-b")
        self.assertNotIn("CUDA_DEVICE_ORDER", os.environ)

    def test_a_key_outside_the_allow_list_is_dropped_and_warned_never_applied(self):
        """An answer must never be able to set an arbitrary variable on this
        process (LD_PRELOAD is the sharpest example): only
        CUDA_VISIBLE_DEVICES and CUDA_DEVICE_ORDER are ever merged in, no
        matter what else a malformed or hostile "env" names. PATH is
        included as a second disallowed key, checked by value rather than
        by absence, since a real PATH is already set in every process."""
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        os.environ.pop("LD_PRELOAD", None)
        original_path = os.environ.get("PATH")
        run_phase1.gpu_claim.launch_env = lambda ans: {
            "CUDA_VISIBLE_DEVICES": "GPU-b", "LD_PRELOAD": "/tmp/evil.so", "PATH": "/tmp/evil:/bin"}
        with mock.patch.object(run_phase1.gpu_claim, "check", return_value=GRANTED_WITH_ENV):
            with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                run_phase1._check_gpu_right_of_way()
        self.assertEqual(os.environ.get("CUDA_VISIBLE_DEVICES"), "GPU-b")
        self.assertNotIn("LD_PRELOAD", os.environ)
        self.assertEqual(os.environ.get("PATH"), original_path)
        warning = err.getvalue()
        self.assertIn("LD_PRELOAD", warning)
        self.assertIn("PATH", warning)
        self.assertIn("dropped", warning)


# --- step 1: the pinned cards become Metashape.app.gpu_mask by PCI bus --------

# What nvidia-smi --query-gpu=index,uuid,pci.bus_id prints on this box, and
# what Metashape 2.2.2's enumGPUDevices() listed for the same two cards.
BUS_LINES = "0, GPU-a, 00000000:41:00.0\n1, GPU-b, 00000000:A1:00.0\n"
DEVICES = [{"name": "NVIDIA GeForce RTX 5090", "pci_bus_id": 65, "pci_domain_id": 0},
           {"name": "NVIDIA GeForce RTX 5090", "pci_bus_id": 161, "pci_domain_id": 0}]


class _Done:
    """A stand-in for subprocess.run's CompletedProcess."""

    def __init__(self, stdout="", returncode=0):
        self.stdout = stdout
        self.returncode = returncode


def _bus_run(stdout=BUS_LINES, returncode=0):
    """A stand-in nvidia-smi answering the bus query; records each command it gets."""
    def run(cmd, **kwargs):
        run.calls.append(list(cmd))
        return _Done(stdout, returncode)
    run.calls = []
    return run


def _never_run(cmd, **kwargs):
    """A runner that fails the test if step 1 asks nvidia-smi anything."""
    raise AssertionError(f"nvidia-smi must not be asked here: {cmd}")


class Step1TestCase(unittest.TestCase):
    """Base: step 1 imported once against a throwaway project and a stand-in Metashape."""

    @classmethod
    def setUpClass(cls):
        cls.project = tempfile.mkdtemp(prefix="gpu_mask_cfg_")
        with open(os.path.join(cls.project, "analysis_params.yaml"), "w", encoding="utf-8") as fh:
            fh.write(MINIMAL_PARAMS)
        cls.step1 = load_module("step1", cls.project)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.project, ignore_errors=True)

    def setUp(self):
        self.app = types.SimpleNamespace(gpu_mask=0, cpu_enable=True, enumGPUDevices=lambda: list(DEVICES))
        # The card check reads no live claim file here (tests/test_card_check.py covers it).
        no_claims = os.path.join(self.project, "no_gpu_claims.json")
        for patcher in (mock.patch.object(self.step1.Metashape, "app", self.app, create=True),
                        mock.patch.object(self.step1, "USE_GPU", True),
                        mock.patch.object(self.step1.card_check, "CLAIMS_PATH", no_claims),
                        mock.patch.dict(os.environ)):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)


class PciBusNumber(Step1TestCase):
    def test_hex_bus_strings_with_or_without_a_domain(self):
        self.assertEqual(self.step1.pci_bus_number("00000000:41:00.0"), 65)
        self.assertEqual(self.step1.pci_bus_number("0000:A1:00.0"), 161)
        self.assertEqual(self.step1.pci_bus_number("a1:00.0"), 161)

    def test_anything_else_is_refused(self):
        for bad in ("", "41", "zz:00.0", "00000000:41", "00000000:41:00.9", "0:41:00.0", None, 65):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.step1.pci_bus_number(bad)


class MetashapeGpuMask(Step1TestCase):
    def test_both_cards_set_both_bits(self):
        self.assertEqual(self.step1.metashape_gpu_mask([65, 161], DEVICES), 3)

    def test_one_card_sets_the_bit_of_its_own_bus_whatever_metashapes_order(self):
        self.assertEqual(self.step1.metashape_gpu_mask([161], DEVICES), 2)
        self.assertEqual(self.step1.metashape_gpu_mask([65], list(reversed(DEVICES))), 2)

    def test_a_card_metashape_does_not_list_refuses(self):
        with self.assertRaises(self.step1.GpuAssignmentError) as ctx:
            self.step1.metashape_gpu_mask([65, 161], [DEVICES[1]])
        self.assertIn("65", str(ctx.exception))

    def test_a_device_without_a_whole_number_bus_never_matches(self):
        odd = [{"pci_bus_id": "65"}, {"pci_bus_id": True}, {"name": "no bus"}, "not a mapping", None]
        with self.assertRaises(self.step1.GpuAssignmentError):
            self.step1.metashape_gpu_mask([65], odd)
        self.assertEqual(self.step1.metashape_gpu_mask([65], odd + [DEVICES[0]]), 1 << len(odd))


class AssignedCardBuses(Step1TestCase):
    def test_uuids_and_indexes_map_to_their_bus_in_order(self):
        run = _bus_run()
        self.assertEqual(self.step1.assigned_card_buses("GPU-b", run), [161])
        self.assertEqual(self.step1.assigned_card_buses(" GPU-a , 1 ", run), [65, 161])
        self.assertIn("--query-gpu=index,uuid,pci.bus_id", run.calls[0])

    def test_a_card_nvidia_smi_does_not_list_refuses_naming_it(self):
        with self.assertRaises(self.step1.GpuAssignmentError) as ctx:
            self.step1.assigned_card_buses("GPU-a,GPU-gone", _bus_run())
        self.assertIn("GPU-gone", str(ctx.exception))

    def test_an_unreadable_nvidia_smi_refuses(self):
        def broken(cmd, **kwargs):
            raise OSError("nvidia-smi: not found")
        for run in (broken, _bus_run(returncode=9), _bus_run("0, GPU-a\n"), _bus_run("0, GPU-a, bus 65\n"),
                    _bus_run("")):
            with self.subTest(run=run):
                with self.assertRaises(self.step1.GpuAssignmentError):
                    self.step1.assigned_card_buses("GPU-a", run)


class SetupGpu(Step1TestCase):
    def test_a_pinned_card_becomes_the_mask(self):
        os.environ["CUDA_VISIBLE_DEVICES"] = "GPU-b"
        self.assertTrue(self.step1.setup_gpu(DEVICES, run=_bus_run()))
        self.assertEqual(self.app.gpu_mask, 2)
        self.assertFalse(self.app.cpu_enable)

    def test_both_pinned_cards_become_both_bits(self):
        os.environ["CUDA_VISIBLE_DEVICES"] = "GPU-a,GPU-b"
        self.assertTrue(self.step1.setup_gpu(DEVICES, run=_bus_run()))
        self.assertEqual(self.app.gpu_mask, 3)

    def test_no_pin_enables_every_device_as_before_and_asks_nothing(self):
        for unpinned in (None, "", "  "):
            with self.subTest(unpinned=unpinned):
                if unpinned is not None:
                    os.environ["CUDA_VISIBLE_DEVICES"] = unpinned
                self.assertTrue(self.step1.setup_gpu(DEVICES, run=_never_run))
                self.assertEqual(self.app.gpu_mask, 3)

    def test_a_pinned_card_metashape_does_not_list_refuses_and_leaves_the_mask(self):
        os.environ["CUDA_VISIBLE_DEVICES"] = "GPU-a"
        for devices in ([DEVICES[1]], []):
            with self.subTest(devices=devices):
                with self.assertRaises(self.step1.GpuAssignmentError):
                    self.step1.setup_gpu(devices, run=_bus_run())
                self.assertEqual(self.app.gpu_mask, 0)

    def test_gpu_off_in_the_parameters_reads_nothing(self):
        os.environ["CUDA_VISIBLE_DEVICES"] = "GPU-gone"
        with mock.patch.object(self.step1, "USE_GPU", False):
            self.assertFalse(self.step1.setup_gpu(DEVICES, run=_never_run))
        self.assertEqual(self.app.gpu_mask, 0)

    def test_main_refuses_to_start_before_any_timepoint(self):
        os.environ["CUDA_VISIBLE_DEVICES"] = "GPU-gone"
        stubs = {"check_temp_free_space": None, "acquire_project_lock": None,
                 "frame_model_dirs": AssertionError("no timepoint may be looked at")}
        with mock.patch.multiple(self.step1, **{name: mock.MagicMock(side_effect=effect)
                                                for name, effect in stubs.items()}):
            with mock.patch.object(self.step1.subprocess, "run", _bus_run()):
                with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                    with self.assertRaises(SystemExit) as ctx:
                        self.step1.main()
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("GPU-gone", out.getvalue())
        self.assertEqual(self.app.gpu_mask, 0)


if __name__ == "__main__":
    unittest.main()

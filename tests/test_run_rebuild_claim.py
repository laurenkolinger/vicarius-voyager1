"""
Module:  tests/test_run_rebuild_claim.py
Purpose: Pin the helper the real rebuild check uses to claim the editor tier of the GPU ladder
         (tests/headless/real_gpu.py): the claim names a pid that covers the Metashape tree, a refused or
         waiting gate stops the start with the gate's sentence, the claim is released after the block even
         on an error, and the pinned cards become a gpu_mask. A stand-in gate stands for the platform's;
         the claims table is never asked and no Metashape starts.
Inputs:  none. Outputs: unittest results.

Run from github_repo:  python3 tests/test_run_rebuild_claim.py
"""
import atexit
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

# The live gate imports the registry library, which reads its root once at import: point it at a throwaway
# folder before anything here can import it, so no test of this file can write the live registry.
os.environ["VICARIUS_3D_REGISTRY_ROOT"] = tempfile.mkdtemp(prefix="claimtest-registry-")
atexit.register(shutil.rmtree, os.environ["VICARIUS_3D_REGISTRY_ROOT"], True)

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "headless"))

import real_gpu  # noqa: E402

BUS_LINES = ["0, GPU-aaaa, 00000000:41:00.0", "1, GPU-bbbb, 00000000:A1:00.0"]
DEVICES = [{"pci_bus_id": 0x41}, {"pci_bus_id": 0xA1}]


class FakeGate(object):
    """A stand-in for manualedit.gpu_gate that records what it was asked."""

    KIND_GUI = "gui"

    class GpuRefused(RuntimeError):
        """The gate's refusal."""

    def __init__(self, refuse=None, claim_decision="granted", claims=None):
        """Set what the gate answers."""
        self.refuse, self.claim_decision = refuse, claim_decision
        self.claims = claims if claims is not None else {"decision": "granted", "cards": ["GPU-bbbb"],
                                                         "env": {"CUDA_VISIBLE_DEVICES": "GPU-bbbb"}}
        self.calls = []

    def check_before_metashape(self, kind, purpose, initials, bench):
        """Record the call; refuse when told to."""
        self.calls.append(("check", kind, purpose, initials, bench))
        if self.refuse:
            raise self.GpuRefused(self.refuse)
        return {"decision": "granted", "claims": self.claims}

    def gui_launch_env(self, answer, base):
        """The environment the answer pins, over `base`."""
        merged = dict(base)
        merged.update(answer.get("env", {}))
        return merged

    def gui_cards(self, answer):
        """The cards the answer assigns."""
        return answer.get("cards")

    def claim_editor(self, job, psx, pid, by, cards=None):
        """Record the claim; answer with the configured decision."""
        self.calls.append(("claim", job, psx, pid, by, cards))
        return {"decision": self.claim_decision, "claim_id": "c1", "reason": "the table said so"}

    def release_editor(self, pid):
        """Record the release."""
        self.calls.append(("release", pid))
        return {"released": True, "absent": False, "reason": ""}


def make_claim(gate, **kwargs):
    """A CardClaim on `gate` with fixed names."""
    return real_gpu.CardClaim(gate, "rebuild-real", "TST_T1_2023_2025.psx", "scratch", "LO", "/scratch", **kwargs)


class CardClaimTests(unittest.TestCase):
    def test_a_granted_claim_names_this_process_and_the_gate_cards(self):
        gate = FakeGate()
        with make_claim(gate) as claim:
            self.assertEqual(claim.env, {"CUDA_VISIBLE_DEVICES": "GPU-bbbb"})
        self.assertEqual(gate.calls[1], ("claim", "rebuild-real", "TST_T1_2023_2025.psx", os.getpid(), "LO",
                                         ["GPU-bbbb"]))
        self.assertEqual(gate.calls[-1], ("release", os.getpid()))

    def test_a_refused_gate_raises_its_sentence_and_claims_nothing(self):
        gate = FakeGate(refuse="Graphics card 1 has 3.0 GB free.")
        with self.assertRaises(real_gpu.ClaimRefused) as ctx:
            with make_claim(gate):
                self.fail("the block must not run")
        self.assertEqual(str(ctx.exception), "Graphics card 1 has 3.0 GB free.")
        self.assertEqual([c[0] for c in gate.calls], ["check"])

    def test_a_claim_the_table_does_not_grant_raises_and_releases_nothing(self):
        for decision in ("wait", "refused", "unasked"):
            with self.subTest(decision=decision):
                gate = FakeGate(claim_decision=decision)
                with self.assertRaises(real_gpu.ClaimRefused) as ctx:
                    with make_claim(gate):
                        self.fail("the block must not run")
                self.assertIn(decision, str(ctx.exception))
                self.assertNotIn("release", [c[0] for c in gate.calls])

    def test_the_claim_is_released_when_the_block_fails(self):
        gate = FakeGate()
        with self.assertRaises(ZeroDivisionError):
            with make_claim(gate):
                1 / 0
        self.assertEqual(gate.calls[-1][0], "release")

    def test_a_bad_initials_error_from_the_gate_is_a_refusal(self):
        gate = FakeGate()
        gate.check_before_metashape = lambda *a: (_ for _ in ()).throw(ValueError("initials must be capitals"))
        with self.assertRaises(real_gpu.ClaimRefused):
            with make_claim(gate):
                pass

    def test_the_log_gets_one_line_per_step(self):
        lines = []
        with make_claim(FakeGate(), log=lines.append):
            pass
        self.assertEqual(len(lines), 2)
        self.assertIn("granted", lines[0])


class CoverageTests(unittest.TestCase):
    def test_the_claim_covers_a_child_and_a_grandchild_not_a_stranger(self):
        parents = {30: 20, 20: 10, 10: 5, 99: 1}
        self.assertEqual(real_gpu.claim_covers(10, 10, parents.get), 0)
        self.assertEqual(real_gpu.claim_covers(30, 10, parents.get), 2)
        self.assertIsNone(real_gpu.claim_covers(99, 10, parents.get))

    def test_the_walk_stops_after_the_watcher_limit(self):
        chain = {n: n - 1 for n in range(100, 80, -1)}
        self.assertEqual(real_gpu.claim_covers(100, 92, chain.get), 8)
        self.assertIsNone(real_gpu.claim_covers(100, 91, chain.get))

    def test_a_loop_in_the_parents_ends(self):
        self.assertIsNone(real_gpu.claim_covers(3, 9, {3: 4, 4: 3}.get))

    def test_a_real_child_is_covered_by_this_process(self):
        child = subprocess.Popen(["/bin/sleep", "5"])
        try:
            self.assertEqual(real_gpu.claim_covers(child.pid, os.getpid(), real_gpu.parent_pid), 1)
        finally:
            child.kill()
            child.wait()


class MaskTests(unittest.TestCase):
    def test_a_pinned_card_sets_its_bit(self):
        self.assertEqual(real_gpu.pinned_gpu_mask("GPU-bbbb", DEVICES, BUS_LINES), 0b10)
        self.assertEqual(real_gpu.pinned_gpu_mask("0", DEVICES, BUS_LINES), 0b01)
        self.assertEqual(real_gpu.pinned_gpu_mask("GPU-aaaa,1", DEVICES, BUS_LINES), 0b11)

    def test_no_pin_means_every_device(self):
        self.assertEqual(real_gpu.pinned_gpu_mask("", DEVICES, BUS_LINES), 0b11)
        self.assertEqual(real_gpu.pinned_gpu_mask(None, DEVICES, BUS_LINES), 0b11)

    def test_an_unknown_card_or_a_card_metashape_lacks_is_refused(self):
        with self.assertRaises(ValueError):
            real_gpu.pinned_gpu_mask("GPU-zzzz", DEVICES, BUS_LINES)
        with self.assertRaises(ValueError):
            real_gpu.pinned_gpu_mask("GPU-bbbb", DEVICES[:1], BUS_LINES)

    def test_garbage_card_lines_are_refused(self):
        with self.assertRaises(ValueError):
            real_gpu.pinned_gpu_mask("0", DEVICES, ["nonsense"])
        with self.assertRaises(ValueError):
            real_gpu.pinned_gpu_mask("0", DEVICES, ["0, GPU-a, nothex"])


class LoadGateTests(unittest.TestCase):
    def test_loading_the_gate_writes_no_bytecode(self):
        self.assertTrue(os.path.isdir(real_gpu.GATE_PARENT))
        gate = real_gpu.load_gate()
        self.assertTrue(callable(gate.claim_editor))
        self.assertTrue(sys.dont_write_bytecode)


if __name__ == "__main__":
    unittest.main()

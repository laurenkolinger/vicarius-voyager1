"""Tests for src/card_check.py and its use in step1.setup_gpu (package V09, narrowed).

Before step 1 builds, the cards Metashape is set to use must be the cards the
run was granted: CUDA_VISIBLE_DEVICES and the cards_assigned of the run's GPU
claim, both read with the platform's confinement tool. A claim's own "cards"
field is what the GPU watcher saw it hold, never its grant. No test calls nvidia-smi, reads the live
claim file or loads a card: every card list, claim file and /proc read is a
stand-in.
"""
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
sys.path.insert(0, SRC)
sys.path.insert(0, HERE)

import card_check  # noqa: E402
from test_progress_logging import MINIMAL_PARAMS, load_module  # noqa: E402  (step 1's stand-in loader)

# nvidia-smi --query-gpu=index,uuid,pci.bus_id on this box, and Metashape's device list for the same cards.
LINES = [(0, "GPU-aaaaaaaa-0000", 65), (1, "GPU-bbbbbbbb-1111", 161)]
BUS_TEXT = "0, GPU-aaaaaaaa-0000, 00000000:41:00.0\n1, GPU-bbbbbbbb-1111, 00000000:A1:00.0\n"
DEVICES = [{"name": "NVIDIA GeForce RTX 5090", "pci_bus_id": 65}, {"name": "NVIDIA GeForce RTX 5090", "pci_bus_id": 161}]
TIERS = [{"name": "voyager"}, {"name": "vega"}]
SELF, PARENT, GRANDPARENT = 4100, 4000, 1
# The confinement tool as it is on main (bd8b269) and on its fix branch (2fe7f81, which reads
# cards_assigned itself); card_check must give the same verdicts with either.
TOOL_FIXTURES = os.path.join(HERE, "fixtures", "gpu_confinement")
TOOL_MAIN = os.path.join(TOOL_FIXTURES, "bd8b269", "gpu_confinement.py")
TOOL_GRANT_BRANCH = os.path.join(TOOL_FIXTURES, "2fe7f81", "gpu_confinement.py")
# Malformed cards_assigned values: each is doubt, never a refusal.
MALFORMED = ("GPU-aaaaaaaa-0000", {"card": 0}, 1, ["junk"], [True], [["GPU-aaaaaaaa-0000"]],
             ["GPU-aaaaaaaa-0000", "junk"], ["GPU-ffffffff-9999"], [0.0], [-1], ["GPU-aaaa"], ["0"], [None])
START_TICKS = {SELF: 900, PARENT: 800, GRANDPARENT: 1}
PARENTS = {SELF: PARENT, PARENT: GRANDPARENT, GRANDPARENT: 0}


def read_proc(pid, name):
    """A stand-in /proc: stat lines for this process, its parent and init; nothing else is readable."""
    if name != "stat" or pid not in START_TICKS:
        raise OSError(f"/proc/{pid}/{name} is not readable here")
    fields = ["S", str(PARENTS[pid])] + ["0"] * 17 + [str(START_TICKS[pid])]
    return f"{pid} (python3) {' '.join(fields)}".encode()


class _Claims(unittest.TestCase):
    """A throwaway claim file per test, judged with the tool as it is on main."""

    TOOL_FILE = TOOL_MAIN

    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="card_check_")
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.claims_path = os.path.join(self.folder, "gpu_claims.json")
        self.tool = card_check.load_tool(self.TOOL_FILE)

    def claim(self, cards, pid=PARENT, ticks=None, run_id="batch_x-turn004", observed=(), raw=False):
        """Write one claim granted `cards` (indexes, or raw cards_assigned values); `observed` is what the watcher saw."""
        ticks = START_TICKS[pid] if ticks is None else ticks
        assigned = list(cards) if raw else [LINES[index][1] for index in cards]
        with open(self.claims_path, "w", encoding="utf-8") as handle:
            json.dump({"claims": {"c1": {"pid": pid, "tier": "voyager", "run_id": run_id, "cards": list(observed),
                                         "cards_assigned": assigned, "start_ticks": ticks}}}, handle)

    def check(self, mask, pin=None, devices=DEVICES, lines=LINES):
        environ = {} if pin is None else {"CUDA_VISIBLE_DEVICES": pin}
        asked = []

        def card_lines():
            asked.append(True)
            return list(lines)

        verdict = card_check.before_build(mask, devices, card_lines, environ, SELF, claims_path=self.claims_path,
                                          read_proc=read_proc, tool=self.tool, tiers=TIERS)
        verdict["asked"] = bool(asked)
        return verdict


class BeforeBuildTests(_Claims):
    def test_one_granted_card_with_the_other_card_left_alone_agrees(self):
        self.claim([1])
        verdict = self.check(0b10, pin="GPU-bbbbbbbb-1111")
        self.assertEqual((verdict["verdict"], verdict["granted"], verdict["selected"]), ("agree", [1], [1]))

    def test_one_granted_card_while_metashape_would_use_both_disagrees(self):
        """The live folder's unsaved change removes the pin after the grant: Metashape would use both cards."""
        self.claim([0])
        verdict = self.check(0b11)
        self.assertEqual((verdict["verdict"], verdict["granted"], verdict["selected"]), ("disagree", [0], [0, 1]))
        self.assertEqual(verdict["sentence"],
                         "Step 1 did not start the build because Metashape is set to use cards 0 and 1, but this run "
                         "was granted card 0 (the claim of run batch_x-turn004 was granted card 0).")

    def test_two_granted_cards_agree(self):
        self.claim([0, 1])
        verdict = self.check(0b11, pin="GPU-aaaaaaaa-0000,GPU-bbbbbbbb-1111")
        self.assertEqual((verdict["verdict"], verdict["selected"]), ("agree", [0, 1]))

    def test_device_numbering_that_differs_from_nvidia_smi_is_matched_by_bus(self):
        """GPU device numbering changes: Metashape lists the cards in the other order."""
        self.claim([1])
        reversed_devices = list(reversed(DEVICES))
        self.assertEqual(self.check(0b01, pin="1", devices=reversed_devices)["verdict"], "agree")
        wrong = self.check(0b10, pin="1", devices=reversed_devices)
        self.assertEqual((wrong["verdict"], wrong["selected"]), ("disagree", [0]))

    def test_the_pin_and_the_claim_naming_different_cards_disagree(self):
        self.claim([0])
        verdict = self.check(0b10, pin="GPU-bbbbbbbb-1111")
        self.assertEqual((verdict["verdict"], verdict["granted"]), ("disagree", []))
        self.assertIn("CUDA_VISIBLE_DEVICES names card 1", verdict["sentence"])
        self.assertIn("the claim of run batch_x-turn004 was granted card 0", verdict["sentence"])

    def test_no_card_granted_and_no_claim_cannot_tell_and_asks_nvidia_smi_nothing(self):
        for pin in (None, "", "  "):
            with self.subTest(pin=pin):
                verdict = self.check(0b11, pin=pin)
                self.assertEqual((verdict["verdict"], verdict["asked"]), ("cannot_tell", False))
                self.assertIn("no card grant to compare", verdict["sentence"])

    def test_a_stale_claim_is_no_grant_and_says_why(self):
        self.claim([0], ticks=12345)
        verdict = self.check(0b11)
        self.assertEqual(verdict["verdict"], "cannot_tell")
        self.assertIn("so the claim is stale", verdict["sentence"])
        pinned = self.check(0b01, pin="0")
        self.assertEqual(pinned["verdict"], "agree")

    def test_a_claim_of_a_process_further_up_counts(self):
        self.claim([1], pid=PARENT)
        self.assertEqual(self.check(0b10)["verdict"], "agree")

    def test_a_claim_file_that_cannot_be_read_is_said_and_the_pin_still_counts(self):
        """Scheduler unavailable during a new request: the claim cannot be read."""
        with open(self.claims_path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        bare = self.check(0b11)
        self.assertEqual(bare["verdict"], "cannot_tell")
        self.assertIn("could not be read as claims", bare["sentence"])
        self.assertEqual(self.check(0b01, pin="0")["verdict"], "agree")

    def test_a_claim_of_a_tier_the_ladder_does_not_know_does_not_count(self):
        with open(self.claims_path, "w", encoding="utf-8") as handle:
            json.dump({"claims": {"c1": {"pid": PARENT, "tier": "nobody", "run_id": "x", "cards": [0],
                                         "start_ticks": START_TICKS[PARENT]}}}, handle)
        self.assertEqual(self.check(0b11)["verdict"], "cannot_tell")

    def test_a_card_list_that_cannot_be_read_cannot_tell(self):
        self.claim([0])

        def broken():
            raise card_check.CardListUnreadable("nvidia-smi exited 9 when asked for the cards' PCI bus")

        verdict = card_check.before_build(0b11, DEVICES, broken, {}, SELF, claims_path=self.claims_path,
                                          read_proc=read_proc, tool=self.tool, tiers=TIERS)
        self.assertEqual(verdict["verdict"], "cannot_tell")
        self.assertIn("nvidia-smi exited 9", verdict["sentence"])

    def test_the_cards_a_claim_was_seen_holding_are_never_read_as_its_grant(self):
        self.claim([0], observed=[0, 1])
        self.assertEqual(self.check(0b11)["verdict"], "disagree")
        self.claim([1], observed=[])
        self.assertEqual(self.check(0b10)["verdict"], "agree")

    def test_a_claim_with_no_card_of_its_own_covers_every_card(self):
        """The shape of the live Voyager 1 claim: cards_assigned empty, the watcher saw both cards."""
        self.claim([], observed=[0, 1])
        verdict = self.check(0b11)
        self.assertEqual((verdict["verdict"], verdict["granted"]), ("agree", [0, 1]))
        self.assertIn("names no card of its own, so it covers every card", verdict["sentence"])

    def test_a_malformed_grant_is_doubt_and_never_a_refusal(self):
        """V1: a corrupt or hand-edited cards_assigned warns with its type and the claim file, and the build goes on."""
        for bad in MALFORMED:
            with self.subTest(bad=bad):
                self.claim(bad, raw=True)
                verdict = self.check(0b11)
                self.assertEqual(verdict["verdict"], "cannot_tell", verdict)
                self.assertIn(self.claims_path, verdict["sentence"])
                self.assertIn("cards_assigned", verdict["sentence"])
                kind = type(bad).__name__ if not isinstance(bad, list) else "list"
                self.assertIn(kind, verdict["sentence"])

    def test_a_malformed_value_is_never_quoted_past_80_characters(self):
        self.claim(["GPU-" + "f" * 500], raw=True)
        verdict = self.check(0b11)
        self.assertEqual(verdict["verdict"], "cannot_tell")
        self.assertNotIn("f" * 81, verdict["sentence"])

    def test_a_valid_grant_by_index_counts_as_by_uuid(self):
        self.claim([1], raw=True)
        self.assertEqual(self.check(0b10)["verdict"], "agree")
        self.assertEqual(self.check(0b11)["verdict"], "disagree")

    def test_a_missing_grant_field_covers_every_card(self):
        with open(self.claims_path, "w", encoding="utf-8") as handle:
            json.dump({"claims": {"c1": {"pid": PARENT, "tier": "voyager", "run_id": "r", "cards": [],
                                         "start_ticks": START_TICKS[PARENT]}}}, handle)
        self.assertEqual(self.check(0b11)["verdict"], "agree")

    def test_the_tool_that_is_read_is_the_platform_confinement_tool(self):
        self.assertEqual(os.path.basename(self.tool.__file__), "gpu_confinement.py")
        self.assertTrue(hasattr(self.tool, "find_claim") and hasattr(self.tool, "parse_visible_devices"))
        self.assertEqual(os.path.abspath(card_check.load_tool().__file__), os.path.abspath(card_check.tool_path()))
        with self.assertRaises(card_check.CardCheckUnavailable):
            card_check.load_tool(os.path.join(self.folder, "missing_tool.py"))


class BeforeBuildWithTheToolsGrantFixTests(BeforeBuildTests):
    """The same cases with the tool of branch work/20261231-gpu-confinement-grant (2fe7f81)."""

    TOOL_FILE = TOOL_GRANT_BRANCH


class Step1SetupGpuTests(unittest.TestCase):
    """setup_gpu refuses before the build on a disagreement and warns when it cannot tell."""

    @classmethod
    def setUpClass(cls):
        cls.project = tempfile.mkdtemp(prefix="card_check_cfg_")
        with open(os.path.join(cls.project, "analysis_params.yaml"), "w", encoding="utf-8") as fh:
            fh.write(MINIMAL_PARAMS)
        cls.step1 = load_module("step1", cls.project)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.project, ignore_errors=True)

    def setUp(self):
        self.app = types.SimpleNamespace(gpu_mask=0, cpu_enable=True, enumGPUDevices=lambda: list(DEVICES))
        self.folder = tempfile.mkdtemp(prefix="card_check_step1_")
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.claims_path = os.path.join(self.folder, "gpu_claims.json")
        for patcher in (mock.patch.object(self.step1.Metashape, "app", self.app, create=True),
                        mock.patch.object(self.step1, "USE_GPU", True),
                        mock.patch.object(card_check, "CLAIMS_PATH", self.claims_path),
                        mock.patch.object(card_check, "_read_proc", read_proc),
                        mock.patch.object(card_check, "_tiers", lambda tool: TIERS),
                        mock.patch.object(self.step1.os, "getpid", return_value=SELF),
                        mock.patch.dict(os.environ)):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)

    def run_stub(self, cmd, **kwargs):
        return types.SimpleNamespace(stdout=BUS_TEXT, returncode=0)

    def test_a_disagreement_refuses_before_the_build_and_leaves_the_mask(self):
        with open(self.claims_path, "w", encoding="utf-8") as handle:
            json.dump({"claims": {"c1": {"pid": PARENT, "tier": "voyager", "run_id": "batch_x-turn004", "cards": [],
                                         "cards_assigned": [LINES[0][1]], "start_ticks": START_TICKS[PARENT]}}}, handle)
        with self.assertRaises(self.step1.GpuAssignmentError) as caught:
            self.step1.setup_gpu(DEVICES, run=self.run_stub)
        self.assertIn("Metashape is set to use cards 0 and 1, but this run was granted card 0", str(caught.exception))
        self.assertEqual(self.app.gpu_mask, 0)

    def test_an_agreement_sets_the_mask(self):
        os.environ["CUDA_VISIBLE_DEVICES"] = "GPU-bbbbbbbb-1111"
        with self.assertLogs(level="INFO") as logs:
            self.assertTrue(self.step1.setup_gpu(DEVICES, run=self.run_stub))
        self.assertEqual(self.app.gpu_mask, 2)
        self.assertTrue(any("the cards this run was granted" in line for line in logs.output), logs.output)

    def test_each_malformed_grant_warns_and_builds(self):
        for bad in MALFORMED:
            with self.subTest(bad=bad):
                with open(self.claims_path, "w", encoding="utf-8") as handle:
                    json.dump({"claims": {"c1": {"pid": PARENT, "tier": "voyager", "run_id": "r", "cards": [],
                                                 "cards_assigned": bad, "start_ticks": START_TICKS[PARENT]}}}, handle)
                self.app.gpu_mask = 0
                with self.assertLogs(level="WARNING") as logs:
                    self.assertTrue(self.step1.setup_gpu(DEVICES, run=self.run_stub))
                self.assertEqual(self.app.gpu_mask, 3)
                self.assertTrue(any(self.claims_path in line for line in logs.output), logs.output)

    def test_no_grant_warns_and_goes_on_with_every_card(self):
        with self.assertLogs(level="WARNING") as logs:
            self.assertTrue(self.step1.setup_gpu(DEVICES, run=self.run_stub))
        self.assertEqual(self.app.gpu_mask, 3)
        self.assertTrue(any("no card grant to compare" in line for line in logs.output), logs.output)


if __name__ == "__main__":
    unittest.main()

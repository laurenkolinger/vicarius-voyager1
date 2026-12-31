"""Tests for Voyager 1 on both cards: src/both_cards.py, step 1's card check and the mask in the results.

Voyager 1 always runs on both graphics cards (Lauren, 2026-12-29: "Voyager 1 always runs on both RTX 5090s";
2026-12-31: "the card check needs to fucking ease up. dont worry . it must run on both cards."). So:

- a build whose GPU claim names one card while Metashape uses both STARTS; the launcher makes the claim name both
  cards and says so in one plain line; step 1's card check never refuses a build over the cards;
- the launcher waits, and never fails, only where the GPU right of way asks a VOYAGER run to wait: while another
  VOYAGER run or a manual edit window holds a card this run is not yet granted;
- each built result records the Metashape card mask the build used.

No test calls nvidia-smi, reads the live claim file, sends a request to port 5090 or loads a card: every card list,
claim file, /proc read, right-of-way answer, release and claim is a stand-in.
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
import time_point_result  # noqa: E402
from test_progress_logging import MINIMAL_PARAMS, load_module  # noqa: E402  (step 1's stand-in loader)

UUID0, UUID1 = "GPU-aaaaaaaa-0000", "GPU-bbbbbbbb-1111"
CARD_TEXT = f"0, {UUID0}\n1, {UUID1}\n"
BUS_TEXT = f"0, {UUID0}, 00000000:41:00.0\n1, {UUID1}, 00000000:A1:00.0\n"
DEVICES = [{"name": "NVIDIA GeForce RTX 5090", "pci_bus_id": 65}, {"name": "NVIDIA GeForce RTX 5090", "pci_bus_id": 161}]
TIERS = [{"name": "voyager"}, {"name": "vega"}, {"name": "editor"}, {"name": "vesper"}]
SELF, PARENT, GRANDPARENT, EDITOR, OTHER_VOYAGER = 4100, 4000, 1, 5000, 6000
START_TICKS = {SELF: 900, PARENT: 800, GRANDPARENT: 1, EDITOR: 700, OTHER_VOYAGER: 600}
PARENTS = {SELF: PARENT, PARENT: GRANDPARENT, GRANDPARENT: 0, EDITOR: GRANDPARENT, OTHER_VOYAGER: GRANDPARENT}
TOOL_FILE = os.path.join(HERE, "fixtures", "gpu_confinement", "bd8b269", "gpu_confinement.py")
RUN_ID = "batch_x-turn004"


def read_proc(pid, name):
    """A stand-in /proc: stat lines for the processes above; nothing else is readable."""
    if name != "stat" or pid not in START_TICKS:
        raise OSError(f"/proc/{pid}/{name} is not readable here")
    fields = ["S", str(PARENTS[pid])] + ["0"] * 17 + [str(START_TICKS[pid])]
    return f"{pid} (python3) {' '.join(fields)}".encode()


def entry(pid, tier, run_id, assigned):
    """One claim as the desktop writes it."""
    return {"pid": pid, "tier": tier, "module": "3D_phase_1" if tier == "voyager" else "manual_edit",
            "run_id": run_id, "by": "LO", "cards": [], "cards_assigned": list(assigned),
            "start_ticks": START_TICKS[pid]}


def granted(*uuids):
    """A granted right-of-way answer naming these go cards ([] means every card, the no-split answer)."""
    return {"decision": "granted", "holders": [], "message": "",
            "cards": [{"index": [UUID0, UUID1].index(u), "uuid": u} for u in uuids]}


class _Launcher(unittest.TestCase):
    """One throwaway claim file per test and stand-ins for every call out of both_cards."""

    def setUp(self):
        import both_cards
        self.both_cards = both_cards
        self.folder = tempfile.mkdtemp(prefix="both_cards_")
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.claims_path = os.path.join(self.folder, "gpu_claims.json")
        self.tool = card_check.load_tool(TOOL_FILE)
        self.said, self.slept, self.released, self.claimed = [], [], [], []
        self.answers = []
        self.claim_answers = []
        self.now = [0.0]

    def write_claims(self, *entries):
        with open(self.claims_path, "w", encoding="utf-8") as handle:
            json.dump({"claims": {f"c{n}": e for n, e in enumerate(entries)}}, handle)

    def ask(self):
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    def release(self, pid=None, claim_id=None):
        self.released.append(pid)
        return {"released": True, "claim_id": "c0"}

    def claim_fn(self, **kwargs):
        self.claimed.append(kwargs)
        return self.claim_answers.pop(0) if self.claim_answers else {"decision": "granted", "claim_id": "c9"}

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now[0] += seconds

    def run_card_query(self, cmd, **kwargs):
        return types.SimpleNamespace(stdout=CARD_TEXT, returncode=0)

    def go(self, environ=None):
        return self.both_cards.run_on_both_cards(
            SELF, environ={} if environ is None else environ, ask=self.ask, release=self.release,
            claim_fn=self.claim_fn, run=self.run_card_query, sleep=self.sleep, clock=lambda: self.now[0],
            say=self.said.append, tool=self.tool, claims_path=self.claims_path, read_proc=read_proc, tiers=TIERS)


class OneCardClaimTests(_Launcher):
    def test_a_one_card_claim_is_made_to_name_both_cards_and_one_line_says_so(self):
        self.write_claims(entry(PARENT, "voyager", RUN_ID, [UUID0]))
        self.answers = [granted(UUID0, UUID1)]
        facts = self.go()
        self.assertEqual(self.released, [PARENT])
        self.assertEqual(len(self.claimed), 1)
        self.assertEqual(self.claimed[0]["cards"], [UUID0, UUID1])
        self.assertEqual((self.claimed[0]["pid"], self.claimed[0]["run_id"], self.claimed[0]["tier"]),
                         (PARENT, RUN_ID, "voyager"))
        self.assertEqual(self.claimed[0]["module"], "3D_phase_1")
        self.assertEqual(self.slept, [])
        self.assertTrue(facts["claim_corrected"])
        self.assertEqual((facts["claim_named"], facts["cards"]), ([0], [0, 1]))
        lines = [line for line in self.said if "claim" in line]
        self.assertEqual(len(lines), 1, self.said)
        self.assertIn(f"the claim of run {RUN_ID} named card 0", lines[0])
        self.assertIn("now names cards 0 and 1", lines[0])
        self.assertIn("both cards", lines[0])

    def test_the_no_split_answer_counts_as_every_card(self):
        self.write_claims(entry(PARENT, "voyager", RUN_ID, [UUID1]))
        self.answers = [granted()]
        self.assertTrue(self.go()["claim_corrected"])
        self.assertEqual(self.claimed[0]["cards"], [UUID0, UUID1])

    def test_a_manual_edit_window_on_the_other_card_is_waited_for_never_failed(self):
        """The ladder grants VOYAGER only card 0 while the window's card 1 lacks the memory gpu_ladder.yaml names."""
        self.write_claims(entry(PARENT, "voyager", RUN_ID, [UUID0]), entry(EDITOR, "editor", "me_BTY_T2", [UUID1]))
        self.answers = [granted(UUID0), granted(UUID0), granted(UUID0, UUID1)]
        facts = self.go()
        self.assertEqual(self.slept, [self.both_cards.WAIT_POLL_S] * 2)
        self.assertTrue(facts["claim_corrected"])
        self.assertEqual(self.claimed[0]["cards"], [UUID0, UUID1])
        waits = [line for line in self.said if "waits" in line]
        self.assertEqual(len(waits), 1, self.said)
        self.assertIn("me_BTY_T2", waits[0])
        self.assertIn("card 1", waits[0])
        self.assertTrue(any("both cards are free" in line for line in self.said), self.said)

    def test_a_wait_answer_is_waited_for(self):
        self.write_claims(entry(PARENT, "voyager", RUN_ID, [UUID0]), entry(EDITOR, "editor", "me_job", [UUID1]))
        self.answers = [{"decision": "wait", "holders": [], "message": "card 1 has 9000 MB free, 24000 needed."},
                        granted(UUID0, UUID1)]
        self.assertTrue(self.go()["claim_corrected"])
        self.assertEqual(self.slept, [self.both_cards.WAIT_POLL_S])
        self.assertTrue(any("card 1 has 9000 MB free" in line for line in self.said), self.said)

    def test_another_voyager_run_on_the_other_card_is_waited_for(self):
        self.write_claims(entry(PARENT, "voyager", RUN_ID, [UUID0]),
                          entry(OTHER_VOYAGER, "voyager", "batch_y-turn001", [UUID1]))
        self.answers = [granted(UUID0), granted(UUID0, UUID1)]
        self.assertTrue(self.go()["claim_corrected"])
        self.assertEqual(self.slept, [self.both_cards.WAIT_POLL_S])

    def test_a_long_wait_says_so_every_half_hour_and_never_ends_the_run(self):
        self.write_claims(entry(PARENT, "voyager", RUN_ID, [UUID0]), entry(EDITOR, "editor", "me_job", [UUID1]))
        rounds = int(2 * self.both_cards.WAIT_REPORT_S / self.both_cards.WAIT_POLL_S) + 1
        self.answers = [granted(UUID0)] * rounds + [granted(UUID0, UUID1)]
        facts = self.go()
        self.assertTrue(facts["claim_corrected"])
        self.assertEqual(len(self.slept), rounds)
        self.assertEqual(len([line for line in self.said if "still waits" in line]), 2, self.said)

    def test_a_card_nothing_waitable_holds_is_not_waited_for_and_the_run_goes_on_both_cards(self):
        """A matrix light or a process VICARIUS did not start keeps card 1 from VOYAGER: no wait, no refusal."""
        self.write_claims(entry(PARENT, "voyager", RUN_ID, [UUID0]))
        self.answers = [granted(UUID0)]
        facts = self.go()
        self.assertEqual((self.slept, self.released, self.claimed), ([], [], []))
        self.assertFalse(facts["claim_corrected"])
        self.assertTrue(any("runs on cards 0 and 1 all the same" in line for line in self.said), self.said)

    def test_a_dead_window_s_claim_is_not_waited_for(self):
        dead = dict(entry(EDITOR, "editor", "me_job", [UUID1]), pid=7777)
        self.write_claims(entry(PARENT, "voyager", RUN_ID, [UUID0]), dead)
        self.answers = [granted(UUID0)]
        self.go()
        self.assertEqual(self.slept, [])

    def test_a_widening_the_ladder_refuses_puts_the_old_claim_back_and_the_run_goes_on(self):
        self.write_claims(entry(PARENT, "voyager", RUN_ID, [UUID0]))
        self.answers = [granted(UUID0, UUID1)]
        self.claim_answers = [{"decision": "wait", "message": "card 1 is short of memory."},
                              {"decision": "granted", "claim_id": "c8"}]
        facts = self.go()
        self.assertFalse(facts["claim_corrected"])
        self.assertEqual([c["cards"] for c in self.claimed], [[UUID0, UUID1], [UUID0]])
        self.assertTrue(any("could not be made to name both cards" in line for line in self.said), self.said)

    def test_a_claim_that_cannot_be_released_is_left_as_it_is(self):
        self.write_claims(entry(PARENT, "voyager", RUN_ID, [UUID0]))
        self.answers = [granted(UUID0, UUID1)]
        self.release = lambda pid=None, claim_id=None: {"error": "no claim for pid 4000"}
        facts = self.go()
        self.assertFalse(facts["claim_corrected"])
        self.assertEqual(self.claimed, [])


class NothingToCorrectTests(_Launcher):
    def test_a_claim_naming_no_card_covers_both_and_nothing_is_asked(self):
        self.write_claims(entry(PARENT, "voyager", RUN_ID, []))
        self.answers = [RuntimeError]
        facts = self.go()
        self.assertEqual((self.released, self.claimed, self.slept), ([], [], []))
        self.assertFalse(facts["claim_corrected"])
        self.assertEqual(facts["claim_named"], [0, 1])
        self.assertEqual(len(self.said), 1, self.said)
        self.assertIn("covers every card", self.said[0])

    def test_a_claim_naming_both_cards_is_left_alone(self):
        self.write_claims(entry(PARENT, "voyager", RUN_ID, [UUID1, UUID0]))
        self.answers = [RuntimeError]
        self.go()
        self.assertEqual((self.released, self.claimed), ([], []))

    def test_no_claim_says_so_and_asks_nothing(self):
        self.write_claims()
        self.answers = [RuntimeError]
        facts = self.go()
        self.assertEqual((self.released, self.claimed, self.slept), ([], [], []))
        self.assertIsNone(facts["claim_named"])
        self.assertTrue(any("no GPU claim names this run" in line for line in self.said), self.said)

    def test_an_unreachable_desktop_is_not_waited_for(self):
        self.write_claims(entry(PARENT, "voyager", RUN_ID, [UUID0]))
        self.answers = [{"decision": "unregistered", "reason": "connection refused"}]
        facts = self.go()
        self.assertEqual((self.released, self.claimed, self.slept), ([], [], []))
        self.assertFalse(facts["claim_corrected"])

    def test_the_bypass_switch_reads_and_asks_nothing(self):
        self.answers = [RuntimeError]
        facts = self.go(environ={"VICARIUS_GPU_BYPASS": "1"})
        self.assertEqual((self.released, self.claimed, self.slept), ([], [], []))
        self.assertEqual(len(self.said), 1)
        self.assertIsNone(facts["claim_named"])

    def test_any_error_is_one_line_and_the_run_goes_on(self):
        self.write_claims(entry(PARENT, "voyager", RUN_ID, [UUID0]))
        for broken in ("ask", "run_card_query", "claim_fn"):
            with self.subTest(broken=broken):
                self.said.clear()
                self.answers = [granted(UUID0, UUID1)]
                with mock.patch.object(self, broken, side_effect=OSError("gone")):
                    facts = self.go()
                self.assertFalse(facts["claim_corrected"])
                self.assertTrue(any("OSError" in line for line in self.said), self.said)

    def test_a_malformed_card_list_is_one_line(self):
        self.write_claims(entry(PARENT, "voyager", RUN_ID, [UUID0]))
        self.run_card_query = lambda cmd, **kw: types.SimpleNamespace(stdout="garbage\n", returncode=0)
        self.answers = [granted(UUID0, UUID1)]
        facts = self.go()
        self.assertFalse(facts["claim_corrected"])
        self.assertEqual(len(self.said), 1, self.said)


class LauncherWiringTests(unittest.TestCase):
    """run_phase1 drops the pin and then makes the claim name both cards, before Metashape is looked for."""

    def test_the_pin_is_dropped_and_the_claim_is_widened_with_this_process_s_id(self):
        import both_cards
        import run_phase1
        calls = []
        with mock.patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": UUID0}), \
                mock.patch.object(both_cards, "run_on_both_cards",
                                  side_effect=lambda pid, **kw: calls.append((pid, os.environ.get(
                                      "CUDA_VISIBLE_DEVICES")))):
            run_phase1._see_every_card()
        self.assertEqual(calls, [(os.getpid(), None)])


class Step1BuildsOnBothCardsTests(unittest.TestCase):
    """Step 1's card check logs a one-card claim and builds on both cards; the mask goes into the results."""

    @classmethod
    def setUpClass(cls):
        cls.project = tempfile.mkdtemp(prefix="both_cards_cfg_")
        with open(os.path.join(cls.project, "analysis_params.yaml"), "w", encoding="utf-8") as fh:
            fh.write(MINIMAL_PARAMS)
        cls.step1 = load_module("step1", cls.project)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.project, ignore_errors=True)

    def setUp(self):
        self.app = types.SimpleNamespace(gpu_mask=0, cpu_enable=True, enumGPUDevices=lambda: list(DEVICES))
        self.folder = tempfile.mkdtemp(prefix="both_cards_step1_")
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

    def test_a_both_card_build_with_a_one_card_claim_starts_and_says_so_in_one_line(self):
        with open(self.claims_path, "w", encoding="utf-8") as handle:
            json.dump({"claims": {"c1": entry(PARENT, "voyager", RUN_ID, [UUID0])}}, handle)
        with self.assertLogs(level="INFO") as logs:
            self.assertTrue(self.step1.setup_gpu(DEVICES, run=self.run_stub))
        self.assertEqual(self.app.gpu_mask, 3)
        lines = [line for line in logs.output if "GPU card check" in line]
        self.assertEqual(len(lines), 1, logs.output)
        self.assertIn("Metashape is set to use cards 0 and 1", lines[0])
        self.assertIn("this run was granted card 0", lines[0])
        self.assertIn("Voyager 1 runs on both cards", lines[0])
        self.assertNotIn("did not start", lines[0])
        self.assertEqual(self.step1.GPU_USED, {"gpu_mask": 3, "gpu_cards": [0, 1]})

    def test_the_card_check_never_refuses_over_the_cards(self):
        """Every disagreement the card check can find is a log line: the pin and the claim apart included."""
        with open(self.claims_path, "w", encoding="utf-8") as handle:
            json.dump({"claims": {"c1": entry(PARENT, "voyager", RUN_ID, [UUID0])}}, handle)
        os.environ["CUDA_VISIBLE_DEVICES"] = UUID1
        self.assertTrue(self.step1.setup_gpu(DEVICES, run=self.run_stub))
        self.assertEqual(self.app.gpu_mask, 2)
        self.assertEqual(self.step1.GPU_USED, {"gpu_mask": 2, "gpu_cards": [1]})

    def test_the_mask_used_goes_into_the_built_result(self):
        self.step1.GPU_USED.clear()
        self.step1.GPU_USED.update(gpu_mask=3, gpu_cards=[0, 1])
        with mock.patch.object(self.step1.time_point_result, "record_proven_build") as record:
            self.step1._record_proven_build("BTY_T2_2024_pbl", "/x/BTY_T2.psx")
        self.assertEqual(record.call_args.kwargs["code_extra"], {"gpu_mask": 3, "gpu_cards": [0, 1]})


class ResultCarriesTheMaskTests(unittest.TestCase):
    """The run's code facts in each result file: code_commit, code_dirty and now code_gpu_mask, code_gpu_cards."""

    RUN = {"id": RUN_ID, "started_at": "2026-12-31T19:00:00-04:00"}

    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="both_cards_result_")
        self.addCleanup(shutil.rmtree, self.folder, True)

    def test_a_built_result_records_the_mask_and_the_cards(self):
        result = time_point_result.proven_build("BTY_T2_2024_pbl", self.folder, "/x/BTY_T2.psx", run=self.RUN,
                                                code={"commit": "a" * 40, "dirty": False, "gpu_mask": 3,
                                                      "gpu_cards": [0, 1]})
        self.assertEqual((result["code_gpu_mask"], result["code_gpu_cards"]), (3, [0, 1]))

    def test_a_result_without_the_mask_has_no_mask_fields(self):
        result = time_point_result.proven_build("BTY_T2_2024_pbl", self.folder, "/x/BTY_T2.psx", run=self.RUN,
                                                code={"commit": "a" * 40, "dirty": False})
        self.assertNotIn("code_gpu_mask", result)

    def test_a_mask_that_is_not_a_card_mask_is_refused_by_the_reader(self):
        good = time_point_result.proven_build("BTY_T2_2024_pbl", self.folder, "/x/BTY_T2.psx", run=self.RUN,
                                              code={"commit": "a" * 40, "dirty": False, "gpu_mask": 3,
                                                    "gpu_cards": [0, 1]})
        for field, bad in (("code_gpu_mask", True), ("code_gpu_mask", -1), ("code_gpu_mask", "3"),
                           ("code_gpu_cards", [True]), ("code_gpu_cards", "0,1"), ("code_gpu_cards", [-1])):
            with self.subTest(field=field, bad=bad):
                with self.assertRaises(time_point_result.ResultError):
                    time_point_result.validate(dict(good, **{field: bad}))

    def test_step1_s_record_merges_the_mask_into_the_run_s_code_facts(self):
        context = {"run": self.RUN, "run_folder": "run_x", "setup_run_id": "", "code": {"commit": "b" * 40,
                                                                                        "dirty": True}}
        environ = {time_point_result.CONTEXT_ENV: time_point_result.context_to_env(context)}
        with mock.patch.object(time_point_result, "write_result", side_effect=lambda folder, result: result):
            result = time_point_result.record_proven_build(self.folder, "BTY_T2_2024_pbl", "/x/BTY_T2.psx",
                                                           environ=environ, say=print,
                                                           code_extra={"gpu_mask": 3, "gpu_cards": [0, 1]})
        self.assertEqual((result["code_commit"], result["code_gpu_mask"], result["code_gpu_cards"]),
                         ("b" * 40, 3, [0, 1]))


if __name__ == "__main__":
    unittest.main()

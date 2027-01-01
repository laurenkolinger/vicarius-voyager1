"""Tests for Voyager 1 on both cards: src/both_cards.py, step 1's card check and the mask in the results.

Voyager 1 always runs on both graphics cards (Lauren, 2026-12-29: "Voyager 1 always runs on both RTX 5090s";
2026-12-31: "the card check needs to fucking ease up. dont worry . it must run on both cards."). So:

- a build whose GPU claim names one card while Metashape uses both STARTS; the launcher makes the claim name both
  cards and says so in one plain line; step 1's card check never refuses a build over the cards;
- the launcher waits, and never fails, only where the GPU right of way asks a VOYAGER run to wait: while another
  VOYAGER run or a manual edit window holds a card this run is not yet granted;
- that wait is never skipped: the claims and the processes on the cards are read again until they agree or a short
  limit passes, a Metashape on a card with no GPU claim is taken for a manual edit window, and a desktop that does not
  answer hands the judgement to the cards and the ladder file read directly, so the run waits until the window has
  closed or its card has the memory;
- each built result records the Metashape card mask the build used.

No test calls nvidia-smi, reads the live claim file or the live ladder file, reads /proc, sends a request to port
5090 or loads a card: every card list, process list, claim file, ladder file, /proc read, right-of-way answer,
release and claim is a stand-in.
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
SELF, PARENT, GRANDPARENT, EDITOR, OTHER_VOYAGER, VEGA = 4100, 4000, 1, 5000, 6000, 6500
# The Metashape of a manual edit window and of another VOYAGER run are children of the claimed processes; a bare
# Metashape belongs to no claim.
EDITOR_METASHAPE, OTHER_METASHAPE, BARE_METASHAPE = 5001, 6001, 7001
METASHAPES = (EDITOR_METASHAPE, OTHER_METASHAPE, BARE_METASHAPE)
START_TICKS = {SELF: 900, PARENT: 800, GRANDPARENT: 1, EDITOR: 700, OTHER_VOYAGER: 600, VEGA: 650,
               EDITOR_METASHAPE: 701, OTHER_METASHAPE: 601, BARE_METASHAPE: 750}
PARENTS = {SELF: PARENT, PARENT: GRANDPARENT, GRANDPARENT: 0, EDITOR: GRANDPARENT, OTHER_VOYAGER: GRANDPARENT,
           VEGA: GRANDPARENT, EDITOR_METASHAPE: EDITOR, OTHER_METASHAPE: OTHER_VOYAGER, BARE_METASHAPE: GRANDPARENT}
METASHAPE_ARGV = ("/home/bizon/applications/metashape-pro_2_2_2_amd64/metashape-pro/metashape", "BTY_T2_2023.psx")
TOOL_FILE = os.path.join(HERE, "fixtures", "gpu_confinement", "bd8b269", "gpu_confinement.py")
RUN_ID = "batch_x-turn004"
FREE_MB, SHORT_MB = 30000, 9000
LADDER_TEXT = """tiers:
  - name: voyager
    beside_editor_min_free_mb: 24000
    beside_editor_min_available_gb: 160
    beside_editor_max_pressure_avg10: 5.0
  - name: vega
  - name: editor
  - name: vesper
"""
MEMINFO, PRESSURE = "/proc/meminfo", "/proc/pressure/memory"
# 256 GB and 92 GB of 10^9 bytes available; the ladder above asks for 160 GB beside a manual edit window.
PLENTY_KB, LITTLE_KB = 250_000_000, 90_000_000
CALM, PRESSED = "some avg10=0.10 avg60=0.00 avg300=0.00 total=9\n", "some avg10=12.50 avg60=3.00 avg300=1.00 total=9\n"
DEAD = {"decision": "unregistered", "reason": "port 5090 could not be reached"}
# A wait that never ends fails the test instead of hanging it.
MAX_SLEEPS = 5000


class Runaway(BaseException):
    """The launcher slept more often than any test allows, so it would have waited for ever."""


def read_proc(pid, name):
    """A stand-in /proc: stat lines for the processes above; nothing else is readable."""
    if name != "stat" or pid not in START_TICKS:
        raise OSError(f"/proc/{pid}/{name} is not readable here")
    fields = ["S", str(PARENTS[pid])] + ["0"] * 17 + [str(START_TICKS[pid])]
    return f"{pid} (python3) {' '.join(fields)}".encode()


def read_proc_with_commands(pid, name):
    """The stand-in /proc above, plus each process's command line: the Metashape pids run Metashape."""
    if name != "cmdline":
        return read_proc(pid, name)
    if pid not in START_TICKS:
        raise OSError(f"/proc/{pid}/cmdline is not readable here")
    return "\0".join(METASHAPE_ARGV if pid in METASHAPES else ("python3", "run.py")).encode()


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
    """One throwaway claim file and ladder file per test, and stand-ins for every call out of both_cards.

    The stand-in clock moves only when the launcher sleeps; `at(seconds, change)` makes a change (a claim written,
    a window closed, memory freed) once the clock reaches that time, so a test reads like what happens on the box.
    """

    def setUp(self):
        import both_cards
        self.both_cards = both_cards
        self.folder = tempfile.mkdtemp(prefix="both_cards_")
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.claims_path = os.path.join(self.folder, "gpu_claims.json")
        self.ladder_path = os.path.join(self.folder, "gpu_ladder.yaml")
        with open(self.ladder_path, "w", encoding="utf-8") as handle:
            handle.write(LADDER_TEXT)
        self.tool = card_check.load_tool(TOOL_FILE)
        self.said, self.slept, self.released, self.claimed = [], [], [], []
        self.answers = []
        self.claim_answers = []
        self.now = [0.0]
        self.asked = 0
        self.free = {0: FREE_MB, 1: FREE_MB}
        self.apps = []
        self.host = {MEMINFO: f"MemTotal: 270000000 kB\nMemAvailable: {PLENTY_KB} kB\n", PRESSURE: CALM}
        self.events = []
        self.card_list_fails = False

    def write_claims(self, *entries):
        with open(self.claims_path, "w", encoding="utf-8") as handle:
            json.dump({"claims": {f"c{n}": e for n, e in enumerate(entries)}}, handle)

    def at(self, seconds, change):
        self.events.append((seconds, change))

    def ask(self):
        self.asked += 1
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    def release(self, pid=None, claim_id=None):
        self.released.append(pid)
        return {"released": True, "claim_id": "c0"}

    def claim_fn(self, **kwargs):
        self.claimed.append(kwargs)
        return self.claim_answers.pop(0) if self.claim_answers else {"decision": "granted", "claim_id": "c9"}

    def sleep(self, seconds):
        self.slept.append(seconds)
        if len(self.slept) > MAX_SLEEPS:
            raise Runaway(f"the launcher slept {len(self.slept)} times")
        self.now[0] += seconds
        for event in [e for e in self.events if e[0] <= self.now[0] + 1e-9]:
            self.events.remove(event)
            event[1]()

    def run_card_query(self, cmd, **kwargs):
        """nvidia-smi: the card list, each card's free memory, or the processes on the cards."""
        query = cmd[1]
        if self.card_list_fails:
            return types.SimpleNamespace(stdout="", returncode=9)
        if query == "--query-gpu=index,uuid":
            text = CARD_TEXT
        elif query == "--query-gpu=index,memory.free":
            text = "".join(f"{index}, {mb}\n" for index, mb in sorted(self.free.items()))
        elif query == "--query-compute-apps=pid,gpu_uuid,used_memory":
            text = "".join(f"{pid}, {uuid}, {mb}\n" for pid, uuid, mb in self.apps)
        else:
            raise AssertionError(f"an nvidia-smi query no test expects: {cmd}")
        return types.SimpleNamespace(stdout=text, returncode=0)

    def read_text(self, path):
        if str(path) not in self.host:
            raise OSError(f"{path} is not readable here")
        return self.host[str(path)]

    def go(self, environ=None):
        """Run the launcher's step as the runner starts it: VICARIUS_GPU_LAUNCHER_CLAIM=1 unless told otherwise."""
        environ = {"VICARIUS_GPU_LAUNCHER_CLAIM": "1"} if environ is None else environ
        return self.both_cards.run_on_both_cards(
            SELF, environ=environ, ask=self.ask, release=self.release,
            claim_fn=self.claim_fn, run=self.run_card_query, sleep=self.sleep, clock=lambda: self.now[0],
            say=self.said.append, tool=self.tool, claims_path=self.claims_path, read_proc=read_proc_with_commands,
            tiers=TIERS, ladder_path=self.ladder_path, read_text=self.read_text)

    def own(self):
        return entry(PARENT, "voyager", RUN_ID, [UUID0])

    def window(self, free=SHORT_MB, claimed=True):
        """A manual edit window on card 1, its Metashape holding 20000 MB there, with `free` MB left on that card."""
        self.free[1] = free
        self.apps.append((EDITOR_METASHAPE if claimed else BARE_METASHAPE, UUID1, 20000))
        if claimed:
            self.write_claims(self.own(), entry(EDITOR, "editor", "me_BTY_T2", [UUID1]))

    def close_window(self, *claims_left):
        """The window closes: its claim and its Metashape are gone and its card's memory is free again."""
        self.write_claims(*claims_left)
        self.apps = [app for app in self.apps if app[0] not in (EDITOR_METASHAPE, BARE_METASHAPE)]
        self.free[1] = FREE_MB

    def waits(self):
        return [line for line in self.said if "waits" in line]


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

    def test_a_vega_run_on_the_other_card_is_not_waited_for(self):
        """VEGA is lower on the ladder than VOYAGER: nothing higher or equal is in the way, so both cards at once."""
        self.write_claims(self.own(), entry(VEGA, "vega", "vega_step6", [UUID1]))
        self.apps.append((VEGA, UUID1, 15000))
        self.answers = [granted(UUID0)]
        facts = self.go()
        self.assertEqual((self.slept, self.claimed), ([], []))
        self.assertFalse(facts["claim_corrected"])
        self.assertTrue(any("runs on cards 0 and 1 all the same" in line for line in self.said), self.said)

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

    def test_no_claim_in_a_run_the_runner_did_not_claim_for_says_so_and_looks_no_longer(self):
        """A run started outside the runner: no claim is promised, so one reading settles it."""
        self.write_claims()
        self.answers = [RuntimeError]
        facts = self.go(environ={})
        self.assertEqual((self.released, self.claimed, self.slept), ([], [], []))
        self.assertIsNone(facts["claim_named"])
        self.assertTrue(any("no GPU claim names this run" in line for line in self.said), self.said)

    def test_an_unreachable_desktop_with_nothing_in_the_way_is_not_waited_for(self):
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


class ClaimNotWrittenYetTests(_Launcher):
    """The runner writes the claim a moment after it starts the run, so one early reading never decides."""

    def test_a_claim_written_half_a_second_after_start_is_found_and_widened(self):
        self.write_claims()
        self.at(0.5, lambda: self.write_claims(self.own()))
        self.answers = [granted(UUID0, UUID1)]
        facts = self.go()
        self.assertTrue(facts["claim_corrected"])
        self.assertEqual(self.claimed[0]["cards"], [UUID0, UUID1])
        self.assertEqual(self.slept, [self.both_cards.CONSISTENT_POLL_S])

    def test_a_claim_written_five_seconds_after_start_is_found_and_widened(self):
        self.write_claims()
        self.at(5.0, lambda: self.write_claims(self.own()))
        self.answers = [granted(UUID0, UUID1)]
        self.assertTrue(self.go()["claim_corrected"])
        self.assertEqual(self.slept, [self.both_cards.CONSISTENT_POLL_S] * 10)

    def test_a_claim_never_written_is_looked_for_until_the_limit_and_the_run_starts_on_both_cards(self):
        self.write_claims()
        self.answers = [granted(UUID0, UUID1)]
        facts = self.go()
        limit, poll = self.both_cards.CONSISTENT_LIMIT_S, self.both_cards.CONSISTENT_POLL_S
        self.assertEqual(self.slept, [poll] * int(limit / poll))
        self.assertEqual((self.released, self.claimed), ([], []))
        self.assertIsNone(facts["claim_named"])
        self.assertTrue(any(f"after {limit} s" in line and "no GPU claim names this run" in line
                            for line in self.said), self.said)

    def test_a_claim_never_written_beside_a_window_short_of_memory_still_waits_for_the_window(self):
        self.write_claims()
        self.window(claimed=False)
        self.at(self.both_cards.CONSISTENT_LIMIT_S + 3 * self.both_cards.WAIT_POLL_S, self.close_window)
        self.answers = [granted(UUID0, UUID1)]
        self.go()
        self.assertEqual(self.slept.count(self.both_cards.WAIT_POLL_S), 3)
        self.assertEqual(len(self.waits()), 1, self.said)
        self.assertIn(str(BARE_METASHAPE), self.waits()[0])

    def test_a_metashape_on_a_card_with_no_claim_is_taken_for_a_manual_edit_window(self):
        """The safe side: the desktop grants both cards, not knowing the window, and the run waits for its memory."""
        self.write_claims(self.own())
        self.window(claimed=False)
        self.answers = [granted(UUID0, UUID1)]
        self.at(self.both_cards.CONSISTENT_LIMIT_S + 2 * self.both_cards.WAIT_POLL_S,
                lambda: self.free.update({1: FREE_MB}))
        facts = self.go()
        self.assertTrue(facts["claim_corrected"])
        self.assertEqual(self.slept.count(self.both_cards.WAIT_POLL_S), 2)
        self.assertTrue(any(str(BARE_METASHAPE) in line and "manual edit window" in line for line in self.waits()),
                        self.said)

    def test_a_window_whose_claim_shows_a_moment_after_its_metashape_is_judged_by_its_claim(self):
        self.write_claims(self.own())
        self.apps.append((EDITOR_METASHAPE, UUID1, 20000))
        self.free[1] = SHORT_MB
        self.at(2.0, lambda: self.write_claims(self.own(), entry(EDITOR, "editor", "me_BTY_T2", [UUID1])))
        self.answers = [granted(UUID0), granted(UUID0, UUID1)]
        facts = self.go()
        poll = self.both_cards.CONSISTENT_POLL_S
        self.assertEqual(self.slept, [poll] * 4 + [self.both_cards.WAIT_POLL_S])
        self.assertTrue(facts["claim_corrected"])
        self.assertTrue(any("me_BTY_T2" in line for line in self.waits()), self.said)


class DesktopNotAnsweringTests(_Launcher):
    """A desktop that does not answer never ends the wait for a manual edit window short of memory."""

    def test_dead_for_the_whole_wait_it_still_waits_after_ten_polls_and_starts_after_the_window_closes(self):
        self.window()
        self.answers = [DEAD]
        self.at(10 * self.both_cards.WAIT_POLL_S, lambda: self.close_window(self.own()))
        facts = self.go()
        self.assertEqual(self.slept, [self.both_cards.WAIT_POLL_S] * 10)
        self.assertEqual(self.asked, 11)
        self.assertEqual((self.released, self.claimed), ([], []))
        self.assertFalse(facts["claim_corrected"])
        self.assertEqual(len(self.waits()), 1, self.said)
        self.assertIn("does not answer", self.waits()[0])
        self.assertIn("me_BTY_T2", self.waits()[0])
        self.assertTrue(any("runs on cards 0 and 1" in line for line in self.said), self.said)

    def test_dead_with_no_window_it_starts_on_both_cards(self):
        self.write_claims(self.own())
        self.answers = [DEAD]
        facts = self.go()
        self.assertEqual(self.slept, [])
        self.assertFalse(facts["claim_corrected"])
        self.assertTrue(any("does not answer" in line and "runs on cards 0 and 1" in line for line in self.said),
                        self.said)

    def test_dead_with_only_a_vega_run_on_the_other_card_it_starts_on_both_cards(self):
        self.write_claims(self.own(), entry(VEGA, "vega", "vega_step6", [UUID1]))
        self.apps.append((VEGA, UUID1, 15000))
        self.answers = [DEAD]
        self.go()
        self.assertEqual(self.slept, [])

    def test_a_desktop_that_stops_answering_in_the_middle_keeps_the_wait_and_says_so_once(self):
        self.window()
        self.answers = [granted(UUID0), granted(UUID0), DEAD]
        self.at(8 * self.both_cards.WAIT_POLL_S, lambda: self.close_window(self.own()))
        self.go()
        self.assertEqual(self.slept, [self.both_cards.WAIT_POLL_S] * 8)
        self.assertEqual(len(self.waits()), 2, self.said)
        self.assertNotIn("does not answer", self.waits()[0])
        self.assertIn("does not answer", self.waits()[1])

    def test_the_window_s_card_getting_the_ladder_s_memory_lets_the_run_start_beside_the_open_window(self):
        self.window()
        self.answers = [DEAD]
        self.at(3 * self.both_cards.WAIT_POLL_S, lambda: self.free.update({1: FREE_MB}))
        self.go()
        self.assertEqual(self.slept, [self.both_cards.WAIT_POLL_S] * 3)

    def test_the_machine_short_of_memory_keeps_the_wait_until_it_has_the_ladder_s_figure(self):
        self.window(free=FREE_MB)
        self.host[MEMINFO] = f"MemAvailable: {LITTLE_KB} kB\n"
        self.answers = [DEAD]
        self.at(2 * self.both_cards.WAIT_POLL_S, lambda: self.host.update({MEMINFO: f"MemAvailable: {PLENTY_KB} kB\n"}))
        self.go()
        self.assertEqual(self.slept, [self.both_cards.WAIT_POLL_S] * 2)
        self.assertIn("92 GB", self.waits()[0])

    def test_memory_pressure_over_the_ladder_s_figure_keeps_the_wait(self):
        self.window(free=FREE_MB)
        self.host[PRESSURE] = PRESSED
        self.answers = [DEAD]
        self.at(self.both_cards.WAIT_POLL_S, lambda: self.host.update({PRESSURE: CALM}))
        self.go()
        self.assertEqual(self.slept, [self.both_cards.WAIT_POLL_S])
        self.assertIn("12.5", self.waits()[0])

    def test_the_machine_s_memory_unreadable_keeps_the_wait(self):
        self.window(free=FREE_MB)
        del self.host[PRESSURE]
        self.answers = [DEAD]
        self.at(2 * self.both_cards.WAIT_POLL_S, lambda: self.close_window(self.own()))
        self.go()
        self.assertEqual(self.slept, [self.both_cards.WAIT_POLL_S] * 2)

    def test_one_line_per_change_of_state_not_one_per_poll(self):
        self.window()
        self.answers = [DEAD]
        for poll in range(1, 20):
            self.at(poll * self.both_cards.WAIT_POLL_S,
                    lambda poll=poll: self.free.update({1: SHORT_MB + 100 * poll}))
        self.at(20 * self.both_cards.WAIT_POLL_S, lambda: self.close_window(self.own()))
        self.go()
        self.assertEqual(len(self.slept), 20)
        self.assertEqual(len(self.waits()), 1, self.said)

    def test_another_voyager_run_is_waited_for_while_the_desktop_does_not_answer_whatever_the_memory(self):
        self.write_claims(self.own(), entry(OTHER_VOYAGER, "voyager", "batch_y-turn001", [UUID1]))
        self.apps.append((OTHER_METASHAPE, UUID1, 20000))
        self.answers = [DEAD]

        def other_run_ends():
            self.write_claims(self.own())
            self.apps = []

        self.at(4 * self.both_cards.WAIT_POLL_S, other_run_ends)
        self.go()
        self.assertEqual(self.slept, [self.both_cards.WAIT_POLL_S] * 4)

    def test_a_refusal_is_judged_like_no_answer_and_named_as_what_it_is(self):
        """A "refused" or "needs_pin" answer grants nothing: the cards decide, and the line names the answer."""
        self.write_claims(self.own(), entry(OTHER_VOYAGER, "voyager", "batch_y-turn001", [UUID1]))
        self.answers = [{"decision": "refused", "holders": [], "message": "model over model on card 1."}]
        self.at(2 * self.both_cards.WAIT_POLL_S, lambda: self.write_claims(self.own()))
        facts = self.go()
        self.assertEqual(self.slept, [self.both_cards.WAIT_POLL_S] * 2)
        self.assertFalse(facts["claim_corrected"])
        self.assertIn("VICARIUS answered refused (model over model on card 1)", self.waits()[0])
        self.assertNotIn("does not answer", " ".join(self.said))

    def test_a_ladder_file_that_cannot_be_read_keeps_the_wait_until_the_window_closes(self):
        self.window(free=FREE_MB)
        os.remove(self.ladder_path)
        self.answers = [DEAD]
        self.at(5 * self.both_cards.WAIT_POLL_S, lambda: self.close_window(self.own()))
        self.go()
        self.assertEqual(self.slept, [self.both_cards.WAIT_POLL_S] * 5)
        self.assertIn(self.ladder_path, self.waits()[0])

    def test_a_claim_never_written_and_a_dead_desktop_still_wait_for_a_window_short_of_memory(self):
        self.window()
        self.write_claims(entry(EDITOR, "editor", "me_BTY_T2", [UUID1]))
        self.answers = [DEAD]
        self.at(self.both_cards.CONSISTENT_LIMIT_S + 2 * self.both_cards.WAIT_POLL_S, self.close_window)
        self.go()
        self.assertEqual(self.slept.count(self.both_cards.WAIT_POLL_S), 2)

    def test_an_ask_that_raises_beside_a_window_short_of_memory_keeps_the_wait(self):
        self.window()
        self.ask = mock.Mock(side_effect=OSError("connection reset"))
        self.at(2 * self.both_cards.WAIT_POLL_S, lambda: self.close_window(self.own()))
        self.go()
        self.assertEqual(self.slept, [self.both_cards.WAIT_POLL_S] * 2)
        self.assertIn("OSError: connection reset", self.waits()[0])

    def test_a_wait_answer_is_waited_for_when_nothing_the_launcher_sees_holds_a_card(self):
        self.write_claims(self.own())
        self.answers = [{"decision": "wait", "holders": [], "message": "the machine has 92 GB available."},
                        granted(UUID0, UUID1)]
        self.assertTrue(self.go()["claim_corrected"])
        self.assertEqual(self.slept, [self.both_cards.WAIT_POLL_S])

    def test_a_claim_shown_late_on_an_ancestor_is_this_run_s_own_and_never_waited_for(self):
        """A "Run in terminal" start claims on the terminal, an ancestor, and that claim can show after the limit."""
        editor = entry(EDITOR, "editor", "me_BTY_T2", [UUID1])
        self.window()
        self.write_claims(editor)
        self.answers = [DEAD]
        limit, poll = self.both_cards.CONSISTENT_LIMIT_S, self.both_cards.WAIT_POLL_S
        self.at(limit + 5, lambda: self.write_claims(self.own(), editor))
        self.at(limit + 2 * poll, lambda: self.close_window(self.own()))
        self.go()
        self.assertEqual(self.slept.count(poll), 2)
        self.assertFalse(any("another VOYAGER run" in line for line in self.said), self.said)

    def test_a_card_list_that_cannot_be_read_beside_a_window_keeps_the_wait(self):
        self.window()
        self.card_list_fails = True
        self.answers = [granted(UUID0, UUID1)]

        def back():
            self.card_list_fails = False
            self.close_window(self.own())

        self.at(self.both_cards.CONSISTENT_LIMIT_S + 2 * self.both_cards.WAIT_POLL_S, back)
        self.go()
        self.assertEqual(self.slept.count(self.both_cards.WAIT_POLL_S), 2)
        self.assertIn("card list", self.waits()[0])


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


class WaitSeenWhileItRunsTests(_Launcher):
    """The runner sends the launcher's output into the job's log file, so each wait line is flushed as it is said."""

    def test_a_wait_line_is_in_the_log_file_while_the_wait_still_runs(self):
        import run_phase1
        log_path = os.path.join(self.folder, "job.log")
        on_disk = []
        self.window()
        self.answers = [DEAD]

        def sleep(seconds):
            with open(log_path, encoding="utf-8") as handle:
                on_disk.append(handle.read())
            self.close_window(self.own())
            self.sleep(seconds)

        real = self.both_cards.run_on_both_cards

        def with_stand_ins(pid, **given):
            """The launcher's own call, with its real pid replaced by the stand-in process tree's."""
            return real(SELF, environ={"VICARIUS_GPU_LAUNCHER_CLAIM": "1"}, ask=self.ask, release=self.release,
                        claim_fn=self.claim_fn, run=self.run_card_query, sleep=sleep, clock=lambda: self.now[0],
                        tool=self.tool, claims_path=self.claims_path, read_proc=read_proc_with_commands, tiers=TIERS,
                        ladder_path=self.ladder_path, read_text=self.read_text, **given)

        with open(log_path, "w", encoding="utf-8", buffering=1 << 16) as log, mock.patch.object(sys, "stdout", log), \
                mock.patch.object(self.both_cards, "run_on_both_cards", with_stand_ins), mock.patch.dict(os.environ):
            os.environ.pop("CUDA_VISIBLE_DEVICES", None)
            run_phase1._see_every_card()
        self.assertEqual(len(on_disk), 1)
        self.assertIn("waits before it uses them", on_disk[0])
        self.assertIn("me_BTY_T2", on_disk[0])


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

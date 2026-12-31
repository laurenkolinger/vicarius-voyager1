"""Tests for src/heartbeat.py, the gap fill's round report and step 1's wiring of both.

A watcher must tell a build that is working from one that has gone silent
and from one that is alive but not moving, without parsing Metashape's
text (audit of 2026-12-30, finding F05). On 2026-12-28 BTY_T1_2023ann sat
in gap fill round 1 for eight hours with its progress at 4 to 7 percent and
its log still growing; these tests replay that shape with a stand-in clock.

No Metashape, no card. Run from github_repo:  python3 tests/test_heartbeat.py
"""
import datetime
import json
import logging
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
sys.path.insert(0, SRC)
sys.path.insert(0, HERE)

import gap_fill  # noqa: E402
import heartbeat  # noqa: E402

AST = datetime.timezone(datetime.timedelta(hours=-4))
START = datetime.datetime(2026, 12, 28, 19, 54, 42, tzinfo=AST)
ID = "BTY_T1_2023ann"
# The one warning the hostile values test leaves: the marker it logs after them.
NOTHING_ELSE = "the hostile values are over"


class Clock:
    """A stand-in for both clocks: monotonic seconds and the AST wall time, moved together."""

    def __init__(self):
        self.seconds = 0.0

    def tick(self):
        return self.seconds

    def now(self):
        return START + datetime.timedelta(seconds=self.seconds)

    def advance(self, seconds):
        self.seconds += seconds


class Cpu:
    """A stand-in processor clock: seconds of processor time a build has used, moved by the test."""

    def __init__(self):
        self.seconds = 100.0

    def read(self, pid):
        return self.seconds


class _Beat(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="beat_")
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.clock = Clock()
        self.cpu = Cpu()
        self.path = heartbeat.heartbeat_path(os.path.join(self.folder, "console"), ID)
        self.beat = heartbeat.Heartbeat(self.path, ID, clock=self.clock.tick, now=self.clock.now,
                                        cpu=self.cpu.read, environ={})

    def assess(self, path=None, **kw):
        kw.setdefault("now", self.clock.now())
        kw.setdefault("cpu", self.cpu.read)
        return heartbeat.assess(path or self.path, **kw)

    def read(self):
        with open(self.path, encoding="utf-8") as handle:
            return json.load(handle)


class HeartbeatFileTests(_Beat):
    def test_a_phase_is_written_at_once_with_its_start(self):
        self.beat.phase("aligning")
        state = self.read()
        self.assertEqual((state["schema"], state["short_id"], state["phase"]), ("voyager1_heartbeat", ID, "aligning"))
        self.assertEqual(state["phase_started_at"], START.isoformat())
        self.assertEqual(state["pid"], os.getpid())
        self.assertEqual(os.listdir(os.path.dirname(self.path)), [os.path.basename(self.path)])

    def test_writes_wait_a_minute_even_for_stage_changes(self):
        self.beat.phase("aligning")
        self.beat.progress("Aligning cameras for BTY_T1_2023ann", 2.0)
        self.assertEqual(self.read()["sub_step"], "", "a change inside the minute waits")
        self.clock.advance(30)
        self.beat.phase("filtering")
        self.assertEqual(self.read()["phase"], "aligning", "a stage change inside the minute waits too")
        self.clock.advance(31)
        self.beat.progress("Filtering", 3.9)
        state = self.read()
        self.assertEqual((state["phase"], state["sub_step"], state["percent"]), ("filtering", "Filtering", 3))

    def test_at_most_one_write_in_any_minute(self):
        """D8: the busiest minute of the 2026-12-29 replay held 4 writes; none may hold more than 1."""
        writes = []
        real_replace = os.replace

        def counted(src, dst):
            writes.append(self.clock.seconds)
            return real_replace(src, dst)

        with mock.patch.object(heartbeat.os, "replace", side_effect=counted):
            for second in range(0, 600):
                self.clock.seconds = float(second)
                if second % 15 == 0:
                    self.beat.phase(("report", "saving", "verifying", "matching")[(second // 15) % 4])
                self.beat.sub_step(f"Call {second % 7}")
                self.beat.progress(f"Call {second % 7}", second % 100)
                self.beat.tick()
        self.assertGreater(len(writes), 5)
        for first, second in zip(writes, writes[1:]):
            self.assertGreaterEqual(second - first, heartbeat.MIN_WRITE_INTERVAL_S, writes)

    def test_a_crawl_keeps_writing_but_stops_changing(self):
        """E2: callbacks that repeat one value while a core spins are not progress: stalled, said busy."""
        self.beat.phase("aligning")
        self.beat.sub_step("Gap fill round 1 for BTY_T1_2023ann", 1)
        self.beat.cameras(203, 1000)
        self.beat.progress("Gap fill round 1 for BTY_T1_2023ann", 4.6)
        changed = self.read()["last_change_at"]
        for _ in range(270):               # 4.5 hours of callbacks at 4.6 percent, one a minute
            self.clock.advance(60)
            self.cpu.seconds += 900        # 15 cores busy, and Metashape's progress never moves
            self.beat.progress("Gap fill round 1 for BTY_T1_2023ann", 4.6)
        state = self.read()
        self.assertEqual((state["last_change_at"], state["last_progress_at"]), (changed, changed))
        self.assertEqual(state["written_at"], self.clock.now().isoformat())
        self.assertEqual((state["round"], state["percent"], state["progress_value"], state["cameras"]),
                         (1, 4, 4.6, {"aligned": 203, "total": 1000}))
        self.assertIs(state["cpu_advanced"], True)
        verdict = self.assess()
        self.assertEqual(verdict["verdict"], "stalled")
        self.assertIn("has stalled: no progress for 270 min (since 2026-12-28 19:54 AST) (aligning, Gap fill round 1 "
                      "for BTY_T1_2023ann at 4%); its processor time is still advancing (busy without progress)",
                      verdict["sentence"])
        later = self.clock.now() + datetime.timedelta(minutes=70)
        hung = self.assess(now=later)
        self.assertEqual(hung["verdict"], "stalled")
        self.assertIn("has stalled: no progress for 340 min (since 2026-12-28 19:54 AST)", hung["sentence"])
        self.assertIn("its processor time has not moved for 70 min (since 2026-12-29 00:24 AST)", hung["sentence"])

    def test_a_whole_percent_move_is_a_change(self):
        self.beat.phase("aligning")
        self.beat.progress("Aligning cameras for X", 5.0)
        self.clock.advance(120)
        self.beat.progress("Aligning cameras for X", 6.0)
        self.assertEqual(self.read()["last_change_at"], self.clock.now().isoformat())

    def test_a_new_sub_step_clears_the_percent_and_keeps_the_round_it_names(self):
        self.beat.phase("aligning")
        self.beat.sub_step("Gap fill round 2 for X", 2)
        self.beat.progress("Gap fill round 2 for X", 50)
        self.beat.sub_step("Gap fill round 3 for X", 3)
        self.clock.advance(60)
        self.beat.cameras(990, 1000)
        state = self.read()
        self.assertEqual((state["sub_step"], state["round"], state["percent"]), ("Gap fill round 3 for X", 3, None))

    def test_hostile_values_never_raise(self):
        self.beat.phase("aligning")
        # assertNoLogs is Python 3.10 and newer; Metashape's 3.9 runs this file too, so a marker line logged
        # last must be the only warning.
        with self.assertLogs(level="WARNING") as seen:
            for pct in (None, "abc", float("nan"), float("inf"), [], -5, 1e300):
                with self.subTest(pct):
                    self.beat.progress("Aligning", pct)
            self.beat.cameras("many", None)
            self.beat.cameras(True, 5)
            logging.getLogger().warning(NOTHING_ELSE)
        self.assertEqual(seen.output, [f"WARNING:root:{NOTHING_ELSE}"])
        self.assertEqual(self.beat.state["percent"], 100)
        self.assertIsNone(self.beat.state["cameras"])

    def test_a_file_that_cannot_be_written_warns_once_and_never_raises(self):
        blocker = os.path.join(self.folder, "blocker")
        open(blocker, "w").close()
        beat = heartbeat.Heartbeat(os.path.join(blocker, "x.heartbeat.json"), ID,
                                   clock=self.clock.tick, now=self.clock.now)
        with self.assertLogs(level="WARNING") as caught:
            beat.phase("aligning")
            beat.phase("filtering")
            self.clock.advance(120)
            beat.progress("Building", 50)
        self.assertEqual(len(caught.records), 1)
        message = caught.records[0].getMessage()
        self.assertIn("could not be kept", message)
        for claim in ("watcher", "driver", "atlas"):
            self.assertNotIn(claim, message)

    def test_short_ids_that_would_leave_the_folder_are_refused(self):
        for bad in ("", "../x", "a/b", ".hidden", None):
            with self.subTest(bad):
                with self.assertRaises(ValueError):
                    heartbeat.heartbeat_path(self.folder, bad)


class AssessTests(_Beat):
    def test_a_quiet_file_is_running_or_stalled_by_progress_and_says_its_processor_time(self):
        """E2: the word comes from progress; processor time is said beside it, never instead of it."""
        self.beat.phase("mesh")
        self.clock.advance(60)
        self.beat.progress("Building mesh for X", 40)
        later = self.clock.now() + datetime.timedelta(minutes=11)
        quiet = self.assess(now=later)
        self.assertEqual((quiet["verdict"], quiet["since_write_s"]), ("running", 660))
        self.cpu.seconds += 50
        much_later = self.clock.now() + datetime.timedelta(minutes=125)
        busy = self.assess(now=much_later)
        self.assertEqual((busy["verdict"], busy["cpu_advanced"]), ("stalled", True))
        self.assertIn("its processor time advanced after the last beat at", busy["sentence"])
        flat = self.assess(now=much_later, cpu=lambda pid: self.cpu.seconds - 50)
        self.assertEqual((flat["verdict"], flat["cpu_advanced"]), ("stalled", False))
        self.assertIn("its processor time has not moved for 126 min", flat["sentence"])
        unknown = self.assess(now=much_later, cpu=lambda pid: None)
        self.assertEqual(unknown["verdict"], "stalled")
        self.assertIn("its processor time could not be read", unknown["sentence"])

    def test_cpu_time_is_written_with_each_beat_and_whether_it_moved(self):
        self.beat.phase("aligning")
        self.assertEqual((self.read()["cpu_s"], self.read()["cpu_advanced"]), (100.0, None))
        self.clock.advance(60)
        self.cpu.seconds += 30
        self.beat.progress("Aligning cameras for X", 1)
        self.assertEqual((self.read()["cpu_s"], self.read()["cpu_advanced"]), (130.0, True))
        self.assertEqual(self.read()["cpu_advanced_at"], self.clock.now().isoformat())
        self.clock.advance(60)
        self.beat.progress("Aligning cameras for X", 2)
        self.assertEqual((self.read()["cpu_s"], self.read()["cpu_advanced"]), (130.0, False))

    def test_processor_time_is_read_from_proc_for_the_process_and_its_children(self):
        own = heartbeat.process_cpu_seconds(os.getpid())
        self.assertIsInstance(own, float)
        self.assertGreater(own, 0)
        self.assertIsNone(heartbeat.process_cpu_seconds(2 ** 30))
        for pid in (None, -1, True, "1"):
            self.assertIsNone(heartbeat.process_cpu_seconds(pid))
        stat = "4242 (metashape (x) y) S 1 4242 4242 0 -1 4194560 1 0 0 0 250 50 10 5 20 0 40 0 1 1 1"
        self.assertEqual(heartbeat.parse_stat(stat), {"pid": 4242, "ppid": 1, "ticks": 315})
        self.assertIsNone(heartbeat.parse_stat("garbage"))

    def test_a_finished_time_point_reads_finished_while_its_sibling_builds(self):
        self.beat.phase("verifying")
        self.clock.advance(61)
        self.beat.checkpoint()
        later = self.clock.now() + datetime.timedelta(hours=3)
        verdict = self.assess(now=later)
        self.assertEqual(verdict["verdict"], "finished")
        self.assertIn("saved and verified at 2026-12-28 19:55 AST", verdict["sentence"])

    def test_the_limits_are_the_reader_s_choice(self):
        self.beat.phase("aligning")
        self.beat.progress("Aligning", 0)
        self.clock.advance(40 * 60)
        self.beat.progress("Aligning", 0.2)
        self.clock.advance(5 * 60)
        self.beat.progress("Aligning", 0.5)
        now = self.clock.now()
        self.assertEqual(self.assess(now=now)["verdict"], "running")
        self.assertEqual(self.assess(now=now, stalled_after_s=30 * 60)["verdict"], "slow")
        self.assertEqual(self.assess(now=now + datetime.timedelta(minutes=31), stalled_after_s=30 * 60)["verdict"],
                         "stalled")

    def test_unreadable_files(self):
        missing = os.path.join(self.folder, "missing.heartbeat.json")
        self.assertEqual(heartbeat.assess(missing)["verdict"], "unreadable")
        for content in ("{", "[]", json.dumps({"schema": "other"}),
                        json.dumps({"schema": "voyager1_heartbeat", "written_at": "soon", "last_change_at": "x"})):
            with self.subTest(content):
                with open(missing, "w") as handle:
                    handle.write(content)
                verdict = heartbeat.assess(missing)
                self.assertEqual(verdict["verdict"], "unreadable")
                self.assertIn(missing, verdict["sentence"])

    def test_a_process_that_is_gone_reads_ended_not_silent(self):
        self.beat.phase("aligning")
        later = self.clock.now() + datetime.timedelta(hours=2)
        verdict = heartbeat.assess(self.path, now=later, alive=lambda pid: False)
        self.assertEqual(verdict["verdict"], "ended")
        self.assertIn("has ended (last seen in aligning)", verdict["sentence"])
        self.assertTrue(heartbeat.pid_alive(os.getpid()))
        for pid in (None, 0, -1, True, "1", 2 ** 31):
            with self.subTest(pid):
                self.assertFalse(heartbeat.pid_alive(pid))

    def test_a_timeout_while_advancing_reads_apart_from_a_timeout_while_stalled(self):
        limit = 10 * 3600
        self.beat.phase("aligning")
        self.beat.progress("Gap fill round 1 for X", 4)
        for minute in range(1, 601):
            self.clock.advance(60)
            self.beat.progress("Gap fill round 1 for X", 4 + minute // 30)
        advancing = self.assess(limit_s=limit - 1)
        self.assertEqual((advancing["verdict"], advancing["over_limit"]), ("running", True))
        self.assertEqual(advancing["elapsed_s"], 600 * 60)
        crawl = heartbeat.Heartbeat(os.path.join(self.folder, "crawl.heartbeat.json"), ID,
                                    clock=self.clock.tick, now=self.clock.now, cpu=self.cpu.read, environ={})
        crawl.phase("aligning")
        crawl.progress("Gap fill round 1 for X", 4)
        for _ in range(600):
            self.clock.advance(60)
            crawl.progress("Gap fill round 1 for X", 4.5)
        stalled = self.assess(crawl.path, limit_s=limit - 1)
        self.assertEqual((stalled["verdict"], stalled["over_limit"]), ("stalled", True))
        self.assertEqual(stalled["since_change_s"], 600 * 60)


class RepeatedWorkAndCheckpointTests(_Beat):
    def test_a_second_try_in_another_process_is_attempt_two(self):
        self.beat.phase("matching")
        self.assertEqual(self.read()["attempt"], 1)
        with mock.patch.object(heartbeat.os, "getpid", return_value=os.getpid() + 1):
            second = heartbeat.Heartbeat(self.path, ID, clock=self.clock.tick, now=self.clock.now, environ={})
        self.assertEqual((second.state["attempt"], second.state["attempt_source"]), (2, "folder"))
        again = heartbeat.Heartbeat(self.path, ID, clock=self.clock.tick, now=self.clock.now, environ={})
        self.assertEqual(again.state["attempt"], 1, "the same process keeps its attempt")

    def test_the_caller_s_attempt_survives_a_flush(self):
        """After a flush the folder is new; the caller's count is the one that survives."""
        beat = heartbeat.Heartbeat(self.path, ID, clock=self.clock.tick, now=self.clock.now,
                                   environ={"VOYAGER1_ATTEMPT": "2"})
        self.assertEqual((beat.state["attempt"], beat.state["attempt_source"]), (2, "caller"))
        with self.assertLogs(level="WARNING") as caught:
            bad = heartbeat.Heartbeat(self.path, ID, clock=self.clock.tick, now=self.clock.now,
                                      environ={"VOYAGER1_ATTEMPT": "two"})
        self.assertEqual((bad.state["attempt"], bad.state["attempt_source"]), (1, "folder"))
        self.assertIn("VOYAGER1_ATTEMPT", caught.records[0].getMessage())

    def test_a_broken_earlier_file_is_set_aside_and_a_fresh_one_starts(self):
        """D5: the reviewer's inputs, an overflowing number and deep nesting, plus bytes that are not UTF-8."""
        folder = os.path.dirname(self.path)
        os.makedirs(folder, exist_ok=True)
        for content in (b"{", b"[]", b'{"attempt": "many"}', b"", b'{"attempt": 1e999}', b"[" * 60000,
                        b"\xff\xfe\x00\x01"):
            with self.subTest(content[:12]):
                with open(self.path, "wb") as handle:
                    handle.write(content)
                with self.assertLogs(level="WARNING") as caught:
                    beat = heartbeat.Heartbeat(self.path, ID, clock=self.clock.tick, now=self.clock.now, environ={})
                self.assertEqual(beat.state["attempt"], 1)
                self.assertEqual(len(caught.records), 1)
                self.assertIn("set aside", caught.records[0].getMessage())
                kept = [n for n in os.listdir(folder) if ".unreadable-" in n]
                self.assertEqual(len(kept), 1, os.listdir(folder))
                with open(os.path.join(folder, kept[0]), "rb") as handle:
                    self.assertEqual(handle.read(), content)
                os.unlink(os.path.join(folder, kept[0]))

    def test_a_rematch_that_reports_progress_is_not_repeated_work(self):
        """D6: the first gap fill round's rematch reports its own label, then the round's alignment resumes."""
        self.beat.phase("aligning")
        self.beat.sub_step("Gap fill round 1 for X", 1)
        self.beat.progress("Matching unaligned photos again for X", 10)
        self.beat.progress("Matching unaligned photos again for X", 100)
        self.beat.progress("Gap fill round 1 for X", 0)
        self.beat.progress("Gap fill round 1 for X", 4)
        self.assertEqual((self.beat.state["sub_step"], self.beat.state["repeats"]), ("Gap fill round 1 for X", 0))

    def test_a_sub_step_begun_again_counts_as_a_repeat(self):
        self.beat.phase("aligning")
        self.beat.progress("Aligning cameras for X", 10)
        self.beat.sub_step("Gap fill round 1 for X", 1)
        self.beat.progress("Aligning cameras for X", 0)
        self.assertEqual(self.beat.state["repeats"], 1)
        self.beat.sub_step("Gap fill round 2 for X", 2)
        self.assertEqual(self.beat.state["repeats"], 0)

    def test_the_checkpoint_is_written_at_once_and_measured(self):
        self.beat.phase("verifying")
        self.assertIsNone(self.read()["last_checkpoint_at"])
        self.assertIsNone(self.assess()["since_checkpoint_s"])
        self.clock.advance(60)
        self.beat.checkpoint()
        self.assertEqual(self.read()["last_checkpoint_at"], self.clock.now().isoformat())
        later = self.clock.now() + datetime.timedelta(minutes=30)
        self.assertEqual(self.assess(now=later)["since_checkpoint_s"], 1800)

    def test_the_last_time_point_s_checkpoint_is_written_at_once(self):
        """E7: a checkpoint inside the minute is the final state and is written at once: finished, never ended."""
        self.beat.phase("verifying")
        self.clock.advance(15)
        self.beat.checkpoint()
        self.assertEqual(self.read()["last_checkpoint_at"], self.clock.now().isoformat())
        gone = self.assess(now=self.clock.now() + datetime.timedelta(minutes=5), alive=lambda pid: False)
        self.assertEqual(gone["verdict"], "finished")
        self.assertIn("saved and verified at", gone["sentence"])

    def test_a_final_flush_writes_a_waiting_change_at_once(self):
        """E7: when a step 1 call ends, every waiting change is written without waiting for the minute."""
        self.beat.phase("report")
        self.clock.advance(5)
        self.beat.phase("saving")
        self.assertEqual(self.read()["phase"], "report")
        heartbeat.flush_pending([self.beat, None])
        self.assertEqual(self.read()["phase"], "report", "an ordinary flush still waits for the minute")
        heartbeat.flush_pending([self.beat, None], final=True)
        self.assertEqual(self.read()["phase"], "saving")


class TimerAndProgressTests(_Beat):
    """E1 and E2: a timer keeps the file fresh, and progress means Metashape's own work moved."""

    def test_the_timer_writes_once_a_minute_with_no_events(self):
        writes = []
        real_replace = os.replace

        def counted(src, dst):
            writes.append(self.clock.seconds)
            return real_replace(src, dst)

        self.beat.phase("depth_maps")
        with mock.patch.object(heartbeat.os, "replace", side_effect=counted):
            for _ in range(60):
                self.clock.advance(10)
                self.cpu.seconds += 10
                self.beat.tick()
        self.assertGreaterEqual(len(writes), 9)
        for first, second in zip(writes, writes[1:]):
            self.assertGreaterEqual(second - first, heartbeat.MIN_WRITE_INTERVAL_S)
        state = self.read()
        self.assertEqual(state["last_change_at"], START.isoformat())
        self.assertLessEqual(self.clock.seconds - writes[-1], heartbeat.MIN_WRITE_INTERVAL_S)
        self.assertGreaterEqual(state["cpu_s"], self.cpu.seconds - heartbeat.MIN_WRITE_INTERVAL_S)
        self.assertIs(state["cpu_advanced"], True)

    def test_a_hang_inside_a_call_reads_stalled_within_the_limit(self):
        """E1, the reviewer's probe: ten minutes of callbacks, five more of processor time, then nothing."""
        self.beat.phase("aligning")
        for minute in range(1, 11):
            self.clock.advance(60)
            self.cpu.seconds += 60
            self.beat.progress("Aligning cameras for X", minute)
            self.beat.tick()
        for minute in range(11, 200):
            self.clock.advance(60)
            if minute <= 15:
                self.cpu.seconds += 60
            self.beat.tick()
            verdict = self.assess()
            if minute <= 70:
                self.assertEqual(verdict["verdict"], "running", minute)
            else:
                self.assertEqual(verdict["verdict"], "stalled", minute)
        self.assertIn("has stalled: no progress for 189 min (since 2026-12-28 20:04 AST)", verdict["sentence"])
        self.assertIn("its processor time has not moved for 184 min (since 2026-12-28 20:09 AST)",
                      verdict["sentence"])

    def test_a_hang_reads_stalled_even_when_the_timer_never_ran(self):
        """E1: the word does not hang on processor time, so a starved timer cannot hide a hang."""
        self.beat.phase("aligning")
        self.beat.progress("Aligning cameras for X", 10)
        self.cpu.seconds += 5000
        later = self.clock.now() + datetime.timedelta(minutes=61)
        self.assertEqual(self.assess(now=later)["verdict"], "stalled")

    def test_a_core_spinning_with_no_progress_is_stalled_not_slow(self):
        """E2: processor time 60 s a minute for ever, and no progress event at all."""
        self.beat.phase("aligning")
        for minute in range(1, 701):
            self.clock.advance(60)
            self.cpu.seconds += 60
            self.beat.tick()
            if minute in (61, 90, 180, 700):
                verdict = self.assess(limit_s=10 * 3600)
                self.assertEqual(verdict["verdict"], "stalled", minute)
                self.assertIn("its processor time is still advancing (busy without progress)", verdict["sentence"])
        self.assertIs(verdict["over_limit"], True)

    def test_slow_means_metashape_s_own_progress_still_moves(self):
        self.beat.phase("aligning")
        self.beat.progress("Gap fill round 1 for X", 4.0)
        for step in range(1, 19):              # 90 minutes, a twentieth of a percent every five
            self.clock.advance(300)
            self.beat.progress("Gap fill round 1 for X", 4.0 + step * 0.05)
        verdict = self.assess()
        self.assertEqual(verdict["verdict"], "slow")
        self.assertIn("is slow: no stage, call or whole percent moved for 90 min (since 2026-12-28 19:54 AST), but "
                      "Metashape's progress still moved, last at 2026-12-28 21:24 AST (aligning, Gap fill round 1 "
                      "for X at 4%)", verdict["sentence"])
        self.assertEqual(self.read()["progress_value"], 4.9)
        later = self.clock.now() + datetime.timedelta(minutes=61)
        self.assertEqual(self.assess(now=later)["verdict"], "stalled")

    def test_callbacks_that_repeat_one_value_are_not_progress(self):
        self.beat.phase("aligning")
        self.beat.progress("Gap fill round 1 for X", 4.0)
        for _ in range(90):
            self.clock.advance(60)
            self.beat.progress("Gap fill round 1 for X", 4.0)
        self.assertEqual(self.assess()["verdict"], "stalled")

    def test_a_crawl_of_one_hundredth_every_ten_minutes_never_reads_stalled(self):
        """F1: 8.20 to 8.30 a hundredth at a time, every ten minutes, a core busy all along: slow, never stalled."""
        label = "Gap fill round 1 for BTY_T1_2023ann"
        self.beat.phase("aligning")
        self.beat.progress(label, 8.20)
        words = set()
        for minute in range(1, 100 + 60):
            self.clock.advance(60)
            self.cpu.seconds += 900
            if minute % 10 == 0 and minute <= 100:
                self.beat.progress(label, (820 + minute // 10) / 100)
            self.beat.tick()
            verdict = self.assess()
            self.assertIn(verdict["verdict"], ("running", "slow"), (minute, verdict["sentence"]))
            words.add(verdict["verdict"])
        self.assertEqual(words, {"running", "slow"})
        self.assertEqual((self.beat.state["progress_value"], self.beat.state["percent"]), (8.3, 8))

    def test_every_hundredth_from_0_to_100_counts_as_progress(self):
        """F1: each of the 10,000 steps of one hundredth is progress, whichever way the float was made."""
        for name, value_of in (("k / 100", lambda k: k / 100), ("k * 0.01", lambda k: k * 0.01),
                               ("0.01 added up", None)):
            with self.subTest(name):
                beat = heartbeat.Heartbeat(os.path.join(self.folder, f"sweep{len(name)}.json"), ID,
                                           clock=self.clock.tick, now=self.clock.now, cpu=self.cpu.read,
                                           environ={})
                beat.progress("Building mesh for X", 0.0)
                running, missed = 0.0, []
                for k in range(1, 10001):
                    self.clock.advance(1)
                    running += 0.01
                    beat.progress("Building mesh for X", running if value_of is None else value_of(k))
                    if beat.state["last_progress_at"] != self.clock.now().isoformat():
                        missed.append(k)
                self.assertEqual(missed, [], f"{len(missed)} steps of one hundredth not counted")
                self.assertEqual((beat.state["percent"], beat.state["progress_value"]), (100, 100.0))

    def test_a_value_that_repeats_or_goes_down_is_not_progress(self):
        """H1: only a rise above the call's highest value is progress; a fall never lowers that mark."""
        label = "Building depth maps for X"
        self.beat.progress(label, 50.0)
        start = self.clock.now().isoformat()
        for value in (50.0, 49.99, 12.5, 12.51, 49.0, 50.0):
            self.clock.advance(60)
            self.beat.progress(label, value)
        self.assertEqual((self.beat.state["last_progress_at"], self.beat.state["last_change_at"]), (start, start))
        self.assertEqual((self.beat.state["progress_value"], self.beat.state["percent"]), (50.0, 50))
        self.clock.advance(60)
        self.beat.progress(label, 50.01)
        self.assertEqual(self.beat.state["last_progress_at"], self.clock.now().isoformat())
        self.assertEqual(self.beat.state["last_change_at"], start)

    def test_a_value_that_loops_reads_stalled_within_the_limit(self):
        """H1: a call that goes round in a loop, with a busy core, reads stalled once its peak is an hour old."""
        def alternate(low, high):
            return lambda minute: [("Gap fill round 1 for X", low if minute % 2 else high)]

        def restart_from_zero(minute):
            return [("Gap fill round 1 for X", round((minute % 10) * 0.46, 2))]

        def two_calls_taking_turns(minute):
            return [("Aligning cameras for X" if (minute // 5) % 2 else "Matching photos for X", 4.6)]

        for name, feed, peak_minute in (("4.59 and 4.60", alternate(4.59, 4.60), 0),
                                        ("4.99 and 5.00", alternate(4.99, 5.00), 0),
                                        ("0 to 4.6 again and again", restart_from_zero, 9),
                                        ("two calls taking turns", two_calls_taking_turns, 5)):
            with self.subTest(name):
                clock, cpu = Clock(), Cpu()
                beat = heartbeat.Heartbeat(os.path.join(self.folder, f"loop{len(name)}.json"), ID, clock=clock.tick,
                                           now=clock.now, cpu=cpu.read, environ={})
                beat.phase("aligning")
                beat.sub_step("Gap fill round 1 for X", 1)
                for minute in range(0, 600):
                    for label, value in feed(minute):
                        beat.progress(label, value)
                    clock.advance(60)
                    cpu.seconds += 900
                    beat.tick()
                    word = heartbeat.assess(beat.path, now=clock.now(), alive=lambda pid: True, cpu=cpu.read)["verdict"]
                    if minute >= peak_minute + 61:
                        self.assertEqual(word, "stalled", (name, minute))

    def test_the_real_falls_of_a_mesh_build_never_read_stalled(self):
        """H1: the 13 falls in the job logs (Building mesh, 1 to 3 percent, regained within 2 minutes) are no stall."""
        label = "Building mesh for X"
        self.beat.phase("mesh")
        falls = {20 + 12 * n: (1, 2, 3)[n % 3] for n in range(13)}
        value, peak, words = 0.0, 0.0, set()
        for minute in range(1, 240):
            if minute in falls:
                value = peak - falls[minute]
            elif minute - 1 in falls:
                value = peak - falls[minute - 1] + 0.5
            else:
                value = peak + 0.2
            peak = max(peak, value)
            self.beat.progress(label, value)
            self.clock.advance(60)
            self.cpu.seconds += 900
            self.beat.tick()
            verdict = self.assess(alive=lambda pid: True)
            self.assertNotEqual(verdict["verdict"], "stalled", (minute, value, verdict["sentence"]))
            words.add(verdict["verdict"])
        self.assertEqual(words, {"running"})

    def test_returning_to_a_call_begun_in_the_same_round_is_not_a_change(self):
        """H1: going back to a label begun before in this round is neither a change nor progress."""
        self.beat.phase("aligning")
        self.beat.progress("Matching photos for X", 4.6)
        self.clock.advance(60)
        self.beat.progress("Aligning cameras for X", 4.6)
        moved = self.clock.now().isoformat()
        self.clock.advance(60)
        self.beat.progress("Matching photos for X", 4.6)
        self.assertEqual((self.beat.state["last_change_at"], self.beat.state["last_progress_at"]), (moved, moved))
        self.assertEqual(self.beat.state["sub_step"], "Matching photos for X")
        self.clock.advance(60)
        self.beat.progress("Matching photos for X", 4.61)
        self.assertEqual(self.beat.state["last_progress_at"], self.clock.now().isoformat())
        self.beat.sub_step("Gap fill round 1 for X", 1)
        self.clock.advance(60)
        self.beat.progress("Matching photos for X", 0.5)
        self.assertEqual(self.beat.state["last_change_at"], self.clock.now().isoformat(), "a new round starts again")

    def test_the_ticker_thread_writes_on_its_own_and_stops(self):
        beat = heartbeat.Heartbeat(os.path.join(self.folder, "t.heartbeat.json"), ID, min_interval_s=0,
                                   cpu=self.cpu.read, environ={})
        beat.phase("mesh")
        os.unlink(beat.path)
        ticker = heartbeat.Ticker(lambda: [beat, None], period_s=0.01)
        ticker.start()
        for _ in range(200):
            if os.path.exists(beat.path):
                break
            ticker.wait(0.01)
        ticker.stop()
        self.assertTrue(os.path.exists(beat.path))
        self.assertFalse(ticker.alive())


class ReadmeWordsTests(unittest.TestCase):
    """E2: the manual and the code say what each word means, and no longer claim more."""

    def test_each_word_has_its_one_line_and_the_false_claims_are_gone(self):
        readme = open(os.path.join(os.path.dirname(HERE), "README.md"), encoding="utf-8").read()
        for word in ("running", "slow", "stalled", "ended", "finished"):
            self.assertEqual(sum(1 for line in readme.splitlines() if line.startswith(f"- `{word}`: ")), 1, word)
        source = open(os.path.join(SRC, "heartbeat.py"), encoding="utf-8").read()
        for claim in ("so a slow build can be told from a hang", "still reads slow while it computes",
                      "processor time still moving is slow work", "a timeout, not a hang"):
            self.assertNotIn(claim, readme + source)


class _Camera:
    def __init__(self, aligned):
        self.transform = object() if aligned else None
        self.enabled = True


class _Region:
    def __init__(self):
        self.center, self.size, self.rot = (0, 0, 0), (1, 1, 1), ((1, 0, 0), (0, 1, 0), (0, 0, 1))


class _Chunk:
    """A chunk whose alignCameras aligns `per_round` more cameras each call."""

    def __init__(self, aligned, total, per_round):
        self.label = ID
        self.cameras = [_Camera(i < aligned) for i in range(total)]
        self.per_round = per_round
        self.meta = {}
        self.tie_points = None
        self.region = _Region()
        self.calls = []

    def matchPhotos(self, **kw):
        self.calls.append("match")

    def alignCameras(self, cameras, reset_alignment, **kw):
        self.calls.append("align")
        for camera in cameras[: self.per_round]:
            camera.transform = object()


class GapFillRoundReportTests(unittest.TestCase):
    CFG = {"processing": {"gap_fill": {"max_rounds": 3, "rematch": False}}}

    def test_the_going_in_count_is_said_before_the_first_round(self):
        lines, rounds = [], []
        chunk = _Chunk(aligned=203, total=1000, per_round=500)
        result = gap_fill.gap_fill_alignment(chunk, self.CFG, log=lines.append,
                                             on_round=lambda n, a, t: rounds.append((n, a, t)))
        self.assertEqual(lines[0], f"Gap fill for {ID}: 203 of 1000 aligned going in, 797 unaligned, up to 3 round(s)")
        self.assertEqual(rounds, [(1, 203, 1000), (2, 703, 1000)])
        self.assertEqual(result["aligned_after"], 1000)

    def test_no_report_when_nothing_is_unaligned(self):
        rounds = []
        gap_fill.gap_fill_alignment(_Chunk(10, 10, 0), self.CFG, log=lambda line: None,
                                    on_round=lambda *a: rounds.append(a))
        self.assertEqual(rounds, [])


class Step1WiringTests(unittest.TestCase):
    """step1._set_stage, _progress_logger and fill_alignment_gaps feed the heartbeat."""

    @classmethod
    def setUpClass(cls):
        from test_progress_logging import MINIMAL_PARAMS, load_module
        cls.project = tempfile.mkdtemp(prefix="beat_step1_")
        with open(os.path.join(cls.project, "analysis_params.yaml"), "w") as handle:
            handle.write(MINIMAL_PARAMS)
        cls.step1 = load_module("step1", cls.project)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.project, ignore_errors=True)

    def setUp(self):
        self.step1._HEARTBEATS.clear()
        self.step1._CURRENT_HEARTBEAT["beat"] = None
        self.addCleanup(self.step1._close_heartbeats)
        self.path = os.path.join(self.project, "console", f"{ID}{heartbeat.SUFFIX}")
        if os.path.exists(self.path):
            os.unlink(self.path)

    def read(self):
        with open(self.path, encoding="utf-8") as handle:
            return json.load(handle)

    def test_a_stage_reaches_the_registry_and_the_heartbeat(self):
        with mock.patch.object(self.step1.registry_client, "stage") as stage:
            self.step1._set_stage(ID, "aligning")
        stage.assert_called_once_with(ID, 1, "aligning")
        self.assertEqual(self.read()["phase"], "aligning")

    def test_progress_and_gap_fill_rounds_reach_the_heartbeat(self):
        with mock.patch.object(self.step1.registry_client, "stage"):
            self.step1._set_stage(ID, "aligning")
        beat = self.step1._CURRENT_HEARTBEAT["beat"]
        beat._min_interval = 0
        self.step1._progress_logger(f"Aligning cameras for {ID}")(42.5)
        self.assertEqual((self.read()["sub_step"], self.read()["percent"]), (f"Aligning cameras for {ID}", 42))
        chunk = _Chunk(aligned=800, total=1000, per_round=200)
        with mock.patch.object(self.step1, "PARAMS", {"processing": {"gap_fill": {"max_rounds": 3, "rematch": False}}}):
            self.step1.fill_alignment_gaps(ID, chunk)
        state = self.read()
        self.assertEqual((state["round"], state["cameras"]), (1, {"aligned": 1000, "total": 1000}))
        self.assertEqual(state["sub_step"], f"Gap fill round 1 for {ID}")

    def test_a_heartbeat_that_cannot_be_made_never_stops_the_stage(self):
        for error in (ValueError("bad"), OverflowError("1e999"), RecursionError("deep"), UnicodeDecodeError(
                "utf-8", b"\xff", 0, 1, "invalid start byte")):
            with self.subTest(type(error).__name__):
                self.step1._HEARTBEATS.clear()
                with mock.patch.object(self.step1.registry_client, "stage") as stage, \
                        mock.patch.object(self.step1.heartbeat, "Heartbeat", side_effect=error):
                    with self.assertLogs(level="WARNING"):
                        self.step1._set_stage(ID, "mesh")
                stage.assert_called_once_with(ID, 1, "mesh")
                self.assertIsNone(self.step1._CURRENT_HEARTBEAT["beat"])

    def test_step1_writes_the_built_result_the_moment_its_check_finds_the_chunk(self):
        """D1: the proof, not the launcher's loop, writes built."""
        import time_point_result as tpr
        context = {"run": {"id": "batch_X_turn001", "started_at": "2026-12-31T05:00:00-04:00"},
                   "run_folder": "run_x", "setup_run_id": "", "code": {}}
        psx = os.path.join(self.project, "BTY_T1.psx")
        with mock.patch.dict(os.environ, {tpr.CONTEXT_ENV: tpr.context_to_env(context)}):
            self.step1._record_proven_build(ID, psx)
        result = tpr.read_result(os.path.join(self.project, "results", f"{ID}.json"))
        self.assertEqual((result["outcome"], result["build"]["proven_by"], result["run"]["id"]),
                         ("built", "step1", "batch_X_turn001"))
        self.assertEqual((result["build"]["step1_status"], result["build"]["registry_pending"]), ("running", True))
        os.unlink(os.path.join(self.project, "results", f"{ID}.json"))
        with mock.patch.dict(os.environ, {tpr.CONTEXT_ENV: "{"}):
            self.step1._record_proven_build(ID, psx)
        self.assertFalse(os.path.exists(os.path.join(self.project, "results", f"{ID}.json")))

    def test_the_end_of_a_call_writes_every_waiting_change_and_stops_the_timer(self):
        """E7: nothing after the last time point would flush it, so the call's end does."""
        with mock.patch.object(self.step1.registry_client, "stage"):
            self.step1._set_stage(ID, "report")
            self.step1._set_stage(ID, "saving")
        self.assertEqual(self.read()["phase"], "report")
        self.assertIsNotNone(self.step1._TICKER["ticker"])
        self.step1._close_heartbeats()
        self.assertEqual(self.read()["phase"], "saving")
        self.assertIsNone(self.step1._TICKER["ticker"])

    def test_a_build_call_that_raises_still_writes_its_waiting_change_and_stops_the_timer(self):
        """E7: a step 1 build call that fails part way also ends with its final heartbeat writes."""
        def failing(transect_ids, psx_path):
            with mock.patch.object(self.step1.registry_client, "stage"):
                self.step1._set_stage(ID, "report")
                self.step1._set_stage(ID, "saving")
            raise RuntimeError("Metashape refused the chunk")

        with mock.patch.object(self.step1, "process_model", side_effect=failing):
            with self.assertRaises(RuntimeError):
                self.step1._build([ID], os.path.join(self.project, "MRS_T1.psx"))
        self.assertEqual(self.read()["phase"], "saving")
        self.assertIsNone(self.step1._TICKER["ticker"])

    def test_every_kill_point_between_the_proof_and_the_registry_leaves_the_pair_agreeing(self):
        """E3: the result's step1_status never runs ahead of the registry's; a pending write is named."""
        import time_point_result as tpr
        ids = ["MRS_T1_2023ann", "MRS_T1_2024ann", "MRS_T1_2025_pbl"]
        context = {"run": {"id": "batch_X_turn001", "started_at": "2026-12-31T05:00:00-04:00"},
                   "run_folder": "run_x", "setup_run_id": "", "code": {}}
        psx = os.path.join(self.project, "MRS_T1.psx")
        operations = 2 * len(ids)

        class Kill(BaseException):
            """The process ends here: nothing after this point runs."""

        for kill_at in range(operations + 1):
            with self.subTest(kill_at=kill_at):
                shutil.rmtree(os.path.join(self.project, "results"), ignore_errors=True)
                registry = {short_id: "running" for short_id in ids}
                done = []

                def step(kind, short_id, word):
                    if len(done) == kill_at:
                        raise Kill()
                    done.append((kind, short_id))
                    if kind == "registry":
                        registry[short_id] = word

                real_write = tpr.write_result

                def counted_write(folder, result):
                    if result["build"]["proven_by"] == "step1" and not result["build"]["registry_pending"]:
                        step("result", result["short_id"], None)
                    return real_write(folder, result)

                with mock.patch.dict(os.environ, {tpr.CONTEXT_ENV: tpr.context_to_env(context)}):
                    for short_id in ids:
                        self.step1._record_proven_build(short_id, psx)
                    facts = {short_id: {"started_at": datetime.datetime.now()} for short_id in ids}
                    with mock.patch.object(self.step1, "registry_success",
                                           side_effect=lambda i, f, p: step("registry", i, "complete")), \
                            mock.patch.object(self.step1.time_point_result, "write_result", side_effect=counted_write):
                        try:
                            self.step1._finish_registry(facts, psx)
                        except Kill:
                            pass
                for short_id in ids:
                    build = tpr.read_result(os.path.join(self.project, "results", f"{short_id}.json"))["build"]
                    agree = build["step1_status"] == registry[short_id]
                    self.assertTrue(agree or build["registry_pending"], (kill_at, short_id, build, registry))
                    if build["step1_status"] == "complete":
                        self.assertEqual(registry[short_id], "complete")
                    if kill_at == operations:
                        self.assertEqual((build["step1_status"], build["registry_pending"]), ("complete", False))

    def test_a_finalization_failure_writes_failed_in_both(self):
        """E3: the registry reads failed after a failed finalization, and so does the result's registry word."""
        import time_point_result as tpr
        context = {"run": {"id": "batch_X_turn001", "started_at": "2026-12-31T05:00:00-04:00"},
                   "run_folder": "run_x", "setup_run_id": "", "code": {}}
        psx = os.path.join(self.project, "MRS_T1.psx")
        with mock.patch.dict(os.environ, {tpr.CONTEXT_ENV: tpr.context_to_env(context)}):
            self.step1._record_proven_build(ID, psx)
            with mock.patch.object(self.step1, "registry_failure") as failure:
                self.step1._fail_registry({ID: {}}, RuntimeError("rename refused"))
        failure.assert_called_once()
        result = tpr.read_result(os.path.join(self.project, "results", f"{ID}.json"))
        self.assertEqual((result["outcome"], result["build"]["step1_status"], result["build"]["registry_pending"]),
                         ("built", "failed", False))
        self.assertEqual(result["reason_code"], "finalization_failed")
        self.assertIn("rename refused", result["reason"])


if __name__ == "__main__":
    unittest.main()

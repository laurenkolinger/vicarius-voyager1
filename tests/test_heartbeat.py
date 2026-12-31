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
                if second == 300:
                    self.beat.checkpoint()
        self.assertGreater(len(writes), 5)
        for first, second in zip(writes, writes[1:]):
            self.assertGreaterEqual(second - first, heartbeat.MIN_WRITE_INTERVAL_S, writes)

    def test_a_crawl_keeps_writing_but_stops_changing(self):
        self.beat.phase("aligning")
        self.beat.sub_step("Gap fill round 1 for BTY_T1_2023ann", 1)
        self.beat.cameras(203, 1000)
        self.beat.progress("Gap fill round 1 for BTY_T1_2023ann", 4.0)
        changed = self.read()["last_change_at"]
        for _ in range(270):               # 4.5 hours of callbacks at 4.x percent, one a minute
            self.clock.advance(60)
            self.cpu.seconds += 900        # 15 cores busy: matching that has not yet moved the percent
            self.beat.progress("Gap fill round 1 for BTY_T1_2023ann", 4.6)
        state = self.read()
        self.assertEqual(state["last_change_at"], changed)
        self.assertEqual(state["written_at"], self.clock.now().isoformat())
        self.assertEqual((state["round"], state["percent"], state["cameras"]), (1, 4, {"aligned": 203, "total": 1000}))
        self.assertIs(state["cpu_advanced"], True)
        verdict = self.assess()
        self.assertEqual(verdict["verdict"], "slow")
        self.assertIn("is slow: no progress for 270 min (since 2026-12-28 19:54 AST), but its processor time "
                      "advanced", verdict["sentence"])
        self.assertIn("(aligning, Gap fill round 1 for BTY_T1_2023ann at 4%)", verdict["sentence"])
        later = self.clock.now() + datetime.timedelta(minutes=70)
        hung = self.assess(now=later)
        self.assertEqual(hung["verdict"], "stalled")
        self.assertIn("has stalled: no progress for 340 min (since 2026-12-28 19:54 AST) and no processor time "
                      "for 70 min (since 2026-12-29 00:24 AST)", hung["sentence"])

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
        with self.assertNoLogs(level="WARNING"):
            for pct in (None, "abc", float("nan"), float("inf"), [], -5, 1e300):
                with self.subTest(pct):
                    self.beat.progress("Aligning", pct)
            self.beat.cameras("many", None)
            self.beat.cameras(True, 5)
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
    def test_a_quiet_file_is_working_slow_or_stalled_by_progress_and_processor_time(self):
        """V07: a call that reports nothing for a while is not a verdict; progress and processor time are."""
        self.beat.phase("mesh")
        self.clock.advance(60)
        self.beat.progress("Building mesh for X", 40)
        later = self.clock.now() + datetime.timedelta(minutes=11)
        quiet = self.assess(now=later)
        self.assertEqual((quiet["verdict"], quiet["since_write_s"]), ("working", 660))
        self.cpu.seconds += 50
        much_later = self.clock.now() + datetime.timedelta(minutes=125)
        slow = self.assess(now=much_later)
        self.assertEqual((slow["verdict"], slow["cpu_advanced"]), ("slow", True))
        self.cpu.seconds += 0.2
        flat = self.assess(now=much_later, cpu=lambda pid: self.cpu.seconds - 50.2)
        self.assertEqual(flat["verdict"], "stalled")
        unknown = self.assess(now=much_later, cpu=lambda pid: None)
        self.assertEqual(unknown["verdict"], "no_progress")
        self.assertIn("could not be read", unknown["sentence"])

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
        self.assertEqual(self.assess(now=now)["verdict"], "working")
        self.assertEqual(self.assess(now=now, stalled_after_s=30 * 60)["verdict"], "stalled")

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
        self.assertEqual((advancing["verdict"], advancing["over_limit"]), ("working", True))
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

    def test_a_pending_checkpoint_is_written_by_a_sibling_s_next_beat(self):
        self.beat.phase("verifying")
        self.clock.advance(5)
        self.beat.checkpoint()
        self.assertIsNone(self.read()["last_checkpoint_at"], "inside the minute the checkpoint waits")
        self.clock.advance(60)
        heartbeat.flush_pending([self.beat, None])
        self.assertIsNotNone(self.read()["last_checkpoint_at"])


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
        os.unlink(os.path.join(self.project, "results", f"{ID}.json"))
        with mock.patch.dict(os.environ, {tpr.CONTEXT_ENV: "{"}):
            self.step1._record_proven_build(ID, psx)
        self.assertFalse(os.path.exists(os.path.join(self.project, "results", f"{ID}.json")))


if __name__ == "__main__":
    unittest.main()

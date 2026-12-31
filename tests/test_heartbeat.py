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


class _Beat(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="beat_")
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.clock = Clock()
        self.path = heartbeat.heartbeat_path(os.path.join(self.folder, "console"), ID)
        self.beat = heartbeat.Heartbeat(self.path, ID, clock=self.clock.tick, now=self.clock.now)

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

    def test_writes_wait_a_minute_between_stage_changes(self):
        self.beat.phase("aligning")
        self.beat.progress("Aligning cameras for BTY_T1_2023ann", 2.0)
        self.assertEqual(self.read()["sub_step"], "Aligning cameras for BTY_T1_2023ann",
                         "a new Metashape call is written at once")
        self.clock.advance(30)
        self.beat.progress("Aligning cameras for BTY_T1_2023ann", 3.2)
        self.assertEqual(self.read()["percent"], 2, "a percent 30 s after the last write must wait")
        self.clock.advance(31)
        self.beat.progress("Aligning cameras for BTY_T1_2023ann", 3.9)
        self.assertEqual(self.read()["percent"], 3)
        self.clock.advance(1)
        self.beat.phase("filtering")
        self.assertEqual(self.read()["phase"], "filtering", "a stage change is written at once")

    def test_a_crawl_keeps_writing_but_stops_changing(self):
        self.beat.phase("aligning")
        self.beat.sub_step("Gap fill round 1 for BTY_T1_2023ann", 1)
        self.beat.cameras(203, 1000)
        self.beat.progress("Gap fill round 1 for BTY_T1_2023ann", 4.0)
        changed = self.read()["last_change_at"]
        for _ in range(270):               # 4.5 hours of callbacks at 4.x percent, one a minute
            self.clock.advance(60)
            self.beat.progress("Gap fill round 1 for BTY_T1_2023ann", 4.6)
        state = self.read()
        self.assertEqual(state["last_change_at"], changed)
        self.assertEqual(state["written_at"], self.clock.now().isoformat())
        self.assertEqual((state["round"], state["percent"], state["cameras"]), (1, 4, {"aligned": 203, "total": 1000}))
        verdict = heartbeat.assess(self.path, now=self.clock.now())
        self.assertEqual(verdict["verdict"], "stalled")
        self.assertIn("alive but has not moved for 270 min (aligning, Gap fill round 1 for BTY_T1_2023ann at 4%)",
                      verdict["sentence"])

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
        self.assertIn("could not be kept", caught.records[0].getMessage())

    def test_short_ids_that_would_leave_the_folder_are_refused(self):
        for bad in ("", "../x", "a/b", ".hidden", None):
            with self.subTest(bad):
                with self.assertRaises(ValueError):
                    heartbeat.heartbeat_path(self.folder, bad)


class AssessTests(_Beat):
    def test_working_silent_and_stalled(self):
        self.beat.phase("mesh")
        self.beat.progress("Building mesh for X", 40)
        self.assertEqual(heartbeat.assess(self.path, now=self.clock.now())["verdict"], "working")
        later = self.clock.now() + datetime.timedelta(minutes=11)
        verdict = heartbeat.assess(self.path, now=later)
        self.assertEqual(verdict["verdict"], "silent")
        self.assertIn("has written nothing for 11 min (mesh, Building mesh for X at 40%)", verdict["sentence"])
        self.assertEqual(heartbeat.assess(self.path, now=later, silent_after_s=3600)["verdict"], "working")

    def test_the_limits_are_the_reader_s_choice(self):
        self.beat.phase("aligning")
        self.beat.progress("Aligning", 0)
        self.clock.advance(40 * 60)
        self.beat.progress("Aligning", 0.2)
        self.clock.advance(5 * 60)
        self.beat.progress("Aligning", 0.5)
        now = self.clock.now()
        self.assertEqual(heartbeat.assess(self.path, now=now)["verdict"], "working")
        self.assertEqual(heartbeat.assess(self.path, now=now, stalled_after_s=30 * 60)["verdict"], "stalled")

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
        advancing = heartbeat.assess(self.path, now=self.clock.now(), limit_s=limit - 1)
        self.assertEqual((advancing["verdict"], advancing["over_limit"]), ("working", True))
        self.assertEqual(advancing["elapsed_s"], 600 * 60)
        crawl = heartbeat.Heartbeat(os.path.join(self.folder, "crawl.heartbeat.json"), ID,
                                    clock=self.clock.tick, now=self.clock.now)
        crawl.phase("aligning")
        crawl.progress("Gap fill round 1 for X", 4)
        for _ in range(600):
            self.clock.advance(60)
            crawl.progress("Gap fill round 1 for X", 4.5)
        stalled = heartbeat.assess(crawl.path, now=self.clock.now(), limit_s=limit - 1)
        self.assertEqual((stalled["verdict"], stalled["over_limit"]), ("stalled", True))
        self.assertEqual(stalled["since_change_s"], 600 * 60)


class RepeatedWorkAndCheckpointTests(_Beat):
    def test_a_second_try_in_another_process_is_attempt_two(self):
        self.beat.phase("matching")
        self.assertEqual(self.read()["attempt"], 1)
        with mock.patch.object(heartbeat.os, "getpid", return_value=os.getpid() + 1):
            second = heartbeat.Heartbeat(self.path, ID, clock=self.clock.tick, now=self.clock.now)
        self.assertEqual(second.state["attempt"], 2)
        again = heartbeat.Heartbeat(self.path, ID, clock=self.clock.tick, now=self.clock.now)
        self.assertEqual(again.state["attempt"], 1, "the same process keeps its attempt")

    def test_a_broken_earlier_file_starts_at_attempt_one(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        for content in ("{", "[]", '{"attempt": "many"}', ""):
            with self.subTest(content):
                with open(self.path, "w") as handle:
                    handle.write(content)
                beat = heartbeat.Heartbeat(self.path, ID, clock=self.clock.tick, now=self.clock.now)
                self.assertEqual(beat.state["attempt"], 1)

    def test_a_sub_step_begun_again_counts_as_a_repeat(self):
        self.beat.phase("aligning")
        self.beat.progress("Aligning cameras for X", 10)
        self.beat.sub_step("Gap fill round 1 for X", 1)
        self.beat.progress("Aligning cameras for X", 0)
        self.assertEqual(self.read()["repeats"], 1)
        self.beat.sub_step("Gap fill round 2 for X", 2)
        self.assertEqual(self.read()["repeats"], 0)

    def test_the_checkpoint_is_written_at_once_and_measured(self):
        self.beat.phase("verifying")
        self.assertIsNone(self.read()["last_checkpoint_at"])
        self.assertIsNone(heartbeat.assess(self.path, now=self.clock.now())["since_checkpoint_s"])
        self.clock.advance(5)
        self.beat.checkpoint()
        self.assertEqual(self.read()["last_checkpoint_at"], self.clock.now().isoformat())
        later = self.clock.now() + datetime.timedelta(minutes=30)
        self.assertEqual(heartbeat.assess(self.path, now=later)["since_checkpoint_s"], 1800)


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
        with mock.patch.object(self.step1.registry_client, "stage") as stage, \
                mock.patch.object(self.step1.heartbeat, "Heartbeat", side_effect=ValueError("bad")):
            with self.assertLogs(level="WARNING"):
                self.step1._set_stage(ID, "mesh")
        stage.assert_called_once_with(ID, 1, "mesh")
        self.assertIsNone(self.step1._CURRENT_HEARTBEAT["beat"])


if __name__ == "__main__":
    unittest.main()

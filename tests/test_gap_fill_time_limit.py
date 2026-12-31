"""
Module:  tests/test_gap_fill_time_limit.py
Purpose: The gap fill round's own time limit (src/gap_fill.py,
         processing.gap_fill.round_time_limit_minutes) and where its record
         goes: step 1's log, the heartbeat's note and the time point's result
         file. On 2026-12-28 BTY_T1_2023ann spent 494 minutes in gap fill
         round 1 and its turn passed the driver's ten-hour limit; a round now
         stops at its limit, keeps what it aligned, and the build goes on.
Inputs:  a stand-in chunk whose alignCameras calls its progress callback on a
         stand-in clock; the real rounds of the job logs, as timed progress
         calls in tests/fixtures/gap_fill_rounds/real_rounds.json; the step 1
         Metashape stand-in (tests/metashape_standin.py) for a whole turn.
Outputs: unittest results. No Metashape, no card, no real photo.

Run from github_repo:  python3 tests/test_gap_fill_time_limit.py
"""
import ast
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import warnings
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SRC = os.path.join(REPO, "src")
sys.path.insert(0, SRC)
sys.path.insert(0, HERE)

import gap_fill  # noqa: E402
import heartbeat  # noqa: E402
import time_point_result  # noqa: E402

REAL_ROUNDS = os.path.join(HERE, "fixtures", "gap_fill_rounds", "real_rounds.json")
MINUTE = 60
ID = "BTY_T1_2023ann"
SEVEN_HOURS = [(minute * MINUTE, min(99, minute // 5)) for minute in range(1, 7 * 60 + 1)]
NO_REMATCH = {"processing": {"gap_fill": {"max_rounds": 3, "rematch": False}}}


def params(**gap_fill_block):
    """Analysis parameters with the gap fill block given (rematch off unless said)."""
    block = {"max_rounds": 3, "rematch": False}
    block.update(gap_fill_block)
    return {"processing": {"gap_fill": block}}


class Clock:
    """A stand-in monotonic clock in seconds."""

    def __init__(self):
        self.seconds = 0.0

    def __call__(self):
        return self.seconds


class Camera:
    """One photo of the chunk: enabled, with a transform when aligned."""

    def __init__(self, index, aligned):
        self.label = f"{ID}_frame_{index:06d}"
        self.enabled = True
        self.transform = ("T", index) if aligned else None
        self.index = index


class Region:
    def __init__(self):
        self.center, self.size, self.rot = (0, 0, 0), (1, 1, 1), ((1, 0, 0), (0, 1, 0), (0, 0, 1))


class RoundChunk:
    """A chunk whose alignCameras aligns photos while calling its progress callback on the stand-in clock.

    Each round takes the next trace of [(seconds from the round's start, percent)]
    (the last one repeats) and aligns `per_call` photos before each call.
    on_stop is what alignCameras does once the callback raises:
    "raise" lets the exception out, "wrap" raises Metashape's own RuntimeError,
    "swallow" goes on calling as if nothing happened, "worse" drops three
    photos aligned before the round and raises.
    """

    def __init__(self, aligned, total, traces, clock, on_stop="raise", per_call=1, match_s=0):
        self.label = ID
        self.cameras = [Camera(i, i < aligned) for i in range(total)]
        self.traces, self.clock, self.on_stop = [list(t) for t in traces], clock, on_stop
        self.per_call, self.match_s = per_call, match_s
        self.meta, self.tie_points, self.region = {}, None, Region()
        self.calls, self.align_kwargs = [], []

    def matchPhotos(self, **kw):
        self.calls.append("match")
        self.clock.seconds += self.match_s

    def alignCameras(self, cameras, reset_alignment, **kw):
        self.calls.append("align")
        self.align_kwargs.append(sorted(kw))
        progress = kw.get("progress")
        trace = self.traces.pop(0) if len(self.traces) > 1 else self.traces[0]
        start = self.clock.seconds
        pending = [camera for camera in cameras if camera.transform is None]
        for offset, pct in trace:
            self.clock.seconds = start + offset
            for camera in pending[:self.per_call]:
                camera.transform = ("T", camera.index)
            pending = pending[self.per_call:]
            if progress is None:
                continue
            try:
                progress(pct)
            except gap_fill.RoundTimeLimit:
                if self.on_stop == "swallow":
                    continue
                if self.on_stop == "worse":
                    for camera in self.cameras[:3]:
                        camera.transform = None
                    raise RuntimeError("Operation cancelled")
                if self.on_stop == "wrap":
                    raise RuntimeError("Operation cancelled")
                raise


def run(chunk, cfg=NO_REMATCH, clock=None, lines=None, progress=None, on_round=None):
    """gap_fill_alignment on the chunk with its own stand-in clock."""
    return gap_fill.gap_fill_alignment(chunk, cfg, log=(lines.append if lines is not None else lambda line: None),
                                       progress=progress, on_round=on_round, clock=clock or chunk.clock)


class TimeLimitTests(unittest.TestCase):
    def test_a_seven_hour_round_stops_at_the_default_limit_and_keeps_what_it_aligned(self):
        clock = Clock()
        chunk = RoundChunk(aligned=500, total=1000, traces=[SEVEN_HOURS], clock=clock)
        lines = []
        result = run(chunk, clock=clock, lines=lines)
        self.assertEqual(gap_fill.DEFAULT_ROUND_TIME_LIMIT_MINUTES, 90)
        self.assertEqual(clock.seconds, 90 * MINUTE)
        self.assertEqual(chunk.calls, ["align"])
        self.assertEqual(result["rounds"], [{"round": 1, "seconds": 5400.0, "aligned_before": 500,
                                             "aligned_after": 590, "ended_by": "time_limit", "restored": False}])
        self.assertEqual((result["aligned_after"], result["gained"], result["ended_by"], result["limit_minutes"]),
                         (590, 90, "time_limit", 90))
        self.assertEqual((result["unaligned"], len(result["unaligned_photos"]), result["unaligned_listed_all"]),
                         (410, gap_fill.MAX_UNALIGNED_LISTED, False))
        self.assertEqual(result["unaligned_photos"][0], f"{ID}_frame_000590")
        self.assertIn(f"Gap fill for {ID}: round 1 stopped at its time limit of 90 min, 590 of 1000 aligned; "
                      "no further round runs", lines)

    def test_the_limit_counts_from_the_round_s_start_the_rematch_included(self):
        clock = Clock()
        chunk = RoundChunk(aligned=500, total=1000, traces=[SEVEN_HOURS], clock=clock, match_s=100 * MINUTE)
        result = run(chunk, cfg=params(rematch=True), clock=clock)
        self.assertEqual(chunk.calls, ["match", "align"])
        self.assertEqual(result["rounds"][0]["seconds"], 101 * MINUTE)
        self.assertEqual(result["rounds"][0]["aligned_after"], 501)

    def test_a_limit_of_zero_never_stops_and_makes_the_call_made_before_the_limit(self):
        for progress in (None, lambda label: (lambda pct: None)):
            with self.subTest(progress=progress is not None):
                clock = Clock()
                chunk = RoundChunk(aligned=500, total=1000, traces=[SEVEN_HOURS], clock=clock)
                result = run(chunk, cfg=params(round_time_limit_minutes=0, max_rounds=1), clock=clock,
                             progress=progress)
                self.assertEqual(clock.seconds, 7 * 60 * MINUTE)
                self.assertEqual((result["rounds"][0]["ended_by"], result["aligned_after"]), ("done", 920))
                self.assertEqual(chunk.align_kwargs, [[] if progress is None else ["progress"]])

    def test_each_way_metashape_may_end_a_stopped_call_reads_as_the_stop(self):
        for mode, restored, aligned in (("raise", False, 590), ("wrap", False, 590), ("swallow", False, 920),
                                        ("worse", True, 500)):
            with self.subTest(mode=mode):
                clock = Clock()
                chunk = RoundChunk(aligned=500, total=1000, traces=[SEVEN_HOURS], clock=clock, on_stop=mode)
                result = run(chunk, clock=clock)
                self.assertEqual((result["ended_by"], result["rounds"][0]["restored"], result["aligned_after"]),
                                 ("time_limit", restored, aligned))
                if restored:
                    self.assertEqual([c.transform for c in chunk.cameras[:3]], [("T", 0), ("T", 1), ("T", 2)])
                    self.assertTrue(all(c.transform is None for c in chunk.cameras[500:]))

    def test_an_error_before_the_limit_is_metashape_s_own_and_goes_out(self):
        class Broken(RoundChunk):
            def alignCameras(self, cameras, reset_alignment, **kw):
                raise RuntimeError("Not enough memory")

        clock = Clock()
        with self.assertRaisesRegex(RuntimeError, "Not enough memory"):
            run(Broken(aligned=5, total=10, traces=[SEVEN_HOURS], clock=clock), clock=clock)

    def test_no_round_follows_a_stopped_one(self):
        clock = Clock()
        quick = [(MINUTE * m, m) for m in range(1, 11)]
        chunk = RoundChunk(aligned=500, total=1000, traces=[quick, SEVEN_HOURS, quick], clock=clock)
        result = run(chunk, clock=clock)
        self.assertEqual([r["ended_by"] for r in result["rounds"]], ["done", "time_limit"])
        self.assertEqual(chunk.calls, ["align", "align"])
        self.assertEqual(result["rounds"][1]["aligned_before"], 510)

    def test_the_inner_progress_callback_still_hears_every_call_up_to_the_stop(self):
        heard = []
        clock = Clock()
        chunk = RoundChunk(aligned=500, total=1000, traces=[SEVEN_HOURS], clock=clock)
        run(chunk, clock=clock, progress=lambda label: (lambda pct: heard.append((label, pct))))
        self.assertEqual(len(heard), 90)
        self.assertEqual(heard[0][0], f"Gap fill round 1 for {ID}")

    def test_the_round_s_limit_is_a_fresh_mark_each_round(self):
        clock = Clock()
        eighty = [(MINUTE * m, m) for m in range(1, 81)]
        chunk = RoundChunk(aligned=0, total=1000, traces=[eighty], clock=clock)
        result = run(chunk, clock=clock)
        self.assertEqual([r["ended_by"] for r in result["rounds"]], ["done", "done", "done"])
        self.assertEqual([r["seconds"] for r in result["rounds"]], [4800.0] * 3)

    def test_nothing_unaligned_needs_no_round_and_says_so(self):
        clock = Clock()
        result = run(RoundChunk(aligned=10, total=10, traces=[SEVEN_HOURS], clock=clock), clock=clock)
        self.assertEqual((result["rounds"], result["ended_by"], result["unaligned"], result["unaligned_photos"],
                          result["unaligned_listed_all"]), ([], "done", 0, [], True))

    def test_the_real_rounds_of_the_job_logs(self):
        """The 13 finished rounds: 12 end well under the limit, BTY_T1's 494-minute round stops at its first call past 90."""
        with open(REAL_ROUNDS, encoding="utf-8") as handle:
            rounds = json.load(handle)["rounds"]
        self.assertEqual(len(rounds), 13)
        stopped = []
        for real in rounds:
            with self.subTest(time_point=real["time_point"], round=real["round"]):
                clock = Clock()
                chunk = RoundChunk(aligned=500, total=1000, traces=[real["calls"]], clock=clock, per_call=0)
                result = run(chunk, cfg=params(max_rounds=1), clock=clock)
                if result["ended_by"] == "time_limit":
                    stopped.append((real["time_point"], result["rounds"][0]["seconds"]))
                else:
                    self.assertLess(real["calls"][-1][0], 90 * MINUTE)
        first_past = min(offset for offset, _ in rounds[7]["calls"] if offset >= 90 * MINUTE)
        self.assertEqual(stopped, [("BTY_T1_2023ann", float(first_past))])
        self.assertLess(first_past, 111 * MINUTE)


class SettingTests(unittest.TestCase):
    BAD = (-1, 1441, 90.0, "90", True, None, [90], {"minutes": 90})

    def test_the_setting_reads_with_its_default(self):
        self.assertEqual(gap_fill.round_time_limit_minutes({}), 90)
        self.assertEqual(gap_fill.round_time_limit_minutes(params(round_time_limit_minutes=0)), 0)
        self.assertEqual(gap_fill.round_time_limit_minutes(params(round_time_limit_minutes=1440)), 1440)
        self.assertEqual(gap_fill.gap_fill_settings(params(round_time_limit_minutes=45))["round_time_limit_minutes"], 45)

    def test_a_bad_value_is_refused_with_a_sentence(self):
        for value in self.BAD:
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as caught:
                    gap_fill.round_time_limit_minutes(params(round_time_limit_minutes=value))
                text = str(caught.exception)
                self.assertTrue(text.startswith("processing.gap_fill.round_time_limit_minutes must be a whole number "
                                                "of minutes from 0 to 1440 (0 means no limit), got "), text)
                self.assertTrue(text.endswith("."))
                self.assertLess(len(text), 200)

    def test_a_block_that_is_not_a_mapping_is_refused_too(self):
        for cfg in ({"processing": {"gap_fill": [1]}}, {"processing": "x"}, "x"):
            with self.subTest(cfg=cfg):
                with self.assertRaisesRegex(ValueError, "cannot read its gap fill settings"):
                    gap_fill.round_time_limit_minutes(cfg)


class ConfigRefusalTests(unittest.TestCase):
    """A bad limit stops the run when config is read, before step 0 extracts a frame, and the launcher refuses it."""

    def setUp(self):
        from test_progress_logging import MINIMAL_PARAMS
        self.minimal = MINIMAL_PARAMS
        self.folder = tempfile.mkdtemp(prefix="gap_fill_limit_")
        self.addCleanup(shutil.rmtree, self.folder, True)

    def write(self, value):
        text = self.minimal.replace("processing:\n", f"processing:\n  gap_fill:\n    round_time_limit_minutes: {value}\n", 1)
        path = os.path.join(self.folder, "analysis_params.yaml")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def load_config(self):
        from test_progress_logging import load_module
        with contextlib.redirect_stdout(io.StringIO()):
            return load_module("config", self.folder)

    def test_config_refuses_a_bad_limit_naming_the_file(self):
        path = self.write("-5")
        with self.assertRaises(ValueError) as caught:
            self.load_config()
        self.assertIn("processing.gap_fill.round_time_limit_minutes must be a whole number", str(caught.exception))
        self.assertIn(path, str(caught.exception))

    def test_config_reads_a_good_limit(self):
        self.write("30")
        self.assertEqual(self.load_config().GAP_FILL_ROUND_TIME_LIMIT_MINUTES, 30)

    def test_the_launcher_refuses_a_parameter_file_with_a_bad_limit(self):
        import run_phase1
        path = self.write("ninety")
        with self.assertRaisesRegex(ValueError, "round_time_limit_minutes must be a whole number"):
            run_phase1.validate_params_file(path)
        self.write("90")
        self.assertEqual(str(run_phase1.validate_params_file(path)), path)

    def tearDown(self):
        from test_progress_logging import MINIMAL_PARAMS, load_module
        good = tempfile.mkdtemp(prefix="gap_fill_limit_good_")
        try:
            with open(os.path.join(good, "analysis_params.yaml"), "w", encoding="utf-8") as handle:
                handle.write(MINIMAL_PARAMS)
            with contextlib.redirect_stdout(io.StringIO()):
                load_module("config", good)
        finally:
            shutil.rmtree(good, ignore_errors=True)


class ResultFileTests(unittest.TestCase):
    """The result file carries build.gap_fill, version 2 unchanged; the record is written when the gap fill ends."""

    RUN = {"id": "batch_x-turn004", "kind": "driver", "started_at": "2026-12-31T07:00:00-04:00"}

    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="gap_fill_result_")
        self.addCleanup(shutil.rmtree, self.folder, True)
        clock = Clock()
        self.summary = run(RoundChunk(aligned=500, total=1000, traces=[SEVEN_HOURS], clock=clock), clock=clock)
        context = {"run": self.RUN, "setup_run_id": "", "run_folder": "", "code": {}}
        self.environ = {time_point_result.CONTEXT_ENV: time_point_result.context_to_env(context)}

    def test_the_record_keeps_only_what_it_should(self):
        record = time_point_result.gap_fill_record(self.summary)
        self.assertEqual(sorted(record), ["aligned_after", "aligned_before", "ended_by", "limit_minutes", "rounds",
                                          "rounds_run", "total", "unaligned", "unaligned_listed_all",
                                          "unaligned_photos"])
        self.assertEqual((record["rounds_run"], record["ended_by"], record["unaligned"]), (1, "time_limit", 410))
        self.assertEqual(record["rounds"][0], {"round": 1, "seconds": 5400.0, "aligned_before": 500,
                                               "aligned_after": 590, "ended_by": "time_limit", "restored": False})

    def test_hostile_summaries_never_raise_and_never_carry_junk(self):
        for summary in (None, "x", {}, {"rounds": "x"}, {"rounds": [1, None, {"seconds": "a", "round": True}]},
                        {"unaligned_photos": ["a" * 5000] * 500, "ended_by": "<script>", "total": -3},
                        {"aligned_after": float("nan"), "limit_minutes": 10 ** 30}):
            with self.subTest(summary=str(summary)[:40]):
                record = time_point_result.gap_fill_record(summary)
                if record is None:
                    continue
                self.assertIn(record["ended_by"], ("done", "time_limit", "no_progress", ""))
                self.assertLessEqual(len(record["unaligned_photos"]), gap_fill.MAX_UNALIGNED_LISTED)
                self.assertTrue(all(len(name) <= 200 for name in record["unaligned_photos"]))
                json.dumps(record, allow_nan=False)

    def test_step1_s_record_reaches_the_built_result_and_the_launcher_s(self):
        written = time_point_result.record_gap_fill(self.folder, ID, self.summary, environ=self.environ, say=print)
        self.assertTrue(os.path.isfile(written))
        built = time_point_result.proven_build(ID, self.folder, "/p/x.psx", run=self.RUN)
        self.assertEqual(built["schema_version"], 2)
        self.assertEqual(built["build"]["gap_fill"]["ended_by"], "time_limit")
        decided = time_point_result.decide(ID, {"stage": "failed", "notes": "step 1 failed: x"}, self.folder,
                                           {"frames": 0}, 1, run=self.RUN)
        self.assertEqual(decided["build"]["gap_fill"]["unaligned"], 410)
        time_point_result.write_result(self.folder, built)
        self.assertEqual(time_point_result.read_result(time_point_result.result_path(self.folder, ID))
                         ["build"]["gap_fill"]["rounds_run"], 1)

    def test_another_run_s_record_is_never_carried(self):
        time_point_result.record_gap_fill(self.folder, ID, self.summary, environ=self.environ, say=print)
        other = dict(self.RUN, id="batch_y-turn001")
        self.assertIsNone(time_point_result.proven_build(ID, self.folder, "/p/x.psx", run=other)["build"]["gap_fill"])

    def test_no_record_without_the_run_s_facts_and_a_build_with_none(self):
        said = []
        self.assertIsNone(time_point_result.record_gap_fill(self.folder, ID, self.summary, environ={},
                                                            say=said.append))
        self.assertEqual(len(said), 1)
        self.assertIsNone(time_point_result.proven_build(ID, self.folder, "/p/x.psx", run=self.RUN)["build"]["gap_fill"])

    def test_a_record_file_that_is_hostile_reads_as_none(self):
        path = time_point_result.gap_fill_path(self.folder, ID)
        os.makedirs(os.path.dirname(path))
        for text in ("{", "[]", json.dumps({"run_id": self.RUN["id"], "gap_fill": "x"}), "\0" * 10,
                     json.dumps({"run_id": self.RUN["id"], "gap_fill": {"rounds": 7}})):
            with self.subTest(text=text[:20]):
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(text)
                gap = time_point_result.proven_build(ID, self.folder, "/p/x.psx", run=self.RUN)["build"]["gap_fill"]
                self.assertTrue(gap is None or isinstance(gap, dict))

    def test_validate_refuses_a_gap_fill_that_is_not_a_mapping(self):
        built = time_point_result.proven_build(ID, self.folder, "/p/x.psx", run=self.RUN)
        built["build"]["gap_fill"] = "x"
        with self.assertRaisesRegex(time_point_result.ResultError, "gap_fill"):
            time_point_result.validate(built)


class HeartbeatNoteTests(unittest.TestCase):
    def test_a_note_is_written_at_once_and_read_back(self):
        folder = tempfile.mkdtemp(prefix="gap_fill_note_")
        self.addCleanup(shutil.rmtree, folder, True)
        path = os.path.join(folder, f"{ID}{heartbeat.SUFFIX}")
        clock = Clock()
        beat = heartbeat.Heartbeat(path, ID, clock=clock)
        beat.sub_step("Gap fill round 1 for X", 1)
        beat.note("gap fill round 1 stopped at its time limit, 410 photos left unaligned")
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
        self.assertEqual(state["note"], "gap fill round 1 stopped at its time limit, 410 photos left unaligned")
        self.assertEqual(state["schema_version"], 2)

    def test_a_new_heartbeat_has_no_note(self):
        folder = tempfile.mkdtemp(prefix="gap_fill_note_")
        self.addCleanup(shutil.rmtree, folder, True)
        beat = heartbeat.Heartbeat(os.path.join(folder, f"{ID}{heartbeat.SUFFIX}"), ID, clock=Clock())
        self.assertIsNone(beat.state["note"])


class Step1WiringTests(unittest.TestCase):
    """fill_alignment_gaps says a stopped round once in the log and the heartbeat, and keeps the record."""

    def setUp(self):
        from test_progress_logging import MINIMAL_PARAMS, load_module
        self.project = tempfile.mkdtemp(prefix="gap_fill_step1_")
        self.addCleanup(shutil.rmtree, self.project, True)
        with open(os.path.join(self.project, "analysis_params.yaml"), "w", encoding="utf-8") as handle:
            handle.write(MINIMAL_PARAMS)
        with contextlib.redirect_stdout(io.StringIO()):
            self.step1 = load_module("step1", self.project)
        self.step1._HEARTBEATS.clear()
        self.step1._CURRENT_HEARTBEAT["beat"] = None
        self.addCleanup(self.step1._close_heartbeats)

    def test_a_stopped_round_is_said_once_and_the_build_goes_on(self):
        with mock.patch.object(self.step1.registry_client, "stage"):
            self.step1._set_stage(ID, "aligning")
        clock = Clock()
        chunk = RoundChunk(aligned=500, total=1000, traces=[SEVEN_HOURS], clock=clock)
        notes = []
        beat = self.step1._CURRENT_HEARTBEAT["beat"]
        with mock.patch.object(self.step1, "PARAMS", NO_REMATCH), mock.patch.object(gap_fill, "_monotonic", clock), \
                mock.patch.object(beat, "note", side_effect=notes.append), \
                mock.patch.object(self.step1.time_point_result, "record_gap_fill") as record:
            with self.assertLogs(level="WARNING") as logs:
                result = self.step1.fill_alignment_gaps(ID, chunk)
        self.assertEqual(result["ended_by"], "time_limit")
        self.assertEqual(notes, ["gap fill round 1 stopped at its time limit, 410 photos left unaligned"])
        warnings_said = [line for line in logs.output if "stopped at its time limit" in line]
        self.assertEqual(len(warnings_said), 1)
        self.assertIn("the build goes on with the 590 photos aligned", warnings_said[0])
        record.assert_called_once()
        self.assertEqual(record.call_args[0][1:3], (ID, result))

    def test_a_round_under_the_limit_says_nothing_more(self):
        clock = Clock()
        chunk = RoundChunk(aligned=500, total=1000, traces=[[(MINUTE, 50)]], clock=clock)
        with mock.patch.object(self.step1, "PARAMS", NO_REMATCH), mock.patch.object(gap_fill, "_monotonic", clock), \
                mock.patch.object(self.step1.time_point_result, "record_gap_fill"):
            with self.assertNoLogs(level="WARNING"):
                self.step1.fill_alignment_gaps(ID, chunk)

    def test_the_fallback_settings_keep_the_default_limit(self):
        with self.assertLogs(level="WARNING"):
            fallback = self.step1.gap_fill_params({"processing": {"gap_fill": {"max_rounds": "x"}}})
        self.assertEqual(fallback["processing"]["gap_fill"]["round_time_limit_minutes"], 90)


class TurnTests(unittest.TestCase):
    """A turn of three time points whose gap fill rounds all stop at their limit still runs every step of each."""

    def test_every_step_runs_when_every_round_stops(self):
        import test_step1_characterization as characterization
        import metashape_standin as standin
        log = []
        parent = tempfile.mkdtemp(prefix="gap_fill_turn_")
        self.addCleanup(shutil.rmtree, parent, True)
        saved = {k: os.environ.get(k) for k in ("CUDA_VISIBLE_DEVICES", "STEP1_MIN_TEMP_FREE_GB")}
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in saved.items()])
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        os.environ["STEP1_MIN_TEMP_FREE_GB"] = "0"
        project = characterization.make_project(parent, characterization.template_params(), characterization.IDS_THREE)
        meta = standin.install(log)
        with contextlib.redirect_stdout(io.StringIO()):
            step1 = characterization.load_step1(project)
        real_fill = step1.fill_alignment_gaps
        real_gap_fill = gap_fill.gap_fill_alignment
        results = []

        def seven_hour_round(chunk, cfg, **kw):
            """The standin's chunk aligns at once; a seven-hour round on its own clock stands in for its gap fill."""
            clock = Clock()
            stand = RoundChunk(aligned=500, total=1000, traces=[SEVEN_HOURS], clock=clock)
            stand.label = getattr(chunk, "label", ID)
            out = real_gap_fill(stand, cfg, clock=clock, **kw)
            results.append(out)
            return out

        with standin.record_side_effects(step1, log, project, meta):
            with mock.patch.object(step1, "fill_alignment_gaps", real_fill), \
                    mock.patch.object(step1.gap_fill, "gap_fill_alignment", seven_hour_round), \
                    contextlib.redirect_stdout(io.StringIO()), warnings.catch_warnings():
                warnings.simplefilter("ignore", ResourceWarning)
                try:
                    step1.main()
                except SystemExit as stop:
                    meta.rec.add("exit", [stop.code])
        names = [entry[0] for entry in log]
        self.assertEqual([r["ended_by"] for r in results], ["time_limit"] * 3)
        for name in ("chunk.buildModel", "chunk.buildTexture", "chunk.buildDem", "chunk.exportReport"):
            self.assertEqual(names.count(name), 3, name)
        self.assertNotIn(["exit", [1], {}], log)


class PythonVersionTests(unittest.TestCase):
    def test_the_files_metashape_runs_parse_as_python_3_9(self):
        for name in ("gap_fill.py", "step1.py", "time_point_result.py", "heartbeat.py", "config.py"):
            with self.subTest(name=name):
                with open(os.path.join(SRC, name), encoding="utf-8") as handle:
                    ast.parse(handle.read(), feature_version=(3, 9))


if __name__ == "__main__":
    unittest.main()

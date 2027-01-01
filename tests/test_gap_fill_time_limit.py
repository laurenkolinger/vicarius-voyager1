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
import contextlib
import io
import json
import logging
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
# The one warning a round under its limit leaves: the marker its test logs after the round.
NOTHING_ELSE = "the round under its limit is over"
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
        self.assertTrue(any(line.startswith(f"Gap fill for {ID}: round 1 stopped at its time limit of 90 min, 590 "
                                            "of 1000 aligned; no further round runs.") for line in lines), lines)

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
        """Every round the job logs hold, 38 in 18 logs: the 37 that ended never trip, and BTY_T1_2023ann's
        494-minute round of 2026-12-28, which never ended, stops at its first call past 90 minutes."""
        with open(REAL_ROUNDS, encoding="utf-8") as handle:
            fixture = json.load(handle)
        rounds = fixture["rounds"]
        self.assertEqual(len(rounds), 38)
        self.assertEqual(len({real["job_log"] for real in rounds}), 18)
        self.assertEqual(fixture["job_logs_read"], 36)
        open_rounds = [real for real in rounds if real["ended_s"] is None]
        self.assertEqual([(r["job_log"][:8], r["time_point"], r["round"]) for r in open_rounds],
                         [("20261228", "BTY_T1_2023ann", 1)])
        stopped = []
        for real in rounds:
            with self.subTest(job_log=real["job_log"], time_point=real["time_point"], round=real["round"]):
                self.assertTrue(real["calls"], "a round with no progress call")
                clock = Clock()
                chunk = RoundChunk(aligned=500, total=1000, traces=[real["calls"]], clock=clock, per_call=0)
                result = run(chunk, cfg=params(max_rounds=1), clock=clock)
                if result["ended_by"] == "time_limit":
                    stopped.append((real["time_point"], result["rounds"][0]["seconds"]))
                else:
                    self.assertIsNotNone(real["ended_s"])
                    self.assertLess(real["ended_s"], 90 * MINUTE)
        first_past = min(offset for offset, _ in open_rounds[0]["calls"] if offset >= 90 * MINUTE)
        self.assertEqual(stopped, [("BTY_T1_2023ann", float(first_past))])
        self.assertLess(first_past, 111 * MINUTE)
        longest = max(real["ended_s"] for real in rounds if real["ended_s"] is not None)
        self.assertLess(longest, 46 * MINUTE)
        widest = max(b[0] - a[0] for real in rounds for a, b in zip(real["calls"], real["calls"][1:]))
        self.assertLess(widest, 21 * MINUTE)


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
            # assertNoLogs is Python 3.10 and newer; Metashape's 3.9 runs this file too, so a marker line logged
            # last must be the only warning.
            with self.assertLogs(level="WARNING") as seen:
                self.step1.fill_alignment_gaps(ID, chunk)
                logging.getLogger().warning(NOTHING_ELSE)
        self.assertEqual(seen.output, [f"WARNING:root:{NOTHING_ELSE}"])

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


class Fragile(Camera):
    """A photo whose transform can no longer be set once armed, as when Metashape refuses a write; `ignores`
    makes it accept the write and keep nothing."""

    def __init__(self, index, aligned, ignores=False):
        object.__setattr__(self, "armed", False)
        object.__setattr__(self, "ignores", ignores)
        super().__init__(index, aligned)

    def __setattr__(self, name, value):
        if name == "transform" and self.armed:
            if self.ignores:
                return
            raise RuntimeError(f"cannot set the transform of camera {self.index}")
        object.__setattr__(self, name, value)


class FragileChunk(RoundChunk):
    """A chunk whose stopped round drops photos aligned before it (on_stop "worse"), replaces its region the way
    alignCameras does, and then refuses to put back the photos named in `fragile` (and the region, when asked)."""

    def __init__(self, aligned, total, traces, clock, fragile=(250,), ignores=False, region_fails=False):
        super().__init__(aligned, total, traces, clock, on_stop="worse")
        for index in fragile:
            self.cameras[index] = Fragile(index, index < aligned, ignores=ignores)
        self.region_fails = region_fails
        self.original_region = (self.region.center, self.region.size, self.region.rot)

    def alignCameras(self, cameras, reset_alignment, **kw):
        replaced = Region()
        replaced.size = (9, 9, 9)
        object.__setattr__(self, "_region", replaced)
        try:
            super().alignCameras(cameras, reset_alignment, **kw)
        finally:
            for camera in self.cameras:
                if isinstance(camera, Fragile):
                    object.__setattr__(camera, "armed", True)

    @property
    def region(self):
        return self._region

    @region.setter
    def region(self, value):
        if getattr(self, "region_fails", False) and getattr(self, "armed_region", False):
            raise RuntimeError("cannot set the region")
        object.__setattr__(self, "_region", value)


class GrowingChunk(FragileChunk):
    """A chunk that holds one photo more after its round than before it, then fails the round as worse."""

    def alignCameras(self, cameras, reset_alignment, **kw):
        self.cameras.append(Camera(len(self.cameras), False))
        super().alignCameras(cameras, reset_alignment, **kw)


class RestoreAllOrNothingTests(unittest.TestCase):
    """G1: a put-back of the alignment of before a stopped round is all or nothing, and nothing is built on less."""

    def stopped(self, **kw):
        clock = Clock()
        chunk = FragileChunk(aligned=500, total=1000, traces=[SEVEN_HOURS], clock=clock, **kw)
        chunk.armed_region = True
        lines = []
        with self.assertRaises(gap_fill.AlignmentRestoreError) as caught:
            run(chunk, clock=clock, lines=lines)
        return chunk, caught.exception, lines

    def test_a_put_back_that_fails_part_way_puts_back_the_rest_and_the_region_then_stops_the_time_point(self):
        chunk, error, lines = self.stopped()
        self.assertEqual([c.transform for c in chunk.cameras[:3]], [("T", 0), ("T", 1), ("T", 2)])
        self.assertTrue(all(c.transform is None for c in chunk.cameras[500:]))
        self.assertEqual((chunk.region.center, chunk.region.size, chunk.region.rot), chunk.original_region)
        text = str(error)
        self.assertIn(f"{ID}_frame_000250", text)
        self.assertIn("1 photo", text)
        self.assertIn("nothing is built", text)
        self.assertNotIn("; ", text)
        self.assertEqual(error.result["ended_by"], "time_limit")
        self.assertTrue(any(f"{ID}_frame_000250" in line for line in lines))

    def test_a_photo_the_round_aligned_is_never_called_aligned_before_the_round(self):
        _chunk, error, _lines = self.stopped(fragile=(500,))
        text = str(error)
        self.assertIn(f"1 photo the round aligned could not be set back to not aligned ({ID}_frame_000500)", text)
        self.assertNotIn("aligned before the round could not be put back", text)
        self.assertNotIn("; ", text)

    def test_a_change_in_the_photo_count_is_never_counted_as_a_photo(self):
        clock = Clock()
        chunk = GrowingChunk(aligned=500, total=1000, traces=[SEVEN_HOURS], clock=clock, fragile=())
        with self.assertRaises(gap_fill.AlignmentRestoreError) as caught:
            run(chunk, clock=clock)
        text = str(caught.exception)
        self.assertIn("the chunk now holds 1001 photos where it held 1000", text)
        self.assertNotRegex(text, r"(?<![0-9])1 photo\b")
        self.assertNotIn("could not be put back (the chunk", text)

    def test_the_three_kinds_are_named_apart_in_one_sentence(self):
        _chunk, error, _lines = self.stopped(fragile=(250, 500))
        text = str(error)
        self.assertIn(f"1 photo aligned before the round could not be put back ({ID}_frame_000250)", text)
        self.assertIn(f"1 photo the round aligned could not be set back to not aligned ({ID}_frame_000500)", text)

    def test_a_region_that_cannot_be_put_back_either_is_named_too(self):
        chunk, error, _lines = self.stopped(region_fails=True)
        self.assertIn(f"{ID}_frame_000250", str(error))
        self.assertIn("region", str(error))
        self.assertEqual([c.transform for c in chunk.cameras[:3]], [("T", 0), ("T", 1), ("T", 2)])

    def test_a_put_back_is_read_back_after_it_is_made(self):
        """A write Metashape accepts and does not keep is caught by reading the transforms again."""
        chunk, error, _lines = self.stopped(ignores=True, fragile=(1,))
        self.assertIn(f"{ID}_frame_000001", str(error))
        self.assertIsNone(chunk.cameras[1].transform)

    def test_a_put_back_that_works_raises_nothing(self):
        clock = Clock()
        chunk = FragileChunk(aligned=500, total=1000, traces=[SEVEN_HOURS], clock=clock, fragile=())
        result = run(chunk, clock=clock)
        self.assertTrue(result["rounds"][0]["restored"])
        self.assertEqual((chunk.region.center, chunk.region.size, chunk.region.rot), chunk.original_region)

    def test_step1_fails_the_time_point_and_records_the_gap_fill(self):
        from test_progress_logging import MINIMAL_PARAMS, load_module
        project = tempfile.mkdtemp(prefix="gap_fill_restore_")
        self.addCleanup(shutil.rmtree, project, True)
        with open(os.path.join(project, "analysis_params.yaml"), "w", encoding="utf-8") as handle:
            handle.write(MINIMAL_PARAMS)
        with contextlib.redirect_stdout(io.StringIO()):
            step1 = load_module("step1", project)
        failure = gap_fill.AlignmentRestoreError("could not put back 1 photo", {"ended_by": "time_limit",
                                                                                "rounds": []})
        with mock.patch.object(step1.gap_fill, "gap_fill_alignment", side_effect=failure), \
                mock.patch.object(step1.time_point_result, "record_gap_fill") as record:
            with self.assertRaises(gap_fill.AlignmentRestoreError), self.assertLogs(level="ERROR"):
                step1.fill_alignment_gaps(ID, RoundChunk(aligned=5, total=10, traces=[[(1, 1)]], clock=Clock()))
        record.assert_called_once()

    def test_a_turn_never_saves_a_chunk_left_worse_and_builds_the_others(self):
        import test_step1_characterization as characterization
        import metashape_standin as standin
        log = []
        parent = tempfile.mkdtemp(prefix="gap_fill_restore_turn_")
        self.addCleanup(shutil.rmtree, parent, True)
        saved = {k: os.environ.get(k) for k in ("CUDA_VISIBLE_DEVICES", "STEP1_MIN_TEMP_FREE_GB")}
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in saved.items()])
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        os.environ["STEP1_MIN_TEMP_FREE_GB"] = "0"
        ids = characterization.IDS_THREE
        project = characterization.make_project(parent, characterization.template_params(), ids)
        meta = standin.install(log)
        with contextlib.redirect_stdout(io.StringIO()):
            step1 = characterization.load_step1(project)
        real_gap_fill = gap_fill.gap_fill_alignment
        real_fill = step1.fill_alignment_gaps

        def second_left_worse(chunk, cfg, **kw):
            if getattr(chunk, "label", "") == ids[1]:
                raise gap_fill.AlignmentRestoreError(
                    f"Gap fill for {ids[1]}: 1 photo could not be put back ({ids[1]}_frame_000250), so nothing is "
                    "built on this chunk", {"ended_by": "time_limit", "rounds": []})
            return real_gap_fill(chunk, cfg, **kw)

        failures = []
        with standin.record_side_effects(step1, log, project, meta):
            with mock.patch.object(step1, "fill_alignment_gaps", real_fill), \
                    mock.patch.object(step1.gap_fill, "gap_fill_alignment", second_left_worse), \
                    mock.patch.object(step1, "registry_failure", side_effect=lambda rid, text: failures.append(
                        (rid, text))), \
                    mock.patch.object(step1.time_point_result, "record_gap_fill"), \
                    contextlib.redirect_stdout(io.StringIO()), warnings.catch_warnings():
                warnings.simplefilter("ignore", ResourceWarning)
                try:
                    step1.main()
                except SystemExit as stop:
                    meta.rec.add("exit", [stop.code])
        names = [entry[0] for entry in log]
        self.assertEqual(names.count("chunk.buildModel"), 2)
        self.assertTrue(meta.disk, "nothing was saved at all")
        for copy_of_disk in meta.disk.values():
            self.assertNotIn(ids[1], [c.label for c in copy_of_disk])
        last = meta.disk[max(meta.disk)]
        self.assertEqual([c.label for c in last], [ids[0], ids[2]])
        self.assertTrue(any(rid == ids[1] and "could not be put back" in text for rid, text in failures), failures)


class SettingsFallBackAloneTests(unittest.TestCase):
    """G2: a gap fill setting that does not read falls back alone; the others keep their values."""

    def setUp(self):
        from test_progress_logging import MINIMAL_PARAMS, load_module
        project = tempfile.mkdtemp(prefix="gap_fill_alone_")
        self.addCleanup(shutil.rmtree, project, True)
        with open(os.path.join(project, "analysis_params.yaml"), "w", encoding="utf-8") as handle:
            handle.write(MINIMAL_PARAMS)
        with contextlib.redirect_stdout(io.StringIO()):
            self.step1 = load_module("step1", project)

    def settings(self, block):
        with self.assertLogs(level="WARNING") as logs:
            fallback = self.step1.gap_fill_params({"processing": {"gap_fill": block, "other": 1}})
        self.assertEqual(fallback["processing"]["other"], 1)
        return gap_fill.gap_fill_settings(fallback), logs.output

    def test_a_valid_limit_is_kept_when_another_setting_does_not_read(self):
        for block, kept in (({"max_rounds": "x", "round_time_limit_minutes": 0, "rematch": False},
                             {"max_rounds": 3, "rematch": False, "round_time_limit_minutes": 0}),
                            ({"max_rounds": 2, "rematch": "maybe", "round_time_limit_minutes": 30},
                             {"max_rounds": 2, "rematch": True, "round_time_limit_minutes": 30}),
                            ({"max_rounds": 99, "rematch": False, "round_time_limit_minutes": 45},
                             {"max_rounds": 3, "rematch": False, "round_time_limit_minutes": 45}),
                            ({"max_rounds": 5, "rematch": True, "round_time_limit_minutes": -4},
                             {"max_rounds": 5, "rematch": True, "round_time_limit_minutes": 90})):
            with self.subTest(block=block):
                settings, output = self.settings(block)
                self.assertEqual(settings, kept)
                bad = [key for key in block if block[key] != kept[key]]
                for key in bad:
                    self.assertTrue(any(key in line for line in output), (key, output))
                for key in set(block) - set(bad):
                    self.assertFalse(any(f"processing.gap_fill.{key}" in line for line in output), (key, output))

    def test_a_block_that_is_not_a_mapping_takes_every_default(self):
        settings, _output = self.settings("none")
        self.assertEqual(settings, {"max_rounds": 3, "rematch": True, "round_time_limit_minutes": 90})


class StopErrorKeptTests(unittest.TestCase):
    """G3: what Metashape raised after the stop is kept and logged, never read only as the stop."""

    def test_metashape_s_own_error_after_the_stop_is_named_in_the_stop_line(self):
        class Memory(RoundChunk):
            def alignCameras(self, cameras, reset_alignment, **kw):
                try:
                    super().alignCameras(cameras, reset_alignment, **kw)
                except gap_fill.RoundTimeLimit:
                    raise RuntimeError("Not enough memory")

        clock = Clock()
        lines = []
        result = run(Memory(aligned=500, total=1000, traces=[SEVEN_HOURS], clock=clock), clock=clock, lines=lines)
        self.assertEqual(result["ended_by"], "time_limit")
        self.assertEqual(result["stop_error"], "RuntimeError: Not enough memory")
        stop = [line for line in lines if "stopped at its time limit" in line]
        self.assertEqual(len(stop), 1)
        self.assertIn("RuntimeError: Not enough memory", stop[0])

    def test_each_ending_of_a_stopped_call_is_said(self):
        for mode, words in (("raise", "Metashape handed back the stop itself"),
                            ("wrap", "RuntimeError: Operation cancelled"),
                            ("swallow", "alignCameras returned normally after the stop")):
            with self.subTest(mode=mode):
                clock = Clock()
                lines = []
                result = run(RoundChunk(aligned=500, total=1000, traces=[SEVEN_HOURS], clock=clock, on_stop=mode),
                             clock=clock, lines=lines)
                stop = [line for line in lines if "stopped at its time limit" in line]
                self.assertIn(words, stop[0])
                self.assertEqual(result["stop_error"], "RuntimeError: Operation cancelled" if mode == "wrap" else "")

    def test_a_round_that_was_not_stopped_has_no_stop_error(self):
        clock = Clock()
        result = run(RoundChunk(aligned=500, total=1000, traces=[[(MINUTE, 50)]], clock=clock), clock=clock)
        self.assertEqual(result["stop_error"], "")


class GapFillRecordVersionTests(unittest.TestCase):
    """G4: the record file carries schema_version like the result file and the heartbeat beside it."""

    RUN = ResultFileTests.RUN

    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="gap_fill_version_")
        self.addCleanup(shutil.rmtree, self.folder, True)
        clock = Clock()
        self.summary = run(RoundChunk(aligned=500, total=1000, traces=[SEVEN_HOURS], clock=clock), clock=clock)
        context = {"run": self.RUN, "setup_run_id": "", "run_folder": "", "code": {}}
        self.environ = {time_point_result.CONTEXT_ENV: time_point_result.context_to_env(context)}

    def test_the_record_carries_version_1(self):
        path = time_point_result.record_gap_fill(self.folder, ID, self.summary, environ=self.environ, say=print)
        with open(path, encoding="utf-8") as handle:
            doc = json.load(handle)
        self.assertEqual((doc["schema"], doc["schema_version"]), ("voyager1_gap_fill", 1))
        self.assertEqual(time_point_result.GAP_FILL_SCHEMA_VERSION, 1)

    def test_a_record_of_another_version_or_none_is_never_carried(self):
        path = time_point_result.record_gap_fill(self.folder, ID, self.summary, environ=self.environ, say=print)
        with open(path, encoding="utf-8") as handle:
            doc = json.load(handle)
        for version in (None, 2, "1", True, 0):
            with self.subTest(version=version):
                changed = dict(doc)
                if version is None:
                    changed.pop("schema_version")
                else:
                    changed["schema_version"] = version
                with open(path, "w", encoding="utf-8") as handle:
                    json.dump(changed, handle)
                built = time_point_result.proven_build(ID, self.folder, "/p/x.psx", run=self.RUN)
                self.assertIsNone(built["build"]["gap_fill"])


if __name__ == "__main__":
    unittest.main()

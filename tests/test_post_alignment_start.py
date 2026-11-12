"""
Module:  tests/test_post_alignment_start.py
Purpose: Pin step1.run_post_alignment_stages when it starts part way, as a rebuild
         of one timepoint does: from each start stage the calls made are exactly
         the tail of an ordinary build's pinned record, the facts of the skipped
         stages are the ones carried in, and a hand placed marker survives the scale
         stage when a filter says so.
Inputs:  the golden record tests/fixtures/step1_calls/one_timepoint.json, the
         recording Metashape stand-in, a throwaway project folder.
Outputs: unittest results. No Metashape, no card, no registry.

Run from github_repo:  python3 tests/test_post_alignment_start.py
"""
import contextlib
import datetime
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import metashape_standin as standin  # noqa: E402
import test_step1_characterization as pin  # noqa: E402  (its loaders and the golden path)

import rebuild_stages  # noqa: E402

LABEL = pin.IDS_ONE[0]
BUILD_COMPLETE = "Step 1 build complete (awaiting save verification)"
FACT_TIMES = ("started_at", "start_time", "end_time", "seconds")
TIE_POINTS_START = 200
TIE_POINTS_FILTERED = 190      # what the stand-in filtering leaves of 200 points
FULL_FACES = 10000
DELIVERY_FACES = 1000
DEM_RESOLUTION = 0.0012
CAMERAS = 3
# What each start finds in the chunk: the products of the stages before it.
HOLDS = {
    "filtering": dict(tie_points=TIE_POINTS_START),
    "mesh": dict(tie_points=TIE_POINTS_FILTERED, depth_maps=True),
    "scaling": dict(tie_points=TIE_POINTS_FILTERED, depth_maps=True, model_faces=FULL_FACES),
    "texturing": dict(tie_points=TIE_POINTS_FILTERED, model_faces=DELIVERY_FACES,
                      elevation_resolution=DEM_RESOLUTION),
}


def golden_record():
    """The pinned record of an ordinary one timepoint build."""
    with open(pin.golden_path("one_timepoint"), encoding="utf-8") as fh:
        return json.load(fh)


def golden_cut(start_stage):
    """The part of the golden record the lifted function makes from `start_stage` on."""
    record = golden_record()
    if start_stage == "filtering":
        first = record.index(["chunk.resetRegion", [], {}])
    else:
        first = record.index(["registry_client.stage", [LABEL, 1, start_stage], {}])
    last = next(i for i, e in enumerate(record)
                if e[0] == "update_tracking" and e[2] == {} and e[1][1].get("Status") == BUILD_COMPLETE)
    return record[first:last + 2]   # through the app.update that follows the tracking row


class Harness(object):
    """A throwaway project, the stand-in and the patched side effects for one call of the function."""

    def __init__(self):
        self.parent = tempfile.mkdtemp(prefix="post_align_")
        self.log = []
        saved = {k: os.environ.get(k) for k in ("CUDA_VISIBLE_DEVICES", "STEP1_MIN_TEMP_FREE_GB")}
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        os.environ["STEP1_MIN_TEMP_FREE_GB"] = "0"
        self._saved_env = saved
        self.project = pin.make_project(self.parent, pin.template_params(), pin.IDS_ONE)
        self.meta = standin.install(self.log)
        with contextlib.redirect_stdout(io.StringIO()):
            self.step1 = pin.load_step1(self.project)
        self.stack = standin.record_side_effects(self.step1, self.log, self.project, self.meta)

    def close(self):
        self.stack.close()
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.parent, ignore_errors=True)

    def call(self, start_stage=None, carried=None, chunk=None, **kwargs):
        """Run the function on `chunk` (default: what `start_stage` finds) and return (log slice, facts)."""
        if chunk is None:
            chunk = self.meta.make_chunk(LABEL, cameras=CAMERAS, aligned=CAMERAS, **HOLDS[start_stage])
        args = {} if start_stage is None else {"start_stage": start_stage}
        before = len(self.log)
        with contextlib.redirect_stdout(io.StringIO()):
            facts = self.step1.run_post_alignment_stages(
                LABEL, chunk, os.path.join(self.project, "TST_T1_2023_2023.psx"), datetime.datetime.now(),
                self.step1.PARAMS["processing"]["step1_products"],
                self.step1.PARAMS["processing"]["model_processing"], carried=carried, **args, **kwargs)
        return json.loads(json.dumps(self.log[before:])), facts


def plain(facts):
    """Facts without the times and the start stamp."""
    return {k: v for k, v in facts.items() if k not in FACT_TIMES}


class StartStageTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)
        _, reference = self.h.call("filtering")
        self.reference = plain(reference)
        self.carried = {k: reference[k] for k in
                        ("scale_status", "scale_error_m", "scale_bars", "faces_full")}
        self.h.log.clear()

    def test_each_start_stage_makes_the_tail_of_the_pinned_record(self):
        for stage in rebuild_stages.START_STAGES:
            with self.subTest(stage=stage):
                recorded, facts = self.h.call(stage, carried=self.carried)
                self.assertEqual(recorded, golden_cut(stage))
                self.assertEqual(plain(facts), self.reference)

    def test_the_default_start_is_the_whole_run(self):
        recorded, _ = self.h.call(None, chunk=self.h.meta.make_chunk(
            LABEL, cameras=CAMERAS, aligned=CAMERAS, **HOLDS["filtering"]))
        self.assertEqual(recorded, golden_cut("filtering"))

    def test_carried_values_reach_the_facts_and_the_texture_page_count(self):
        carried = {"scale_status": "MANUAL_NEEDED", "scale_error_m": 0.0123, "scale_bars": 1, "faces_full": 777}
        recorded, facts = self.h.call("texturing", carried=carried)
        self.assertEqual((facts["scale_status"], facts["scale_error_m"], facts["scale_bars"], facts["faces_full"]),
                         ("MANUAL_NEEDED", 0.0123, 1, 777))
        uv = next(e for e in recorded if e[0] == "chunk.buildUV")
        self.assertEqual(uv[2]["page_count"], 4)    # the fixed unscaled page count
        self.assertEqual(facts["scale_error_ppm"], 16400)

    def test_a_later_start_without_its_facts_is_refused_before_any_call(self):
        for carried in (None, {}, {"scale_status": "PASS", "scale_error_m": 0.0, "scale_bars": 2}):
            with self.subTest(carried=carried):
                with self.assertRaises(ValueError) as ctx:
                    self.h.call("texturing", carried=carried)
                self.assertRegex(str(ctx.exception), r"scale_status|faces_full")
        self.assertEqual(self.h.log, [])

    def test_the_missing_fact_is_named(self):
        with self.assertRaises(ValueError) as ctx:
            self.h.call("texturing", carried={"scale_status": "PASS", "scale_error_m": 0.0, "scale_bars": 2})
        self.assertIn("faces_full", str(ctx.exception))

    def test_a_start_that_needs_no_facts_takes_none(self):
        for stage in ("filtering", "mesh", "scaling"):
            with self.subTest(stage=stage):
                self.h.call(stage, carried=None)

    def test_an_unknown_start_is_refused_before_any_call(self):
        for bad in ("dem", "matching", "", None, 5):
            with self.subTest(stage=bad):
                with self.assertRaises(ValueError):
                    self.h.step1.run_post_alignment_stages(
                        LABEL, self.h.meta.make_chunk(LABEL), "x.psx", datetime.datetime.now(), {}, {}, start_stage=bad)
        self.assertEqual(self.h.log, [])

    def test_a_stage_that_raises_propagates(self):
        chunk = self.h.meta.make_chunk(LABEL, cameras=CAMERAS, aligned=CAMERAS, script=standin.ChunkScript(
            fail_at="mesh"), **HOLDS["mesh"])
        with self.assertRaises(RuntimeError):
            self.h.call("mesh", chunk=chunk)


class StopAfterTests(unittest.TestCase):
    """stop_after ends the run right after the named stage, with no later call made."""

    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    @staticmethod
    def cut_before_next_stage(stage):
        """The golden record from the first call of the whole run to the last call of `stage`."""
        record = golden_cut("filtering")
        stages = rebuild_stages.POST_ALIGNMENT_STAGES
        if stage == stages[-1]:
            end = next(i for i, e in enumerate(record) if e[0] == "update_tracking"
                       and e[1][1].get("Status") == BUILD_COMPLETE)
        else:
            nxt = stages[stages.index(stage) + 1]
            end = record.index(["registry_client.stage", [LABEL, 1, nxt], {}])
        return record[:end]

    def test_the_calls_end_with_the_named_stage_for_every_stage(self):
        for stage in rebuild_stages.POST_ALIGNMENT_STAGES:
            with self.subTest(stage=stage):
                self.h.log.clear()
                chunk = self.h.meta.make_chunk(LABEL, cameras=CAMERAS, aligned=CAMERAS, **HOLDS["filtering"])
                with self.assertRaises(self.h.step1.StopAfterStage) as ctx:
                    self.h.call("filtering", chunk=chunk, stop_after=stage)
                self.assertEqual(ctx.exception.stage, stage)
                self.assertEqual(json.loads(json.dumps(self.h.log)), self.cut_before_next_stage(stage))

    def test_a_stop_after_a_stage_before_the_start_or_an_unknown_one_is_refused_before_any_call(self):
        for start, bad in (("mesh", "filtering"), ("scaling", "depth_maps"), ("texturing", "decimating"),
                           ("filtering", "matching"), ("filtering", ""), ("filtering", 4), ("filtering", ["dem"])):
            with self.subTest(start=start, stop_after=bad):
                with self.assertRaises(ValueError):
                    self.h.call(start, carried={"scale_status": "PASS", "scale_error_m": 0.0, "scale_bars": 2,
                                                "faces_full": 1}, stop_after=bad)
        self.assertEqual(self.h.log, [])

    def test_a_run_without_stop_after_is_the_whole_run(self):
        recorded, facts = self.h.call("filtering", stop_after=None)
        self.assertEqual(recorded, golden_cut("filtering"))
        self.assertEqual(facts["faces_delivery"], DELIVERY_FACES)


class HandMarkersSurviveTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def chunk(self):
        hand = (("past", (9.0, 9.0, 9.0)), ("point 5", (8.0, 8.0, 8.0)))
        return self.h.meta.make_chunk(LABEL, cameras=CAMERAS, aligned=CAMERAS, markers=hand, **HOLDS["scaling"])

    def test_the_filter_keeps_hand_markers_and_removes_the_unlisted_target(self):
        chunk = self.chunk()
        recorded, _ = self.h.call("scaling", chunk=chunk,
                                  removable_marker=lambda m: bool(re.fullmatch(rebuild_stages.TARGET_LABEL, m.label)))
        labels = [m.label for m in chunk.markers]
        self.assertIn("past", labels)
        self.assertIn("point 5", labels)
        self.assertNotIn("target 9", labels)
        self.assertIn(["chunk.remove", [["marker:target 9"]], {}], recorded)

    def test_without_the_filter_every_unlisted_marker_is_removed_as_before(self):
        chunk = self.chunk()
        self.h.call("scaling", chunk=chunk)
        self.assertEqual(sorted(m.label for m in chunk.markers),
                         ["target 1000", "target 1010", "target 1020", "target 1030"])


if __name__ == "__main__":
    unittest.main()

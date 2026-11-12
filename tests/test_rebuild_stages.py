"""
Module:  tests/test_rebuild_stages.py
Purpose: Pin the stage table a rebuild of one timepoint reads (src/rebuild_stages.py):
         the order of the stages after the alignment, where a run may start, and
         which starts a chunk's contents allow.
Inputs:  none (a pure table, no Metashape).
Outputs: unittest results.

Run from github_repo:  python3 tests/test_rebuild_stages.py
"""
import itertools
import os
import re
import sys
import unittest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import rebuild_stages as rs  # noqa: E402

HOLD_KEYS = ("tie_points", "depth_maps", "model", "elevation", "texture")


def offered(result):
    """{stage: offered?} of an offered_start_stages answer."""
    return {row["stage"]: row["offered"] for row in result}


class StagesFromTests(unittest.TestCase):
    def test_each_start_stage_is_the_tail_of_the_stage_order(self):
        for stage in rs.START_STAGES:
            with self.subTest(stage=stage):
                tail = rs.POST_ALIGNMENT_STAGES[rs.POST_ALIGNMENT_STAGES.index(stage):]
                self.assertEqual(rs.stages_from(stage), tail)

    def test_the_first_stage_runs_everything(self):
        self.assertEqual(rs.stages_from(rs.FIRST_STAGE), rs.POST_ALIGNMENT_STAGES)

    def test_an_unknown_stage_is_a_value_error(self):
        for bad in ("matching", "dem", "", "FILTERING", "filtering ", None, 3, ["mesh"]):
            with self.subTest(stage=bad):
                with self.assertRaises(ValueError):
                    rs.stages_from(bad)

    def test_every_start_stage_is_a_known_stage_with_needs_and_clears(self):
        for stage in rs.START_STAGES:
            self.assertIn(stage, rs.POST_ALIGNMENT_STAGES)
            self.assertIn(stage, rs.START_NEEDS)
            self.assertIn(stage, rs.START_CLEARS)

    def test_the_target_label_matches_only_a_detected_target(self):
        for good in ("target 1", "target 1000", "target 20"):
            self.assertTrue(re.fullmatch(rs.TARGET_LABEL, good), good)
        for bad in ("past", "point 5", "target", "target x", "Target 1", "target 1\n", "my target 1", "target 1 b"):
            self.assertFalse(re.fullmatch(rs.TARGET_LABEL, bad), bad)


class OfferedStartStagesTests(unittest.TestCase):
    def holds(self, **flags):
        base = {key: False for key in HOLD_KEYS}
        base.update(flags)
        return base

    def test_all_combinations_follow_the_needs(self):
        for values in itertools.product((False, True), repeat=len(HOLD_KEYS)):
            holds = dict(zip(HOLD_KEYS, values))
            for build_dem, delete in itertools.product((False, True), repeat=2):
                with self.subTest(holds=holds, build_dem=build_dem, delete=delete):
                    result = rs.offered_start_stages(holds, build_dem, delete)
                    self.assertEqual([r["stage"] for r in result], list(rs.START_STAGES))
                    got = offered(result)
                    self.assertEqual(got["filtering"], holds["tie_points"])
                    self.assertEqual(got["mesh"], holds["tie_points"] and holds["depth_maps"])
                    self.assertEqual(got["scaling"], holds["model"] and holds["depth_maps"])
                    want_texturing = (holds["model"] and (holds["elevation"] or not build_dem)
                                      and not holds["depth_maps"] and delete)
                    self.assertEqual(got["texturing"], want_texturing)
                    for row in result:
                        self.assertEqual(bool(row["missing"]), not row["offered"])

    def test_texturing_is_never_offered_when_depth_maps_are_kept(self):
        full = self.holds(tie_points=True, model=True, elevation=True)
        self.assertFalse(offered(rs.offered_start_stages(full, True, False))["texturing"])
        self.assertTrue(offered(rs.offered_start_stages(full, True, True))["texturing"])

    def test_elevation_is_not_asked_when_no_elevation_model_is_built(self):
        holds = self.holds(model=True)
        self.assertTrue(offered(rs.offered_start_stages(holds, False, True))["texturing"])
        self.assertFalse(offered(rs.offered_start_stages(holds, True, True))["texturing"])

    def test_missing_names_what_is_missing_in_plain_words(self):
        rows = {r["stage"]: r for r in rs.offered_start_stages(self.holds(), True, True)}
        self.assertEqual(rows["filtering"]["missing"], ["tie_points"])
        self.assertEqual(rows["mesh"]["missing"], ["tie_points", "depth_maps"])
        self.assertEqual(rows["texturing"]["missing"], ["model", "elevation"])
        full = {r["stage"]: r for r in rs.offered_start_stages(
            self.holds(tie_points=True, depth_maps=True, model=True, elevation=True), True, True)}
        self.assertEqual(full["texturing"]["missing"], ["no_depth_maps"])

    def test_wrong_types_raise_type_error(self):
        good = self.holds()
        for bad in (None, [], "x", 3, {"tie_points": "yes"}):
            with self.subTest(holds=bad):
                with self.assertRaises(TypeError):
                    rs.offered_start_stages(bad)
        for switch in (None, "yes", 1, [True]):
            with self.subTest(switch=switch):
                with self.assertRaises(TypeError):
                    rs.offered_start_stages(good, switch, True)
                with self.assertRaises(TypeError):
                    rs.offered_start_stages(good, True, switch)

    def test_a_missing_hold_key_is_a_type_error_naming_it(self):
        holds = self.holds()
        del holds["model"]
        with self.assertRaises(TypeError) as ctx:
            rs.offered_start_stages(holds)
        self.assertIn("model", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()

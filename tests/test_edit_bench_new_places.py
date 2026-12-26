"""Tests for the edit bench check of run_phase1's sibling hold, on the old and the new places.

Voyager 1 appends a new timepoint into its siblings' processing folder, so a
transect is held while any sibling's processing folder sits on an edit bench.
Since 2026-12-25 a manual edit job on the new places works in its own job
folder under <local processing>/manual_edit, which only the 3D path library
(vicarius/_METADATA/3d/layout3d.py) names; the old bench
(/mnt/rip/driver_staging/editbench) stays a bench for older jobs.

Every place comes from a made-up places settings file in a temporary folder
(tests/places_fixture.py); the registry is a temporary root through
VICARIUS_3D_REGISTRY_ROOT, so nothing touches the platform's files.
"""
import io
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
sys.path.insert(0, SRC)
sys.path.insert(0, HERE)

import registry_client  # noqa: E402
import run_phase1  # noqa: E402
import places_fixture as pf  # noqa: E402
from test_run_phase1_guards import _TcrmpLoopHarness, _args  # noqa: E402

JOB = "20261225-0900_MRS_T1_2024ann_LO"
BATCH = "20261225-0800_MRS_T1-T2_2023ann_to_2025_pbl_LO"
ROW = {"readable_id": "MRS_T1_2025_pbl", "site": "MRS", "transect": "T1", "manual_edit_status": ""}
SIBLING_ID = "MRS_T1_2024ann"


def _sibling(location):
    """The one sibling of ROW, free of manual edit and reservation, at `location`."""
    return [{"readable_id": SIBLING_ID, "site": "MRS", "transect": "T1", "manual_edit_status": "",
             "processing_location": location}]


class _PlacesCase(unittest.TestCase):
    """A temporary folder with made-up places settings the library reads."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patcher = mock.patch.dict(os.environ, {pf.SETTINGS_ENV: pf.write_places(self.tmp)})
        patcher.start()
        self.addCleanup(patcher.stop)
        # The old bench outside the places settings: edit_bench_root() falls
        # back to the documented default when no other source names one.
        patcher = mock.patch.object(run_phase1, "DRIVER_NAS_YAML", Path(self.tmp) / "absent_nas.yaml")
        patcher.start()
        self.addCleanup(patcher.stop)
        registry = mock.patch.object(registry_client, "registry_root", return_value=self.tmp)
        registry.start()
        self.addCleanup(registry.stop)

    def _check(self):
        with self.assertLogs(level="WARNING"):   # the fallback bench is warned about, as today
            return run_phase1.edit_bench_check()

    def _hold(self, location):
        return run_phase1._sibling_hold(ROW, _sibling(location), {}, self._check())


class BenchCheckTests(_PlacesCase):
    """What the check holds and what it lets through, one place at a time."""

    def test_a_project_on_the_old_bench_is_held_and_the_bench_is_named(self):
        bench = run_phase1.FALLBACK_EDIT_BENCH
        self.assertEqual(self._hold(bench + "/MRS_T1_3D"),
                         f"MRS_T1 is held: {SIBLING_ID} sits on the edit bench {bench}")
        self.assertEqual(self._hold(bench), f"MRS_T1 is held: {SIBLING_ID} sits on the edit bench {bench}")

    def test_the_old_bench_the_places_settings_name_is_held(self):
        bench = pf.old_bench(self.tmp)
        self.assertEqual(self._hold(bench + "/MRS_T1_3D"),
                         f"MRS_T1 is held: {SIBLING_ID} sits on the edit bench {bench}")

    def test_a_project_on_a_job_bench_of_the_new_places_is_held_and_the_job_folder_named(self):
        bench = os.path.join(pf.job_parent(self.tmp), JOB)
        self.assertEqual(self._hold(bench + "/MRS_T1_3D"),
                         f"MRS_T1 is held: {SIBLING_ID} sits on the edit bench {bench}")
        self.assertEqual(self._hold(bench), f"MRS_T1 is held: {SIBLING_ID} sits on the edit bench {bench}")

    def test_a_voyager1_work_folder_of_the_new_places_is_let_through(self):
        self.assertIsNone(self._hold(os.path.join(pf.voyager1_stage(self.tmp), BATCH, "MRS_T1")))

    def test_the_old_workbench_is_let_through(self):
        self.assertIsNone(self._hold("/mnt/rip/driver_staging/batch_20260914/turn001/MRS_T1_3D"))
        self.assertIsNone(self._hold(os.path.join(pf.old_staging(self.tmp), "batch_20260914", "turn001", "MRS_T1_3D")))

    def test_a_name_that_only_starts_like_a_bench_is_let_through(self):
        self.assertIsNone(self._hold(run_phase1.FALLBACK_EDIT_BENCH + "2/MRS_T1_3D"))
        self.assertIsNone(self._hold(pf.job_parent(self.tmp) + "_old/" + JOB))
        self.assertIsNone(self._hold(pf.job_parent(self.tmp)), "the parent of the job benches is no bench")

    def test_a_server_copy_and_a_blank_location_are_let_through_as_today(self):
        self.assertIsNone(self._hold(f"nas-standin:/volume91/{pf.WORKING_SHARE}/MRS_T1/MRS_T1_3D"))
        self.assertIsNone(self._hold(""))
        self.assertIsNone(self._hold("   "))
        self.assertIsNone(run_phase1._sibling_hold(ROW, [{**_sibling("")[0], "processing_location": None}], {},
                                                   self._check()))

    def test_a_path_that_climbs_with_dot_dot_is_held(self):
        into = os.path.join(pf.voyager1_stage(self.tmp), "..", "manual_edit", JOB, "MRS_T1_3D")
        out_of = os.path.join(pf.job_parent(self.tmp), JOB, "..", "..", "voyager1", BATCH, "MRS_T1")
        for location in (into, out_of, run_phase1.FALLBACK_EDIT_BENCH + "/./MRS_T1_3D"):
            reason = self._hold(location)
            self.assertIsNotNone(reason, location)
            self.assertTrue(reason.startswith(f"MRS_T1 is held: {SIBLING_ID} has the processing location "), reason)
            self.assertIn("'.' or '..'", reason)
            self.assertTrue(reason.endswith("edit bench"), reason)

    def test_a_link_into_a_job_bench_is_held(self):
        bench = os.path.join(pf.job_parent(self.tmp), JOB)
        os.makedirs(os.path.join(bench, "MRS_T1_3D"))
        elsewhere = os.path.join(pf.voyager1_stage(self.tmp), BATCH)
        os.makedirs(elsewhere)
        link = os.path.join(elsewhere, "MRS_T1")
        os.symlink(os.path.join(bench, "MRS_T1_3D"), link)
        self.assertEqual(self._hold(link), f"MRS_T1 is held: {SIBLING_ID} sits on the edit bench {bench}")

    def test_a_link_into_the_old_bench_is_held(self):
        bench = pf.old_bench(self.tmp)
        os.makedirs(os.path.join(bench, "MRS_T1_3D"))
        link = os.path.join(self.tmp, "MRS_T1_link")
        os.symlink(os.path.join(bench, "MRS_T1_3D"), link)
        self.assertEqual(self._hold(link), f"MRS_T1 is held: {SIBLING_ID} sits on the edit bench {bench}")

    def test_the_one_root_form_keeps_the_shared_sentence(self):
        # The desktop's and the driver's copies of the hold are compared with
        # this one by vicarius_ui_os/tests/test_voyager_sibling_hold.py, which
        # passes one bench folder as text.
        bench = run_phase1.FALLBACK_EDIT_BENCH
        self.assertEqual(run_phase1._sibling_hold(ROW, _sibling(bench + "/MRS_T1_3D"), {}, bench),
                         f"MRS_T1 is held: {SIBLING_ID} sits on the edit bench")


class UnreadableLibraryTests(_PlacesCase):
    """No places settings, or no path library: the check refuses loudly, never lets a project through."""

    def _assert_whole_sentence(self, text):
        self.assertTrue(text.startswith("Voyager 1 cannot tell which folders are edit benches"), text)
        self.assertTrue(text.endswith("."), text)
        self.assertNotIn("\n", text)

    def test_a_missing_settings_file_is_refused_with_a_whole_sentence(self):
        missing = os.path.join(self.tmp, "no_such_places3d.json")
        with mock.patch.dict(os.environ, {pf.SETTINGS_ENV: missing}):
            with self.assertRaises(RuntimeError) as ctx:
                self._check()
        self._assert_whole_sentence(str(ctx.exception))
        self.assertIn(missing, str(ctx.exception))

    def test_a_malformed_settings_file_is_refused(self):
        broken = os.path.join(self.tmp, "broken.json")
        with open(broken, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        with mock.patch.dict(os.environ, {pf.SETTINGS_ENV: broken}):
            with self.assertRaises(RuntimeError) as ctx:
                self._check()
        self._assert_whole_sentence(str(ctx.exception))

    def test_a_missing_library_is_refused(self):
        real = run_phase1._shared_library

        def without_layout(name):
            if name == "layout3d":
                raise ImportError("No module named 'layout3d'")
            return real(name)

        with mock.patch.object(run_phase1, "_shared_library", side_effect=without_layout):
            with self.assertRaises(RuntimeError) as ctx:
                self._check()
        self._assert_whole_sentence(str(ctx.exception))
        self.assertIn("No module named 'layout3d'", str(ctx.exception))


class SelectionOnTheNewPlacesTests(_TcrmpLoopHarness):
    """select_rows holds a new timepoint whose sibling is on a job bench, before any folder exists."""

    def _select(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rows = run_phase1.select_rows(_args())
        return [r["readable_id"] for r in rows], out.getvalue()

    def test_a_sibling_on_a_job_bench_holds_the_transect(self):
        bench = os.path.join(pf.job_parent(self.registry_root), JOB)
        registry_client.update(SIBLING_ID, site="MRS", transect="T1", year="2024", season_token="ann",
                               process="true", processing_location=bench + "/MRS_T1_3D")
        ids, text = self._select()
        self.assertNotIn(self.READABLE_ID, ids)
        self.assertIn(f"MRS_T1 is held: {SIBLING_ID} sits on the edit bench {bench}.", text)
        self.assertEqual(registry_client.row(self.READABLE_ID)["processing_location"], "")

    def test_a_sibling_in_a_voyager1_work_folder_holds_nothing(self):
        work = os.path.join(pf.voyager1_stage(self.registry_root), BATCH, "MRS_T1")
        registry_client.update(SIBLING_ID, site="MRS", transect="T1", year="2024", season_token="ann",
                               process="false", processing_location=work)
        ids, _text = self._select()
        self.assertIn(self.READABLE_ID, ids)

    def test_unreadable_places_stop_the_selection_before_any_folder(self):
        with mock.patch.dict(os.environ, {pf.SETTINGS_ENV: os.path.join(self.registry_root, "absent.json")}):
            with self.assertRaises(RuntimeError) as ctx:
                self._select()
        self.assertIn("cannot tell which folders are edit benches", str(ctx.exception))
        self.assertEqual(registry_client.row(self.READABLE_ID)["processing_location"], "")


if __name__ == "__main__":
    unittest.main()

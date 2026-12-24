"""
Module:  tests/test_rebuild_timepoint.py
Purpose: Pin the rebuild script (src/rebuild_timepoint.py): from each start stage it
         runs Voyager 1's own stages on one existing chunk in place; every refusal
         is decided before the first change; a failed stage leaves the registry
         figures and status.csv alone; a stop on request saves and writes no figure;
         hand placed markers survive the scale stage.
Inputs:  throwaway bench folders made with the Metashape stand-in
         (tests/rebuild_fixture.py). No Metashape, no card, no registry, no real data.
Outputs: unittest results.

Run from github_repo:  python3 tests/test_rebuild_timepoint.py
"""
import json
import os
import re
import subprocess
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
for path in (HERE, SRC):
    if path not in sys.path:
        sys.path.insert(0, path)

import metashape_standin as standin  # noqa: E402
import rebuild_fixture as rf  # noqa: E402
import rebuild_stages  # noqa: E402
import test_post_alignment_start as start_tests  # noqa: E402  (the golden cuts)

REGISTRY_FIGURES = ("tie_points", "faces_full", "faces_delivery", "texture_pages", "dem_mm_per_pix",
                    "scale_status", "scale_error_mm", "scale_error_ppm", "scale_error_pct",
                    "scale_bars", "scale_type", "scale_length_m")
STAGE_STAGES = rebuild_stages.POST_ALIGNMENT_STAGES
HAND_LABELS = ("past", "point 5")


def contains(log, sequence):
    """True when `sequence` appears in `log` as consecutive entries."""
    n = len(sequence)
    return any(log[i:i + n] == sequence for i in range(len(log) - n + 1))


def calls(log, name):
    """Every recorded entry called `name`."""
    return [e for e in log if e[0] == name]


class Base(unittest.TestCase):
    def fixture(self, *args, **kwargs):
        fx = rf.Fixture(*args, **kwargs)
        self.addCleanup(fx.close)
        return fx


class EachStartStageTests(Base):
    def test_each_start_stage(self):
        for stage in rebuild_stages.START_STAGES:
            with self.subTest(stage=stage):
                fx = self.fixture(stage)
                before = fx.project_chunks()
                code, answer, log = fx.run()
                self.assertEqual(code, 0, answer)
                self.assertEqual(answer["outcome"], "rebuilt")
                self.assertTrue(contains(log, start_tests.golden_cut(stage)), stage)
                after = fx.project_chunks()
                self.assertEqual([(a[0], a[1]) for a in after], [(b[0], b[1]) for b in before])
                self.assertEqual(answer["chunk_key"], fx.keys[1])
                self.assertEqual(answer["chunk_index"], 1)
                self.assertEqual(answer["start_stage"], stage)
                self.assertEqual(answer["stages_run"], list(rebuild_stages.stages_from(stage)))
                self.assertEqual(answer["protocol"], 1)
                self.assertEqual(answer["failed_stage"], "")

    def test_the_other_chunks_are_not_touched(self):
        fx = self.fixture("filtering")
        before = fx.project_chunks()
        fx.run()
        after = fx.project_chunks()
        self.assertEqual(after[0], before[0])
        self.assertEqual(after[2], before[2])

    def test_success_writes_the_figures_once(self):
        fx = self.fixture("filtering")
        rows_before = fx.status_rows()
        code, answer, log = fx.run()
        recorded = calls(log, "registry_client.record_rebuild")
        self.assertEqual([c[1][1] for c in recorded], ["running", "rebuilt"])
        rebuilt = recorded[-1]
        self.assertEqual(sorted(rebuilt[2]["figures"]), sorted(REGISTRY_FIGURES))
        self.assertEqual(rebuilt[2]["figures"]["scale_type"], "automatic")
        self.assertEqual(rebuilt[2]["by"], "LO")
        self.assertEqual(rebuilt[2]["start_stage"], "filtering")
        self.assertEqual(rebuilt[2]["snapshot_folder"], "<project>")
        self.assertEqual(answer["figures"]["faces_delivery"], rf.DELIVERY_FACES)
        for forbidden in ("psx_file", "step1_status", "manual_edit_status", "processing_location"):
            for entry in calls(log, "registry_client.update"):
                self.assertNotIn(forbidden, entry[2])
        rows_after = fx.status_rows()
        self.assertEqual(rows_after[rf.OTHERS[0]], rows_before[rf.OTHERS[0]])
        self.assertEqual(rows_after[rf.OTHERS[1]], rows_before[rf.OTHERS[1]])
        self.assertEqual(rows_after[rf.REBUILT]["Step 1 complete"], "True")
        self.assertEqual(rows_after[rf.REBUILT]["Status"], "Step 1 complete")

    def test_figures_columns_match_the_registry_library_when_it_has_them(self):
        import registry_client
        library_dir = registry_client._library_dir()
        if library_dir not in sys.path:
            sys.path.insert(0, library_dir)
        import registry
        columns = getattr(registry, "REBUILD_FIGURE_COLUMNS", None)
        if columns is None:
            self.skipTest("this registry library has no REBUILD_FIGURE_COLUMNS yet")
        import rebuild_timepoint
        self.assertEqual(tuple(columns), rebuild_timepoint.FIGURE_COLUMNS)

    def test_gap_fill_on_by_default_off_with_the_flag(self):
        fx = self.fixture("filtering")
        fx.meta.gap_fill_result = dict(fx.meta.gap_fill_result, gained=4)
        code, answer, log = fx.run()
        self.assertEqual(len(calls(log, "fill_alignment_gaps")), 1)
        self.assertEqual(answer["gap_fill"], {"ran": True, "gained": 4})
        self.assertIn(["registry_client.stage", [rf.REBUILT, 1, "aligning"], {}], log)
        fx2 = self.fixture("filtering")
        code, answer, log = fx2.run(fx2.argv(**{"--no-gap-fill": True}))
        self.assertEqual(calls(log, "fill_alignment_gaps"), [])
        self.assertEqual(answer["gap_fill"], {"ran": False, "gained": 0})

    def test_a_later_start_does_not_realign(self):
        fx = self.fixture("scaling")
        code, answer, log = fx.run()
        self.assertEqual(calls(log, "fill_alignment_gaps"), [])
        self.assertEqual(answer["gap_fill"], {"ran": False, "gained": 0})


class RefusalTests(Base):
    """Every refusal is decided before the first change: exit 2, one sentence, nothing mutated."""

    def assert_refused(self, fx, argv=None, expect=None):
        status_before = fx.status_bytes() if os.path.exists(os.path.join(fx.project, "status.csv")) else None
        code, answer, log = fx.run(argv)
        self.assertEqual(code, 2, answer)
        self.assertIsNotNone(answer)
        self.assertEqual(answer["outcome"], "refused")
        self.assertRegex(answer["reason"], r"^[^\n]+\.$")
        self.assertEqual(rf.mutating(log), [])
        self.assertEqual(calls(log, "document.save"), [])
        if status_before is not None:
            self.assertEqual(fx.status_bytes(), status_before)
        if expect:
            self.assertIn(expect, answer["reason"])
        return answer

    def test_no_such_chunk(self):
        fx = self.fixture()
        self.assert_refused(fx, fx.argv(**{"--chunk": "TST_T1_2030ann"}), "TST_T1_2030ann")

    def test_a_chunk_the_registry_knows_but_the_project_does_not_hold(self):
        fx = self.fixture()
        label = "TST_T1_2030ann"
        fx.rows[label] = dict(fx.rows[rf.REBUILT], readable_id=label)
        self.assert_refused(fx, fx.argv(**{"--chunk": label}), "holds no chunk")

    def test_two_chunks_with_the_label(self):
        fx = self.fixture()
        doc = fx.meta.Document()
        doc.open(fx.psx, read_only=True, ignore_lock=True)
        twin = fx.meta.make_chunk(rf.REBUILT, tie_points=10)
        doc.adopt(twin)
        doc.save(fx.psx)
        self.assert_refused(fx, expect="more than one")

    def test_a_project_that_will_not_open(self):
        fx = self.fixture()
        fx.meta.open_fails = True
        self.assert_refused(fx, expect="open")

    def test_a_project_that_opens_read_only(self):
        fx = self.fixture()
        fx.meta.window_holds_project = True
        self.assert_refused(fx, expect="window")

    def test_the_processing_lock_held_by_another_process(self):
        fx = self.fixture()
        lock_path = os.path.join(fx.project, ".processing.lock")
        holder = subprocess.Popen(
            [sys.executable, "-c", "import fcntl,sys\nf=open(sys.argv[1],'w')\nfcntl.flock(f,fcntl.LOCK_EX)\n"
             "print('held',flush=True)\nsys.stdin.read()", lock_path],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "held")
            self.assert_refused(fx, expect="already running")
        finally:
            holder.stdin.close()    # the holder ends when its input ends
            holder.wait(timeout=10)

    def test_parameters_that_turn_tcrmp_mode_off(self):
        import test_step1_characterization as pin
        params = pin.template_params()
        params["processing"]["tcrmp"] = False
        self.assert_refused(self.fixture(params=params), expect="registry")

    def test_a_row_not_in_review(self):
        for status in ("awaiting", "done", "editing", ""):
            with self.subTest(status=status):
                self.assert_refused(self.fixture(row_cells={"manual_edit_status": status}), expect="review")

    def test_a_row_that_is_not_there(self):
        fx = self.fixture()
        fx.rows.pop(rf.REBUILT)
        self.assert_refused(fx, expect="registry")

    def test_processing_location_not_the_given_folder(self):
        fx = self.fixture(row_cells={"processing_location": "/somewhere/else/BID_T2_3D"})
        self.assert_refused(fx, expect="processing location")

    def test_the_start_stages_needs_are_missing(self):
        fx = self.fixture("filtering")            # tie points only, no depth maps
        self.assert_refused(fx, fx.argv(**{"--start-stage": "mesh"}), "depth maps")
        fx = self.fixture("filtering")
        self.assert_refused(fx, fx.argv(**{"--start-stage": "texturing"}))

    def test_a_texturing_start_on_a_model_that_was_not_decimated_is_refused(self):
        # the row says the full mesh had 1000 faces and the chunk's model has 1000: the decimating stage never ran
        fx = self.fixture("texturing", row_cells={"faces_full": str(rf.DELIVERY_FACES)})
        self.assert_refused(fx, None, "decimated")
        self.assertEqual(fx.project_chunks()[1][2], rf.DELIVERY_FACES)

    def test_a_texturing_start_when_the_face_figures_cannot_say_is_refused(self):
        for cell in ("", "x", "0"):
            with self.subTest(faces_full=cell):
                fx = self.fixture("texturing", row_cells={"faces_full": cell})
                self.assert_refused(fx)

    def test_a_texturing_start_on_a_decimated_model_is_accepted(self):
        fx = self.fixture("texturing")            # 1000 faces against a recorded 10000 and a factor of 10
        code, answer, log = fx.run()
        self.assertEqual(code, 0, answer)

    def test_unknown_start_stages(self):
        fx = self.fixture()
        for bad in ("dem", "matching", "", "FILTERING", "filtering;x"):
            with self.subTest(stage=bad):
                self.assert_refused(fx, fx.argv(**{"--start-stage": bad}))

    def test_frames_missing_or_fewer_than_the_cameras(self):
        fx = self.fixture()
        folder = os.path.join(fx.project, "frames", rf.REBUILT)
        os.remove(os.path.join(folder, sorted(os.listdir(folder))[0]))
        self.assert_refused(fx, expect="photos")
        fx = self.fixture()
        for name in os.listdir(os.path.join(fx.project, "frames", rf.REBUILT)):
            os.remove(os.path.join(fx.project, "frames", rf.REBUILT, name))
        os.rmdir(os.path.join(fx.project, "frames", rf.REBUILT))
        self.assert_refused(fx, expect="frames")

    def test_a_psx_outside_the_folder_or_reached_through_dot_dot(self):
        fx = self.fixture()
        outside = os.path.join(fx.parent, "other.psx")
        with open(outside, "w") as fh:
            fh.write("{}")
        self.assert_refused(fx, fx.argv(**{"--psx": outside}), "folder")
        through = os.path.join(fx.project, "..", os.path.basename(fx.project), rf.PSX_NAME)
        self.assert_refused(fx, fx.argv(**{"--psx": through}))
        self.assert_refused(fx, fx.argv(**{"--psx": os.path.join(fx.project, "nothing.psx")}))
        self.assert_refused(fx, fx.argv(**{"--psx": os.path.join(fx.project, "status.csv")}))

    def test_malformed_empty_and_oversized_parameter_files(self):
        for name, text in (("malformed", "a: [unclosed\n  - b: {"), ("empty", ""), ("not a mapping", "- 1\n- 2\n"),
                           ("oversized", "# " + "x" * (1024 * 1024 + 10) + "\nproject: {}\n")):
            with self.subTest(case=name):
                fx = self.fixture(params=text, preload=False)
                answer = self.assert_refused(fx, expect="analysis_params.yaml")
                self.assertNotIn("Traceback", answer["reason"])

    def test_temp_space_under_the_floor(self):
        fx = self.fixture(temp_floor_gb="99999999")
        self.assert_refused(fx, expect="free")

    def test_odd_chunk_labels(self):
        fx = self.fixture()
        for label in ("a b", "x;rm -rf y", "../x", "", "T" * 300, rf.REBUILT + "\n", "'" + rf.REBUILT):
            with self.subTest(label=label[:20]):
                self.assert_refused(fx, fx.argv(**{"--chunk": label}))

    def test_odd_initials_job_and_answer_paths(self):
        fx = self.fixture()
        for bad in ("lo", "L", "LOLOL", "L O", "L;O", ""):
            with self.subTest(by=bad):
                self.assert_refused(fx, fx.argv(**{"--by": bad}))
        for bad in ("a b", "x;y", "../z", "J" * 100):
            with self.subTest(job=bad):
                self.assert_refused(fx, fx.argv(**{"--job": bad}))

    def test_a_missing_argument_is_a_refusal_with_a_sentence(self):
        fx = self.fixture()
        argv = [a for a in fx.argv() if a not in ("--by", "LO")]
        self.assert_refused(fx, argv, "--by")

    def test_a_stop_after_before_the_start_or_unknown(self):
        fx = self.fixture("scaling")
        for bad in ("filtering", "depth_maps", "matching", "", "x y"):
            with self.subTest(stop_after=bad):
                self.assert_refused(fx, fx.argv(**{"--stop-after": bad}))


class NeverAppendsDeletesOrRenamesTests(Base):
    def test_never_appends_deletes_or_renames(self):
        fx = self.fixture("filtering")
        with mock.patch("os.rename", side_effect=AssertionError("os.rename was called")), \
                mock.patch("shutil.rmtree", side_effect=AssertionError("rmtree was called")):
            code, answer, log = fx.run()
        self.assertEqual(code, 0, answer)
        self.assertEqual(calls(log, "document.addChunk"), [])
        self.assertEqual(calls(log, "document.remove"), [])


class HandMarkersTests(Base):
    def test_scale_stage_run_twice_leaves_one_set_of_bars(self):
        import test_step1_characterization as pin
        params = pin.template_params()
        params["processing"]["step1_products"]["delete_depth_maps"] = False   # the depth maps stay: scaling stays offered
        fx = self.fixture("scaling", params=params)
        for _ in range(2):
            code, answer, log = fx.run()
            self.assertEqual(code, 0, answer)
        chunks = {c[0]: c for c in fx.project_chunks()}
        label, key, faces, markers, bars = chunks[rf.REBUILT]
        for hand in HAND_LABELS:
            self.assertIn(hand, markers)
        self.assertEqual([m for m in markers if m not in HAND_LABELS],
                         ["target 1000", "target 1010", "target 1020", "target 1030"])
        self.assertEqual(bars, 3)    # the hand bar and the two configured bars

    def test_hand_markers_survive_a_run_from_filtering(self):
        fx = self.fixture("filtering")
        fx.run()
        markers = {c[0]: c[3] for c in fx.project_chunks()}[rf.REBUILT]
        for hand in HAND_LABELS:
            self.assertIn(hand, markers)


class FailureTests(Base):
    def test_a_stage_that_raises_leaves_the_figures_alone(self):
        # Scale never blocks a build (a scaling that raises goes on unscaled), so it is tested apart.
        for stage in [s for s in STAGE_STAGES if s != "scaling"]:
            with self.subTest(stage=stage):
                fx = self.fixture("filtering")
                fx.meta.scripts[rf.REBUILT] = standin.ChunkScript(fail_at=stage)
                status_before = fx.status_bytes()
                code, answer, log = fx.run()
                self.assertEqual(code, 1, answer)
                self.assertEqual(answer["outcome"], "failed")
                self.assertEqual(answer["failed_stage"], stage)
                recorded = calls(log, "registry_client.record_rebuild")
                self.assertEqual([c[1][1] for c in recorded], ["running", "failed"])
                self.assertNotIn("figures", recorded[-1][2])
                self.assertIn("stand-in failure", recorded[-1][2]["reason"])
                for entry in calls(log, "registry_client.update"):
                    self.assertNotIn("step1_status", entry[2])
                self.assertEqual(calls(log, "document.save"), [])
                self.assertEqual(fx.status_bytes(), status_before)

    def test_a_scaling_that_raises_goes_on_unscaled_as_in_a_build(self):
        fx = self.fixture("filtering")
        fx.meta.scripts[rf.REBUILT] = standin.ChunkScript(fail_at="scaling")
        code, answer, log = fx.run()
        self.assertEqual(code, 0, answer)
        self.assertEqual(answer["figures"]["scale_status"], "MANUAL_NEEDED")

    def test_a_save_that_cannot_be_verified_fails_and_restores_status(self):
        fx = self.fixture("filtering")
        status_before = fx.status_bytes()
        with mock.patch.object(fx.step1, "verify_psx_chunk", return_value=False):
            code, answer, log = fx.run()
        self.assertEqual(code, 1)
        self.assertEqual(answer["outcome"], "failed")
        self.assertEqual(fx.status_bytes(), status_before)
        self.assertEqual(calls(log, "registry_client.record_rebuild")[-1][1][1], "failed")

    def test_a_registry_that_refuses_the_figures_is_a_failure_naming_it(self):
        fx = self.fixture("filtering")
        seen = []

        def record(rid, outcome, **kw):
            seen.append(outcome)
            if outcome == "rebuilt":
                raise ValueError("figure outside the columns")

        with mock.patch.object(fx.step1.registry_client, "record_rebuild", record):
            code, answer, log = fx.run()
        self.assertEqual(code, 1)
        self.assertIn("figure outside the columns", answer["reason"])
        self.assertEqual(seen, ["running", "rebuilt", "failed"])


class StopAfterTests(Base):
    def test_stop_after_each_stage(self):
        for stage in STAGE_STAGES:
            with self.subTest(stage=stage):
                fx = self.fixture("filtering")
                status_before = fx.status_bytes()
                code, answer, log = fx.run(fx.argv(**{"--stop-after": stage}))
                self.assertEqual(code, 0, answer)
                self.assertEqual(answer["outcome"], "partial")
                self.assertEqual(answer["stages_run"], list(STAGE_STAGES[:STAGE_STAGES.index(stage) + 1]))
                cut = start_tests.StopAfterTests.cut_before_next_stage(stage)
                at = next(i for i in range(len(log)) if log[i:i + len(cut)] == cut)
                after = [e[0] for e in log[at + len(cut):]]
                self.assertEqual(after[0], "document.save")
                self.assertEqual(len(calls(log, "document.save")), 1)
                self.assertNotIn("chunk.exportReport", [e[0] for e in log])
                recorded = calls(log, "registry_client.record_rebuild")
                self.assertEqual([c[1][1] for c in recorded], ["running", "partial"])
                self.assertNotIn("figures", recorded[-1][2])
                self.assertEqual(answer["figures"], {})
                self.assertEqual(fx.status_bytes(), status_before)

    def test_nothing_of_a_later_stage_is_in_the_log(self):
        fx = self.fixture("filtering")
        code, answer, log = fx.run(fx.argv(**{"--stop-after": "mesh"}))
        names = [e[0] for e in log]
        for later in ("chunk.detectMarkers", "chunk.buildDem", "chunk.decimateModel", "chunk.buildTexture"):
            self.assertNotIn(later, names)

    def test_a_second_run_from_the_next_stage_reaches_the_end(self):
        fx = self.fixture("filtering")
        code, answer, log = fx.run(fx.argv(**{"--stop-after": "mesh"}))
        self.assertEqual(answer["outcome"], "partial")
        os.remove(fx.answer)
        # The project now holds a model and depth maps and no elevation model: scaling is next.
        code, answer, log = fx.run(fx.argv(**{"--start-stage": "scaling"}))
        self.assertEqual(code, 0, answer)
        self.assertEqual(answer["outcome"], "rebuilt")


class CpuOnlyTests(Base):
    def test_cpu_only_never_enables_a_card(self):
        fx = self.fixture("filtering")
        with mock.patch.object(fx.step1, "setup_gpu", side_effect=AssertionError("setup_gpu called")):
            code, answer, log = fx.run()
        self.assertEqual(code, 0, answer)
        masks = [e[1][0] for e in log if e[0] == "app.gpu_mask="]
        self.assertTrue(masks)
        self.assertEqual(set(masks), {0})
        self.assertEqual([e for e in log if e[0] == "app.enumGPUDevices"], [])

    def test_without_cpu_only_the_cards_are_set_up(self):
        fx = self.fixture("filtering")
        with mock.patch.object(fx.step1, "setup_gpu", return_value=True) as setup:
            code, answer, log = fx.run(fx.argv(**{"--cpu-only": None}))
        self.assertEqual(code, 0, answer)
        setup.assert_called_once_with()

    def test_a_card_the_launcher_pinned_that_cannot_be_held_is_a_refusal(self):
        fx = self.fixture("filtering")
        error = fx.step1.GpuAssignmentError("CUDA_VISIBLE_DEVICES names GPU-x, which nvidia-smi does not list")
        with mock.patch.object(fx.step1, "setup_gpu", side_effect=error):
            code, answer, log = fx.run(fx.argv(**{"--cpu-only": None}))
        self.assertEqual(code, 2)
        self.assertEqual(answer["outcome"], "refused")
        self.assertEqual(rf.mutating(log), [])


class CommitPointTests(Base):
    """The answer file is the commit point: no figure reaches the registry before it holds the figures."""

    @staticmethod
    def killed_at_the_registry_write(fx):
        """Run the script with the process killed as it starts the registry's rebuilt write."""
        def record(rid, outcome, **kw):
            if outcome == "rebuilt":
                raise KeyboardInterrupt
            fx.log.append(["registry_client.record_rebuild", [rid, outcome], kw])

        with mock.patch.object(fx.step1.registry_client, "record_rebuild", record):
            try:
                fx.run()
            except KeyboardInterrupt:
                pass

    def read_answer(self, fx):
        with open(fx.answer, encoding="utf-8") as fh:
            return json.load(fh)

    def test_the_answer_holds_the_figures_before_the_registry_is_written(self):
        fx = self.fixture("filtering")
        seen = []

        def record(rid, outcome, **kw):
            if outcome == "rebuilt":
                seen.append(self.read_answer(fx))

        with mock.patch.object(fx.step1.registry_client, "record_rebuild", record):
            code, answer, log = fx.run()
        self.assertEqual(code, 0, answer)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["outcome"], "rebuilt")
        self.assertEqual(sorted(seen[0]["figures"]), sorted(REGISTRY_FIGURES))
        self.assertIs(seen[0]["registry_recorded"], False)
        self.assertEqual(seen[0]["job"], "batch_rb_20261112-170000")
        self.assertIs(answer["registry_recorded"], True)

    def test_a_stop_before_the_answer_is_written_writes_no_figure(self):
        fx = self.fixture("filtering")
        with mock.patch("rebuild_timepoint.write_answer", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                fx.run()
        self.assertFalse(os.path.exists(fx.answer))
        self.assertEqual([c[1][1] for c in calls(fx.log, "registry_client.record_rebuild")], ["running"])

    def test_a_stop_after_the_answer_and_before_the_registry_leaves_a_repeatable_commit(self):
        fx = self.fixture("filtering")
        self.killed_at_the_registry_write(fx)
        answer = self.read_answer(fx)
        self.assertEqual((answer["outcome"], answer["registry_recorded"]), ("rebuilt", False))
        self.assertEqual(sorted(answer["figures"]), sorted(REGISTRY_FIGURES))
        self.assertEqual([c[1][1] for c in calls(fx.log, "registry_client.record_rebuild")], ["running"])
        # the caller finishes the write from the answer file, and may do it twice
        import rebuild_timepoint
        for _ in range(2):
            self.assertEqual(rebuild_timepoint.record_answer(fx.answer)[0], 0)
        recorded = calls(fx.log, "registry_client.record_rebuild")
        self.assertEqual([c[1][1] for c in recorded], ["running", "rebuilt", "rebuilt"])
        self.assertEqual(recorded[1][2]["figures"], answer["figures"])
        self.assertEqual((recorded[1][2]["by"], recorded[1][2]["start_stage"], recorded[1][2]["job"]),
                         ("LO", "filtering", "batch_rb_20261112-170000"))
        self.assertEqual(recorded[1][2]["snapshot_folder"], "<project>")
        self.assertEqual(recorded[1][2]["report_pdf"], answer["report_file"].replace(fx.project, "<project>"))
        self.assertIs(self.read_answer(fx)["registry_recorded"], True)

    def test_a_registry_that_fails_after_the_answer_makes_the_answer_a_failure_with_no_figures(self):
        fx = self.fixture("filtering")

        def record(rid, outcome, **kw):
            if outcome == "rebuilt":
                raise ValueError("figure outside the columns")

        with mock.patch.object(fx.step1.registry_client, "record_rebuild", record):
            code, answer, log = fx.run()
        self.assertEqual(code, 1)
        on_disk = self.read_answer(fx)
        self.assertEqual((on_disk["outcome"], on_disk["figures"], on_disk["registry_recorded"]), ("failed", {}, False))
        self.assertIn("figure outside the columns", on_disk["reason"])

    def test_a_failure_to_mark_the_answer_recorded_keeps_the_rebuild(self):
        fx = self.fixture("filtering")
        import rebuild_timepoint
        real, count = rebuild_timepoint.write_answer, []

        def flaky(path, answer):
            count.append(1)
            if len(count) > 1:
                raise OSError("disk full")
            return real(path, answer)

        with mock.patch("rebuild_timepoint.write_answer", flaky):
            code, answer, log = fx.run()
        self.assertEqual(code, 0)
        on_disk = self.read_answer(fx)
        self.assertEqual((on_disk["outcome"], on_disk["registry_recorded"]), ("rebuilt", False))
        self.assertEqual([c[1][1] for c in calls(log, "registry_client.record_rebuild")], ["running", "rebuilt"])
        self.assertEqual(rebuild_timepoint.record_answer(fx.answer)[0], 0)
        self.assertIs(self.read_answer(fx)["registry_recorded"], True)

    def test_a_registry_error_in_record_answer_is_said_on_stderr_and_exits_1(self):
        fx = self.fixture("filtering")
        self.killed_at_the_registry_write(fx)
        import contextlib
        import io
        import rebuild_timepoint

        def record(rid, outcome, **kw):
            raise ValueError("figure outside the columns")

        err = io.StringIO()
        with mock.patch.object(fx.step1.registry_client, "record_rebuild", record), contextlib.redirect_stderr(err):
            code, message = rebuild_timepoint.record_answer(fx.answer)
        self.assertEqual(code, 1)
        self.assertIn("figure outside the columns", message)
        self.assertIn("ValueError", err.getvalue())
        self.assertIn(fx.answer, err.getvalue())
        self.assertIs(self.read_answer(fx)["registry_recorded"], False)

    def test_a_stopped_after_run_and_a_failed_run_write_no_figure_and_no_commit(self):
        fx = self.fixture("filtering")
        code, answer, log = fx.run(fx.argv(**{"--stop-after": "mesh"}))
        self.assertEqual(answer["outcome"], "partial")
        self.assertEqual(answer["figures"], {})
        self.assertIs(answer["registry_recorded"], False)
        import rebuild_timepoint
        code, message = rebuild_timepoint.record_answer(fx.answer)
        self.assertEqual(code, 2)
        self.assertIn("partial", message)
        self.assertEqual([c[1][1] for c in calls(fx.log, "registry_client.record_rebuild")], ["running", "partial"])

    def test_record_answer_refuses_an_answer_it_cannot_trust(self):
        import rebuild_timepoint
        fx = self.fixture("filtering")
        fx.run()
        good = self.read_answer(fx)
        base = len(calls(fx.log, "registry_client.record_rebuild"))

        def write(answer):
            with open(fx.answer, "w", encoding="utf-8") as fh:
                json.dump(answer, fh)

        bad = {
            "wrong protocol": dict(good, protocol=2),
            "failed outcome": dict(good, outcome="failed"),
            "unknown figure": dict(good, figures=dict(good["figures"], extra=1)),
            "missing figure": dict(good, figures={k: v for k, v in good["figures"].items() if k != "tie_points"}),
            "bad readable id": dict(good, readable_id="../x"),
            "bad initials": dict(good, by="l"),
            "bad stage": dict(good, start_stage="a;b"),
            "relative psx": dict(good, psx="x.psx"),
            "psx not a project": dict(good, psx="/etc/passwd"),
            "bad job": dict(good, job="a b"),
            "not an object": [1],
        }
        for name, answer in bad.items():
            write(answer)
            code, message = rebuild_timepoint.record_answer(fx.answer)
            self.assertEqual(code, 2, name)
            self.assertTrue(message.endswith("."), name)
        with open(fx.answer, "w") as fh:
            fh.write("{not json")
        self.assertEqual(rebuild_timepoint.record_answer(fx.answer)[0], 2)
        self.assertEqual(rebuild_timepoint.record_answer(os.path.join(fx.parent, "none.json"))[0], 2)
        self.assertEqual(rebuild_timepoint.record_answer("relative.json")[0], 2)
        self.assertEqual(len(calls(fx.log, "registry_client.record_rebuild")), base, "a refusal wrote to the registry")

    def test_record_answer_is_reachable_from_the_command_line_form(self):
        import rebuild_timepoint
        fx = self.fixture("filtering")
        self.killed_at_the_registry_write(fx)
        self.assertEqual(rebuild_timepoint.main(["--record-answer", fx.answer]), 0)
        self.assertIs(self.read_answer(fx)["registry_recorded"], True)
        self.assertEqual(rebuild_timepoint.main(["--record-answer"]), 2)


class ScaleNoteTests(Base):
    """The scale stage's registry note is written only after the commit point of a rebuild."""

    def note_calls(self, log):
        return [e for e in calls(log, "registry_client.update") if "notes" in e[2]]

    def test_a_failed_rebuild_leaves_no_scale_note(self):
        fx = self.fixture("filtering")
        fx.meta.scripts[rf.REBUILT] = standin.ChunkScript(fail_at="scaling")      # scale ends MANUAL_NEEDED
        with mock.patch.object(fx.step1, "verify_psx_chunk", return_value=False):  # and the run fails later
            code, answer, log = fx.run()
        self.assertEqual(code, 1, answer)
        self.assertEqual(self.note_calls(log), [])

    def test_a_good_rebuild_writes_the_note_after_the_registry_record(self):
        fx = self.fixture("filtering")
        fx.meta.scripts[rf.REBUILT] = standin.ChunkScript(fail_at="scaling")
        code, answer, log = fx.run()
        self.assertEqual(code, 0, answer)
        notes = self.note_calls(log)
        self.assertEqual(len(notes), 1)
        self.assertIn("MANUAL SCALE NEEDED", notes[0][2]["notes"])
        names = [e[0] + (":" + e[1][1] if e[0] == "registry_client.record_rebuild" else "") for e in log]
        self.assertLess(names.index("registry_client.record_rebuild:rebuilt"), log.index(notes[0]))

    def test_a_stopped_rebuild_leaves_no_scale_note(self):
        fx = self.fixture("filtering")
        fx.meta.scripts[rf.REBUILT] = standin.ChunkScript(fail_at="scaling")
        code, answer, log = fx.run(fx.argv(**{"--stop-after": "dem"}))
        self.assertEqual(answer["outcome"], "partial")
        self.assertEqual(self.note_calls(log), [])

    def test_a_note_that_cannot_be_written_does_not_fail_a_committed_rebuild(self):
        fx = self.fixture("filtering")
        fx.meta.scripts[rf.REBUILT] = standin.ChunkScript(fail_at="scaling")
        with mock.patch.object(fx.step1, "registry_note", side_effect=OSError("registry busy")):
            code, answer, log = fx.run()
        self.assertEqual(code, 0, answer)
        self.assertEqual(answer["outcome"], "rebuilt")


class AnswerFileTests(Base):
    def test_the_answer_has_every_field(self):
        fx = self.fixture("filtering")
        code, answer, log = fx.run()
        for field in ("protocol", "outcome", "reason", "readable_id", "psx", "chunk_key", "chunk_index",
                      "start_stage", "gap_fill", "stages_run", "failed_stage", "figures", "aligned_cameras",
                      "total_cameras", "report_file", "targets_removed", "bars_removed", "by", "started_at",
                      "finished_at", "job", "registry_recorded"):
            self.assertIn(field, answer)
        self.assertEqual(answer["readable_id"], rf.REBUILT)
        self.assertEqual(answer["by"], "LO")
        self.assertEqual((answer["aligned_cameras"], answer["total_cameras"]), (rf.CAMERAS, rf.CAMERAS))
        self.assertEqual(answer["targets_removed"], 4)
        self.assertEqual(answer["bars_removed"], 1)
        self.assertRegex(answer["started_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d-04:00$")
        self.assertTrue(answer["report_file"].endswith(rf.REBUILT + "_step1.pdf"))

    def test_answer_is_atomic_and_never_follows_a_symlink(self):
        fx = self.fixture("filtering")
        target = os.path.join(fx.parent, "precious.txt")
        with open(target, "w") as fh:
            fh.write("keep me")
        os.symlink(target, fx.answer)
        code, answer, log = fx.run()
        with open(target) as fh:
            self.assertEqual(fh.read(), "keep me")
        self.assertFalse(os.path.islink(fx.answer))
        self.assertEqual(code, 0)
        leftovers = [n for n in os.listdir(fx.parent) if n.startswith(".") and n.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_a_second_script_on_the_same_folder_is_refused_by_the_lock(self):
        fx = self.fixture("filtering")
        import rebuild_timepoint
        lock = fx.step1.acquire_project_lock("test holder")   # this process holds the flock
        try:
            code, answer, log = fx.run()
            self.assertEqual(code, 2)
            self.assertEqual(answer["outcome"], "refused")
        finally:
            lock.close()


if __name__ == "__main__":
    unittest.main()

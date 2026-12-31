"""Tests for src/time_point_result.py and its use in run_phase1.run_tcrmp_mode.

One result file per time point, results/<short id>.json in the processing
folder, tells the driver built, refused or failed, at which stage and why.
The audit of 2026-12-30 (finding F02) asks for a four-season project with a
step 0 refusal, a decoder failure, and a missing chunk despite a clean exit:
each gives three built results and one named gap, and nothing that is not a
readable built result of this run counts as built.

No Metashape, no ffmpeg, no card: the saved project is a stand-in built from
the same zip and XML layout Metashape 2.2 writes, and the steps are stand-ins.

Run from github_repo:  python3 tests/test_time_point_result.py
"""
import datetime
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
sys.path.insert(0, SRC)
sys.path.insert(0, HERE)

import time_point_result as tpr  # noqa: E402
import step0_naming  # noqa: E402

AST = datetime.timezone(datetime.timedelta(hours=-4))
ID = "MRS_T1_2023ann"


def make_psx(folder, labels, name="MRS_T1.psx", chunk_paths=None):
    """A saved project in Metashape's layout: <name>.psx, <name>.files/project.zip, <i>/chunk.zip."""
    folder = Path(folder)
    psx = folder / name
    files = psx.with_suffix(".files")
    files.mkdir(parents=True, exist_ok=True)
    psx.write_text('<?xml version="1.0" encoding="UTF-8"?>\n'
                   '<document version="1.2.0" path="{projectname}.files/project.zip"/>\n')
    paths = chunk_paths or [f"{i}/chunk.zip" for i in range(len(labels))]
    chunks = "".join(f'<chunk id="{i}" path="{p}"/>' for i, p in enumerate(paths))
    with zipfile.ZipFile(files / "project.zip", "w") as z:
        z.writestr("doc.xml", f'<?xml version="1.0"?><document version="1.2.0"><chunks>{chunks}</chunks></document>')
    for label, path in zip(labels, paths):
        if ".." in path or path.startswith("/"):
            continue
        target = files / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(target, "w") as z:
            z.writestr("doc.xml", f'<?xml version="1.0"?><chunk label="{label}" enabled="true"/>')
    return str(psx)


def make_frames(folder, short_id, count=3, record=True):
    """frames/<id>/ with `count` frames, and the frame record beside it when `record`."""
    frames = Path(folder) / "frames" / short_id
    frames.mkdir(parents=True, exist_ok=True)
    for n in range(1, count + 1):
        (frames / f"TCRMP_{short_id}_{n:05d}.tiff").write_bytes(b"II*\x00")
    if record:
        (frames.parent / f"{short_id}.frame_record.json").write_text("{}")


class _Folder(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="tpr_"))
        self.addCleanup(shutil.rmtree, self.folder, True)


class ChunkReadingTests(_Folder):
    def test_labels_come_from_the_saved_project(self):
        psx = make_psx(self.folder, ["MRS_T1_2023ann", "MRS_T1_2024ann"])
        self.assertEqual(tpr.psx_chunk_labels(psx), ["MRS_T1_2023ann", "MRS_T1_2024ann"])

    def test_chunk_in_project_names_what_is_there_when_it_is_missing(self):
        psx = make_psx(self.folder, ["MRS_T1_2023ann"])
        found, why = tpr.chunk_in_project(psx, "MRS_T1_2024ann")
        self.assertFalse(found)
        self.assertIn("holds 1 chunk(s) (MRS_T1_2023ann) and none is MRS_T1_2024ann", why)

    def test_no_project_named_is_not_found(self):
        self.assertEqual(tpr.chunk_in_project(None, ID)[0], False)
        self.assertIn("names no project", tpr.chunk_in_project("", ID)[1])

    def test_a_missing_project_is_a_reason_not_a_crash(self):
        found, why = tpr.chunk_in_project(str(self.folder / "nope.psx"), ID)
        self.assertFalse(found)
        self.assertIn("is not on disk", why)

    def test_a_project_index_that_is_not_a_zip_is_named(self):
        psx = make_psx(self.folder, [ID])
        (self.folder / "MRS_T1.files" / "project.zip").write_bytes(b"not a zip")
        with self.assertRaises(tpr.ResultError) as caught:
            tpr.psx_chunk_labels(psx)
        self.assertIn("project.zip could not be read (BadZipFile", str(caught.exception))

    def test_a_missing_chunk_file_is_named(self):
        psx = make_psx(self.folder, [ID])
        os.unlink(self.folder / "MRS_T1.files" / "0" / "chunk.zip")
        self.assertFalse(tpr.chunk_in_project(psx, ID)[0])

    def test_a_chunk_path_leaving_the_project_is_refused(self):
        for bad in ("../../etc/chunk.zip", "/etc/chunk.zip"):
            with self.subTest(bad):
                psx = make_psx(self.folder, [ID], chunk_paths=[bad])
                with self.assertRaises(tpr.ResultError) as caught:
                    tpr.psx_chunk_labels(psx)
                self.assertIn("not a folder inside the project", str(caught.exception))

    def test_an_oversized_index_is_refused_before_it_is_read(self):
        psx = make_psx(self.folder, [ID])
        with mock.patch.object(tpr, "MAX_DOC_BYTES", 10):
            with self.assertRaises(tpr.ResultError) as caught:
                tpr.psx_chunk_labels(psx)
        self.assertIn("too large to be a chunk list", str(caught.exception))

    def test_hostile_xml_is_a_reason(self):
        psx = make_psx(self.folder, [ID])
        with zipfile.ZipFile(self.folder / "MRS_T1.files" / "project.zip", "w") as z:
            z.writestr("doc.xml", "<document><chunks><chunk")
        self.assertFalse(tpr.chunk_in_project(psx, ID)[0])


class NoteTests(unittest.TestCase):
    def test_the_newest_step0_note_wins(self):
        notes = "step 0 failed: old decode error; resumed after interrupted run; step 0 could not start: in parts"
        self.assertEqual(tpr.step0_note(notes), ("refused", "in parts"))

    def test_no_step0_note(self):
        for notes in ("", None, "resumed after interrupted run", 7):
            with self.subTest(notes):
                self.assertEqual(tpr.step0_note(notes), ("", ""))


class DecideTests(_Folder):
    def _row(self, **kw):
        row = {"readable_id": ID, "step1_status": "complete", "psx_file": "", "notes": ""}
        row.update(kw)
        return row

    def _decide(self, row, exit_code=0, **kw):
        return tpr.decide(ID, row, self.folder, tpr.extraction_facts(self.folder, ID), exit_code, **kw)

    def test_built_needs_the_chunk_in_the_saved_project(self):
        make_frames(self.folder, ID)
        psx = make_psx(self.folder, [ID])
        result = self._decide(self._row(psx_file=psx))
        self.assertEqual((result["outcome"], result["stage"], result["reason"]), ("built", "build", ""))
        self.assertEqual(result["extraction"], {"status": "ok", "frames": 3,
                                                "frame_record": str(self.folder / "frames" / f"{ID}.frame_record.json")})
        self.assertIs(result["build"]["chunk_in_project"], True)

    def test_a_clean_exit_with_no_chunk_is_a_failed_build(self):
        make_frames(self.folder, ID)
        psx = make_psx(self.folder, ["MRS_T1_2024ann"])
        result = self._decide(self._row(psx_file=psx))
        self.assertEqual((result["outcome"], result["stage"]), ("failed", "build"))
        self.assertIn("ended cleanly and the registry reads step 1 complete, but no chunk of MRS_T1_2023ann",
                      result["reason"])
        self.assertIs(result["build"]["chunk_in_project"], False)

    def test_a_step0_refusal_is_refused_at_extraction_with_its_sentence(self):
        sentence = step0_naming.multi_part_refusal(ID, "A_1.MP4;A_2.MP4")
        result = self._decide(self._row(step1_status="", stage="failed", notes=f"step 0 could not start: {sentence}"))
        self.assertEqual((result["outcome"], result["stage"]), ("refused", "extraction"))
        self.assertEqual(result["reason"], sentence)

    def test_a_decoder_failure_with_partial_frames_is_failed_at_extraction(self):
        make_frames(self.folder, ID, count=2, record=False)
        result = self._decide(self._row(step1_status="", notes="step 0 failed: ffmpeg exited 183 on A.MP4"))
        self.assertEqual((result["outcome"], result["stage"], result["reason"]),
                         ("failed", "extraction", "ffmpeg exited 183 on A.MP4."))
        self.assertEqual(result["extraction"]["frames"], 2)

    def test_frames_made_before_frame_records_existed_count_when_no_note_says_otherwise(self):
        make_frames(self.folder, ID, record=False)
        psx = make_psx(self.folder, [ID])
        self.assertEqual(self._decide(self._row(psx_file=psx))["outcome"], "built")
        result = self._decide(self._row(step1_status="failed"), exit_code=1, failure="Step 1 failed with return code 1")
        self.assertEqual((result["outcome"], result["stage"], result["extraction"]["status"]),
                         ("failed", "build", "ok"))

    def test_built_stands_when_step1_stopped_later_on_a_sibling(self):
        make_frames(self.folder, ID)
        psx = make_psx(self.folder, [ID])
        result = self._decide(self._row(psx_file=psx), exit_code=1)
        self.assertEqual(result["outcome"], "built")
        self.assertEqual(result["build"]["exit_code"], 1)

    def test_a_clean_exit_that_left_the_row_unfinished_is_failed(self):
        make_frames(self.folder, ID)
        result = self._decide(self._row(step1_status=""))
        self.assertIn("ended cleanly but the registry reads step 1 blank", result["reason"])

    def test_no_frames_and_no_note(self):
        result = self._decide(self._row(step1_status=""), exit_code=None)
        self.assertEqual((result["outcome"], result["stage"]), ("failed", "extraction"))
        self.assertIn("left no frames", result["reason"])

    def test_launcher_refusals_take_the_stage_they_are_given(self):
        result = self._decide(self._row(step1_status=""), exit_code=None, refusal="Only 3 GB free on /mnt/tear")
        self.assertEqual((result["outcome"], result["stage"], result["extraction"]["status"]),
                         ("refused", "preparation", "not_run"))
        make_frames(self.folder, ID)
        result = self._decide(self._row(step1_status=""), exit_code=None, refusal="Low disk", refusal_stage="build")
        self.assertEqual((result["stage"], result["extraction"]["status"]), ("build", "ok"))

    def test_a_long_reason_is_one_capped_line(self):
        result = self._decide(self._row(step1_status=""), exit_code=None, refusal="word\n" * 500)
        self.assertLessEqual(len(result["reason"]), tpr.MAX_REASON_CHARS + 1)
        self.assertNotIn("\n", result["reason"])

    def test_run_facts_are_carried(self):
        result = self._decide(self._row(step1_status=""), exit_code=None, refusal="x",
                              code={"commit": "e3ade38", "dirty": True}, run_id="R1", run_folder="run_1")
        self.assertEqual((result["code_commit"], result["code_dirty"], result["run_id"], result["run_folder"]),
                         ("e3ade38", True, "R1", "run_1"))
        result = self._decide(self._row(step1_status=""), exit_code=None, refusal="x", code={"dirty": "yes"})
        self.assertIsNone(result["code_dirty"])


class ContractTests(_Folder):
    def _good(self, **kw):
        result = tpr.decide(ID, {"step1_status": ""}, self.folder, {"frames": 0, "frame_record": None}, None,
                            refusal="Low disk")
        result.update(kw)
        return result

    def test_short_ids_that_are_not_time_points_are_refused(self):
        for bad in ("../etc/passwd", "", None, 5, "x" * 200, "MRS_T1_2023ann/../../x", "MRS_T1_2023ann\n",
                    "mrs_t1_2023ann"):
            with self.subTest(bad):
                with self.assertRaises(tpr.ResultError):
                    tpr.result_path(self.folder, bad)

    def test_every_broken_contract_is_refused(self):
        cases = {
            "schema": self._good(schema="other"),
            "outcome": self._good(outcome="maybe"),
            "stage": self._good(stage="later"),
            "built with a reason": self._good(outcome="built"),
            "failed without a reason": self._good(reason=""),
            "reason type": self._good(reason=None),
            "written_at": self._good(written_at="yesterday"),
            "extraction": self._good(extraction="ok"),
            "not a mapping": ["outcome", "built"],
        }
        for name, result in cases.items():
            with self.subTest(name):
                with self.assertRaises(tpr.ResultError):
                    tpr.validate(result)

    def test_written_in_one_rename_and_read_back(self):
        path = tpr.write_result(self.folder, self._good())
        self.assertEqual(path, self.folder / "results" / f"{ID}.json")
        self.assertEqual(sorted(os.listdir(path.parent)), [f"{ID}.json"])
        self.assertEqual(tpr.read_result(path)["outcome"], "refused")

    def test_never_written_outside_a_real_local_folder(self):
        nas_style = "storage:/volume9/example/MRS_T1/MRS_T1_3D"
        for bad in (nas_style, "relative/folder", str(self.folder / "missing"), str(self.folder / "file")):
            (self.folder / "file").write_text("")
            with self.subTest(bad):
                with self.assertRaises(tpr.ResultError):
                    tpr.write_result(bad, self._good())
        self.assertFalse(Path("relative").exists())
        self.assertFalse(Path("storage:").exists())

    def test_a_failed_write_names_the_path_and_leaves_no_temp(self):
        with mock.patch.object(tpr.os, "replace", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(tpr.ResultError) as caught:
                tpr.write_result(self.folder, self._good())
        self.assertIn("could not be written to", str(caught.exception))
        self.assertEqual(os.listdir(self.folder / "results"), [])

    def test_hostile_or_broken_files_are_errors_naming_the_file(self):
        folder = self.folder / "results"
        folder.mkdir()
        path = folder / f"{ID}.json"
        for content in (b"{not json", b"[1, 2]", b"\xff\xfe", b"null", json.dumps({"schema": "x"}).encode()):
            with self.subTest(content[:10]):
                path.write_bytes(content)
                with self.assertRaises(tpr.ResultError) as caught:
                    tpr.read_result(path)
                self.assertIn(str(path), str(caught.exception))
        path.write_bytes(b" " * (tpr.MAX_RESULT_BYTES + 1))
        with self.assertRaises(tpr.ResultError):
            tpr.read_result(path)
        with self.assertRaises(tpr.ResultError):
            tpr.read_result(folder / "MRS_T1_2099ann.json")

    def test_a_result_under_another_time_point_s_name_is_refused(self):
        path = tpr.write_result(self.folder, self._good())
        os.rename(path, path.with_name("MRS_T1_2024ann.json"))
        with self.assertRaises(tpr.ResultError) as caught:
            tpr.read_result(path.with_name("MRS_T1_2024ann.json"))
        self.assertIn("not the time point of its name", str(caught.exception))

    def test_concurrent_writers_never_show_a_reader_half_a_file(self):
        stop = threading.Event()
        errors = []

        def writer(n):
            while not stop.is_set():
                try:
                    tpr.write_result(self.folder, self._good(reason=f"Writer {n} wrote this."))
                except tpr.ResultError as exc:
                    errors.append(str(exc))

        threads = [threading.Thread(target=writer, args=(n,)) for n in range(3)]
        for t in threads:
            t.start()
        reads = 0
        path = self.folder / "results" / f"{ID}.json"
        try:
            while reads < 300:
                if path.exists():
                    self.assertTrue(tpr.read_result(path)["reason"].startswith("Writer "))
                    reads += 1
        finally:
            stop.set()
            for t in threads:
                t.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(os.listdir(path.parent)), [f"{ID}.json"])


class SummarizeTests(_Folder):
    def _built(self, short_id):
        result = tpr.decide(short_id, {}, self.folder, {"frames": 0, "frame_record": None}, None, refusal="x")
        result.update(outcome="built", reason="", stage="build",
                      extraction={"status": "ok", "frames": 1, "frame_record": None},
                      build={"status": "ok", "exit_code": 0, "psx": "p", "chunk_in_project": True,
                             "step1_status": "complete"})
        tpr.write_result(self.folder, result)

    def test_three_successful_chunks_and_one_refusal_produce_a_partial_outcome(self):
        ids = ["MRS_T1_2023ann", "MRS_T1_2024ann", "MRS_T1_2025_pbl"]
        for short_id in ids:
            self._built(short_id)
        refused = tpr.decide("MRS_T1_2024_pbl", {"notes": "step 0 could not start: in parts", "step1_status": ""},
                             self.folder, {"frames": 0, "frame_record": None}, 0)
        tpr.write_result(self.folder, refused)
        asked = ["MRS_T1_2023ann", "MRS_T1_2024ann", "MRS_T1_2024_pbl", "MRS_T1_2025_pbl"]
        summary = tpr.summarize(asked, {i: self.folder for i in asked})
        self.assertEqual((summary["outcome"], summary["built"]), ("partial", ids))
        self.assertEqual(summary["gaps"], {"MRS_T1_2024_pbl": "MRS_T1_2024_pbl refused at extraction: in parts."})
        self.assertEqual(tpr.summarize([], {})["outcome"], "nothing_built")

    def test_missing_folder_missing_file_and_stale_results_are_gaps(self):
        old = tpr.decide(ID, {}, self.folder, {"frames": 0, "frame_record": None}, None, refusal="x")
        old.update(outcome="built", reason="", written_at="2026-12-01T00:00:00-04:00",
                   extraction={"status": "ok", "frames": 1, "frame_record": None},
                   build={"status": "ok", "exit_code": 0, "psx": "p", "chunk_in_project": True, "step1_status": "complete"})
        tpr.write_result(self.folder, old)
        summary = tpr.summarize([ID, "MRS_T1_2024ann", "MRS_T1_2025_pbl"],
                                {ID: self.folder, "MRS_T1_2024ann": self.folder},
                                not_before="2026-12-31T00:00:00-04:00")
        self.assertEqual(summary["built"], [])
        self.assertIn("before this run started", summary["gaps"][ID])
        self.assertIn("wrote no readable result", summary["gaps"]["MRS_T1_2024ann"])
        self.assertIn("no processing folder", summary["gaps"]["MRS_T1_2025_pbl"])
        self.assertEqual(tpr.summarize([ID], {ID: self.folder})["built"], [ID])

    def test_a_start_time_without_its_offset_is_an_error(self):
        for bad in ("2026-12-31 03:00", "soon"):
            with self.subTest(bad):
                with self.assertRaises(tpr.ResultError):
                    tpr.summarize([ID], {ID: self.folder}, not_before=bad)


# --- through the launcher ----------------------------------------------------

import registry_client  # noqa: E402
import run_phase1  # noqa: E402
from test_run_phase1_guards import _TcrmpLoopHarness, _args  # noqa: E402

FOUR = ["MRS_T1_2023ann", "MRS_T1_2024ann", "MRS_T1_2024_pbl", "MRS_T1_2025_pbl"]
SEASONS = {"MRS_T1_2024ann": ("2024", "ann", "2024_annual"), "MRS_T1_2024_pbl": ("2024", "pbl", "2024_pbl"),
           "MRS_T1_2025_pbl": ("2025", "pbl", "2025_pbl")}


class LauncherWritesOneResultPerTimePoint(_TcrmpLoopHarness):
    """Four time points of one transect through run_tcrmp_mode with stand-in steps."""

    def setUp(self):
        super().setUp()
        for short_id, (year, token, folder) in SEASONS.items():
            video_dir = os.path.join(self.corpus_root, folder)
            os.makedirs(video_dir)
            registry_client.update(short_id, site="MRS", transect="T1", year=year, season_token=token,
                                   process="true", video_location=video_dir,
                                   original_videos=f"TCRMP{year}0412_3D_MRS_T1.MOV")

    def _stand_in_steps(self, refused=(), decoder=(), no_chunk=()):
        """run_step0 and run_step1 stand-ins that leave what the real steps leave."""
        def step0(project_dir):
            for short_id in FOUR:
                if short_id in refused:
                    sentence = step0_naming.multi_part_refusal(short_id, "P_1.MP4;P_2.MP4")
                    registry_client.update(short_id, stage="failed", notes=f"step 0 could not start: {sentence}")
                elif short_id in decoder:
                    make_frames(project_dir, short_id, count=4, record=False)
                    registry_client.update(short_id, stage="failed",
                                           notes="step 0 failed: ffmpeg exited 183 decoding the video")
                else:
                    make_frames(project_dir, short_id)

        def step1(project_dir, metashape):
            extracted = [i for i in FOUR if (Path(project_dir) / "frames" / f"{i}.frame_record.json").exists()]
            psx = make_psx(project_dir, [i for i in extracted if i not in no_chunk])
            for short_id in extracted:
                registry_client.update(short_id, step1_status="complete", stage="done", psx_file=psx)

        self.mock_run_step0.side_effect = step0
        self.mock_run_step1.side_effect = step1

    def _summary(self, started):
        folder = str(self._project_dir())
        return tpr.summarize(FOUR, {i: folder for i in FOUR}, not_before=started)

    def test_three_built_and_one_named_gap_for_each_failure(self):
        cases = {
            "step 0 refusal": ({"refused": ["MRS_T1_2024_pbl"]}, "MRS_T1_2024_pbl",
                               "refused at extraction: MRS_T1_2024_pbl was not extracted because its recording "
                               "is still in 2 parts"),
            "decoder failure": ({"decoder": ["MRS_T1_2024ann"]}, "MRS_T1_2024ann",
                                "failed at extraction: ffmpeg exited 183"),
            "missing chunk after a clean exit": ({"no_chunk": ["MRS_T1_2025_pbl"]}, "MRS_T1_2025_pbl",
                                                 "failed at build: Step 1 ended cleanly and the registry reads "
                                                 "step 1 complete, but no chunk of MRS_T1_2025_pbl"),
        }
        for name, (kw, gap, words) in cases.items():
            with self.subTest(name):
                for short_id in FOUR:
                    registry_client.update(short_id, step1_status="", stage="", notes="", psx_file="")
                shutil.rmtree(os.path.join(self.corpus_root, "MRS_T1_3D"), ignore_errors=True)
                self._stand_in_steps(**kw)
                started = datetime.datetime.now(AST).replace(microsecond=0).isoformat()
                out = self._run(_args(run_id="RUN_F02"))
                summary = self._summary(started)
                self.assertEqual(summary["outcome"], "partial")
                self.assertEqual(summary["built"], [i for i in FOUR if i != gap], out)
                self.assertEqual(list(summary["gaps"]), [gap])
                self.assertIn(words, summary["gaps"][gap])
                self.assertEqual(out.count("RESULT "), 4, out)
                result = tpr.read_result(self._project_dir() / "results" / f"{gap}.json")
                self.assertEqual(result["run_id"], "RUN_F02")
                self.assertNotEqual(result["outcome"], "built")

    def test_a_step1_crash_records_the_time_point_it_stopped_on_and_nothing_after(self):
        self._stand_in_steps()
        self.mock_run_step1.side_effect = run_phase1.StepFailed("Step 1 failed with return code 1", 1)
        started = datetime.datetime.now(AST).replace(microsecond=0).isoformat()
        with self.assertRaises(SystemExit):
            self._run(_args())
        summary = self._summary(started)
        self.assertEqual((summary["outcome"], summary["built"]), ("nothing_built", []))
        self.assertIn("failed at build: Step 1 failed with return code 1", summary["gaps"]["MRS_T1_2023ann"])
        for short_id in FOUR[1:]:
            self.assertIn(f"failed at preparation: The run stopped on MRS_T1_2023ann (Step 1 failed with return "
                          f"code 1) before {short_id} began", summary["gaps"][short_id])

    def test_an_error_outside_a_step_still_gives_every_selected_time_point_an_outcome(self):
        self._stand_in_steps()
        started = datetime.datetime.now(AST).replace(microsecond=0).isoformat()
        with mock.patch.object(run_phase1, "apply_param_overrides", side_effect=RuntimeError("bad override")):
            with self.assertRaises(SystemExit):
                self._run(_args())
        gaps = self._summary(started)["gaps"]
        self.assertEqual(list(gaps), FOUR)
        self.assertIn("The run stopped on MRS_T1_2023ann with an error (bad override)", gaps["MRS_T1_2023ann"])

    def test_a_rerun_records_finished_time_points_as_built_without_rebuilding_them(self):
        self._stand_in_steps()
        self._run(_args())
        self.mock_run_step1.reset_mock()
        started = datetime.datetime.now(AST).replace(microsecond=0).isoformat()
        out = self._run(_args())
        self.assertEqual(self.mock_run_step1.call_count, 0, out)
        summary = self._summary(started)
        self.assertEqual((summary["outcome"], summary["built"]), ("complete", FOUR))

    def test_a_result_that_cannot_be_written_is_said_and_the_run_goes_on(self):
        self._stand_in_steps()
        with mock.patch.object(tpr, "write_result", side_effect=tpr.ResultError("Disk refused.")):
            out = self._run(_args())
        self.assertEqual(out.count("could not be written (ResultError: Disk refused.)"), 4, out)
        self.assertEqual(self.mock_run_step1.call_count, 4)


if __name__ == "__main__":
    unittest.main()

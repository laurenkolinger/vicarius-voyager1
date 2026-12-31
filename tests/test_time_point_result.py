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
# The run every unit test's result belongs to, and one earlier run.
RUN = {"id": "batch_20261231-050000_turn001", "started_at": "2026-12-31T05:00:00-04:00"}
EARLIER_RUN = {"id": "batch_20261201-050000_turn001", "started_at": "2026-12-01T05:00:00-04:00"}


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
        self.assertEqual(tpr.step0_note(notes), ("refused", "in parts", ""))

    def test_the_reason_code_is_read_apart_from_the_sentence(self):
        notes = "step 0 could not start: [recording_in_parts] X was not extracted because its recording is in 2 parts"
        self.assertEqual(tpr.step0_note(notes), ("refused", "X was not extracted because its recording is in 2 parts",
                                                 "recording_in_parts"))

    def test_no_step0_note(self):
        for notes in ("", None, "resumed after interrupted run", 7):
            with self.subTest(notes):
                self.assertEqual(tpr.step0_note(notes), ("", "", ""))


class DecideTests(_Folder):
    def _row(self, **kw):
        row = {"readable_id": ID, "step1_status": "complete", "psx_file": "", "notes": ""}
        row.update(kw)
        return row

    def _decide(self, row, exit_code=0, **kw):
        kw.setdefault("run", RUN)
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
        note = f"step 0 could not start: [{step0_naming.RECORDING_IN_PARTS}] {sentence}"
        result = self._decide(self._row(step1_status="", stage="failed", notes=note))
        self.assertEqual((result["outcome"], result["stage"]), ("refused", "extraction"))
        self.assertEqual((result["reason"], result["reason_code"]), (sentence, "recording_in_parts"))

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
                              code={"commit": "e3ade38", "dirty": True}, setup_run_id="R1", run_folder="run_1")
        self.assertEqual((result["code_commit"], result["code_dirty"], result["setup_run_id"], result["run_folder"]),
                         ("e3ade38", True, "R1", "run_1"))
        self.assertEqual((result["schema_version"], result["run"]), (2, RUN))
        result = self._decide(self._row(step1_status=""), exit_code=None, refusal="x", code={"dirty": "yes"})
        self.assertIsNone(result["code_dirty"])


class ContractTests(_Folder):
    def _good(self, **kw):
        result = tpr.decide(ID, {"step1_status": ""}, self.folder, {"frames": 0, "frame_record": None}, None,
                            refusal="Low disk", run=RUN)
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
            "written_at without its offset": self._good(written_at="2026-12-31T03:00:00"),
            "no run block": self._good(run=None),
            "run id blank": self._good(run={"id": "", "started_at": RUN["started_at"]}),
            "run start without its offset": self._good(run={"id": "R", "started_at": "2026-12-31T05:00:00"}),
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
    def _built(self, short_id, run=RUN, folder=None):
        result = tpr.decide(short_id, {}, self.folder, {"frames": 0, "frame_record": None}, None, refusal="x",
                            run=run)
        result.update(outcome="built", reason="", stage="build",
                      extraction={"status": "ok", "frames": 1, "frame_record": None},
                      build={"status": "ok", "exit_code": 0, "psx": "p", "chunk_in_project": True,
                             "step1_status": "complete", "registry_pending": False, "proven_by": "launcher"})
        tpr.write_result(folder or self.folder, result)

    def test_three_successful_chunks_and_one_refusal_produce_a_partial_outcome(self):
        ids = ["MRS_T1_2023ann", "MRS_T1_2024ann", "MRS_T1_2025_pbl"]
        for short_id in ids:
            self._built(short_id)
        refused = tpr.decide("MRS_T1_2024_pbl", {"notes": "step 0 could not start: in parts", "step1_status": ""},
                             self.folder, {"frames": 0, "frame_record": None}, 0, run=RUN)
        tpr.write_result(self.folder, refused)
        asked = ["MRS_T1_2023ann", "MRS_T1_2024ann", "MRS_T1_2024_pbl", "MRS_T1_2025_pbl"]
        summary = tpr.summarize(asked, {i: self.folder for i in asked}, run_id=RUN["id"])
        self.assertEqual((summary["outcome"], summary["built"]), ("partial", ids))
        self.assertEqual(summary["gaps"], {"MRS_T1_2024_pbl": "MRS_T1_2024_pbl refused at extraction: in parts."})
        self.assertEqual(tpr.summarize([], {}, run_id=RUN["id"])["outcome"], "nothing_built")

    def test_missing_folder_missing_file_and_stale_results_are_gaps(self):
        old = tpr.decide(ID, {}, self.folder, {"frames": 0, "frame_record": None}, None, refusal="x",
                         run=EARLIER_RUN)
        old.update(outcome="built", reason="", written_at="2026-12-01T00:00:00-04:00",
                   extraction={"status": "ok", "frames": 1, "frame_record": None},
                   build={"status": "ok", "exit_code": 0, "psx": "p", "chunk_in_project": True,
                          "step1_status": "complete", "registry_pending": False, "proven_by": "launcher"})
        tpr.write_result(self.folder, old)
        summary = tpr.summarize([ID, "MRS_T1_2024ann", "MRS_T1_2025_pbl"],
                                {ID: self.folder, "MRS_T1_2024ann": self.folder},
                                not_before="2026-12-31T00:00:00-04:00")
        self.assertEqual(summary["built"], [])
        self.assertIn("before this run started", summary["gaps"][ID])
        self.assertIn("2026-12-01 00:00 AST", summary["gaps"][ID])
        self.assertEqual(list(summary["stale"]), [ID])
        self.assertIn("wrote no result", summary["gaps"]["MRS_T1_2024ann"])
        self.assertIn("no folder", summary["gaps"]["MRS_T1_2025_pbl"])
        self.assertEqual(tpr.summarize([ID], {ID: self.folder}, run_id=EARLIER_RUN["id"])["built"], [ID])

    def test_a_start_time_without_its_offset_is_an_error(self):
        for bad in ("2026-12-31 03:00", "soon"):
            with self.subTest(bad):
                with self.assertRaises(ValueError):
                    tpr.summarize([ID], {ID: self.folder}, not_before=bad)


def built_result(short_id, folder, run=RUN, written_at=None):
    """A built result of `run` for short_id, as the launcher writes it."""
    result = tpr.decide(short_id, {}, folder, {"frames": 0, "frame_record": None}, None, refusal="x", run=run)
    result.update(outcome="built", reason="", stage="build",
                  extraction={"status": "ok", "frames": 1, "frame_record": None},
                  build={"status": "ok", "exit_code": 0, "psx": "p", "chunk_in_project": True,
                         "step1_status": "complete", "registry_pending": False, "proven_by": "launcher"})
    if written_at:
        result["written_at"] = written_at
    return result


class BuiltIsNeverUndoneTests(_Folder):
    """D1: once a time point is proven built in a run, nothing later in that run writes it as failed."""

    def test_a_later_failure_of_the_same_run_keeps_the_built_file(self):
        tpr.write_result(self.folder, built_result(ID, self.folder))
        failed = tpr.decide(ID, {"step1_status": ""}, self.folder, {"frames": 0, "frame_record": None}, None,
                            not_reached="The run stopped on MRS_T1_2024_pbl before this time point began", run=RUN)
        path = tpr.write_result(self.folder, failed)
        self.assertEqual(tpr.read_result(path)["outcome"], "built")

    def test_a_new_run_may_write_over_an_older_run_s_built_file(self):
        tpr.write_result(self.folder, built_result(ID, self.folder, run=EARLIER_RUN))
        failed = tpr.decide(ID, {"step1_status": ""}, self.folder, {"frames": 0, "frame_record": None}, None,
                            refusal="Low disk", run=RUN)
        self.assertEqual(tpr.read_result(tpr.write_result(self.folder, failed))["outcome"], "refused")

    def test_a_step1_proof_is_a_built_result_with_its_own_evidence(self):
        result = tpr.proven_build(ID, self.folder, str(self.folder / "MRS_T1.psx"), run=RUN, run_folder="run_x")
        self.assertEqual((result["outcome"], result["build"]["proven_by"], result["build"]["chunk_in_project"]),
                         ("built", "step1", True))
        self.assertEqual((result["build"]["step1_status"], result["build"]["registry_pending"]), ("running", True),
                         "E3: the registry still reads running until the end of the step 1 call")

    def test_the_registry_word_is_written_once_the_registry_has_it(self):
        """E3: after the registry write, the result carries the same word and nothing pending."""
        tpr.write_result(self.folder, tpr.proven_build(ID, self.folder, "old.psx", run=RUN))
        context = {"run": RUN, "run_folder": "run_x", "setup_run_id": "", "code": {}}
        environ = {tpr.CONTEXT_ENV: tpr.context_to_env(context)}
        tpr.record_registry_word(self.folder, ID, "complete", "new.psx", environ=environ)
        build = tpr.read_result(self.folder / "results" / f"{ID}.json")["build"]
        self.assertEqual((build["step1_status"], build["registry_pending"], build["psx"]), ("complete", False, "new.psx"))
        tpr.record_registry_word(self.folder, ID, "failed", "new.psx", reason="The psx rename failed",
                                 reason_code="finalization_failed", environ=environ)
        result = tpr.read_result(self.folder / "results" / f"{ID}.json")
        self.assertEqual((result["outcome"], result["build"]["step1_status"], result["reason_code"]),
                         ("built", "failed", "finalization_failed"))
        lines = []
        self.assertIsNone(tpr.record_registry_word(self.folder, "MRS_T1_2024ann", "complete", "p", environ=environ,
                                                   say=lines.append))
        self.assertEqual(len(lines), 1)
        other = {tpr.CONTEXT_ENV: tpr.context_to_env(dict(context, run=EARLIER_RUN))}
        self.assertIsNone(tpr.record_registry_word(self.folder, ID, "complete", "p", environ=other, say=lines.append))
        self.assertEqual(tpr.read_result(self.folder / "results" / f"{ID}.json")["build"]["step1_status"], "failed")

    def test_the_launcher_s_built_result_names_nothing_pending(self):
        make_frames(self.folder, ID)
        psx = make_psx(self.folder, [ID])
        result = tpr.decide(ID, {"step1_status": "complete", "psx_file": psx}, self.folder,
                            tpr.extraction_facts(self.folder, ID), 0, run=RUN)
        self.assertEqual((result["outcome"], result["build"]["step1_status"], result["build"]["registry_pending"]),
                         ("built", "complete", False))

    def test_not_reached_is_judged_on_the_evidence_first(self):
        make_frames(self.folder, ID)
        psx = make_psx(self.folder, [ID])
        result = tpr.decide(ID, {"step1_status": "complete", "psx_file": psx}, self.folder,
                            tpr.extraction_facts(self.folder, ID), 1,
                            not_reached="The run stopped on MRS_T1_2024_pbl before this time point began", run=RUN)
        self.assertEqual(result["outcome"], "built")
        never = tpr.decide(ID, {"step1_status": ""}, self.folder, tpr.extraction_facts(self.folder, ID), None,
                           not_reached="The run stopped on MRS_T1_2024_pbl before this time point began", run=RUN)
        self.assertEqual((never["outcome"], never["stage"]), ("failed", "preparation"))


class RunIdentityTests(_Folder):
    """D3: every result names its run; the id is the caller's, else the run folder's own."""

    def test_the_caller_s_run_id_wins(self):
        run = tpr.run_identity(self.folder, RUN["started_at"], environ={"VOYAGER1_RUN_ID": "batch_X_turn004"})
        self.assertEqual(run, {"id": "batch_X_turn004", "started_at": RUN["started_at"]})

    def test_otherwise_the_run_folder_s_own_id(self):
        run_dir = self.folder / "run_20261231_050000"
        run_dir.mkdir()
        self.assertEqual(tpr.run_identity(run_dir, RUN["started_at"], environ={})["id"], "run_20261231_050000")
        (run_dir / "project.json").write_text(json.dumps({"id": "run_minted_by_the_launcher"}))
        self.assertEqual(tpr.run_identity(run_dir, RUN["started_at"], environ={})["id"], "run_minted_by_the_launcher")

    def test_a_bad_caller_id_falls_back_with_one_line(self):
        run_dir = self.folder / "run_20261231_050000"
        run_dir.mkdir()
        lines = []
        run = tpr.run_identity(run_dir, RUN["started_at"], environ={"VOYAGER1_RUN_ID": "../../x\n"}, say=lines.append)
        self.assertEqual(run["id"], "run_20261231_050000")
        self.assertEqual(len(lines), 1)
        self.assertIn("VOYAGER1_RUN_ID", lines[0])

    def test_a_damaged_project_json_is_set_aside_and_never_stops_the_run(self):
        run_dir = self.folder / "run_20261231_050000"
        run_dir.mkdir()
        for content in (b"\xff\xfe\x00", b"[" * 60000, b'{"id": 5}'):
            with self.subTest(content[:8]):
                (run_dir / "project.json").write_bytes(content)
                lines = []
                run = tpr.run_identity(run_dir, RUN["started_at"], environ={}, say=lines.append)
                self.assertEqual(run["id"], "run_20261231_050000")
                self.assertEqual(len(lines), 1)
                kept = [n for n in os.listdir(run_dir) if n.startswith("project.json.unreadable-")]
                self.assertTrue(kept, os.listdir(run_dir))
                for name in kept:
                    os.unlink(run_dir / name)

    def test_with_no_folder_and_no_caller_id_the_run_mints_one(self):
        run = tpr.run_identity(None, RUN["started_at"], environ={})
        self.assertTrue(run["id"].startswith("voyager1_20261231-050000_"), run)

    def test_the_context_crosses_to_step1_through_one_variable(self):
        context = {"run": RUN, "run_folder": "run_x", "setup_run_id": "", "code": {"commit": "abc", "dirty": False}}
        env = {tpr.CONTEXT_ENV: tpr.context_to_env(context)}
        self.assertEqual(tpr.context_from_env(env)["run"], RUN)
        for bad in ("", "{", "[]", json.dumps({"run": {"id": ""}}), "[" * 60000):
            with self.subTest(bad[:8]):
                self.assertIsNone(tpr.context_from_env({tpr.CONTEXT_ENV: bad}))


class ReaderTests(_Folder):
    """D3 and D4: the reader needs the run it started, sets stale files apart, and never raises on a file."""

    FIVE = ["MRS_T1_2023ann", "MRS_T1_2024ann", "MRS_T1_2025_pbl", "MRS_T1_2024_pbl", "MRS_T1_2026ann"]

    def test_the_reader_needs_a_run_id_or_a_start_time(self):
        with self.assertRaises(ValueError) as caught:
            tpr.summarize([ID], {ID: self.folder})
        self.assertIn("run id", str(caught.exception))

    def test_three_built_a_stale_built_and_a_killed_time_point_read_partial(self):
        for short_id in self.FIVE[:3]:
            tpr.write_result(self.folder, built_result(short_id, self.folder))
        tpr.write_result(self.folder, built_result(self.FIVE[3], self.folder, run=EARLIER_RUN,
                                                   written_at="2026-12-01T06:00:00-04:00"))
        folders = {i: self.folder for i in self.FIVE}
        for how in ({"run_id": RUN["id"]}, {"not_before": RUN["started_at"]},
                    {"run_id": RUN["id"], "not_before": RUN["started_at"]}):
            with self.subTest(how):
                summary = tpr.summarize(self.FIVE, folders, **how)
                self.assertEqual((summary["outcome"], summary["built"]), ("partial", self.FIVE[:3]))
                self.assertEqual(list(summary["stale"]), [self.FIVE[3]])
                self.assertEqual(list(summary["gaps"]), self.FIVE[3:])
                self.assertIn("wrote no result", summary["gaps"][self.FIVE[4]])

    def test_another_run_s_file_written_after_the_start_is_stale_by_its_run_id(self):
        other = {"id": "run_20261231_051500", "started_at": "2026-12-31T05:15:00-04:00"}
        tpr.write_result(self.folder, built_result(ID, self.folder, run=other))
        summary = tpr.summarize([ID], {ID: self.folder}, run_id=RUN["id"], not_before=RUN["started_at"])
        self.assertEqual((summary["outcome"], list(summary["stale"])), ("nothing_built", [ID]))
        self.assertIn("run_20261231_051500", summary["stale"][ID])

    def test_a_fraction_of_a_second_does_not_make_this_run_s_file_old(self):
        tpr.write_result(self.folder, built_result(ID, self.folder, written_at="2026-12-31T05:00:00-04:00"))
        summary = tpr.summarize([ID], {ID: self.folder}, not_before="2026-12-31T05:00:00.700000-04:00")
        self.assertEqual(summary["built"], [ID])

    def test_hostile_files_read_as_unreadable_with_their_reason(self):
        path = self.folder / "results" / f"{ID}.json"
        path.parent.mkdir()
        good = built_result(ID, self.folder)
        no_offset = dict(good, written_at="2026-12-31T03:00:00")
        cases = {"no offset": json.dumps(no_offset).encode(), "nested": b"[" * 60000,
                 "nested object": b'{"a":' * 20000, "not utf-8": b"\xff\xfe{"}
        for name, content in cases.items():
            with self.subTest(name):
                path.write_bytes(content)
                summary = tpr.summarize([ID], {ID: self.folder}, run_id=RUN["id"],
                                        not_before="2026-12-31T00:00:00-04:00")
                self.assertEqual(summary["outcome"], "nothing_built")
                self.assertIn(ID, summary["unreadable"])
                self.assertIn(str(path), summary["unreadable"][ID])

    def test_asked_as_one_string_is_refused_and_a_repeat_counts_once(self):
        with self.assertRaises(ValueError):
            tpr.summarize(ID, {ID: self.folder}, run_id=RUN["id"])
        tpr.write_result(self.folder, built_result(ID, self.folder))
        summary = tpr.summarize([ID, ID], {ID: self.folder}, run_id=RUN["id"])
        self.assertEqual((summary["built"], summary["outcome"]), ([ID], "complete"))

    def test_a_time_point_may_be_looked_for_in_more_than_one_folder(self):
        run_dir = self.folder / "run_x"
        run_dir.mkdir()
        tpr.write_result(run_dir, built_result(ID, run_dir))
        summary = tpr.summarize([ID], {ID: [self.folder / "missing", run_dir]}, run_id=RUN["id"])
        self.assertEqual(summary["built"], [ID])

    def test_times_a_person_reads_are_minutes_in_atlantic_standard_time(self):
        self.assertEqual(tpr.as_ast_text("2026-12-31T09:15:42+00:00"), "2026-12-31 05:15 AST")
        self.assertEqual(tpr.as_ast_text("not a time"), "not a time")

    def test_a_stale_reason_shows_minutes_and_seconds_only_inside_one_minute(self):
        folder = self.folder
        start = "2026-12-31T05:00:30-04:00"
        run = {"id": "batch_20261231-044000_turn001", "started_at": "2026-12-31T04:40:00-04:00"}
        tpr.write_result(folder, built_result("BTY_T1_2023ann", folder, run=run,
                                              written_at="2026-12-31T05:00:12-04:00"))
        tpr.write_result(folder, built_result("BTY_T1_2024ann", folder, run=run,
                                              written_at="2026-12-31T04:41:12-04:00"))
        stale = tpr.summarize(["BTY_T1_2023ann", "BTY_T1_2024ann"], {"BTY_T1_2023ann": folder,
                                                                    "BTY_T1_2024ann": folder},
                              not_before=start)["stale"]
        self.assertIn("written at 2026-12-31 05:00:12 AST, before this run started at 2026-12-31 05:00:30 AST",
                      stale["BTY_T1_2023ann"])
        self.assertIn("written at 2026-12-31 04:41 AST, before this run started at 2026-12-31 05:00 AST",
                      stale["BTY_T1_2024ann"])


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
        self.runs_root = Path(tempfile.mkdtemp(prefix="tpr_runs_"))
        self.addCleanup(shutil.rmtree, self.runs_root, True)
        self.run_dirs = []
        self.mock_create_vicarius_run.side_effect = self._make_run_dir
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

    def _make_run_dir(self, purpose, study, record=None):
        """A run folder like create_vicarius_run's, with a run record carrying a code block."""
        run_dir = self.runs_root / f"run_20261231_05{len(self.run_dirs):04d}"
        run_dir.mkdir()
        content = record if record is not None else (
            "run:\n  name: x\ncode:\n  commit: e3ade3849126bef48a93d1d04ec12e3451d0786d\n  dirty: false\n").encode()
        (run_dir / "analysis_params.yaml").write_bytes(content)
        self.run_dirs.append(run_dir)
        return run_dir

    def _summary(self, started):
        folders = [str(self._project_dir()), str(self.run_dirs[-1])]
        return tpr.summarize(FOUR, {i: folders for i in FOUR}, not_before=started)

    def test_three_built_and_one_named_gap_for_each_failure(self):
        cases = {
            "step 0 refusal": ({"refused": ["MRS_T1_2024_pbl"]}, "MRS_T1_2024_pbl",
                               "refused at extraction: MRS_T1_2024_pbl was not extracted because its recording "
                               "is in 2 parts"),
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
                self.assertEqual(result["setup_run_id"], "RUN_F02")
                self.assertEqual(result["run"]["id"], self.run_dirs[-1].name)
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
        out = self._run(_args(ids=",".join(FOUR)))
        self.assertEqual(self.mock_run_step1.call_count, 0, out)
        summary = self._summary(started)
        self.assertEqual((summary["outcome"], summary["built"]), ("complete", FOUR))

    def test_three_built_in_one_call_and_the_fourth_failing_on_its_turn_read_three_built_one_failed(self):
        """D1, the reviewer's case: step 1 builds three in its first call and fails the fourth twice."""
        failing = "MRS_T1_2024_pbl"
        self._stand_in_steps()
        calls = []

        def step1(project_dir, metashape):
            calls.append(project_dir)
            environ = dict(os.environ, **run_phase1._RESULT_ENV)
            if len(calls) > 1:
                raise run_phase1.StepFailed("Step 1 failed with return code 1", 1)
            psx = make_psx(project_dir, [i for i in FOUR if i != failing])
            for short_id in FOUR:
                if short_id == failing:
                    registry_client.update(short_id, step1_status="failed", stage="failed")
                    continue
                registry_client.update(short_id, step1_status="complete", stage="done", psx_file=psx)
                # What step 1 does the moment its own check finds the saved chunk.
                tpr.record_proven_build(project_dir, short_id, psx, environ=environ, say=lambda line: None)

        self.mock_run_step1.side_effect = step1
        started = datetime.datetime.now(AST).replace(microsecond=0).isoformat()
        with self.assertRaises(SystemExit):
            out = self._run(_args())
        summary = self._summary(started)
        self.assertEqual(summary["built"], [i for i in FOUR if i != failing], summary)
        self.assertEqual(list(summary["gaps"]), [failing])
        self.assertIn("failed at build", summary["gaps"][failing])
        outcomes = sorted(tpr.read_result(self._project_dir() / "results" / f"{i}.json")["outcome"] for i in FOUR)
        self.assertEqual(outcomes, ["built", "built", "built", "failed"])

    def test_a_run_writes_results_only_in_folders_it_owns(self):
        """D2: a skipped row on an edit bench, or one refused, gets its result in the run's own folder only."""
        self._stand_in_steps()
        bench = Path(self.corpus_root) / "editbench" / "BID_T2_3D"
        patcher = mock.patch.object(run_phase1, "edit_bench_root", return_value=str(bench.parent))
        patcher.start()
        self.addCleanup(patcher.stop)
        staging = Path(self.corpus_root) / "voyager1_stage" / "turn006" / "LBH_T3_3D"
        for folder in (bench, staging):
            folder.mkdir(parents=True)
            (folder / "keep.txt").write_text("another job's work")
        video = Path(self.corpus_root) / "BID_videos"
        video.mkdir()
        registry_client.update("BID_T2_2023ann", site="BID", transect="T2", year="2023", season_token="ann",
                               process="true", video_location=str(video), original_videos="TCRMP20231015_3D_BID_T2.MOV",
                               step1_status="complete", processing_location=str(bench))
        registry_client.update("LBH_T3_2023ann", site="LBH", transect="T3", year="2023", season_token="ann",
                               process="true", video_location=str(Path(self.corpus_root) / "nowhere"),
                               original_videos="TCRMP20231015_3D_LBH_T3.MOV", processing_location=str(staging))
        watched = [bench.parent, staging.parent.parent, video]

        def listing():
            found = {}
            for root in watched:
                for path in sorted(root.rglob("*")):
                    stat = path.lstat()
                    found[str(path)] = (stat.st_size, stat.st_mtime_ns)
            return found

        before = listing()
        out = self._run(_args())
        self.assertEqual(listing(), before, out)
        self.assertFalse((self.run_dirs[-1] / "results" / "LBH_T3_2023ann.json").exists(),
                         "a run that names nothing records no skip")
        for short_id in FOUR:
            registry_client.update(short_id, step1_status="", stage="", notes="", psx_file="")
        out = self._run(_args(ids=",".join(FOUR + ["BID_T2_2023ann", "LBH_T3_2023ann"])))
        self.assertEqual(listing(), before, out)
        run_results = self.run_dirs[-1] / "results"
        self.assertEqual(sorted(os.listdir(run_results)), ["BID_T2_2023ann.json", "LBH_T3_2023ann.json"], out)
        skipped = tpr.read_result(run_results / "LBH_T3_2023ann.json")
        self.assertEqual((skipped["outcome"], skipped["stage"]), ("refused", "preparation"))
        self.assertEqual(tpr.read_result(run_results / "BID_T2_2023ann.json")["run"]["id"], self.run_dirs[-1].name)
        self.assertIn("RESULT BID_T2_2023ann: no copy in its processing folder (it sits on the edit bench", out)

    def test_an_already_built_skip_is_also_copied_where_the_driver_reads(self):
        """E6: the run folder holds the record; the processing folder gets a copy when no other job holds it."""
        self._stand_in_steps()
        self._run(_args(ids=",".join(FOUR)))
        started = datetime.datetime.now(AST).replace(microsecond=0).isoformat()
        out = self._run(_args(ids=",".join(FOUR)))
        run_id = self.run_dirs[-1].name
        here = tpr.summarize(FOUR, {i: str(self._project_dir()) for i in FOUR}, run_id=run_id, not_before=started)
        self.assertEqual(here["outcome"], "complete", out)
        for short_id in FOUR:
            record = tpr.read_result(self.run_dirs[-1] / "results" / f"{short_id}.json")
            copy = tpr.read_result(self._project_dir() / "results" / f"{short_id}.json")
            self.assertEqual(record, copy)
        lock = open(self._project_dir() / ".processing.lock", "a")
        self.addCleanup(lock.close)
        import fcntl
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        before = {name: (self._project_dir() / "results" / name).read_bytes()
                  for name in os.listdir(self._project_dir() / "results")}
        out = self._run(_args(ids=",".join(FOUR)))
        after = {name: (self._project_dir() / "results" / name).read_bytes()
                 for name in os.listdir(self._project_dir() / "results")}
        self.assertEqual(after, before, "a folder another process holds gets no copy")
        self.assertEqual(out.count("no copy in its processing folder"), 4, out)
        self.assertEqual(sorted(os.listdir(self.run_dirs[-1] / "results")), sorted(f"{i}.json" for i in FOUR))

    def test_a_damaged_run_record_is_set_aside_and_never_stops_the_run(self):
        """D5: a run record that is not UTF-8 or is deeply nested is kept aside, a fresh one written, the run goes on."""
        for name, record in (("not utf-8", b"\xff\xfe\x00code: x"), ("nested", b"[" * 60000)):
            with self.subTest(name):
                for short_id in FOUR:
                    registry_client.update(short_id, step1_status="", stage="", notes="", psx_file="")
                self._stand_in_steps()
                self.mock_create_vicarius_run.side_effect = lambda purpose, study: self._make_run_dir(
                    purpose, study, record=record)
                out = self._run(_args())
                run_dir = self.run_dirs[-1]
                kept = [n for n in os.listdir(run_dir) if n.startswith("analysis_params.yaml.unreadable-")]
                self.assertEqual(len(kept), 1, os.listdir(run_dir))
                self.assertEqual((run_dir / kept[0]).read_bytes(), record)
                fresh = (run_dir / "analysis_params.yaml").read_text(encoding="utf-8")
                self.assertIn("code:", fresh)
                self.assertEqual(out.count("was set aside"), 1, out)
                self.assertEqual(out.count("RESULT "), 4, out)

    def test_a_result_that_cannot_be_written_is_said_and_the_run_goes_on(self):
        self._stand_in_steps()
        with mock.patch.object(tpr, "write_result", side_effect=tpr.ResultError("Disk refused.")):
            out = self._run(_args())
        self.assertEqual(out.count("could not be written (ResultError: Disk refused.)"), 4, out)
        self.assertEqual(self.mock_run_step1.call_count, 4)


if __name__ == "__main__":
    unittest.main()

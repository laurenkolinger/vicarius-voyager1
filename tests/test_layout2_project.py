"""
Module:  tests/test_layout2_project.py
Purpose: One project per job (--own-project-per-job, set only by the driver)
         and the reference step after step 1 (--reference-projects): a job of
         its own never reuses another season set's processing folder or psx,
         the four-chunk rule counts only the job's own chunks, a psx_file in
         server form is never opened as a local file, and the run record
         names each reference season and the finished project it came from,
         built through the 3D path library. With the switch off every path is
         the one main takes (test_layout1_still_reuses_sibling).
Inputs:  a temporary registry root (VICARIUS_3D_REGISTRY_ROOT), made-up places
         settings (tests/places_fixture.py), the fake Metashape of
         tests/fake_metashape_references.py; run_step0 and run_step1 mocked.
Outputs: unittest results. No Metashape, no card, no real registry or drive.

Run from github_repo: python3 tests/test_layout2_project.py
"""
import io
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
for path in (HERE, SRC):
    if path not in sys.path:
        sys.path.insert(0, path)

import fake_metashape_references as fake  # noqa: E402
import reference_seasons as rs  # noqa: E402
import registry_client  # noqa: E402
import run_phase1  # noqa: E402
from test_run_phase1_guards import _TcrmpLoopHarness, _args, _statvfs_result  # noqa: E402
import test_step1_characterization as pin  # noqa: E402
from places_fixture import WORKING_SHARE  # noqa: E402

SIBLING = "MRS_T1_2022ann"
OWN_KEY = "own_project_per_job"


def params_text(project_dir):
    """The text of a processing folder's analysis_params.yaml."""
    return (Path(project_dir) / "analysis_params.yaml").read_text(encoding="utf-8")


class OwnProjectFolderTests(_TcrmpLoopHarness):
    """prepare_tcrmp_folder with and without the job's own project."""

    def setUp(self):
        super().setUp()
        self.other_set = os.path.join(self.corpus_root, "other_season_set", "MRS_T1_3D")
        os.makedirs(self.other_set)
        # A row of another season set, still selectable (registry_client.rows_for
        # lists only rows marked to process), whose folder main's rule reuses.
        registry_client.update(SIBLING, site="MRS", transect="T1", year="2022", season_token="ann",
                               process="true", processing_location=self.other_set,
                               psx_file=os.path.join(self.other_set, "MRS_T1_2022_2022.psx"))

    def prepare(self, **kw):
        """prepare_tcrmp_folder for the harness row, quietly."""
        with redirect_stdout(io.StringIO()):
            return run_phase1.prepare_tcrmp_folder(registry_client.row(self.READABLE_ID), **kw)

    def test_layout1_still_reuses_sibling(self):
        project_dir = self.prepare()
        self.assertEqual(str(project_dir), self.other_set)
        self.assertNotIn(OWN_KEY, params_text(project_dir))

    def test_own_project_ignores_other_season_set_sibling(self):
        project_dir = self.prepare(job_ids={self.READABLE_ID})
        self.assertNotEqual(str(project_dir), self.other_set)
        self.assertEqual(project_dir.parent, Path(self.video_dir).parent)
        self.assertIs(yaml.safe_load(params_text(project_dir))["processing"][OWN_KEY], True)
        again = self.prepare(job_ids={self.READABLE_ID})
        self.assertEqual(again, project_dir, "a resumed job finds its own folder again")

    def test_folder_made_own_then_run_off_reads_false(self):
        project_dir = self.prepare(job_ids={self.READABLE_ID})
        registry_client.update(SIBLING, processing_location="")
        with redirect_stdout(io.StringIO()):
            run_phase1.prepare_tcrmp_folder(registry_client.row(self.READABLE_ID))
        self.assertIs(yaml.safe_load(params_text(project_dir))["processing"][OWN_KEY], False)


class Step1OwnChunksTests(unittest.TestCase):
    """step1's chunk count and preferred psx with the switch on and off."""

    @classmethod
    def setUpClass(cls):
        cls.parent = tempfile.mkdtemp(prefix="v1_own_")
        cls.project = pin.make_project(cls.parent, pin.template_params(), pin.IDS_ONE)
        log = []
        meta = pin.standin.install(log)
        del meta
        with redirect_stdout(io.StringIO()):
            cls.step1 = pin.load_step1(cls.project)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.parent, ignore_errors=True)

    def doc_class(self, chunks):
        """A Metashape stand-in whose documents hold `chunks` (label, meta dict) pairs."""
        def _chunk(label, meta):
            chunk = fake.Chunk(label=label)
            for key, value in meta.items():
                chunk.meta[key] = value
            return chunk

        class _Doc:
            def __init__(self):
                self.chunks = []

            def open(self, path, read_only=False, ignore_lock=False):
                self.chunks = [_chunk(label, meta) for label, meta in chunks]
        return types.SimpleNamespace(Document=_Doc)

    def count(self, on, chunks):
        """count_chunks_in_psx of a project holding `chunks`, with the switch `on`."""
        psx = os.path.join(self.parent, "MRS_T1_2023_2024.psx")
        Path(psx).write_text("x", encoding="utf-8")
        with mock.patch.object(self.step1, "Metashape", self.doc_class(chunks)), \
                mock.patch.object(self.step1, "OWN_PROJECT_PER_JOB", on):
            return self.step1.count_chunks_in_psx(psx)

    def test_four_chunk_rule_counts_own_chunks(self):
        chunks = [("MRS_T1_2023ann", {}), ("MRS_T1_2024ann", {}),
                  ("MRS_T1_2021ann reference", {"vicarius_role": "reference", "vicarius_reference_of": "c-1"}),
                  ("MRS_T1_2022ann reference", {"vicarius_role": "reference", "vicarius_reference_of": "c-2"})]
        self.assertEqual(self.count(True, chunks), 2)
        self.assertEqual(self.count(False, chunks), 4, "with the switch off every chunk counts, as on main")

    def test_server_form_psx_file_read(self):
        inside = os.path.join(self.project, "MRS_T1_2023_2023.psx")
        Path(inside).write_text("x", encoding="utf-8")
        elsewhere = os.path.join(self.parent, "MRS_T1_2022_2022.psx")
        Path(elsewhere).write_text("x", encoding="utf-8")
        rows = [{"readable_id": "MRS_T1_2021ann", "psx_file": f"nas-host:/volume91/{WORKING_SHARE}/MRS_T1/MRS_T1_3D/"
                 "MRS_T1_2021_2021.psx"},
                {"readable_id": "MRS_T1_2022ann", "psx_file": elsewhere}]
        with mock.patch.object(self.step1.registry_client, "rows_for", return_value=rows):
            with mock.patch.object(self.step1, "OWN_PROJECT_PER_JOB", True):
                self.assertIsNone(self.step1.preferred_psx("MRS", "T1", "MRS_T1_2023ann"))
                rows.append({"readable_id": "MRS_T1_2023ann", "psx_file": inside})
                self.assertEqual(self.step1.preferred_psx("MRS", "T1", "MRS_T1_2023ann"), inside)
            rows.pop()
            with mock.patch.object(self.step1, "OWN_PROJECT_PER_JOB", False):
                self.assertEqual(self.step1.preferred_psx("MRS", "T1", "MRS_T1_2023ann"), elsewhere,
                                 "with the switch off a sibling's psx still wins, as on main")


class ReferenceRunTests(_TcrmpLoopHarness):
    """run_tcrmp_mode with references: the step runs after step 1 and the run record names each season."""

    READABLE_ID = "MRS_T1_2025ann"

    def setUp(self):
        super().setUp()
        self.refs_dir = os.path.join(self.corpus_root, "references")
        self.refs = []
        for short_id, copy_id in (("MRS_T1_2024ann", "c-24"), ("MRS_T1_2025_pbl", "c-25p")):
            folder = os.path.join(self.refs_dir, short_id)
            os.makedirs(folder)
            psx = fake.make_project(os.path.join(folder, short_id + ".psx"), [{"label": short_id}])
            self.refs.append({"short_id": short_id, "copy_id": copy_id, "psx": psx, "place": "archivea_test"})
        self.run_dir = Path(self.corpus_root) / "run_record"
        self.run_dir.mkdir()
        (self.run_dir / "analysis_params.yaml").write_text(
            yaml.safe_dump({"run": {"name": "run_x"}, "code": {"commit": "abc", "dirty": False}}), encoding="utf-8")
        patcher = mock.patch.object(run_phase1, "create_vicarius_run", return_value=self.run_dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.mock_run_step1.side_effect = self.fake_step1
        self.calls = []

    def fake_step1(self, project_dir, metashape_path):
        """What step 1 leaves: the job's psx and a complete row naming it."""
        psx = os.path.join(str(project_dir), "MRS_T1_2025_2025.psx")
        fake.make_project(psx, [{"label": self.READABLE_ID}])
        registry_client.update(self.READABLE_ID, step1_status="complete", psx_file=psx)

    def fake_subprocess(self, cmd, **kw):
        """Run reference_seasons.main in this process against the fake, as Metashape would run the script."""
        self.calls.append(cmd)
        self.assertEqual(cmd[:3], ["/fake/metashape", "-r", str(Path(SRC) / "reference_seasons.py")])
        return types.SimpleNamespace(returncode=rs.main(cmd[3:], metashape=fake))

    def run_with(self, args):
        """run_tcrmp_mode with the reference step's Metashape call routed to the fake."""
        with mock.patch.object(run_phase1.subprocess, "run", side_effect=self.fake_subprocess):
            return self._run(args)

    def test_reference_step_runs_after_step1_and_records_the_run(self):
        args = _args(own_project_per_job=True, reference_list=rs.check_references(self.refs))
        self.run_with(args)
        self.assertEqual(len(self.calls), 1)
        psx = registry_client.row(self.READABLE_ID)["psx_file"]
        doc = fake.Document()
        doc.open(psx, read_only=True)
        self.assertEqual([c.label for c in doc.chunks],
                         [self.READABLE_ID, "MRS_T1_2024ann reference", "MRS_T1_2025_pbl reference"])
        record = yaml.safe_load((self.run_dir / "analysis_params.yaml").read_text(encoding="utf-8"))
        self.assertEqual(record["code"], {"commit": "abc", "dirty": False}, "the code block is kept")
        used = record["reference_seasons"]
        self.assertEqual([entry["short_id"] for entry in used], ["MRS_T1_2024ann", "MRS_T1_2025_pbl"])
        layout3d = run_phase1._shared_library("layout3d")
        settings = layout3d.load_settings()
        for entry in used:
            parsed = layout3d.parse_store_path(settings, entry["project"])
            self.assertEqual((parsed.store, parsed.short_id, parsed.place.name),
                             ("finished", entry["short_id"], "archivea_test"))
            self.assertEqual(entry["appended_into"], psx)

    def test_resumed_job_with_every_season_finished_still_gets_its_references(self):
        args = _args(own_project_per_job=True, reference_list=rs.check_references(self.refs),
                     ids=self.READABLE_ID)
        with mock.patch.object(run_phase1, "run_step1", side_effect=self.fake_step1):
            with mock.patch.object(run_phase1.subprocess, "run", return_value=types.SimpleNamespace(returncode=9)):
                with self.assertRaises(SystemExit):
                    self.run_with_plain(args)
        self.assertEqual(registry_client.row(self.READABLE_ID)["step1_status"], "complete")
        self.calls = []
        self.run_with(args)
        self.assertEqual(len(self.calls), 1, "the second run appends the references, with no step 1")
        doc = fake.Document()
        doc.open(registry_client.row(self.READABLE_ID)["psx_file"], read_only=True)
        self.assertEqual(len(doc.chunks), 3)

    def run_with_plain(self, args):
        """run_tcrmp_mode with every subprocess already patched by the caller."""
        return self._run(args)

    def test_switch_off_runs_no_reference_step_and_writes_no_record(self):
        self.run_with(_args())
        self.assertEqual(self.calls, [])
        record = yaml.safe_load((self.run_dir / "analysis_params.yaml").read_text(encoding="utf-8"))
        self.assertNotIn("reference_seasons", record)
        self.assertNotIn(OWN_KEY, params_text(Path(registry_client.row(self.READABLE_ID)["processing_location"])))

    def test_failed_reference_step_stops_the_run_with_its_reason(self):
        bad = [dict(self.refs[0], place="not_a_finished_place")]
        with self.assertRaises(SystemExit) as stop:
            self.run_with(_args(own_project_per_job=True, reference_list=bad))
        self.assertEqual(stop.exception.code, 1)
        self.assertEqual(self.calls, [], "a reference whose place is not a finished place never reaches Metashape")

    def test_reference_step_refused_when_metashape_reports_failure(self):
        out = io.StringIO()
        with mock.patch.object(run_phase1.subprocess, "run",
                               return_value=types.SimpleNamespace(returncode=rs.EXIT_FAILED)), \
                mock.patch.object(run_phase1.os, "statvfs", return_value=_statvfs_result(10000)), \
                redirect_stdout(out), self.assertRaises(SystemExit) as stop:
            run_phase1.run_tcrmp_mode(_args(own_project_per_job=True,
                                            reference_list=rs.check_references(self.refs)), "/fake/metashape")
        self.assertEqual(stop.exception.code, 1)
        self.assertIn("reference step", out.getvalue())


class ReferenceStepGuardTests(unittest.TestCase):
    """_run_reference_step: a held lock, and an exit 0 whose report says the step failed."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="v1_refstep_"))
        self.addCleanup(shutil.rmtree, self.folder, True)
        (self.folder / "reports").mkdir()

    def test_held_lock_refuses_before_metashape(self):
        holder = run_phase1.acquire_processing_lock(self.folder)
        self.addCleanup(run_phase1.release_processing_lock, holder)
        with mock.patch.object(run_phase1.subprocess, "run") as started:
            with self.assertRaisesRegex(RuntimeError, "holds the lock"):
                run_phase1._run_reference_step(self.folder, str(self.folder / "MRS_T1_2025_2025.psx"), [],
                                               "/fake/metashape", "MRS_T1")
        started.assert_not_called()

    def test_exit_zero_with_a_failed_report_stops(self):
        def fake_run(cmd, **kw):
            Path(cmd[cmd.index("--report") + 1]).write_text('{"ok": false, "error": "refused: x"}', encoding="utf-8")
            return types.SimpleNamespace(returncode=0)
        with mock.patch.object(run_phase1.subprocess, "run", side_effect=fake_run):
            with self.assertRaisesRegex(RuntimeError, "refused: x"):
                run_phase1._run_reference_step(self.folder, str(self.folder / "MRS_T1_2025_2025.psx"), [],
                                               "/fake/metashape", "MRS_T1")
        (self.folder / "reports" / "MRS_T1_reference_seasons.json").write_text('{"ok": true}', encoding="utf-8")
        with mock.patch.object(run_phase1.subprocess, "run", return_value=types.SimpleNamespace(returncode=0)):
            with self.assertRaisesRegex(RuntimeError, "no readable report"):
                run_phase1._run_reference_step(self.folder, str(self.folder / "MRS_T1_2025_2025.psx"), [],
                                               "/fake/metashape", "MRS_T1")


class InspectReferenceTests(unittest.TestCase):
    """inspect_psx reports reference chunks apart, and a project without one exactly as before."""

    def inspect(self, chunks):
        """inspect_psx of a fixture project holding `chunks`."""
        import inspect_psx
        docs = {"/p/MRS_T1_2025_2025.psx": inspect_psx.FakeDocument.from_spec({"chunks": chunks})}
        return inspect_psx.inspect_psx("/p/MRS_T1_2025_2025.psx", docs.__getitem__, lambda: {}, 0.002, 0.75, "fake")

    def test_reference_chunks_reported_apart(self):
        own = {"label": "MRS_T1_2025ann", "cameras": 3, "faces": 10, "textures": 1}
        ref = {"label": "MRS_T1_2024ann reference", "cameras": 3, "model": False, "role": "reference"}
        document = self.inspect([own, ref])
        self.assertEqual([c["label"] for c in document["chunks"]], ["MRS_T1_2025ann"])
        self.assertEqual([c["label"] for c in document["reference_chunks"]], ["MRS_T1_2024ann reference"])
        self.assertNotIn("reference_chunks", self.inspect([own]))


class RoleRuleDriftTests(unittest.TestCase):
    """step1.py and inspect_psx.py carry the reference role as constants; they must match the shared season calls."""

    def test_role_constants_match_psx_seasons(self):
        import inspect_psx
        ps = rs._psx_seasons()
        step1_text = Path(SRC, "step1.py").read_text(encoding="utf-8")
        self.assertIn(f'CHUNK_ROLE_KEY = "{ps.ROLE_KEY}"', step1_text)
        self.assertIn(f'REFERENCE_ROLE = "{ps.REFERENCE_ROLE}"', step1_text)
        self.assertEqual((inspect_psx.ROLE_KEY, inspect_psx.REFERENCE_ROLE), (ps.ROLE_KEY, ps.REFERENCE_ROLE))
        self.assertEqual(rs.SHORT_ID_PATTERN.pattern, ps.SHORT_ID_PATTERN.pattern)


class ReferenceFlagTests(unittest.TestCase):
    """The two command-line flags: shape checked before any work, references only with a project of its own."""

    def parse(self, argv):
        """build_parser plus finalize_args; returns (args or None, exit code)."""
        parser = run_phase1.build_parser()
        try:
            with redirect_stdout(io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                args = parser.parse_args(argv)
                run_phase1.finalize_args(parser, args)
        except SystemExit as exc:
            return None, exc.code
        return args, 0

    def test_defaults_are_off(self):
        args, code = self.parse([])
        self.assertEqual(code, 0)
        self.assertFalse(args.own_project_per_job)
        self.assertEqual(args.reference_list, [])

    def test_references_need_a_project_of_its_own(self):
        text = json.dumps([{"short_id": "MRS_T1_2024ann", "copy_id": "c", "psx": "/r/MRS_T1_2024ann.psx",
                            "place": "archivea_test"}])
        self.assertEqual(self.parse(["--reference-projects", text])[1], 2)
        args, code = self.parse(["--own-project-per-job", "--reference-projects", text])
        self.assertEqual(code, 0)
        self.assertEqual(args.reference_list[0]["short_id"], "MRS_T1_2024ann")
        self.assertEqual(self.parse(["--own-project-per-job", "--reference-projects", "[{"])[1], 2)


if __name__ == "__main__":
    unittest.main()

"""
Module:  tests/test_reference_seasons.py
Purpose: The reference step (src/reference_seasons.py) against the fake
         Metashape (tests/fake_metashape_references.py): references appended
         oldest first, labelled and marked the way Start manual edit reads
         them, relinked to frames/<short id>/ beside the project, stripped of
         every dense part, refused for a duplicate short id or a label that
         is not its short id, and recognised by Start manual edit's own role
         reader as references while every season of the job stays its own.
Inputs:  throwaway projects in a temporary folder; Start manual edit's role
         readers, loaded read only by path from its clone when it is on this
         machine.
Outputs: unittest results. No Metashape, no licence, no card.

Run from github_repo: python3 tests/test_reference_seasons.py
"""
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SRC = os.path.join(REPO, "src")
VICARIUS_ROOT = os.environ.get("VICARIUS_ROOT", "/mnt/rip/vicarius_drive/vicarius")
for path in (HERE, SRC):
    if path not in sys.path:
        sys.path.insert(0, path)

import fake_metashape_references as fake  # noqa: E402
import reference_seasons as rs  # noqa: E402

MANUAL_EDIT = os.path.join(VICARIUS_ROOT, "modules", "manual_edit", "github_repo", "manualedit")
OWN = "SCP_T2_2025ann"
OLDER, NEWER = "SCP_T2_2024ann", "SCP_T2_2025_pbl"


def load_by_path(name, path):
    """Import one file by path without writing bytecode beside it (the clone is read only to this test)."""
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ReferenceStepTests(unittest.TestCase):
    """append_references on a job project with one own season and two finished seasons fetched."""

    def setUp(self):
        fake.reset()
        self.root = tempfile.mkdtemp(prefix="v1_refs_")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.project_dir = os.path.join(self.root, "voyager1", "batch", "SCP_T2", "SCP_T2_3D")
        os.makedirs(os.path.join(self.project_dir, "frames", OWN))
        self.psx = fake.make_project(os.path.join(self.project_dir, "SCP_T2_2025_2025.psx"),
                                     [{"label": OWN, "frames": os.path.join(self.project_dir, "frames", OWN)}])
        self.refs = [self.fetched(NEWER, "c-newer"), self.fetched(OLDER, "c-older")]   # newest first on purpose

    def fetched(self, short_id, copy_id, label=None, chunks=1, meta=None):
        """A fetched finished season project under references/<short id>/, without frames."""
        folder = os.path.join(self.root, "voyager1", "batch", "SCP_T2", "references", short_id)
        os.makedirs(folder, exist_ok=True)
        specs = [{"label": label or short_id, "frames": "/volume93/finished/" + short_id + "/frames/" + short_id,
                  "meta": meta}] + [{"label": "extra %d" % i} for i in range(chunks - 1)]
        psx = fake.make_project(os.path.join(folder, short_id + ".psx"), specs)
        return {"short_id": short_id, "copy_id": copy_id, "psx": psx, "place": "archivea_test"}

    def reopen(self):
        """The saved job project, read only."""
        doc = fake.Document()
        doc.open(self.psx, read_only=True)
        return doc

    def test_references_appended_oldest_first(self):
        report = rs.append_references(self.psx, self.refs, metashape=fake)
        labels = [chunk.label for chunk in self.reopen().chunks]
        self.assertEqual(labels, [OWN, OLDER + " reference", NEWER + " reference"])
        self.assertEqual([entry["short_id"] for entry in report["appended"]], [OLDER, NEWER])
        appends = [call[1] for call in fake.CALLS if call[0] == "append"]
        self.assertEqual([os.path.basename(path) for path in appends], [OLDER + ".psx", NEWER + ".psx"])

    def test_reference_labels_and_meta(self):
        rs.append_references(self.psx, self.refs, metashape=fake)
        chunks = {chunk.label: chunk for chunk in self.reopen().chunks}
        for short_id, copy_id in ((OLDER, "c-older"), (NEWER, "c-newer")):
            meta = chunks[short_id + " reference"].meta
            self.assertEqual(meta["vicarius_role"], "reference")
            self.assertEqual(meta["vicarius_reference_of"], copy_id)
        self.assertEqual(chunks[OWN].meta.keys(), [])

    def test_relink_pass_runs(self):
        report = rs.append_references(self.psx, self.refs, metashape=fake)
        for chunk in self.reopen().chunks:
            if chunk.label == OWN:
                continue
            short_id = chunk.label.split(" ")[0]
            for camera in chunk.cameras:
                self.assertEqual(os.path.dirname(camera.photo.path),
                                 os.path.join(self.project_dir, "frames", short_id))
        self.assertEqual([entry["relinked"] for entry in report["appended"]], [3, 3])
        self.assertFalse(os.path.exists(os.path.join(self.project_dir, "frames", OLDER)),
                         "the relink names the frames folder; it never copies a frame")

    def test_reference_keeps_cameras_tie_points_markers_and_transform_only(self):
        rich = self.fetched(OLDER, "c-older")
        doc = fake.Document()
        doc.open(rich["psx"])
        doc.chunks[0].depth_maps_sets = [fake.Part("depth_maps", 50)]
        doc.chunks[0].orthomosaics = [fake.Part("orthomosaic", 50)]
        doc.save()
        report = rs.append_references(self.psx, [rich], metashape=fake)
        chunk = [c for c in self.reopen().chunks if c.label == OLDER + " reference"][0]
        self.assertIsNotNone(chunk.tie_points)
        self.assertEqual((len(chunk.cameras), len(chunk.markers), len(chunk.scalebars)), (3, 4, 2))
        self.assertIsNotNone(chunk.transform.matrix)
        for name in rs.DENSE_PARTS:
            self.assertEqual(getattr(chunk, name), [], name)
        self.assertEqual(report["appended"][0]["removed"],
                         ["depth_maps_sets", "models", "elevations", "orthomosaics"])

    def test_one_reference_adds_its_tie_points_and_chunk_root_only(self):
        before = fake.project_bytes(self.psx)
        rs.append_references(self.psx, [self.refs[1]], metashape=fake)
        added = fake.project_bytes(self.psx) - before
        data = fake.DEFAULT_BYTES["tie_points"] + fake.DEFAULT_BYTES["chunk_root"]
        full = data + fake.DEFAULT_BYTES["models"] + fake.DEFAULT_BYTES["elevations"]
        self.assertGreaterEqual(added, data)
        self.assertLess(added, data + 2048, "only the project file's text grows beside the tie points")
        self.assertLess(added, full // 10)
        print(f"\n  fake: one reference adds {added} bytes (tie points {fake.DEFAULT_BYTES['tie_points']}, "
              f"chunk root {fake.DEFAULT_BYTES['chunk_root']}); kept whole it would add about {full}")

    def test_duplicate_short_id_refused(self):
        twice = [self.refs[1], dict(self.refs[1], copy_id="c-other")]
        with self.assertRaisesRegex(rs.ReferenceSeasonError, "named twice"):
            rs.append_references(self.psx, twice, metashape=fake)
        own = self.fetched(OWN, "c-own")
        with self.assertRaisesRegex(rs.ReferenceSeasonError, "season of its own"):
            rs.append_references(self.psx, [own], metashape=fake)
        rs.append_references(self.psx, [self.refs[1]], metashape=fake)
        with self.assertRaisesRegex(rs.ReferenceSeasonError, "from copy 'c-older'"):
            rs.append_references(self.psx, [dict(self.refs[1], copy_id="c-other")], metashape=fake)
        self.assertEqual([c.label for c in self.reopen().chunks], [OWN, OLDER + " reference"])

    def test_same_reference_again_is_left_as_it_is(self):
        rs.append_references(self.psx, self.refs, metashape=fake)
        fake.reset()
        report = rs.append_references(self.psx, self.refs, metashape=fake)
        self.assertEqual(report["already"], [OLDER, NEWER])
        self.assertEqual(report["appended"], [])
        self.assertFalse([call for call in fake.CALLS if call[0] in ("append", "save")])

    def test_label_that_is_not_its_short_id_refused(self):
        wrong = self.fetched(OLDER, "c-older", label="Chunk 1")
        with self.assertRaisesRegex(rs.ReferenceSeasonError, "not its short id"):
            rs.append_references(self.psx, [wrong], metashape=fake)
        self.assertEqual([c.label for c in self.reopen().chunks], [OWN], "nothing is saved after a refusal")

    def test_reference_of_another_transect_or_two_chunks_refused(self):
        other = self.fetched("SCP_T3_2024ann", "c-3")
        with self.assertRaisesRegex(rs.ReferenceSeasonError, "another transect"):
            rs.append_references(self.psx, [other], metashape=fake)
        double = self.fetched(OLDER, "c-older", chunks=2)
        with self.assertRaisesRegex(rs.ReferenceSeasonError, "holds 2 chunks"):
            rs.append_references(self.psx, [double], metashape=fake)
        marked = self.fetched(NEWER, "c-newer", meta={"vicarius_role": "reference"})
        with self.assertRaisesRegex(rs.ReferenceSeasonError, "itself a reference"):
            rs.append_references(self.psx, [marked], metashape=fake)

    def test_hostile_reference_lists_refused(self):
        for value, words in ((None, "must be a list"), ([1], "must be an object"),
                             ([dict(self.refs[0], extra="x")], "unknown keys"),
                             ([dict(self.refs[0], short_id="SCP_T2_25ann")], "not a season short id"),
                             ([dict(self.refs[0], psx="relative.psx")], "absolute path"),
                             ([dict(self.refs[0], psx="/x/" + OLDER + ".psx")], "absolute path"),
                             ([dict(self.refs[0], place="Archive A")], "not a place name"),
                             ([dict(self.refs[0], copy_id="c\n1")], "one line of text"),
                             ([self.refs[0], self.refs[1], self.fetched("SCP_T2_2023ann", "c-3")], "at most 2")):
            with self.subTest(words=words):
                with self.assertRaisesRegex(rs.ReferenceSeasonError, words):
                    rs.check_references(value)
        with self.assertRaisesRegex(rs.ReferenceSeasonError, "not readable JSON"):
            rs.parse_reference_projects("[{")
        with self.assertRaisesRegex(rs.ReferenceSeasonError, "does not exist"):
            rs.append_references(self.psx, [dict(self.refs[1], psx=os.path.join(self.root, OLDER + ".psx"))],
                                 metashape=fake)

    def test_main_writes_a_report_and_exits_one_on_refusal(self):
        listing = os.path.join(self.root, "refs.json")
        report_path = os.path.join(self.root, "report.json")
        with open(listing, "w", encoding="utf-8") as fh:
            json.dump(self.refs, fh)
        self.assertEqual(rs.main(["--psx", self.psx, "--references", listing, "--report", report_path],
                                 metashape=fake), rs.EXIT_OK)
        with open(report_path, encoding="utf-8") as fh:
            self.assertTrue(json.load(fh)["ok"])
        self.assertEqual(fake.app.gpu_mask, 0)
        with open(listing, "w", encoding="utf-8") as fh:
            json.dump([dict(self.refs[0], copy_id="c-changed")], fh)
        self.assertEqual(rs.main(["--psx", self.psx, "--references", listing, "--report", report_path],
                                 metashape=fake), rs.EXIT_FAILED)
        with open(report_path, encoding="utf-8") as fh:
            self.assertIn("from copy 'c-newer'", json.load(fh)["error"])
        self.assertEqual(rs.main(["--psx", "relative.psx", "--references", listing, "--report", report_path],
                                 metashape=fake), rs.EXIT_USAGE)


@unittest.skipUnless(os.path.isdir(MANUAL_EDIT), "Start manual edit's clone is not on this machine: " + MANUAL_EDIT)
class ManualEditRecognitionTests(unittest.TestCase):
    """Start manual edit's own readers take every appended reference for a reference and no season of the job."""

    def test_manual_edit_recognises_every_reference_and_no_own_season(self):
        step = ReferenceStepTests("test_relink_pass_runs")
        step.setUp()
        self.addCleanup(shutil.rmtree, step.root, True)
        own_two = fake.make_project(os.path.join(step.project_dir, "SCP_T2_2025_2026.psx"),
                                    [{"label": OWN}, {"label": "SCP_T2_2026_pbl"}])
        rs.append_references(own_two, step.refs, metashape=fake)
        report_script = load_by_path("me_project_report", os.path.join(MANUAL_EDIT, "scripts", "project_report.py"))
        chunks_mod = load_by_path("me_reference_chunks", os.path.join(MANUAL_EDIT, "reference_chunks.py"))
        align = load_by_path("me_align_chunks", os.path.join(MANUAL_EDIT, "scripts", "align_chunks.py"))
        doc = fake.Document()
        doc.open(own_two, read_only=True)
        report = {"chunks": [dict({"label": c.label}, **report_script.role_facts(c)) for c in doc.chunks]}
        own = chunks_mod.own_report(report)
        self.assertEqual([c["label"] for c in own["chunks"]], [OWN, "SCP_T2_2026_pbl"])
        self.assertEqual(own["reference_chunks"], [OLDER + " reference", NEWER + " reference"])
        self.assertEqual([chunks_mod.is_reference(c) for c in report["chunks"]], [False, False, True, True])
        self.assertEqual([align.reference_season_key(label) for label in own["reference_chunks"]],
                         [(2024, 1), (2025, 0)])


if __name__ == "__main__":
    unittest.main()

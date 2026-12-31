"""
Module:  tests/test_continuation_check.py
Purpose: A continuation adds one missing time point to a project whose other
         time points are already built, and never rebuilds, renames or
         removes a built chunk. These tests hold Voyager 1 to that:
         src/continuation.py refuses, before the project is touched, when the
         saved chunk list differs from --expect-chunks in any way, when the
         project is open elsewhere, when the before record (the manifest the
         driver writes) does not match the files, and for every hostile shape
         of project, path and record named in the recovery design
         (.superpowers/sdd/2026-12-31-reset-sequel/reports/v05_t2_recovery_design.md,
         R14 to R19, R23, R24); the launcher, step 1 and the folder
         preparation follow it.
Inputs:  throwaway projects in Metashape 2.2's zip and XML layout, made with
         zipfile; a made-up registry; a stand-in for Metashape.
Outputs: unittest results. Nothing starts Metashape, a graphics card, ffmpeg
         or the storage server.

Run from github_repo:  python3 tests/test_continuation_check.py
"""
import argparse
import ast
import contextlib
import csv
import fcntl
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SRC = os.path.join(REPO, "src")
for _path in (HERE, SRC):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import time_point_result as tpr  # noqa: E402

try:
    import continuation  # noqa: E402
except ImportError:  # red before the module exists: every test that needs it fails on its own
    continuation = None

BUILT = ("BTY_T2_2023ann", "BTY_T2_2024ann", "BTY_T2_2025_pbl")
GAP = "BTY_T2_2024_pbl"
STEM = "BTY_T2_2023_2025"
HOLD = "batch_20261231-090000/turn001"
# A continuation is sent only by the driver, which marks the runs it starts with VOYAGER1_STARTED_BY=driver; every
# test here stands in for such a run (tests/test_cli_contract.py proves the refusal of any other).
DRIVER_RUN = mock.patch.dict(os.environ, {"VOYAGER1_STARTED_BY": "driver"})


def setUpModule():
    """Every test of this file runs as a run the driver started."""
    DRIVER_RUN.start()


def tearDownModule():
    """The environment as it was."""
    DRIVER_RUN.stop()
OTHER_HOLD = "batch_20261231-080000/turn002"
COPY = "C20261229-203909-1"
STAMP_FOLDER = "continuation_20261231-090000"
SERVER_FORM = "nas.example:/volume1/models3d/BTY_T2/BTY_T2_3D"
PARAMS_TEXT = "processing:\n  tcrmp: true\n  max_chunks_per_psx: 4\n"
PSX_TEXT = ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<document version="1.2.0" path="{projectname}.files/project.zip"/>\n')
BIG_DOC_BYTES = 8 * 1024 * 1024 + 1


# --- a project in Metashape's layout -----------------------------------------


def write_zip(path: Path, text: str) -> None:
    """A zip holding one doc.xml with `text`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("doc.xml", text)


def index_doc(chunks, next_id=None) -> str:
    """project.zip's doc.xml over [(key, path)]."""
    keys = [key for key, _path in chunks]
    following = next_id if next_id is not None else (max(keys) + 1 if keys else 0)
    body = "".join(f'<chunk id="{key}" path="{path}"/>' for key, path in chunks)
    return (f'<?xml version="1.0"?><document version="1.2.0"><chunks next_id="{following}" active_id="0">'
            f'{body}</chunks><meta><property name="Project/AbsolutePaths" value="false"/></meta></document>')


def chunk_doc(label: str, cameras: int = 2) -> str:
    """A chunk's doc.xml: its label, its photos and one frame."""
    shots = "".join(f'<camera id="{n}" sensor_id="0" label="f{n}"/>' for n in range(cameras))
    return (f'<?xml version="1.0"?><chunk label="{label}" enabled="true" version="1.2.0">'
            f'<cameras next_id="{cameras}">{shots}</cameras>'
            f'<frames next_id="1"><frame id="0" path="0/frame.zip"/></frames></chunk>')


def frame_doc(label: str, model: bool = True) -> str:
    """A frame's doc.xml: where each photo is, and the model."""
    shots = "".join(f'<camera camera_id="{n}"><photo path="../../../frames/{label}/f{n}.tiff"/></camera>'
                    for n in range(2))
    built = '<model id="0" path="model/model.zip"/>' if model else ""
    return f'<?xml version="1.0"?><frame version="1.2.0"><cameras>{shots}</cameras>{built}</frame>'


def add_chunk(files: Path, key: int, label: str) -> None:
    """The files of one built chunk under <stem>.files/<key>/."""
    write_zip(files / str(key) / "chunk.zip", chunk_doc(label))
    write_zip(files / str(key) / "0" / "frame.zip", frame_doc(label))
    model = files / str(key) / "0" / "model" / "model.zip"
    model.parent.mkdir(parents=True, exist_ok=True)
    model.write_bytes(f"model of {label}".encode())


def build_project(root, labels=BUILT, stem=STEM, transect="BTY_T2") -> Path:
    """<root>/<transect>/<transect>_3D/<stem>.psx with a built chunk per label, frames, records and the small files."""
    folder = Path(root) / transect / f"{transect}_3D"
    files = folder / f"{stem}.files"
    files.mkdir(parents=True)
    psx = folder / f"{stem}.psx"
    psx.write_text(PSX_TEXT)
    for key, label in enumerate(labels):
        add_chunk(files, key, label)
        frames = folder / "frames" / label
        frames.mkdir(parents=True, exist_ok=True)
        for n in range(2):
            (frames / f"f{n}.tiff").write_bytes(b"II*\x00" + label.encode())
        (frames.parent / f"{label}.frame_record.json").write_text(json.dumps({"id": label}))
        (folder / "reports").mkdir(exist_ok=True)
        (folder / "reports" / f"{label}_step1.pdf").write_bytes(b"%PDF " + label.encode())
    write_zip(files / "project.zip", index_doc([(key, f"{key}/chunk.zip") for key in range(len(labels))]))
    (folder / "status.csv").write_text("readable_id,Step 1 complete\n" + "".join(f"{l},True\n" for l in labels))
    (folder / "analysis_params.yaml").write_text(PARAMS_TEXT)
    (folder / ".processing.lock").write_text("pid=1 step=step1\n")
    (folder / ".venv" / "bin").mkdir(parents=True)
    (folder / ".venv" / "bin" / "python").write_text("")
    (folder / "console").mkdir()
    (folder / "console" / "step1_20261229_133247.log").write_text("built\n")
    return psx


def listing(folder: Path) -> dict:
    """{relative path: (kind, size, mtime_ns, sha256 or link target)} of every file and link under `folder`."""
    found = {}
    for path in sorted(Path(folder).rglob("*")):
        rel = path.relative_to(folder).as_posix()
        stat = path.lstat()
        if path.is_symlink():
            found[rel] = ("link", 0, stat.st_mtime_ns, os.readlink(path))
        elif path.is_file():
            found[rel] = ("file", stat.st_size, stat.st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())
    return found


SAVED_FOLDER = "saved"


def saved_files(stem=STEM) -> tuple:
    """The four files a build rewrites, whose copies the driver keeps in <record>/saved/ (the way back)."""
    return (f"{stem}.psx", f"{stem}.files/project.zip", "status.csv", "analysis_params.yaml")


def write_manifest(psx, labels=BUILT, root=None, complete=True, record=None, chunks=None, edit=None,
                   saved=True) -> Path:
    """The before record the driver writes, format 1, under <transect>/record/<stamp>/before_manifest.json,
    with the saved copies of the four files a build rewrites in <stamp>/saved/ unless saved is False."""
    psx = Path(psx)
    folder = psx.parent
    record = Path(record) if record else folder.parent / "record" / STAMP_FOLDER
    record.mkdir(parents=True, exist_ok=True)
    files = []
    for rel, (kind, size, mtime_ns, digest) in listing(folder).items():
        if kind == "link":
            files.append({"path": rel, "size": 0, "mtime_ns": mtime_ns, "sha256": "", "kind": "link",
                          "target": digest})
        else:
            files.append({"path": rel, "size": size, "mtime_ns": mtime_ns, "sha256": digest, "kind": "file",
                          "target": None})
    doc = {"format": 1, "root": str(root or folder), "made_at": "2026-12-31T09:00:00-04:00", "complete": complete,
           "files": files,
           "chunks": chunks if chunks is not None else [{"key": k, "label": l, "path": f"{k}/chunk.zip"}
                                                        for k, l in enumerate(labels)],
           "photo_paths": {}}
    if edit:
        edit(doc)
    path = record / "before_manifest.json"
    path.write_text(json.dumps(doc))
    if saved:
        for rel in saved_files(psx.stem):
            target = record / SAVED_FOLDER / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((folder / rel).read_bytes())
    return path


def a_continuation(psx, manifest, expect=BUILT, new_ids=(GAP,), hold_id=HOLD):
    """The continuation the launcher would build from its flags."""
    return continuation.Continuation(psx=str(psx), expect=tuple(expect), new_ids=tuple(new_ids),
                                     manifest=str(manifest), hold_id=hold_id)


def held_registry(missing=(), other=()):
    """(rows, facts) of BTY_T2 as the registry gives them, every row held by HOLD except those named."""
    ids = BUILT + (GAP,)
    rows = [{"readable_id": i, "site": "BTY", "transect": "T2"} for i in ids]
    facts = {}
    for i in ids:
        if i in missing:
            continue
        held = OTHER_HOLD if i in other else HOLD
        facts[i] = {"continuation": {"held_by": {"value": held}, "copy": {"value": COPY}}}
    return rows, facts


class _Project(unittest.TestCase):
    """One fresh project per test, in a folder without links."""

    def setUp(self):
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="continuation_")))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.psx = build_project(self.root)
        self.folder = self.psx.parent
        self.files = self.psx.with_suffix(".files")
        self.frames = self.folder / "frames"
        self.empty_proc = self.root / "proc"
        self.empty_proc.mkdir()

    def check(self, c=None, cap=4, manifest=None, proc_root=None):
        """check_continuation on this project, the before record taken now unless one is given."""
        if c is None:
            c = a_continuation(self.psx, manifest or write_manifest(self.psx))
        return continuation.check_continuation(c, cap=cap, frames_dir=str(self.frames),
                                               proc_root=str(proc_root or self.empty_proc))

    def refused(self, words, **kw):
        """check() raises ContinuationRefused naming `words`, as one sentence, and changes nothing."""
        manifest = kw.pop("manifest", None)
        if kw.get("c") is None:
            kw["c"] = a_continuation(self.psx, manifest or write_manifest(self.psx))
        before = listing(self.root)
        with self.assertRaises(continuation.ContinuationRefused) as caught:
            self.check(**kw)
        sentence = str(caught.exception)
        self.assertIn(words, sentence)
        self.assertTrue(sentence.endswith("."), sentence)
        self.assertNotIn("\n", sentence)
        self.assertEqual(listing(self.root), before, "a refusal changed a file")
        return sentence


# --- R14: the three expected chunks are accepted -----------------------------


class AcceptTests(_Project):
    def test_check_continuation_accepts_the_three_expected_chunks(self):
        manifest = write_manifest(self.psx)
        before = listing(self.root)
        self.assertIsNone(self.check(manifest=manifest))
        self.assertEqual(listing(self.root), before)

    def test_what_a_build_may_change_or_add_is_accepted_on_a_resume(self):
        manifest = write_manifest(self.psx)
        (self.folder / "status.csv").write_text("changed by step 0\n")
        (self.folder / "analysis_params.yaml").write_text(PARAMS_TEXT + "# force_rerun false\n")
        (self.folder / ".processing.lock").write_text("pid=2 step=prepare+step0\n")
        (self.frames / GAP).mkdir()
        (self.frames / GAP / "f0.tiff").write_bytes(b"new")
        (self.frames / f"{GAP}.frame_record.json").write_text("{}")
        (self.folder / "console" / "step0_20261231_091500.log").write_text("new\n")
        (self.folder / "results").mkdir()
        (self.folder / "results" / f"{GAP}.json").write_text("{}")
        (self.folder / "results" / f"{GAP}.gap_fill.json").write_text("{}")
        self.assertIsNone(self.check(manifest=manifest))

    def test_the_new_chunk_folder_may_hold_files_only_under_the_next_key(self):
        manifest = write_manifest(self.psx)
        (self.files / "3").mkdir()
        (self.files / "3" / "chunk.zip").write_bytes(b"partial")
        self.assertIsNone(self.check(manifest=manifest))
        (self.files / "4").mkdir()
        (self.files / "4" / "chunk.zip").write_bytes(b"stray")
        self.refused(f"{STEM}.files/4/chunk.zip is new", manifest=manifest)


# --- R15 and the data rule: every refusal, before the project is touched -----


class ChunkListRefusalTests(_Project):
    """The saved chunk list differs from --expect-chunks in any way."""

    def test_a_chunk_relabelled_is_named(self):
        expect = ("BTY_T2_2023ann", "BTY_T2_2024ann", "BTY_T2_2025ann")
        manifest = write_manifest(self.psx, labels=expect)
        sentence = self.refused("the chunk with key 2 is labelled BTY_T2_2025_pbl where BTY_T2_2025ann is expected",
                                c=a_continuation(self.psx, manifest, expect=expect), manifest=manifest)
        self.assertIn(str(self.psx), sentence)

    def test_a_missing_chunk_is_named(self):
        expect = BUILT + ("BTY_T2_2026ann",)
        manifest = write_manifest(self.psx, labels=expect)
        self.refused("BTY_T2_2026ann is expected and is not in the project",
                     c=a_continuation(self.psx, manifest, expect=expect, new_ids=("BTY_T2_2024_pbl",)),
                     manifest=manifest, cap=5)

    def test_an_extra_chunk_is_named(self):
        shutil.rmtree(self.root / "BTY_T2")
        self.psx = build_project(self.root, labels=BUILT + ("BTY_T2_2025ann",))
        expect = BUILT
        self.refused("BTY_T2_2025ann is in the project and is not expected",
                     c=a_continuation(self.psx, write_manifest(self.psx), expect=expect), cap=5)

    def test_reordered_chunks_are_named(self):
        expect = ("BTY_T2_2024ann", "BTY_T2_2023ann", "BTY_T2_2025_pbl")
        manifest = write_manifest(self.psx, labels=expect)
        self.refused("holds the same chunks in another order (BTY_T2_2023ann, BTY_T2_2024ann, BTY_T2_2025_pbl)",
                     c=a_continuation(self.psx, manifest, expect=expect), manifest=manifest)

    def test_the_gap_already_a_chunk_is_refused(self):
        shutil.rmtree(self.root / "BTY_T2")
        self.psx = build_project(self.root, labels=BUILT + (GAP,))
        self.refused(f"{GAP} is already a chunk of the project",
                     c=a_continuation(self.psx, write_manifest(self.psx)), cap=5)

    def test_the_cap_reached_is_refused(self):
        self.refused("holds 3 chunks, and its limit of 3 chunks leaves no room for BTY_T2_2024_pbl", cap=3)

    def test_duplicate_labels_are_refused(self):
        shutil.rmtree(self.root / "BTY_T2")
        self.psx = build_project(self.root, labels=("BTY_T2_2023ann", "BTY_T2_2024ann", "BTY_T2_2024ann"))
        self.refused("two chunks carry the label BTY_T2_2024ann",
                     c=a_continuation(self.psx, write_manifest(self.psx)))

    def test_two_missing_time_points_where_one_is_expected_are_refused(self):
        manifest = write_manifest(self.psx)
        self.refused("A continuation adds exactly one time point, and 2 were asked for (BTY_T2_2024_pbl, "
                     "BTY_T2_2026ann)",
                     c=a_continuation(self.psx, manifest, new_ids=(GAP, "BTY_T2_2026ann")), manifest=manifest)

    def test_a_gap_of_another_transect_is_refused(self):
        manifest = write_manifest(self.psx)
        self.refused("MRS_T1_2024_pbl is not a time point of BTY_T2",
                     c=a_continuation(self.psx, manifest, new_ids=("MRS_T1_2024_pbl",)), manifest=manifest)

    def test_expected_chunks_of_another_transect_are_refused(self):
        expect = ("BTY_T2_2023ann", "MRS_T1_2024ann", "BTY_T2_2025_pbl")
        manifest = write_manifest(self.psx, labels=expect)
        self.refused("MRS_T1_2024ann is not a time point of BTY_T2",
                     c=a_continuation(self.psx, manifest, expect=expect), manifest=manifest)

    def test_a_gap_outside_the_year_range_is_refused(self):
        manifest = write_manifest(self.psx)
        self.refused("BTY_T2_2026ann's year 2026 lies outside the project's years 2023 to 2025",
                     c=a_continuation(self.psx, manifest, new_ids=("BTY_T2_2026ann",)), manifest=manifest)

    def test_a_frame_record_missing_is_refused(self):
        (self.frames / "BTY_T2_2024ann.frame_record.json").unlink()
        self.refused("BTY_T2_2024ann has no frame record")


class SavedProjectRefusalTests(_Project):
    """The saved project cannot be read whole: a cut save, an empty chunk, a hostile index."""

    def test_an_unreadable_project_zip_is_refused(self):
        (self.files / "project.zip").write_bytes(b"not a zip")
        self.refused("project.zip could not be read (BadZipFile")

    def test_a_project_zip_cut_in_the_middle_of_a_save_is_refused(self):
        whole = (self.files / "project.zip").read_bytes()
        (self.files / "project.zip").write_bytes(whole[: len(whole) // 2])
        self.refused("project.zip could not be read")

    def test_an_index_naming_a_chunk_whose_file_was_never_written_is_refused(self):
        write_zip(self.files / "project.zip", index_doc([(0, "0/chunk.zip"), (1, "1/chunk.zip"),
                                                         (2, "2/chunk.zip"), (3, "3/chunk.zip")]))
        self.refused("3/chunk.zip could not be read", cap=5)

    def test_an_empty_project_file_is_refused(self):
        self.psx.write_text("")
        self.refused("is not a Metashape project file")

    def test_a_doc_xml_over_8_mb_is_refused(self):
        write_zip(self.files / "project.zip", "<document>" + " " * BIG_DOC_BYTES + "</document>")
        self.refused("too large to be a chunk list")

    def test_an_index_path_out_of_the_project_is_refused(self):
        write_zip(self.files / "project.zip", index_doc([(0, "../../x/chunk.zip")]))
        self.refused("which is not a folder inside the project")

    def test_a_chunk_key_that_is_not_a_number_is_refused(self):
        text = index_doc([(0, "0/chunk.zip"), (1, "1/chunk.zip"), (2, "2/chunk.zip")]).replace('id="2"', 'id="two"')
        write_zip(self.files / "project.zip", text)
        self.refused("names a chunk with the key 'two'")

    def test_a_chunk_with_no_photos_is_refused(self):
        write_zip(self.files / "1" / "chunk.zip", chunk_doc("BTY_T2_2024ann", cameras=0))
        self.refused("The chunk BTY_T2_2024ann (key 1) holds no photos")

    def test_a_chunk_with_no_frame_file_is_refused(self):
        (self.files / "1" / "0" / "frame.zip").unlink()
        self.refused("1/0/frame.zip could not be read")

    def test_a_chunk_with_no_model_is_refused(self):
        write_zip(self.files / "1" / "0" / "frame.zip", frame_doc("BTY_T2_2024ann", model=False))
        self.refused("The chunk BTY_T2_2024ann (key 1) holds no model")

    def test_a_chunk_whose_model_file_is_gone_is_refused(self):
        (self.files / "1" / "0" / "model" / "model.zip").unlink()
        self.refused("its model file 1/0/model/model.zip is not on disk")


class OpenElsewhereRefusalTests(_Project):
    """The project is open in another program."""

    def fake_proc(self, pid: int, cmdline=(), fds=(), name="metashape") -> Path:
        """A process table entry: its command line, its open files and its parent."""
        entry = self.empty_proc / str(pid)
        (entry / "fd").mkdir(parents=True)
        (entry / "cmdline").write_bytes(b"\0".join(part.encode() for part in cmdline) + b"\0")
        (entry / "comm").write_text(name + "\n")
        (entry / "stat").write_text(f"{pid} ({name}) S 1 {pid} {pid} 0\n")
        for n, target in enumerate(fds):
            os.symlink(target, entry / "fd" / str(n))
        return entry

    def test_metashape_s_lock_file_is_refused(self):
        manifest = write_manifest(self.psx)
        (self.files / "lock").write_text("vicar-mainframe/bizon")
        self.refused(f"carries Metashape's lock file {self.files / 'lock'}", manifest=manifest)

    def test_a_process_holding_a_project_file_open_is_refused(self):
        self.fake_proc(4242, cmdline=("/opt/metashape/metashape",), fds=(str(self.files / "project.zip"),))
        self.refused("process 4242 (metashape) holds")

    def test_a_process_naming_the_project_on_its_command_line_is_refused(self):
        self.fake_proc(4343, cmdline=("/opt/metashape/metashape", str(self.psx)))
        self.refused("process 4343 (metashape) was started on it")

    def test_the_processing_lock_held_is_refused(self):
        manifest = write_manifest(self.psx)
        with open(self.folder / ".processing.lock", "r") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            # A second open file description is a second holder, as another process would be.
            self.refused("its processing lock", manifest=manifest)

    def test_our_own_process_is_not_another_program(self):
        own = self.fake_proc(os.getpid(), cmdline=("python3", "run_phase1.py", "--continue-project", str(self.psx)))
        self.assertTrue(own.exists())
        self.assertIsNone(self.check())


class BeforeRecordRefusalTests(_Project):
    """The before record does not match the files, or is not the record of this project."""

    def test_a_hash_that_differs_is_refused(self):
        manifest = write_manifest(self.psx)
        model = self.files / "0" / "0" / "model" / "model.zip"
        stat = model.stat()
        model.write_bytes(model.read_bytes()[:-1] + b"X")
        os.utime(model, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.refused(f"{STEM}.files/0/0/model/model.zip differs from the before record (its SHA-256)",
                     manifest=manifest)

    def test_a_size_that_differs_is_refused(self):
        manifest = write_manifest(self.psx)
        frame = self.frames / "BTY_T2_2023ann" / "f0.tiff"
        before = frame.stat().st_size
        frame.write_bytes(frame.read_bytes() + b"!")
        self.refused(f"frames/BTY_T2_2023ann/f0.tiff differs from the before record (its size: {before} bytes "
                     f"before, {before + 1} now)", manifest=manifest)

    def test_a_file_of_the_record_that_is_gone_is_refused(self):
        manifest = write_manifest(self.psx)
        (self.frames / "BTY_T2_2023ann" / "f1.tiff").unlink()
        self.refused("frames/BTY_T2_2023ann/f1.tiff is in the before record and is missing", manifest=manifest)

    def test_a_new_file_no_build_makes_is_refused(self):
        manifest = write_manifest(self.psx)
        (self.frames / "BTY_T2_2023ann" / "f9.tiff").write_bytes(b"stray")
        self.refused("frames/BTY_T2_2023ann/f9.tiff is new", manifest=manifest)

    def test_a_temporary_file_left_by_a_cut_save_is_refused(self):
        manifest = write_manifest(self.psx)
        (self.files / "project.zip.tmp").write_bytes(b"half")
        self.refused(f"{STEM}.files/project.zip.tmp is new", manifest=manifest)

    def test_a_link_where_the_record_has_a_file_is_refused(self):
        manifest = write_manifest(self.psx)
        report = self.folder / "reports" / "BTY_T2_2023ann_step1.pdf"
        report.unlink()
        os.symlink("/etc/hostname", report)
        self.refused("reports/BTY_T2_2023ann_step1.pdf differs from the before record (a file before, a link now)",
                     manifest=manifest)

    def rewrite_index(self, **kw):
        """project.zip rewritten with the same chunk table, as a program other than this build would."""
        write_zip(self.files / "project.zip", index_doc([(k, f"{k}/chunk.zip") for k in range(3)], **kw))

    def test_an_index_rewritten_with_the_same_chunks_is_refused(self):
        manifest = write_manifest(self.psx)
        text = index_doc([(k, f"{k}/chunk.zip") for k in range(3)]).replace('value="false"', 'value="true"')
        write_zip(self.files / "project.zip", text)
        self.refused(f"{STEM}.files/project.zip differs from the before record", manifest=manifest)

    def test_an_index_naming_another_next_chunk_key_is_refused(self):
        manifest = write_manifest(self.psx)
        self.rewrite_index(next_id=7)
        self.refused(f"{STEM}.files/project.zip differs from the before record", manifest=manifest)

    def test_a_rewritten_project_file_is_refused(self):
        manifest = write_manifest(self.psx)
        self.psx.write_text(PSX_TEXT + "\n")
        self.refused(f"{STEM}.psx differs from the before record", manifest=manifest)

    def test_a_record_with_a_false_fingerprint_for_both_files_metashape_opens_is_refused(self):
        def lie(doc):
            for line in doc["files"]:
                if line["path"] in (f"{STEM}.psx", f"{STEM}.files/project.zip"):
                    line["sha256"], line["size"] = "0" * 64, line["size"] + 1
        manifest = write_manifest(self.psx, edit=lie)
        # The way back is checked first: the saved copies no longer equal such a record.
        self.refused("does not match the before record", manifest=manifest)
        doc = continuation.read_manifest(str(manifest), str(self.folder))
        found = continuation.compare_with_manifest(doc, str(self.folder), stem=STEM, new_key=3, gap_id=GAP)
        self.assertEqual([phrase.split(" (")[0] for phrase in found],
                         [f"{STEM}.files/project.zip differs from the before record",
                          f"{STEM}.psx differs from the before record"])

    def test_only_the_lock_status_and_parameters_may_differ_before_the_build(self):
        self.assertEqual(sorted(continuation.changed_before_build()),
                         [".processing.lock", "analysis_params.yaml", "status.csv"])

    def test_after_the_build_the_project_file_and_its_index_may_differ(self):
        manifest = write_manifest(self.psx)
        self.rewrite_index(next_id=4)
        self.psx.write_text(PSX_TEXT + "\n")
        doc = continuation.read_manifest(str(manifest), str(self.folder))
        self.assertEqual(continuation.compare_with_manifest(doc, str(self.folder), stem=STEM, new_key=3, gap_id=GAP,
                                                            after_build=True), [])
        self.assertEqual(len(continuation.compare_with_manifest(doc, str(self.folder), stem=STEM, new_key=3,
                                                                gap_id=GAP)), 2)

    def test_a_record_that_is_not_complete_is_refused(self):
        self.refused("is not complete", manifest=write_manifest(self.psx, complete=False))

    def test_a_record_of_another_transect_is_refused(self):
        other = build_project(self.root, labels=("MRS_T1_2023ann",), stem="MRS_T1_2023_2023", transect="MRS_T1")
        foreign = write_manifest(other, labels=("MRS_T1_2023ann",))
        record = self.folder.parent / "record" / STAMP_FOLDER
        record.mkdir(parents=True)
        (record / "before_manifest.json").write_bytes(foreign.read_bytes())
        self.refused(f"is the record of {other.parent}, not of {self.folder}",
                     manifest=record / "before_manifest.json")

    def test_a_record_whose_chunk_table_differs_is_refused(self):
        table = [{"key": 0, "label": "BTY_T2_2023ann", "path": "0/chunk.zip"},
                 {"key": 1, "label": "BTY_T2_2025_pbl", "path": "1/chunk.zip"},
                 {"key": 2, "label": "BTY_T2_2024ann", "path": "2/chunk.zip"}]
        self.refused("the before record lists the chunk with key 1 as BTY_T2_2025_pbl at 1/chunk.zip",
                     manifest=write_manifest(self.psx, chunks=table))

    def test_a_record_outside_the_transect_s_record_folder_is_refused(self):
        elsewhere = self.root / "elsewhere"
        self.refused("is not a before record of BTY_T2",
                     manifest=write_manifest(self.psx, record=elsewhere))

    def test_a_record_of_another_format_is_refused(self):
        self.refused("is format 2, and Voyager 1 reads format 1",
                     manifest=write_manifest(self.psx, edit=lambda doc: doc.update(format=2)))

    def test_a_record_that_is_not_json_is_refused(self):
        manifest = write_manifest(self.psx)
        manifest.write_text("{not json")
        self.refused("could not be read as JSON", manifest=manifest)

    def test_a_record_with_a_hostile_path_is_refused(self):
        def hostile(doc):
            doc["files"].append({"path": "../../etc/passwd", "size": 1, "mtime_ns": 1, "sha256": "0" * 64,
                                 "kind": "file", "target": None})
        self.refused("names the file '../../etc/passwd', which is not a plain path inside the project",
                     manifest=write_manifest(self.psx, edit=hostile))

    def test_a_record_that_is_missing_is_refused(self):
        manifest = write_manifest(self.psx)
        manifest.unlink()
        self.refused("could not be read", manifest=manifest)


class WayBackRefusalTests(_Project):
    """The way back after a cut save: the saved copies of the four files a build rewrites, beside the record."""

    def saved(self, manifest, rel):
        return Path(manifest).parent / SAVED_FOLDER / rel

    def test_the_saved_copies_are_named_where_the_design_puts_them(self):
        manifest = write_manifest(self.psx)
        c = a_continuation(self.psx, manifest)
        self.assertEqual(continuation.saved_copies(c), {rel: str(self.saved(manifest, rel)) for rel in saved_files()})

    def test_a_missing_saved_copy_of_the_project_file_is_refused(self):
        manifest = write_manifest(self.psx)
        self.saved(manifest, f"{STEM}.psx").unlink()
        sentence = self.refused("saved copy", manifest=manifest)
        self.assertIn(str(self.saved(manifest, f"{STEM}.psx")), sentence)

    def test_a_saved_copy_of_the_index_that_differs_from_the_record_is_refused(self):
        manifest = write_manifest(self.psx)
        self.saved(manifest, f"{STEM}.files/project.zip").write_bytes(b"not the index")
        sentence = self.refused("saved copy", manifest=manifest)
        self.assertIn("project.zip", sentence)

    def test_a_saved_copy_of_the_same_size_and_other_bytes_is_named_by_its_fingerprint(self):
        manifest = write_manifest(self.psx)
        copy = self.saved(manifest, "status.csv")
        copy.write_bytes(copy.read_bytes()[:-1] + b"X")
        sentence = self.refused("saved copy", manifest=manifest)
        self.assertIn("does not match the before record (its SHA-256), so it is no way back", sentence)

    def test_a_saved_copy_hard_linked_to_the_live_project_file_is_refused(self):
        manifest = write_manifest(self.psx)
        copy = self.saved(manifest, f"{STEM}.psx")
        copy.unlink()
        os.link(self.psx, copy)
        sentence = self.refused("saved copy", manifest=manifest)
        self.assertIn(f"is the project's own {STEM}.psx under a second name (a hard link)", sentence)
        self.assertEqual(sentence.count(". "), 0)

    def test_a_saved_copy_with_a_second_name_elsewhere_is_refused(self):
        manifest = write_manifest(self.psx)
        copy = self.saved(manifest, "status.csv")
        os.link(copy, self.root / "status_elsewhere.csv")
        sentence = self.refused("saved copy", manifest=manifest)
        self.assertIn("has 2 names on its disk (a hard link)", sentence)

    def test_a_saved_copy_that_is_a_link_is_refused(self):
        manifest = write_manifest(self.psx)
        copy = self.saved(manifest, "status.csv")
        copy.unlink()
        os.symlink(self.folder / "status.csv", copy)
        self.refused("saved copy", manifest=manifest)

    def test_a_record_without_any_saved_copy_is_refused(self):
        self.refused("saved copy", manifest=write_manifest(self.psx, saved=False))


class PathRefusalTests(_Project):
    """Relative paths, links and a project outside its processing folder."""

    def test_a_relative_project_path_is_refused(self):
        manifest = write_manifest(self.psx)
        relative = os.path.relpath(self.psx)
        self.refused("is not an absolute path", c=a_continuation(relative, manifest), manifest=manifest)

    def test_a_relative_record_path_is_refused(self):
        manifest = write_manifest(self.psx)
        self.refused("is not an absolute path", c=a_continuation(self.psx, os.path.relpath(manifest)),
                     manifest=manifest)

    def test_a_project_path_through_a_link_is_refused(self):
        manifest = write_manifest(self.psx)
        link = self.root / "BTY_T2_link"
        os.symlink(self.root / "BTY_T2", link)
        through = link / "BTY_T2_3D" / f"{STEM}.psx"
        self.refused(f"passes through the link {link}", c=a_continuation(through, manifest), manifest=manifest)

    def test_a_record_path_through_a_link_is_refused(self):
        manifest = write_manifest(self.psx)
        link = self.root / "record_link"
        os.symlink(manifest.parent, link)
        self.refused(f"passes through the link {link}",
                     c=a_continuation(self.psx, link / "before_manifest.json"), manifest=manifest)

    def test_a_path_with_dot_dot_is_refused(self):
        manifest = write_manifest(self.psx)
        winding = f"{self.folder}/../BTY_T2_3D/{STEM}.psx"
        self.refused("is not in its plain form", c=a_continuation(winding, manifest), manifest=manifest)

    def test_a_psx_outside_the_project_folder_is_refused(self):
        manifest = write_manifest(self.psx)
        outside = self.folder.parent / f"{STEM}.psx"
        outside.write_text(PSX_TEXT)
        self.refused("is not directly inside the processing folder BTY_T2_3D",
                     c=a_continuation(outside, manifest), manifest=manifest)

    def test_a_psx_not_named_for_the_transect_s_years_is_refused(self):
        renamed = self.folder / "BTY_T2_project.psx"
        self.psx.rename(renamed)
        self.files.rename(self.folder / "BTY_T2_project.files")
        manifest = write_manifest(renamed)
        self.refused("is not named for BTY_T2's years", c=a_continuation(renamed, manifest), manifest=manifest)

    def test_a_psx_that_is_not_on_disk_is_refused(self):
        manifest = write_manifest(self.psx)
        self.refused("is not on disk", c=a_continuation(self.folder / "BTY_T2_2023_2024.psx", manifest),
                     manifest=manifest)


# --- the flags, and what step 1 is handed ------------------------------------


class FlagTests(unittest.TestCase):
    def test_expect_chunks_are_short_ids_in_their_order(self):
        self.assertEqual(continuation.parse_expect(" BTY_T2_2023ann,BTY_T2_2024ann ,BTY_T2_2025_pbl"), BUILT)
        for bad in ("", ",", "BTY_T2_2023ann,BTY_T2_2023ann", "BTY_T2_2023ann,../x", "a" * 50):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    continuation.parse_expect(bad)

    def test_the_hold_id_reaches_step_1(self):
        c = continuation.Continuation(psx="/a/BTY_T2/BTY_T2_3D/BTY_T2_2023_2025.psx", expect=BUILT, new_ids=(GAP,),
                                      manifest="/a/BTY_T2/record/x/before_manifest.json", hold_id=HOLD)
        self.assertEqual(continuation.from_env({continuation.ENV_NAME: continuation.to_env(c)}).hold_id, HOLD)
        hostile = json.loads(continuation.to_env(c))
        hostile["hold_id"] = "batch\nturn"
        with self.assertRaises(ValueError):
            continuation.from_env({continuation.ENV_NAME: json.dumps(hostile)})

    def test_the_continuation_reaches_step_1_whole(self):
        c = continuation.Continuation(psx="/a/BTY_T2/BTY_T2_3D/BTY_T2_2023_2025.psx", expect=BUILT,
                                      new_ids=(GAP,), manifest="/a/BTY_T2/record/x/before_manifest.json")
        environ = {continuation.ENV_NAME: continuation.to_env(c)}
        self.assertEqual(continuation.from_env(environ), c)
        self.assertIsNone(continuation.from_env({}))
        for bad in ("{", "[]", json.dumps({"psx": 1}), "x" * 70000):
            with self.subTest(bad=bad[:20]):
                with self.assertRaises(ValueError):
                    continuation.from_env({continuation.ENV_NAME: bad})


class ParserTests(unittest.TestCase):
    """The launcher's flags: exit 2 with one sentence for a continuation that cannot be read."""

    def parse(self, *argv):
        import run_phase1
        parser = run_phase1.build_parser()
        args = parser.parse_args(list(argv))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            run_phase1.finalize_args(parser, args)
        return args

    def refused(self, words, *argv):
        err = io.StringIO()
        import run_phase1
        parser = run_phase1.build_parser()
        with contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:
                run_phase1.finalize_args(parser, parser.parse_args(list(argv)))
        self.assertEqual(caught.exception.code, 2)
        self.assertIn(words, err.getvalue())

    FULL = ("--tcrmp", "--ids", GAP, "--continue-project", "/a/BTY_T2/BTY_T2_3D/BTY_T2_2023_2025.psx",
            "--expect-chunks", ",".join(BUILT), "--before-manifest",
            "/a/BTY_T2/record/continuation_20261231-090000/before_manifest.json", "--hold-id", HOLD)

    def test_a_whole_continuation_is_read(self):
        args = self.parse(*self.FULL)
        self.assertEqual(args.continuation.expect, BUILT)
        self.assertEqual(args.continuation.new_ids, (GAP,))
        self.assertEqual(args.hold_id, HOLD)

    def test_no_continuation_reads_as_none(self):
        args = self.parse("--tcrmp", "--ids", GAP)
        self.assertIsNone(args.continuation)
        self.assertIsNone(args.hold_id)

    def test_each_missing_companion_is_named(self):
        full = list(self.FULL)
        for flag in ("--expect-chunks", "--before-manifest", "--hold-id", "--ids"):
            with self.subTest(flag=flag):
                at = full.index(flag)
                self.refused(f"needs {flag}", *(full[:at] + full[at + 2:]))

    def test_a_companion_without_the_project_is_refused(self):
        self.refused("--expect-chunks is used only with --continue-project", "--expect-chunks", ",".join(BUILT))

    def test_a_relative_project_is_refused_at_once(self):
        argv = list(self.FULL)
        argv[argv.index("--continue-project") + 1] = "BTY_T2_3D/BTY_T2_2023_2025.psx"
        self.refused("is not an absolute path", *argv)

    def test_a_continuation_never_rebuilds_or_builds_alone(self):
        for extra in (("--force",), ("--own-project-per-job",), ("--no-tcrmp",)):
            with self.subTest(extra=extra):
                self.refused("A continuation", *(self.FULL + extra))

    def test_a_hold_id_without_the_project_is_refused(self):
        self.refused("--hold-id is used only with --continue-project", "--tcrmp", "--ids", GAP, "--hold-id", HOLD)

    def test_the_hold_id_rides_with_the_continuation(self):
        self.assertEqual(self.parse(*self.FULL).continuation.hold_id, HOLD)

    def test_a_hold_id_of_hostile_text_is_refused(self):
        self.refused("--hold-id may hold only", "--tcrmp", "--hold-id", "batch\nturn")


# --- R16: a sibling's location that is not a folder on this machine ----------

from test_run_phase1_guards import TEMPLATE_PARAMS, _TcrmpLoopHarness, _args, _statvfs_result  # noqa: E402
import status_rows  # noqa: E402
import status_seed  # noqa: E402
import registry_client  # noqa: E402
import run_phase1  # noqa: E402


def continuation_facts_allowed():
    """Let the made-up registry store the continuation section, as the driver's library does once merged."""
    sections = tuple(registry_client._registry.FACT_SECTIONS)
    if run_phase1.CONTINUATION_SECTION in sections:
        return contextlib.nullcontext()
    return mock.patch.object(registry_client._registry, "FACT_SECTIONS",
                             sections + (run_phase1.CONTINUATION_SECTION,))


class _Transect(_TcrmpLoopHarness):
    """BTY_T2 as it stands after its deposit: three built rows naming the server copy, one gap row."""

    def setUp(self):
        super().setUp()
        self.root = Path(os.path.realpath(self.corpus_root))
        self.psx = build_project(self.root)
        self.folder = self.psx.parent
        # A deposited project carries the full parameter file the steps read and a status.csv on the current
        # header (the real BTY_T2 one has its 44 columns), not the short ones above.
        shutil.copy(TEMPLATE_PARAMS, str(self.folder / "analysis_params.yaml"))
        header = status_rows._config_for(self.folder).headers
        with open(self.folder / "status.csv", "w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=header, restval="")
            writer.writeheader()
            for label in BUILT:
                writer.writerow({"readable_id": label, "Model ID": label, "Step 1 complete": "True"})
        self.gap_video = self.root / "BTY_T2" / "BTY_T2_2024_pbl"
        self.gap_video.mkdir()
        years = {"BTY_T2_2023ann": ("2023", "ann"), "BTY_T2_2024ann": ("2024", "ann"),
                 "BTY_T2_2025_pbl": ("2025", "pbl"), GAP: ("2024", "pbl")}
        for short_id, (year, token) in years.items():
            built = short_id in BUILT
            video = self.root / "BTY_T2" / short_id
            video.mkdir(exist_ok=True)
            registry_client.update(short_id, site="BTY", transect="T2", year=year, season_token=token,
                                   process="true", video_location=str(video),
                                   original_videos=f"TCRMP{year}0417_3D_BTY_T2.MP4",
                                   processing_location=SERVER_FORM if built else "",
                                   psx_file=f"{SERVER_FORM}/{STEM}.psx" if built else "",
                                   step1_status="complete" if built else "", stage="done" if built else "failed")
        self.patch_facts = continuation_facts_allowed()
        self.patch_facts.start()
        self.addCleanup(self.patch_facts.stop)

    def hold(self, held_by=HOLD, ids=BUILT + (GAP,)):
        """The hold the continuation's make writes on the rows of the transect."""
        for short_id in ids:
            registry_client.facts(short_id, run_phase1.CONTINUATION_SECTION, {"held_by": held_by, "copy": COPY})


class PrepareTests(_Transect):
    def test_prepare_refuses_a_server_form_sibling_location(self):
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)
        before = listing(self.root)
        with self.assertRaises(RuntimeError) as caught, contextlib.redirect_stdout(io.StringIO()):
            run_phase1.prepare_tcrmp_folder(registry_client.row(GAP))
        sentence = str(caught.exception)
        self.assertIn(f"names the processing folder {SERVER_FORM!r}, which is not a folder on this machine",
                      sentence)
        self.assertNotIn("\n", sentence)
        self.assertEqual(listing(self.root), before)
        self.assertFalse((self.root / "nas.example:").exists())

    def test_prepare_refuses_a_relative_sibling_location(self):
        registry_client.update("BTY_T2_2023ann", processing_location="BTY_T2/BTY_T2_3D")
        registry_client.update("BTY_T2_2024ann", processing_location="BTY_T2/BTY_T2_3D")
        registry_client.update("BTY_T2_2025_pbl", processing_location="BTY_T2/BTY_T2_3D")
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)
        with self.assertRaises(RuntimeError) as caught, contextlib.redirect_stdout(io.StringIO()):
            run_phase1.prepare_tcrmp_folder(registry_client.row(GAP))
        self.assertIn("'BTY_T2/BTY_T2_3D', which is not a folder on this machine", str(caught.exception))

    def test_a_continuation_prepares_the_project_it_continues(self):
        with contextlib.redirect_stdout(io.StringIO()):
            made = run_phase1.prepare_tcrmp_folder(registry_client.row(GAP), project_dir=self.folder)
        self.assertEqual(made, self.folder)
        self.assertEqual(registry_client.row(GAP)["processing_location"], str(self.folder))
        for short_id in BUILT:
            self.assertEqual(registry_client.row(short_id)["processing_location"], SERVER_FORM)


# --- R24: the hold --------------------------------------------------------------


class HoldTests(_Transect):
    def facts(self):
        return run_phase1._hold_facts()

    def siblings(self):
        return [registry_client.row(i) for i in BUILT + (GAP,)]

    def test_hold_id_passes_its_own_hold_and_refuses_another(self):
        self.hold()
        row = registry_client.row(GAP)
        sentence = run_phase1._sibling_hold(row, self.siblings(), self.facts(), lambda location: None)
        self.assertEqual(sentence, f"BTY_T2 is held: the continuation of working copy {COPY} is running "
                                   f"(batch batch_20261231-090000)")
        self.assertIsNone(run_phase1._sibling_hold(row, self.siblings(), self.facts(), lambda location: None,
                                                   hold_id=HOLD))
        self.assertEqual(run_phase1._sibling_hold(row, self.siblings(), self.facts(), lambda location: None,
                                                  hold_id=OTHER_HOLD), sentence)

    def test_a_hold_on_the_row_itself_holds_it(self):
        self.hold(ids=(GAP,))
        self.assertIn("is held: the continuation of working copy",
                      run_phase1._sibling_hold(registry_client.row(GAP), self.siblings(), self.facts(),
                                               lambda location: None))

    def test_its_own_hold_never_lets_a_manual_edit_through(self):
        self.hold()
        status_seed.seed_status(registry_client._registry, "BTY_T2_2023ann", "editing")
        self.assertEqual(run_phase1._sibling_hold(registry_client.row(GAP), self.siblings(), self.facts(),
                                                  lambda location: None, hold_id=HOLD),
                         "BTY_T2 is held: BTY_T2_2023ann is in manual edit (editing)")

    def test_a_continuation_needs_every_row_held_by_its_own_turn(self):
        self.hold(ids=BUILT)
        sentence = continuation.hold_refusal("BTY_T2", self.siblings(), self.facts(), HOLD)
        self.assertEqual(sentence, f"BTY_T2 is not held by this turn ({HOLD}); nothing was built: "
                                   f"{GAP} carries no hold.")
        self.hold(ids=(GAP,), held_by=OTHER_HOLD)
        self.assertIn(f"{GAP} carries the hold {OTHER_HOLD}",
                      continuation.hold_refusal("BTY_T2", self.siblings(), self.facts(), HOLD))
        self.hold()
        self.assertEqual(continuation.hold_refusal("BTY_T2", self.siblings(), self.facts(), HOLD), "")


# --- R23 and the data rule through the launcher ---------------------------------


def append_chunk(psx: Path, label: str) -> None:
    """What a good build leaves: a new folder under the next key and an index naming it; nothing else changed."""
    files = psx.with_suffix(".files")
    table = tpr.psx_chunk_table(psx)
    key = table["next_key"]
    add_chunk(files, key, label)
    write_zip(files / "project.zip", index_doc([(c["key"], c["path"]) for c in table["chunks"]]
                                               + [(key, f"{key}/chunk.zip")]))


class LauncherTests(_Transect):
    def setUp(self):
        super().setUp()
        self.runs = self.root / "runs"
        self.runs.mkdir()
        self.mock_create_vicarius_run.side_effect = self.make_run
        self.manifest = write_manifest(self.psx)
        self.hold()

    def make_run(self, purpose, study):
        run_dir = self.runs / f"run_20261231_0900{len(list(self.runs.iterdir())):02d}"
        run_dir.mkdir()
        (run_dir / "analysis_params.yaml").write_text("run:\n  name: x\n")
        return run_dir

    def args(self, **kw):
        c = a_continuation(self.psx, self.manifest, **{k: kw.pop(k) for k in ("expect", "new_ids") if k in kw})
        base = {"ids": ",".join(c.new_ids), "continuation": c, "hold_id": HOLD}
        base.update(kw)
        return _args(**base)

    def stand_in_steps(self):
        def step0(project_dir):
            frames = Path(project_dir) / "frames" / GAP
            frames.mkdir(parents=True)
            (frames / "f0.tiff").write_bytes(b"new frame")
            (frames.parent / f"{GAP}.frame_record.json").write_text("{}")
            (Path(project_dir) / "console" / "step0_20261231_091500.log").write_text("step 0\n")

        def step1(project_dir, metashape):
            environ = dict(os.environ, **run_phase1._RESULT_ENV, **run_phase1._CONTINUATION_ENV)
            handed = continuation.from_env(environ)
            self.assertEqual(handed.psx, str(self.psx))
            self.assertEqual(handed.hold_id, HOLD)
            self.assertEqual(tpr.context_from_env(environ)["continuation"]["before_record"], str(self.manifest))
            append_chunk(self.psx, GAP)
            registry_client.update(GAP, step1_status="complete", stage="done", psx_file=str(self.psx))

        self.mock_run_step0.side_effect = step0
        self.mock_run_step1.side_effect = step1

    def results_anywhere(self):
        found = {}
        for path in self.root.rglob("results/*.json"):
            found.setdefault(path.stem, []).append(path)
        return found

    def test_continuation_writes_its_result_file(self):
        self.stand_in_steps()
        out = self._run(self.args())
        result = tpr.read_result(self.folder / "results" / f"{GAP}.json")
        self.assertEqual(result["outcome"], "built", out)
        self.assertTrue(result["build"]["chunk_in_project"])
        self.assertEqual(sorted(self.results_anywhere()), [GAP])
        self.assertEqual(registry_client.row(GAP)["processing_location"], str(self.folder))
        for short_id in BUILT:
            self.assertEqual(registry_client.row(short_id)["processing_location"], SERVER_FORM)
        doc = continuation.read_manifest(str(self.manifest), str(self.folder))
        self.assertEqual(continuation.compare_with_manifest(doc, str(self.folder), stem=STEM, new_key=3,
                                                            gap_id=GAP, after_build=True), [])
        self.assertEqual(tpr.psx_chunk_labels(self.psx), list(BUILT) + [GAP])
        self.assertEqual(result["continuation"]["saved_copies"],
                         continuation.saved_copies(a_continuation(self.psx, self.manifest)))
        self.assertEqual(result["continuation"]["before_record"], str(self.manifest))

    def refused_run(self, words, **kw):
        """run_tcrmp_mode exits 2 saying `words`, before any step and without changing the project."""
        before = listing(self.folder)
        out = io.StringIO()
        with mock.patch.object(run_phase1.os, "statvfs", return_value=_statvfs_result(10000)), \
                contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as caught:
                run_phase1.run_tcrmp_mode(self.args(**kw), "/fake/metashape")
        self.assertEqual(caught.exception.code, 2, out.getvalue())
        self.assertIn(words, out.getvalue())
        self.mock_run_step0.assert_not_called()
        self.mock_run_step1.assert_not_called()
        self.assertEqual(listing(self.folder), before, "a refused continuation changed the project")
        results = self.results_anywhere()
        self.assertEqual([p for p in results if p in BUILT], [], "an earlier time point got a result file")
        return results

    def test_a_refused_continuation_writes_outcome_refused_at_preparation(self):
        (self.psx.with_suffix(".files") / "lock").write_text("vicar-mainframe/bizon")
        self.manifest = write_manifest(self.psx)
        results = self.refused_run("lock")
        result = tpr.read_result(results[GAP][0])
        self.assertEqual((result["outcome"], result["stage"]), ("refused", "preparation"))
        self.assertIn("Metashape's lock file", result["reason"])
        self.assertEqual(result["continuation"]["project"], str(self.psx))
        self.assertTrue(str(results[GAP][0]).startswith(str(self.runs)))

    def test_a_continuation_not_held_by_its_turn_is_refused(self):
        self.hold(held_by=OTHER_HOLD, ids=(GAP,))
        results = self.refused_run("held")
        self.assertIn("is held", tpr.read_result(results[GAP][0])["reason"])

    def test_a_built_gap_is_refused_and_nothing_is_rebuilt(self):
        registry_client.update(GAP, step1_status="complete")
        results = self.refused_run("already")
        self.assertIn(GAP, results)

    def test_two_time_points_asked_are_refused(self):
        registry_client.update("BTY_T2_2026ann", site="BTY", transect="T2", year="2026", season_token="ann",
                               process="true", video_location=str(self.gap_video),
                               original_videos="TCRMP20260417_3D_BTY_T2.MP4")
        self.hold(ids=BUILT + (GAP, "BTY_T2_2026ann"))
        results = self.refused_run("exactly one time point", new_ids=(GAP, "BTY_T2_2026ann"))
        self.assertEqual(sorted(results), sorted([GAP, "BTY_T2_2026ann"]))

    def test_a_missing_way_back_is_refused_before_anything(self):
        (self.manifest.parent / SAVED_FOLDER / f"{STEM}.files" / "project.zip").unlink()
        self.refused_run("saved copy")

    def test_a_record_that_no_longer_matches_is_refused_before_anything(self):
        (self.folder / "frames" / "BTY_T2_2023ann" / "f0.tiff").write_bytes(b"changed")
        self.refused_run("differs from the before record")

    def test_a_check_that_cannot_finish_is_a_refusal_not_a_crash(self):
        """A file that vanishes while the folder is read refuses with a result, like any other difference."""
        with mock.patch.object(continuation, "check_continuation", side_effect=FileNotFoundError(2, "gone")):
            results = self.refused_run("The continuation check could not finish")
        self.assertIn("FileNotFoundError", tpr.read_result(results[GAP][0])["reason"])


# --- R17 to R19: step 1 ----------------------------------------------------------


class FakeChunk(object):
    def __init__(self, label):
        self.label = label


class FakeWorld(object):
    """What the stand-in Metashape saw: every open, save and removal."""

    def __init__(self, labels=BUILT, open_raises=False):
        self.labels, self.open_raises, self.calls = list(labels), open_raises, []

    def module(self):
        world = self

        class Document(object):
            def __init__(self):
                self.chunks = []

            def open(self, path, read_only=False, ignore_lock=False):
                world.calls.append(("open", path, read_only, ignore_lock))
                if world.open_raises:
                    raise RuntimeError("Empty XML data")
                self.chunks = [FakeChunk(label) for label in world.labels]

            def save(self, path=None):
                world.calls.append(("save", path))

            def addChunk(self):
                chunk = FakeChunk("")
                self.chunks.append(chunk)
                world.calls.append(("addChunk",))
                return chunk

            def remove(self, chunks):
                world.calls.append(("remove", [c.label for c in chunks]))

        return types.SimpleNamespace(Document=Document, app=types.SimpleNamespace(update=lambda: None))


def load_step1(project_dir):
    from test_progress_logging import load_module
    with contextlib.redirect_stdout(io.StringIO()):
        return load_module("step1", str(project_dir))


class Step1Tests(unittest.TestCase):
    def setUp(self):
        from test_progress_logging import MINIMAL_PARAMS
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="continuation_step1_")))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.psx = build_project(self.root)
        self.folder = self.psx.parent
        (self.folder / "analysis_params.yaml").write_text(MINIMAL_PARAMS)
        self.manifest = write_manifest(self.psx)
        self.c = a_continuation(self.psx, self.manifest)
        self.step1 = load_step1(self.folder)

    def process_unpatched_registry(self, world):
        """process() with the registry's fact reader left to the caller's own patch."""
        rows, _holds = held_registry()
        with mock.patch.object(self.step1.registry_client, "all_rows", return_value=rows), \
                mock.patch.object(self.step1, "checkpoint_pause"), \
                mock.patch.object(self.step1, "get_transect_status", return_value={}), \
                mock.patch.object(self.step1, "Metashape", world.module()):
            return self.step1.process_model([GAP], str(self.psx), continuation=self.c)

    def process(self, world, facts=None, registry=None, **patches):
        step1 = self.step1
        quiet = {"process_transect": mock.DEFAULT, "verify_psx_chunk": mock.DEFAULT,
                 "get_transect_status": mock.DEFAULT, "update_tracking": mock.DEFAULT,
                 "_finish_registry": mock.DEFAULT, "_fail_registry": mock.DEFAULT,
                 "_record_proven_build": mock.DEFAULT, "_set_stage": mock.DEFAULT,
                 "years_in_psx": mock.DEFAULT, "registry_note": mock.DEFAULT, "checkpoint_pause": mock.DEFAULT,
                 "_heartbeat_for": mock.DEFAULT}
        rows, holds = held_registry(**(registry or {}))
        with mock.patch.multiple(step1, **quiet) as mocks, mock.patch.object(step1, "Metashape", world.module()), \
                mock.patch.object(step1.manifest, "append_event"), \
                mock.patch.object(step1.registry_client, "all_rows", return_value=rows), \
                mock.patch.object(step1.registry_client, "all_fact_sections_by_id", return_value=holds):
            mocks["process_transect"].return_value = facts
            mocks["verify_psx_chunk"].return_value = True
            mocks["get_transect_status"].return_value = {}
            mocks["years_in_psx"].return_value = [2023, 2024, 2025]
            mocks["_heartbeat_for"].return_value = None
            for name, value in patches.items():
                mocks[name].side_effect = value
            return step1.process_model([GAP], str(self.psx), continuation=self.c)

    def test_process_model_never_quarantines_in_a_continuation(self):
        before = listing(self.root)
        world = FakeWorld(open_raises=True)
        with self.assertRaises(continuation.ContinuationRefused) as caught:
            self.process(world)
        self.assertIn("could not be opened", str(caught.exception))
        self.assertEqual(listing(self.root), before)
        self.assertFalse(list(self.folder.glob("*.corrupt_*")))
        self.assertEqual([call[0] for call in world.calls], ["open"])

    def test_the_continuation_opens_the_project_writable_and_never_past_another_s_lock(self):
        world = FakeWorld()
        self.process(world, facts={"started_at": None, "report_file": ""})
        self.assertEqual(world.calls[0], ("open", str(self.psx), False, False))

    def test_failed_build_is_not_saved_in_a_continuation(self):
        world = FakeWorld()
        final, results = self.process(world, facts=None)
        self.assertEqual(results, {})
        self.assertEqual(final, str(self.psx))
        self.assertNotIn("save", [call[0] for call in world.calls])

    def test_a_good_build_is_saved_into_the_named_project_and_never_renamed(self):
        world = FakeWorld()
        with mock.patch.object(self.step1, "rename_psx_range") as rename:
            final, results = self.process(world, facts={"started_at": None, "report_file": ""})
        self.assertEqual(final, str(self.psx))
        self.assertIn(GAP, results)
        self.assertTrue(all(call[1] == str(self.psx) for call in world.calls if call[0] == "save"))
        rename.assert_not_called()

    def test_chunks_metashape_reads_otherwise_are_refused_unsaved(self):
        world = FakeWorld(labels=("BTY_T2_2023ann", "BTY_T2_2024ann"))
        with self.assertRaises(continuation.ContinuationRefused) as caught:
            self.process(world, facts={"started_at": None, "report_file": ""})
        self.assertIn("Metashape reads the chunks", str(caught.exception))
        self.assertNotIn("save", [call[0] for call in world.calls])

    def test_a_chunk_of_the_gap_is_never_swapped_out(self):
        world = FakeWorld(labels=BUILT + (GAP,))
        with self.assertRaises(continuation.ContinuationRefused):
            self.process(world, facts={"started_at": None, "report_file": ""})
        self.assertNotIn("remove", [call[0] for call in world.calls])
        self.assertNotIn("save", [call[0] for call in world.calls])

    def test_a_hold_gone_since_the_launcher_stops_the_build_before_the_project_is_opened(self):
        world = FakeWorld()
        with self.assertRaises(continuation.ContinuationRefused) as caught:
            self.process(world, facts={"started_at": None, "report_file": ""}, registry={"missing": (GAP,)})
        self.assertIn("is not held by this turn", str(caught.exception))
        self.assertEqual(world.calls, [])

    def test_a_hold_of_another_turn_stops_the_build_before_the_project_is_opened(self):
        world = FakeWorld()
        with self.assertRaises(continuation.ContinuationRefused) as caught:
            self.process(world, facts={"started_at": None, "report_file": ""},
                         registry={"other": ("BTY_T2_2023ann",)})
        self.assertIn(OTHER_HOLD, str(caught.exception))
        self.assertEqual(world.calls, [])

    def test_a_continuation_handed_no_hold_id_is_refused_before_the_open(self):
        self.c = a_continuation(self.psx, self.manifest, hold_id="")
        world = FakeWorld()
        with self.assertRaises(continuation.ContinuationRefused) as caught:
            self.process(world, facts={"started_at": None, "report_file": ""})
        self.assertIn("no hold", str(caught.exception))
        self.assertEqual(world.calls, [])

    def test_step1_exits_2_when_the_hold_is_gone(self):
        step1 = self.step1
        world = FakeWorld()
        rows, holds = held_registry(missing=(GAP,))
        env = {continuation.ENV_NAME: continuation.to_env(self.c)}
        with mock.patch.dict(os.environ, env), \
                mock.patch.multiple(step1, check_temp_free_space=mock.DEFAULT, acquire_project_lock=mock.DEFAULT,
                                    setup_gpu=mock.DEFAULT, checkpoint_pause=mock.DEFAULT), \
                mock.patch.object(step1, "Metashape", world.module()), \
                mock.patch.object(step1, "frame_model_dirs", return_value=list(BUILT + (GAP,))), \
                mock.patch.object(step1, "get_transect_status",
                                  side_effect=lambda tid: {"Step 1 complete": "True" if tid in BUILT else "False"}), \
                mock.patch.object(step1.registry_client, "configure"), \
                mock.patch.object(step1.registry_client, "all_rows", return_value=rows), \
                mock.patch.object(step1.registry_client, "all_fact_sections_by_id", return_value=holds), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit) as caught:
                step1.main()
        self.assertEqual(caught.exception.code, step1.CONTINUATION_REFUSED_EXIT)
        self.assertIn("is not held by this turn", out.getvalue())
        self.assertEqual(world.calls, [])

    def test_a_way_back_gone_since_the_launcher_saves_nothing(self):
        (self.manifest.parent / SAVED_FOLDER / f"{STEM}.psx").unlink()
        world = FakeWorld()
        with self.assertRaises(continuation.ContinuationRefused) as caught:
            self.process(world, facts={"started_at": None, "report_file": ""})
        self.assertIn("saved copy", str(caught.exception))
        self.assertNotIn("save", [call[0] for call in world.calls])

    def refused_at_the_save(self):
        """The sentence step 1 gives when the check right before its save refuses; nothing is saved."""
        world = FakeWorld()
        with self.assertRaises(continuation.ContinuationRefused) as caught:
            self.process(world, facts={"started_at": None, "report_file": ""})
        self.assertNotIn("save", [call[0] for call in world.calls])
        return str(caught.exception)

    def test_a_link_on_the_way_to_a_saved_copy_says_the_chunk_was_not_saved(self):
        saved = self.manifest.parent / SAVED_FOLDER
        (saved / f"{STEM}.files").rename(saved / "real_files")
        os.symlink(saved / "real_files", saved / f"{STEM}.files")
        sentence = self.refused_at_the_save()
        self.assertIn("passes through the link", sentence)
        self.assertIn(self.step1.NOT_SAVED, sentence)

    def test_a_before_record_gone_at_the_save_says_the_chunk_was_not_saved(self):
        self.manifest.unlink()
        sentence = self.refused_at_the_save()
        self.assertIn("could not be read", sentence)
        self.assertIn(self.step1.NOT_SAVED, sentence)

    def test_a_before_record_that_is_not_json_at_the_save_says_the_chunk_was_not_saved(self):
        self.manifest.write_text("not json")
        sentence = self.refused_at_the_save()
        self.assertIn("could not be read as JSON", sentence)
        self.assertIn(self.step1.NOT_SAVED, sentence)

    def test_a_registry_that_cannot_be_read_stops_the_build_before_the_project_is_opened(self):
        world = FakeWorld()
        with mock.patch.object(self.step1.registry_client, "all_fact_sections_by_id", side_effect=OSError("gone")):
            with self.assertRaises(continuation.ContinuationRefused) as caught:
                self.process_unpatched_registry(world)
        self.assertEqual(str(caught.exception),
                         f"The registry could not be read (OSError: gone), so the hold {HOLD} on the rows of "
                         f"{GAP}'s transect cannot be proven and nothing was built.")
        self.assertEqual(world.calls, [])

    def test_the_result_step1_writes_names_the_way_back(self):
        block = {"project": str(self.psx), "before_record": str(self.manifest),
                 "saved_copies": continuation.saved_copies(self.c)}
        context = {"run": {"id": "run_20261231_090000", "started_at": "2026-12-31T09:00:00-04:00"}, "code": {},
                   "continuation": block}
        environ = {tpr.CONTEXT_ENV: tpr.context_to_env(context)}
        path = tpr.record_proven_build(str(self.folder), GAP, str(self.psx), environ=environ, say=lambda line: None)
        self.assertEqual(tpr.read_result(path)["continuation"], block)

    def test_continuation_target_is_the_named_project(self):
        step1 = self.step1
        counted = lambda psx: len(tpr.psx_chunk_labels(psx))  # noqa: E731
        self.assertEqual(step1.current_psx(str(self.folder), "BTY", "T2", 2024, 4, counted,
                                           continuation_psx=str(self.psx)), (str(self.psx), False))
        with self.assertRaises(continuation.ContinuationRefused) as caught:
            step1.current_psx(str(self.folder), "BTY", "T2", 2024, 4, counted,
                              continuation_psx=str(self.folder / "BTY_T2_2024_2024.psx"))
        self.assertIn("never starts a new one", str(caught.exception))
        with self.assertRaises(continuation.ContinuationRefused):
            step1.current_psx(str(self.folder), "BTY", "T2", 2024, 3, counted, continuation_psx=str(self.psx))
        with self.assertRaises(continuation.ContinuationRefused):
            step1.current_psx(str(self.root), "BTY", "T2", 2024, 4, counted, continuation_psx=str(self.psx))

    def run_main(self, unprocessed, labels=BUILT):
        step1 = self.step1
        built = set(BUILT)
        env = {continuation.ENV_NAME: continuation.to_env(self.c)}
        status = lambda tid: {"Step 1 complete": "True" if tid in built else "False"}  # noqa: E731
        with mock.patch.dict(os.environ, env), \
                mock.patch.multiple(step1, check_temp_free_space=mock.DEFAULT, acquire_project_lock=mock.DEFAULT,
                                    setup_gpu=mock.DEFAULT, print_manual_gate=mock.DEFAULT,
                                    verify_psx_chunk=mock.DEFAULT, registry_failure=mock.DEFAULT,
                                    update_tracking=mock.DEFAULT) as mocks, \
                mock.patch.object(step1, "frame_model_dirs", return_value=list(unprocessed)), \
                mock.patch.object(step1, "get_transect_status", side_effect=status), \
                mock.patch.object(step1, "_build", return_value=(str(self.psx), {})) as build, \
                mock.patch.object(step1.registry_client, "configure"), \
                contextlib.redirect_stdout(io.StringIO()):
            mocks["verify_psx_chunk"].return_value = False
            code = None
            try:
                step1.main()
            except SystemExit as stop:
                code = stop.code
        return code, build, mocks

    def test_step1_builds_only_the_gap_into_the_named_project(self):
        code, build, mocks = self.run_main(BUILT + (GAP,))
        build.assert_called_once()
        self.assertEqual(build.call_args[0][:2], ([GAP], str(self.psx)))
        self.assertEqual(build.call_args[1]["continuation"], self.c)
        mocks["registry_failure"].assert_not_called()

    def test_step1_refuses_when_a_built_time_point_reads_unbuilt(self):
        step1 = self.step1
        env = {continuation.ENV_NAME: continuation.to_env(self.c)}
        with mock.patch.dict(os.environ, env), \
                mock.patch.multiple(step1, check_temp_free_space=mock.DEFAULT, acquire_project_lock=mock.DEFAULT,
                                    setup_gpu=mock.DEFAULT), \
                mock.patch.object(step1, "frame_model_dirs", return_value=list(BUILT + (GAP,))), \
                mock.patch.object(step1, "get_transect_status", return_value={"Step 1 complete": "False"}), \
                mock.patch.object(step1, "_build") as build, \
                mock.patch.object(step1.registry_client, "configure"), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                step1.main()
        self.assertNotEqual(caught.exception.code, 0)
        build.assert_not_called()

    def test_step1_refuses_a_check_that_cannot_finish_without_building(self):
        step1 = self.step1
        env = {continuation.ENV_NAME: continuation.to_env(self.c)}
        with mock.patch.dict(os.environ, env), \
                mock.patch.multiple(step1, check_temp_free_space=mock.DEFAULT, acquire_project_lock=mock.DEFAULT,
                                    setup_gpu=mock.DEFAULT), \
                mock.patch.object(step1, "frame_model_dirs", return_value=list(BUILT + (GAP,))), \
                mock.patch.object(step1, "get_transect_status",
                                  side_effect=lambda tid: {"Step 1 complete": "True" if tid in BUILT else "False"}), \
                mock.patch.object(step1.continuation, "check_project", side_effect=PermissionError(13, "denied")), \
                mock.patch.object(step1, "_build") as build, \
                mock.patch.object(step1.registry_client, "configure"), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit) as caught:
                step1.main()
        self.assertEqual(caught.exception.code, step1.CONTINUATION_REFUSED_EXIT)
        self.assertIn("could not finish", out.getvalue())
        build.assert_not_called()

    def test_step1_refuses_a_project_opened_since_the_launcher_checked_it(self):
        (self.psx.with_suffix(".files") / "lock").write_text("vicar-mainframe/bizon")
        step1 = self.step1
        env = {continuation.ENV_NAME: continuation.to_env(self.c)}
        with mock.patch.dict(os.environ, env), \
                mock.patch.multiple(step1, check_temp_free_space=mock.DEFAULT, acquire_project_lock=mock.DEFAULT,
                                    setup_gpu=mock.DEFAULT), \
                mock.patch.object(step1, "frame_model_dirs", return_value=list(BUILT + (GAP,))), \
                mock.patch.object(step1, "get_transect_status",
                                  side_effect=lambda tid: {"Step 1 complete": "True" if tid in BUILT else "False"}), \
                mock.patch.object(step1, "_build") as build, \
                mock.patch.object(step1.registry_client, "configure"), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                step1.main()
        self.assertNotEqual(caught.exception.code, 0)
        build.assert_not_called()


# --- the manual, and the files Metashape runs ----------------------------------


class DocumentationTests(unittest.TestCase):
    def test_the_readme_says_how_a_missing_time_point_is_added(self):
        with open(os.path.join(REPO, "README.md"), encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("## Adding a missing time point to a deposited project", text)
        for flag in ("--continue-project", "--expect-chunks", "--before-manifest", "--hold-id"):
            self.assertIn(flag, text)

    def test_the_files_metashape_runs_parse_as_python_3_9(self):
        for name in ("continuation.py", "step1.py", "time_point_result.py"):
            with self.subTest(name=name):
                with open(os.path.join(SRC, name), encoding="utf-8") as handle:
                    ast.parse(handle.read(), feature_version=(3, 9))

    def test_the_naming_rules_agree_with_the_3d_library(self):
        lib = os.path.join(os.environ.get("VICARIUS_ROOT", "/mnt/rip/vicarius_drive/vicarius"), "_METADATA", "3d")
        if not os.path.isdir(lib):
            self.skipTest("the 3D library is not on this machine")
        sys.path.insert(0, lib)
        try:
            import naming3d
        finally:
            sys.path.remove(lib)
        self.assertEqual(continuation.processing_folder_name("BTY", "T2"), naming3d.processing_folder_name("BTY", "T2"))
        self.assertEqual(continuation.psx_name("BTY", "T2", 2023, 2025),
                         naming3d.psx_range_name("BTY", "T2", [2023, 2025]))


if __name__ == "__main__":
    unittest.main()

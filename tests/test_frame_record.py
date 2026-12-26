"""The frame record of extraction: what step 0 wrote, frame by frame.

Step 0 writes, after the last part of a timepoint and before it marks the
timepoint extracted, one JSON file beside the season's frame folder:
`<processing folder>/frames/<short id>.frame_record.json`. It lists every
frame's name, bytes and SHA-256, and the decode path ffmpeg used (graphics
card or software). The frame codec's `compress --expect` reads it, so a
compressed season is proven against the frames as they were extracted.

`src/frame_record.py` is also a command that writes the same record for a
frame folder that already exists (a season extracted before step 0 wrote
records): dry run by default, `--apply` to write, never over a record that
lists other frames, never changing a frame.

These tests stage step 0 against a throwaway project folder as
tests/test_frame_window.py does: no ffmpeg runs, no video is opened, no
registry is written, no graphics card is touched. Every folder is a made-up
one under the system's temporary folder.

Run from github_repo:  python3 tests/test_frame_record.py
"""
import hashlib
import importlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SRC = os.path.join(REPO, "src")
VICARIUS_ROOT = os.environ.get("VICARIUS_ROOT", "/mnt/rip/vicarius_drive/vicarius")
LIB_DIR = os.path.join(VICARIUS_ROOT, "_METADATA", "3d")
CODEC = os.path.join(LIB_DIR, "seasons", "frames_codec.py")
CODEC_TESTS = os.path.join(LIB_DIR, "tests")
for path in (HERE, SRC, LIB_DIR):
    if path not in sys.path:
        sys.path.insert(0, path)

import frame_record  # noqa: E402
from test_frame_window import FakeFfmpeg, VIDEO_NAME, load_step0, params_text  # noqa: E402

TOOL = os.path.join(SRC, "frame_record.py")
PYTHON = sys.executable
PYTHON39 = "/usr/bin/python3.9"
SHORT_ID = "TST_T1_2023ann"
HUGE_FOLDER_FRAMES = 1000
HUGE_FOLDER_SECONDS_LIMIT = 60.0
EXIT_OK, EXIT_REFUSED, EXIT_BAD_INPUT = 0, 1, 2


def sha256_of(path):
    """The SHA-256 of one file's bytes, read here independently of the tool."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def make_frames(folder, count, size=64, stem=SHORT_ID):
    """Write `count` made-up frame files of distinct content; return their paths."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for n in range(1, count + 1):
        path = folder / f"{stem}_{n:05d}.tiff"
        path.write_bytes((f"frame {n} ".encode() * size)[:size + n])
        paths.append(path)
    return paths


def snapshot(folder):
    """Every entry below a folder with its bytes and modification time."""
    out = {}
    for root, dirs, files in os.walk(folder):
        for name in dirs + files:
            path = os.path.join(root, name)
            st = os.lstat(path)
            out[os.path.relpath(path, folder)] = (st.st_size, st.st_mtime_ns)
    return out


def superseded_records(frames_dir):
    """The superseded records beside the frame folders, <id>.frame_record.superseded-<YYYYMMDD-HHMMSS>.json."""
    pattern = re.compile(re.escape(SHORT_ID) + r"\.frame_record\.superseded-[0-9]{8}-[0-9]{6}\.json\Z")
    return sorted(p for p in Path(frames_dir).iterdir() if pattern.match(p.name))


def run_tool(*args):
    """Run the command line in its own process; return (exit code, output)."""
    proc = subprocess.run([PYTHON, "-B", TOOL, *args], stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, timeout=300)
    return proc.returncode, proc.stdout.decode(errors="replace")


class ContentFfmpeg(FakeFfmpeg):
    """FakeFfmpeg writing frames with distinct bytes and a real banner on stderr."""

    BANNER = (b"ffmpeg version 6.1.1-3ubuntu5 Copyright (c) 2000-2023 the FFmpeg developers\n"
              b"  libavcodec     60. 31.102 / 60. 31.102\n")

    def __call__(self, cmd, stdout=None, stderr=None):
        proc = super().__call__(cmd, stdout=stdout, stderr=stderr)
        inner = proc.communicate
        banner = self.BANNER

        def communicate(timeout=None):
            out, err = inner(timeout)
            return out, banner + err

        proc.communicate = communicate
        return proc

    def _write_frames(self, cmd):
        pattern = cmd[-1]
        start = int(cmd[cmd.index("-start_number") + 1])
        for n in range(start, start + self.frames):
            with open(pattern % n, "wb") as fh:
                fh.write(f"pixels of frame {n}".encode() * 7)


class Step0Case(unittest.TestCase):
    """One throwaway project folder; step 0 runs against a stand-in ffmpeg."""

    def setUp(self):
        self.project_dir = tempfile.mkdtemp(prefix="frame_record_")
        self.addCleanup(shutil.rmtree, self.project_dir, ignore_errors=True)
        with open(os.path.join(self.project_dir, "analysis_params.yaml"), "w") as fh:
            fh.write(params_text(frames=5))
        self.step0 = load_step0(self.project_dir)
        client = self.step0.registry_client
        for name, value in (("enabled", False), ("stage", None), ("update", None), ("row", None)):
            patcher = mock.patch.object(client, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(self.step0.manifest, "append_event")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.video = os.path.join(self.project_dir, VIDEO_NAME)
        self.frames_dir = Path(self.project_dir) / "frames"
        self.season = self.frames_dir / SHORT_ID
        self.record = self.frames_dir / f"{SHORT_ID}.frame_record.json"

    def probe(self):
        """A fixed ffprobe answer: 61.2 s at 30 frames a second."""
        return {"codec": "h264", "container": "mov,mp4", "width": 3840, "height": 2160,
                "fps": 30.0, "duration_s": 61.2, "nb_frames": 1836}

    def run_timepoint(self, fake, hw=()):
        """process_timepoint on the stand-in video; returns its result."""
        with mock.patch.object(self.step0.subprocess, "Popen", side_effect=fake), \
                mock.patch.object(self.step0.videos, "probe", return_value=self.probe()), \
                mock.patch.object(self.step0.videos, "hwaccel_args", return_value=list(hw)):
            return self.step0.process_timepoint(SHORT_ID, [self.video], tcrmp=False)

    def load_record(self):
        """The record step 0 wrote, as a dict."""
        return json.loads(self.record.read_text(encoding="utf-8"))


class Step0WritesTheRecord(Step0Case):
    def test_record_lists_every_frame(self):
        self.assertEqual(self.run_timepoint(ContentFfmpeg(5)), (SHORT_ID, True))
        doc = self.load_record()
        frames = sorted(self.season.iterdir())
        self.assertEqual(len(frames), 5)
        self.assertEqual([f["name"] for f in doc["frames"]], [p.name for p in frames])
        for line, path in zip(doc["frames"], frames):
            self.assertEqual(line["bytes"], path.stat().st_size)
            self.assertEqual(line["sha256"], sha256_of(path))
        self.assertEqual(doc["frame_count"], 5)
        self.assertEqual(doc["total_bytes"], sum(p.stat().st_size for p in frames))
        self.assertEqual(doc["short_id"], SHORT_ID)
        self.assertEqual(doc["frames_folder"], SHORT_ID)
        self.assertEqual(doc["written_by"], "step 0")
        self.assertTrue(doc["made_at"].endswith("-04:00"), doc["made_at"])

    def test_record_names_decode_path(self):
        cases = (
            ("graphics card", dict(hw=("-hwaccel", "cuda")), False, False),
            ("software", dict(hw=("-hwaccel", "cuda")), True, True),
            ("software", dict(hw=()), False, False),
        )
        for expected, kwargs, fail_first, card_failed in cases:
            with self.subTest(expected=expected, fail_first=fail_first, hw=kwargs["hw"]):
                # A fresh start for each case: no frames, no status row.
                shutil.rmtree(self.frames_dir, ignore_errors=True)
                status_csv = os.path.join(self.project_dir, "status.csv")
                if os.path.exists(status_csv):
                    os.remove(status_csv)
                fake = ContentFfmpeg(5, fail_first=fail_first)
                self.assertEqual(self.run_timepoint(fake, **kwargs), (SHORT_ID, True))
                decode = self.load_record()["decode"]
                self.assertEqual(decode["path"], expected)
                self.assertEqual(len(decode["parts"]), 1)
                part = decode["parts"][0]
                self.assertEqual(part["decode"], expected)
                self.assertEqual(part["graphics_card_failed"], card_failed)
                self.assertEqual(part["video"], VIDEO_NAME)
                self.assertEqual(part["frames"], 5)
                self.assertAlmostEqual(part["rate_fps"], 5 / 61.2)
                self.assertEqual(part["ffmpeg"], "6.1.1-3ubuntu5")
                self.assertEqual(part["libavcodec"], "60.31.102")

    def test_record_written_before_step1(self):
        seen = []
        real = self.step0.update_tracking

        def spy(readable_id, fields):
            if fields.get("Step 0 complete") == "True":
                seen.append(self.record.is_file())
            return real(readable_id, fields)

        with mock.patch.object(self.step0, "update_tracking", side_effect=spy):
            self.assertEqual(self.run_timepoint(ContentFfmpeg(5)), (SHORT_ID, True))
        # The record exists at the moment step 0 marks the timepoint extracted,
        # which is what step 1 waits for.
        self.assertEqual(seen, [True])

    def test_record_outside_frame_folder(self):
        self.assertEqual(self.run_timepoint(ContentFfmpeg(5)), (SHORT_ID, True))
        self.assertEqual(self.record.parent, self.frames_dir)
        self.assertTrue(self.record.is_file())
        inside = sorted(p.name for p in self.season.iterdir())
        self.assertTrue(all(name.endswith(".tiff") for name in inside), inside)
        self.assertEqual(sorted(p.name for p in self.frames_dir.iterdir()),
                         [SHORT_ID, self.record.name])

    def test_record_failure_never_fails_extraction(self):
        self.season.mkdir(parents=True)
        (self.season / "notes.txt").write_text("a stray file")
        with self.assertLogs(level="WARNING") as logged:
            self.assertEqual(self.run_timepoint(ContentFfmpeg(5)), (SHORT_ID, True))
        self.assertFalse(self.record.exists())
        self.assertEqual(self.step0.get_transect_status(SHORT_ID)["Step 0 complete"], "True")
        said = "\n".join(logged.output)
        self.assertIn("notes.txt", said)
        self.assertIn("frame_record.py", said)
        self.assertIn("--apply", said)

    def test_no_frames_extracted_writes_no_record(self):
        with self.assertLogs(level="WARNING"):
            self.assertEqual(self.run_timepoint(ContentFfmpeg(0)), (SHORT_ID, True))
        self.assertFalse(self.record.exists())

    def test_existing_record_of_other_frames_is_superseded(self):
        """Frames drawn afresh (after a rewind left the record behind): the old record is set aside, not kept in
        force and not overwritten; a line names it; the new record lists the new frames."""
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        self.record.write_text(json.dumps({"record_format": 1, "frames": [
            {"name": "x_00001.tiff", "bytes": 1, "sha256": "0" * 64}]}))
        before = self.record.read_bytes()
        with self.assertLogs(level="INFO") as logged:
            self.assertEqual(self.run_timepoint(ContentFfmpeg(5)), (SHORT_ID, True))
        aside = superseded_records(self.frames_dir)
        self.assertEqual(len(aside), 1, aside)
        self.assertEqual(aside[0].read_bytes(), before)
        self.assertEqual([f["name"] for f in self.load_record()["frames"]],
                         sorted(p.name for p in self.season.iterdir()))
        said = "\n".join(logged.output)
        self.assertIn(aside[0].name, said)
        self.assertIn("other frames", said)
        self.assertEqual(self.step0.get_transect_status(SHORT_ID)["Step 0 complete"], "True")

    def test_same_frames_drawn_again_supersede_nothing(self):
        self.assertEqual(self.run_timepoint(ContentFfmpeg(5)), (SHORT_ID, True))
        os.remove(os.path.join(self.project_dir, "status.csv"))
        self.assertEqual(self.run_timepoint(ContentFfmpeg(5)), (SHORT_ID, True))
        self.assertEqual(superseded_records(self.frames_dir), [])


class BackfillTool(unittest.TestCase):
    """The command for a frame folder that already exists."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="frame_record_tool_"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.frames_dir = self.root / "SCP_T2_3D" / "frames"
        self.season = self.frames_dir / SHORT_ID
        self.paths = make_frames(self.season, 6)
        self.record = self.frames_dir / f"{SHORT_ID}.frame_record.json"

    def test_dry_run_writes_nothing(self):
        before = snapshot(self.root)
        code, out = run_tool("--frames", str(self.season), "--short-id", SHORT_ID)
        self.assertEqual(code, EXIT_OK, out)
        self.assertIn("Dry run", out)
        self.assertIn("--apply", out)
        self.assertEqual(snapshot(self.root), before)

    def test_apply_writes_the_step0_format(self):
        code, out = run_tool("--frames", str(self.season), "--short-id", SHORT_ID, "--apply")
        self.assertEqual(code, EXIT_OK, out)
        doc = json.loads(self.record.read_text())
        self.assertEqual([f["name"] for f in doc["frames"]], [p.name for p in self.paths])
        self.assertEqual([f["sha256"] for f in doc["frames"]], [sha256_of(p) for p in self.paths])
        self.assertEqual(doc["written_by"], "backfill")
        self.assertEqual(doc["decode"]["path"], "not recorded")
        self.assertEqual(doc["record_format"], frame_record.RECORD_FORMAT)
        self.assertFalse(any(p.name.endswith(".partial") for p in self.frames_dir.iterdir()))

    def test_never_changes_a_frame(self):
        before = snapshot(self.season)
        code, out = run_tool("--frames", str(self.season), "--short-id", SHORT_ID, "--apply")
        self.assertEqual(code, EXIT_OK, out)
        self.assertEqual(snapshot(self.season), before)

    def test_same_record_left_alone(self):
        self.assertEqual(run_tool("--frames", str(self.season), "--short-id", SHORT_ID, "--apply")[0],
                         EXIT_OK)
        before = (self.record.read_bytes(), self.record.stat().st_mtime_ns)
        code, out = run_tool("--frames", str(self.season), "--short-id", SHORT_ID, "--apply")
        self.assertEqual(code, EXIT_OK, out)
        self.assertIn("already lists", out)
        self.assertEqual((self.record.read_bytes(), self.record.stat().st_mtime_ns), before)

    def test_refuses_to_overwrite_a_differing_record(self):
        self.assertEqual(run_tool("--frames", str(self.season), "--short-id", SHORT_ID, "--apply")[0],
                         EXIT_OK)
        before = self.record.read_bytes()
        self.paths[2].write_bytes(b"changed after the record")
        for extra in ((), ("--apply",)):
            with self.subTest(extra=extra):
                code, out = run_tool("--frames", str(self.season), "--short-id", SHORT_ID, *extra)
                self.assertEqual(code, EXIT_REFUSED, out)
                self.assertIn(self.paths[2].name, out)
                self.assertIn("--supersede", out)
                self.assertEqual(self.record.read_bytes(), before)
                self.assertEqual(superseded_records(self.frames_dir), [])

    def test_supersede_sets_the_differing_record_aside(self):
        self.assertEqual(run_tool("--frames", str(self.season), "--short-id", SHORT_ID, "--apply")[0],
                         EXIT_OK)
        before = self.record.read_bytes()
        self.paths[2].write_bytes(b"changed after the record")
        frames_before = snapshot(self.season)
        tree_before = snapshot(self.root)
        code, out = run_tool("--frames", str(self.season), "--short-id", SHORT_ID, "--supersede")
        self.assertEqual(code, EXIT_OK, out)
        self.assertIn("Dry run", out)
        self.assertIn("set aside", out)
        self.assertEqual(snapshot(self.root), tree_before)
        code, out = run_tool("--frames", str(self.season), "--short-id", SHORT_ID, "--supersede", "--apply")
        self.assertEqual(code, EXIT_OK, out)
        aside = superseded_records(self.frames_dir)
        self.assertEqual(len(aside), 1, aside)
        self.assertEqual(aside[0].read_bytes(), before)
        self.assertIn(aside[0].name, out)
        doc = json.loads(self.record.read_text())
        self.assertEqual([f["sha256"] for f in doc["frames"]], [sha256_of(p) for p in self.paths])
        self.assertEqual(snapshot(self.season), frames_before)

    def test_supersede_with_nothing_to_set_aside(self):
        for _ in range(2):          # no record yet, then the same record
            code, out = run_tool("--frames", str(self.season), "--short-id", SHORT_ID, "--supersede", "--apply")
            self.assertEqual(code, EXIT_OK, out)
        self.assertIn("already lists", out)
        self.assertEqual(superseded_records(self.frames_dir), [])

    def test_superseded_record_is_never_read_as_current(self):
        aside = self.frames_dir / f"{SHORT_ID}.frame_record.superseded-20261225-120000.json"
        aside.write_text("{cut off")
        self.assertEqual(run_tool("--frames", str(self.season), "--short-id", SHORT_ID, "--apply")[0], EXIT_OK)
        code, out = run_tool("--frames", str(self.season), "--short-id", SHORT_ID, "--apply")
        self.assertEqual(code, EXIT_OK, out)
        self.assertIn("already lists", out)
        self.assertEqual(aside.read_text(), "{cut off")

    def test_supersede_never_overwrites_an_older_superseded_record(self):
        self.assertEqual(run_tool("--frames", str(self.season), "--short-id", SHORT_ID, "--apply")[0],
                         EXIT_OK)
        before = self.record.read_bytes()
        self.paths[2].write_bytes(b"changed after the record")
        taken = self.frames_dir / f"{SHORT_ID}.frame_record.superseded-20261225-120000.json"
        taken.write_text("an older set-aside record")
        with mock.patch.object(frame_record, "now_compact", return_value="20261225-120000"):
            with self.assertRaises(frame_record.FrameRecordError) as caught:
                frame_record.write_record(self.season, SHORT_ID, writer=frame_record.WRITER_BACKFILL,
                                          apply=True, supersede=True)
        self.assertIn(taken.name, str(caught.exception))
        self.assertEqual(taken.read_text(), "an older set-aside record")
        self.assertEqual(self.record.read_bytes(), before)

    def test_short_id_must_name_the_folder(self):
        code, out = run_tool("--frames", str(self.season), "--short-id", "BID_T1_2024ann", "--apply")
        self.assertEqual(code, EXIT_BAD_INPUT, out)
        self.assertFalse(self.record.exists())

    def test_bad_input(self):
        for args in ((["--frames", str(self.root / "missing"), "--short-id", "missing"]),
                     (["--frames", str(self.season), "--short-id", "../x"]),
                     (["--frames", str(self.season)]),
                     (["--frames", str(self.paths[0]), "--short-id", SHORT_ID])):
            with self.subTest(args=args):
                code, out = run_tool(*args)
                self.assertEqual(code, EXIT_BAD_INPUT, out)
        self.assertFalse(self.record.exists())


class Adversarial(unittest.TestCase):
    """Broken and hostile folders: each refused with one sentence, no record left."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="frame_record_adv_"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.frames_dir = self.root / "frames"
        self.season = self.frames_dir / SHORT_ID
        self.record = self.frames_dir / f"{SHORT_ID}.frame_record.json"

    def write(self, **kwargs):
        """frame_record.write_record on the season folder, writing."""
        return frame_record.write_record(self.season, SHORT_ID, writer=frame_record.WRITER_BACKFILL,
                                         apply=True, **kwargs)

    def assert_refused(self, *words):
        """write_record refuses; the sentence carries every word; no record or partial."""
        with self.assertRaises(frame_record.FrameRecordError) as caught:
            self.write()
        for word in words:
            self.assertIn(word, str(caught.exception))
        self.assertFalse(self.record.exists())
        self.assertFalse(Path(str(self.record) + frame_record.PARTIAL_SUFFIX).exists())
        return str(caught.exception)

    def test_empty_frame_folder(self):
        self.season.mkdir(parents=True)
        self.assert_refused("holds no frames", str(self.season))

    def test_frame_changes_while_hashed(self):
        paths = make_frames(self.season, 4)
        real = frame_record._digest_stream

        def growing(handle):
            if handle.name == str(paths[1]):
                with open(paths[1], "ab") as other:
                    other.write(b"more bytes written while the frame was read")
            return real(handle)

        with mock.patch.object(frame_record, "_digest_stream", side_effect=growing):
            self.assert_refused(paths[1].name, "changed while")

    def test_frame_added_while_hashed(self):
        paths = make_frames(self.season, 3)
        real = frame_record._digest_stream

        def adding(handle):
            if handle.name == str(paths[0]):
                (self.season / f"{SHORT_ID}_00099.tiff").write_bytes(b"late")
            return real(handle)

        with mock.patch.object(frame_record, "_digest_stream", side_effect=adding):
            self.assert_refused("changed while")

    def test_non_tiff_file_in_folder(self):
        make_frames(self.season, 3)
        (self.season / "thumbs.db").write_bytes(b"x")
        self.assert_refused("thumbs.db", "not a TIFF frame")

    def test_subfolder_and_hostile_names_refused(self):
        make_frames(self.season, 2)
        (self.season / "nested.tiff").mkdir()
        self.assert_refused("nested.tiff")
        (self.season / "nested.tiff").rmdir()
        (self.season / "bad\nname.tiff").write_bytes(b"x")
        self.assert_refused("plain frame file name")

    def test_upper_case_suffix_is_a_frame(self):
        (self.season).mkdir(parents=True)
        (self.season / "A_00001.TIF").write_bytes(b"one")
        result = self.write()
        self.assertEqual(result.frames, 1)

    def test_huge_folder_1000_small_files(self):
        make_frames(self.season, HUGE_FOLDER_FRAMES, size=256)
        started = time.monotonic()
        result = self.write()
        seconds = time.monotonic() - started
        print(f"\n  1,000 made-up frames recorded in {seconds:.2f} s", file=sys.stderr)
        self.assertLess(seconds, HUGE_FOLDER_SECONDS_LIMIT)
        self.assertEqual(result.frames, HUGE_FOLDER_FRAMES)
        doc = json.loads(self.record.read_text())
        self.assertEqual(len(doc["frames"]), HUGE_FOLDER_FRAMES)
        self.assertEqual(len({f["name"] for f in doc["frames"]}), HUGE_FOLDER_FRAMES)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads every file")
    def test_unreadable_frame(self):
        paths = make_frames(self.season, 3)
        os.chmod(paths[1], 0)
        self.addCleanup(os.chmod, paths[1], stat.S_IRUSR | stat.S_IWUSR)
        self.assert_refused(paths[1].name, "cannot be read")

    def test_record_half_written_by_a_killed_run(self):
        make_frames(self.season, 3)
        partial = Path(str(self.record) + frame_record.PARTIAL_SUFFIX)
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        partial.write_text('{"record_format": 1, "frames": [{"na')
        # A partial left by a stopped run is cleared and the record written whole.
        result = self.write()
        self.assertEqual(result.action, frame_record.ACTION_WRITTEN)
        self.assertFalse(partial.exists())
        json.loads(self.record.read_text())
        # A record cut off under its real name is no record: a dry run says it
        # would be replaced, --apply replaces it and says so.
        self.record.write_text('{"record_format": 1, "frames": [{"name": "TST')
        dry = frame_record.write_record(self.season, SHORT_ID, writer=frame_record.WRITER_BACKFILL,
                                        apply=False)
        self.assertEqual(dry.action, frame_record.ACTION_WOULD_REPLACE_HALF_WRITTEN)
        self.assertTrue(self.record.read_text().endswith('"TST'))
        done = self.write()
        self.assertEqual(done.action, frame_record.ACTION_REPLACED_HALF_WRITTEN)
        self.assertEqual(len(json.loads(self.record.read_text())["frames"]), 3)

    def test_two_writers_one_record(self):
        make_frames(self.season, 300, size=2048)
        procs = [subprocess.Popen([PYTHON, "-B", TOOL, "--frames", str(self.season),
                                   "--short-id", SHORT_ID, "--apply"],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT) for _ in range(2)]
        outcomes = [(p.wait(timeout=300), p.stdout.read().decode()) for p in procs]
        for code, out in outcomes:
            self.assertIn(code, (EXIT_OK, EXIT_REFUSED), out)
        self.assertIn(EXIT_OK, [code for code, _ in outcomes])
        doc = json.loads(self.record.read_text())
        self.assertEqual(len(doc["frames"]), 300)
        self.assertEqual(sorted(p.name for p in self.frames_dir.iterdir()), [SHORT_ID, self.record.name])

    def test_record_path_never_inside_a_folder(self):
        for bad in ("", ".", "..", "a/b", "a\\b", "x\n", ".hidden"):
            with self.subTest(short_id=bad), self.assertRaises(frame_record.FrameRecordInputError):
                frame_record.record_path(self.season, bad)
        self.assertEqual(frame_record.record_path(self.season, SHORT_ID), self.record)


class CodecReadsTheRecord(unittest.TestCase):
    """The shared frame codec accepts, through --expect, a record written here."""

    def setUp(self):
        try:
            sys.path.insert(0, CODEC_TESTS)
            self.tiff_maker = importlib.import_module("tiff_maker")
        except ImportError as exc:
            self.skipTest(f"the codec's test frames need numpy and tifffile ({exc})")
        if not os.path.isfile(CODEC):
            self.skipTest(f"the frame codec is not at {CODEC}")
        self.root = Path(tempfile.mkdtemp(prefix="frame_record_codec_"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.season = self.root / "frames" / SHORT_ID
        self.season.mkdir(parents=True)
        for n in range(1, 4):
            self.tiff_maker.write_frame(self.season / f"{SHORT_ID}_{n:05d}.tiff", seed=n)
        self.record = frame_record.write_record(self.season, SHORT_ID, writer=frame_record.WRITER_STEP0,
                                                apply=True).path

    def compress(self, name):
        """Run the codec's compress with --expect on the season; return (code, output)."""
        dst = self.root / name / SHORT_ID
        dst.parent.mkdir()
        proc = subprocess.run(
            ["/usr/bin/python3", "-B", CODEC, "compress", "--src", str(self.season), "--dst", str(dst),
             "--record", str(self.root / name / "compression.json"), "--workers", "1",
             "--expect", str(self.record)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
        return proc.returncode, proc.stdout.decode(errors="replace")

    def test_codec_accepts_a_record_written_here(self):
        code, out = self.compress("closing")
        self.assertEqual(code, 0, out)

    def test_codec_stops_on_a_frame_changed_after_the_record(self):
        frame = self.season / f"{SHORT_ID}_00002.tiff"
        self.tiff_maker.write_frame(frame, seed=99)
        code, out = self.compress("closing_changed")
        self.assertEqual(code, 1, out)
        self.assertIn(frame.name, out)


class Python39(unittest.TestCase):
    """Step 0 runs on the Python 3.9 Metashape ships; the record module must too."""

    @unittest.skipUnless(os.path.exists(PYTHON39), "python3.9 is not installed here")
    def test_tool_runs_on_python39(self):
        root = Path(tempfile.mkdtemp(prefix="frame_record_py39_"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        season = root / "frames" / SHORT_ID
        make_frames(season, 2)
        proc = subprocess.run([PYTHON39, "-B", TOOL, "--frames", str(season), "--short-id", SHORT_ID,
                               "--apply"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout.decode(errors="replace"))
        for script in ("frame_record.py", "step0.py"):
            with self.subTest(script=script):
                check = subprocess.run([PYTHON39, "-B", "-c",
                                        "import ast,sys; ast.parse(open(sys.argv[1]).read())",
                                        os.path.join(SRC, script)],
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
                self.assertEqual(check.returncode, 0, check.stdout.decode(errors="replace"))


if __name__ == "__main__":
    unittest.main(verbosity=2)

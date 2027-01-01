"""
Module:  tests/test_step0_room_pause.py
Purpose: Pin that step 0 pauses for room, and never goes on to the next time point, when ffmpeg runs out of room
         writing frames (or the floor, processing.min_free_disk_gb, is not met before a time point): exit 42, the
         time point not marked failed, its frames kept, no software retry after a full disk, no later time point
         started, one sentence with the folder and the free bytes noted against the time point; and that the next
         run, once room is made, extracts the paused time point whole and counts its frames right although the
         paused run left some of them behind. A decode failure that is not for room still retries in software.
Inputs:  throwaway project folders and a stubbed registry; ffmpeg stood in by a function that writes frame files,
         and, for the real fill, the real ffmpeg writing a real video's frames onto a 320 KiB memory volume in a
         private namespace (unshare), grown afterwards as a person making room would.
Outputs: unittest results. No graphics card: hardware decoding is off in every case that runs ffmpeg.

Run from github_repo:  python3 tests/test_step0_room_pause.py
"""
import contextlib
import csv
import errno
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
for path in (HERE, SRC):
    if path not in sys.path:
        sys.path.insert(0, path)

import yaml  # noqa: E402

from test_step0_counts_refused_rows import MINIMAL_PARAMS, load_step0  # noqa: E402

PAUSED = 42
FRAMES = 10
IDS = ("MRS_T1_2023ann", "MRS_T1_2024ann", "MRS_T1_2025ann")
VIDEOS = ("TCRMP20231015_3D_MRS_T1.MOV", "TCRMP20241015_3D_MRS_T1.MOV", "TCRMP20251015_3D_MRS_T1.MOV")
FFMPEG_FULL = ("[vost#0:0/tiff @ 0x64e4e457c5c0] Error submitting a packet to the muxer: No space left on device\n"
               "[out#0/image2 @ 0x64e4e4504000] Error muxing a packet\nConversion failed!")
FFMPEG_FULL_EXIT = 228
PROBE = {"width": 64, "height": 48, "codec": "h264", "duration_s": 2.0, "nb_frames": 20, "container": "mov"}
UNSHARE = "/usr/bin/unshare"
FFMPEG = "/usr/bin/ffmpeg"
CHILD_FLAG = "--child-on-small-volume"
SMALL_VOLUME = "320k"      # holds one time point's frames and the logs, not two
BIG_VOLUME = "16m"
REAL_FRAMES = 12            # 12 frames of 64x48 at 16 bits a channel: about 220 KB a time point


class Project(object):
    """One project folder, three registry rows, and the calls a run makes."""

    def __init__(self, parent, floor=0, frames=FRAMES, videos_dir=None):
        self.dir = os.path.join(parent, "MRS_T1_3D")
        os.makedirs(self.dir)
        self.videos = videos_dir or self.dir
        params = yaml.safe_load(MINIMAL_PARAMS)
        params["processing"].update(frames_per_transect=frames, min_free_disk_gb=floor)
        with open(os.path.join(self.dir, "analysis_params.yaml"), "w") as fh:
            yaml.safe_dump(params, fh, sort_keys=False)
        for name in VIDEOS:
            path = os.path.join(self.videos, name)
            if not os.path.exists(path):
                open(path, "wb").close()
        self.rows = [{"readable_id": rid, "original_videos": video, "processing_location": self.dir,
                      "video_location": self.videos} for rid, video in zip(IDS, VIDEOS)]
        self.updates, self.notes = [], {}

    def _update(self, readable_id, **fields):
        self.updates.append((readable_id, fields))
        if "notes" in fields:
            self.notes[readable_id] = fields["notes"]

    def main(self, patches=()):
        """step0.main() once with the registry stubbed; returns (exit code or None, console text)."""
        start = len(self.updates)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            step0 = load_step0(self.dir)
        client = step0.registry_client
        row = lambda rid: dict(next(r for r in self.rows if r["readable_id"] == rid), notes=self.notes.get(rid, ""))
        with contextlib.ExitStack() as stack:
            for name, value in (("rows_for", lambda **kw: list(self.rows)), ("enabled", lambda: True),
                                ("update", self._update), ("configure", lambda params: None), ("row", row),
                                ("stage", lambda rid, step, stage: self._update(rid, stage=stage)),
                                ("facts", lambda *a, **k: None)):
                stack.enter_context(mock.patch.object(client, name, value))
            for make in patches:
                stack.enter_context(make(step0))
            code = None
            with contextlib.redirect_stdout(out):
                try:
                    step0.main()
                except SystemExit as stop:
                    code = stop.code
        self.last_updates = self.updates[start:]
        return code, out.getvalue()

    def tracking(self):
        """{readable id: status.csv row as a dict}."""
        with open(os.path.join(self.dir, "status.csv"), newline="") as fh:
            rows = list(csv.reader(fh))
        return {r[rows[0].index("Model ID")]: dict(zip(rows[0], r)) for r in rows[1:] if r}

    def frames(self, readable_id):
        """The frame files of a time point."""
        folder = os.path.join(self.dir, "frames", readable_id)
        return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


class FakeFfmpeg(object):
    """Stands in for step0._run_ffmpeg: writes frame files by the pattern, or fails as told."""

    def __init__(self, fail_video=None, partial=3, stderr=FFMPEG_FULL, code=FFMPEG_FULL_EXIT, fail_hardware=None):
        self.calls, self.fail_video, self.partial = [], fail_video, partial
        self.stderr, self.code, self.fail_hardware = stderr, code, fail_hardware

    def __call__(self, video_path, out_pattern, rate, start_number, hwaccel_args, progress_cb=None, window=None):
        name = os.path.basename(video_path)
        self.calls.append((name, list(hwaccel_args)))
        if hwaccel_args and self.fail_hardware and self.fail_video in (None, name):
            return subprocess.CompletedProcess([], self.fail_hardware[0], b"", self.fail_hardware[1].encode())
        failing = name == self.fail_video
        for i in range(self.partial if failing else FRAMES):
            with open(out_pattern % (start_number + i), "wb") as fh:
                fh.write(b"frame")
        if failing:
            return subprocess.CompletedProcess([], self.code, b"", self.stderr.encode())
        return subprocess.CompletedProcess([], 0, b"", b"")


def patched(fake, hardware=False):
    """The patches a unit case runs step 0 under: the probe, the decode choice and ffmpeg."""
    decode = ["-hwaccel", "cuda"] if hardware else []
    return (lambda s: mock.patch.object(s, "_probe_recording", lambda rid, path: dict(PROBE)),
            lambda s: mock.patch.object(s.videos, "hwaccel_args", lambda codec: list(decode)),
            lambda s: mock.patch.object(s, "_run_ffmpeg", fake))


class Step0Case(unittest.TestCase):
    def setUp(self):
        self.parent = tempfile.mkdtemp(prefix="step0_room_")
        self.addCleanup(shutil.rmtree, self.parent, True)

    def assert_paused_on_the_second(self, project, code):
        self.assertEqual(code, PAUSED)
        second, third = IDS[1], IDS[2]
        self.assertNotIn((second, {"stage": "failed"}), project.last_updates)
        self.assertIn("Voyager 1 paused for room in the extraction of " + second, project.notes.get(second, ""))
        self.assertIn("bytes free", project.notes[second])
        self.assertFalse([u for u in project.last_updates if u[0] == third])
        rows = project.tracking()
        self.assertEqual(rows[IDS[0]]["Step 0 complete"], "True")
        self.assertNotEqual(rows.get(second, {}).get("Step 0 complete"), "True")
        self.assertNotIn("Error", rows.get(second, {}).get("Status", ""))


class FullDiskInExtractionTests(Step0Case):
    def test_ffmpeg_out_of_room_pauses_and_keeps_its_frames(self):
        project = Project(self.parent)
        fake = FakeFfmpeg(fail_video=VIDEOS[1])
        code, said = project.main(patched(fake))
        self.assert_paused_on_the_second(project, code)
        self.assertEqual(len(project.frames(IDS[1])), 3)
        self.assertNotIn(VIDEOS[2], [name for name, _ in fake.calls])
        self.assertIn("make room on that disk, then press Resume.", said)

    def test_no_software_retry_after_a_full_disk_on_the_graphics_card(self):
        project = Project(self.parent)
        fake = FakeFfmpeg(fail_video=VIDEOS[1], fail_hardware=(FFMPEG_FULL_EXIT, FFMPEG_FULL))
        code, _ = project.main(patched(fake, hardware=True))
        self.assertEqual(code, PAUSED)
        self.assertEqual([c for c in fake.calls if c[0] == VIDEOS[1]], [(VIDEOS[1], ["-hwaccel", "cuda"])])

    def test_a_decode_failure_that_is_not_for_room_still_retries_in_software(self):
        project = Project(self.parent)
        fake = FakeFfmpeg(fail_hardware=(1, "Invalid data found when processing input"))
        code, _ = project.main(patched(fake, hardware=True))
        self.assertIn(code, (None, 0))
        self.assertEqual([c for c in fake.calls if c[0] == VIDEOS[1]],
                         [(VIDEOS[1], ["-hwaccel", "cuda"]), (VIDEOS[1], [])])


class EntryGuardTests(Step0Case):
    """A write out of room anywhere in step 0, outside the guarded extraction, still pauses it: run_main."""

    def _entry(self, failure):
        project = Project(self.parent)
        with contextlib.redirect_stdout(io.StringIO()):
            step0 = load_step0(project.dir)
        with mock.patch.object(step0, "main", side_effect=failure), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(BaseException) as caught:
                step0.run_main()
        return caught.exception

    def test_a_room_failure_anywhere_pauses(self):
        stop = self._entry(OSError(errno.ENOSPC, "No space left on device", self.parent))
        self.assertIsInstance(stop, SystemExit)
        self.assertEqual(stop.code, PAUSED)

    def test_any_other_failure_is_raised_as_it_was(self):
        stop = self._entry(RuntimeError("something else"))
        self.assertIsInstance(stop, RuntimeError)


class ResumeAfterRoomTests(Step0Case):
    def test_the_next_run_extracts_the_paused_time_point_whole_and_counts_it_right(self):
        project = Project(self.parent)
        project.main(patched(FakeFfmpeg(fail_video=VIDEOS[1])))
        fake = FakeFfmpeg()
        code, _ = project.main(patched(fake))
        self.assertIn(code, (None, 0))
        self.assertEqual([name for name, _ in fake.calls], [VIDEOS[1], VIDEOS[2]])
        rows = project.tracking()
        for readable_id in IDS:
            self.assertEqual(rows[readable_id]["Step 0 complete"], "True", readable_id)
            self.assertEqual(rows[readable_id]["Frames Extracted"], str(FRAMES), readable_id)
            self.assertEqual(len(project.frames(readable_id)), FRAMES, readable_id)


class FloorBeforeEachTimePointTests(Step0Case):
    def test_under_the_floor_after_the_first_pauses_before_the_second(self):
        project = Project(self.parent, floor=200)
        fake = FakeFfmpeg()

        def short_once_the_first_is_extracted(step0):
            real = step0.room.read_room

            def read(folder, floor):
                done = step0.get_transect_status(IDS[0]).get("Step 0 complete") == "True"
                free = (150 if done else 300) * step0.room.GIB
                return step0.room.RoomReading(real(folder, 0).folder, free, float(floor), "")
            return mock.patch.object(step0.room, "read_room", read)
        code, said = project.main(patched(fake) + (short_once_the_first_is_extracted,))
        self.assertEqual(code, PAUSED)
        self.assertEqual([name for name, _ in fake.calls], [VIDEOS[0]])
        self.assertIn("Voyager 1 paused for room before the extraction of " + IDS[1], said)
        self.assertIn("under its floor of 200 GiB", said)


def child_on_small_volume(volume, videos):
    """In the child: the real ffmpeg fills the 320 KiB volume on the second time point; grow it; run again."""
    project = Project(volume, frames=REAL_FRAMES, videos_dir=videos)
    no_card = (lambda s: mock.patch.object(s.videos, "hwaccel_args", lambda codec: []),)
    first_code, first_said = project.main(no_card)
    first = {"code": first_code, "said": first_said[-3000:], "notes": project.notes.get(IDS[1], ""),
             "failed": [u for u in project.last_updates if u[1].get("stage") == "failed"],
             "complete": {k: v.get("Step 0 complete") for k, v in project.tracking().items()},
             "third": [u for u in project.last_updates if u[0] == IDS[2]],
             "left": len(project.frames(IDS[1]))}
    subprocess.run(["mount", "-t", "tmpfs", "-o", "remount,size=" + BIG_VOLUME, "tmpfs", volume], check=True)
    second_code, _ = project.main(no_card)
    rows = project.tracking()
    print(json.dumps({"first": first, "second": {
        "code": second_code, "complete": {k: v.get("Step 0 complete") for k, v in rows.items()},
        "counted": {k: v.get("Frames Extracted") for k, v in rows.items()},
        "on_disk": {rid: len(project.frames(rid)) for rid in IDS}}}))


@unittest.skipUnless(os.path.exists(UNSHARE) and os.path.exists(FFMPEG), "unshare or ffmpeg is not installed")
class RealFullVolumeTests(unittest.TestCase):
    def test_the_real_ffmpeg_on_a_full_volume_pauses_and_the_run_after_room_is_made_finishes(self):
        parent = tempfile.mkdtemp(prefix="step0_room_volume_")
        self.addCleanup(shutil.rmtree, parent, True)
        videos, volume = os.path.join(parent, "videos"), os.path.join(parent, "volume")
        os.makedirs(videos)
        os.makedirs(volume)
        for name in VIDEOS:
            subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                            "testsrc=size=64x48:rate=10", "-t", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                            os.path.join(videos, name)], check=True, timeout=120)
        script = (f"mount -t tmpfs -o size={SMALL_VOLUME} tmpfs '{volume}' && "
                  f"'{sys.executable}' -B '{os.path.abspath(__file__)}' {CHILD_FLAG} '{volume}' '{videos}'")
        done = subprocess.run([UNSHARE, "-rm", "/bin/sh", "-c", script], capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stderr[-3000:])
        outcome = json.loads(done.stdout.strip().splitlines()[-1])
        first, second = outcome["first"], outcome["second"]
        self.assertEqual(first["code"], PAUSED, first["said"])
        self.assertIn("a write failed for want of room", first["notes"])
        self.assertIn("No space left on device", first["notes"])
        self.assertEqual(first["failed"], [])
        self.assertEqual(first["third"], [])
        self.assertEqual(first["complete"][IDS[0]], "True")
        self.assertNotEqual(first["complete"].get(IDS[1]), "True")
        self.assertGreater(first["left"], 0)
        self.assertIn(second["code"], (None, 0))
        self.assertEqual(second["complete"], {rid: "True" for rid in IDS})
        self.assertEqual(second["counted"], {rid: str(REAL_FRAMES) for rid in IDS})
        self.assertEqual(second["on_disk"], {rid: REAL_FRAMES for rid in IDS})


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == CHILD_FLAG:
        child_on_small_volume(sys.argv[2], sys.argv[3])
        sys.exit(0)
    unittest.main()

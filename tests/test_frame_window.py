"""The frame time window: step 0 can take its frames from one stretch of a video.

Two settings in a processing folder's analysis_params.yaml choose the stretch:
`processing.frame_window_start_s` (seconds from the start of the video) and
`processing.frame_window_s` (the stretch's length in seconds; 0 means the whole
video). With a window, ffmpeg seeks with `-ss <start> -t <length>` placed before
`-i`, and the frame rate is computed over the window instead of over the whole
video, so 150 frames from a 35 s window are spaced as a normal run spaces 1000
frames over a transect.

A parameter file without either key (every processing folder made before the
window existed) reads as no window and gives exactly today's ffmpeg command.

These tests stage step 0 against a throwaway project folder, as
tests/test_step0_counts_refused_rows.py does. No ffmpeg runs: the process call
is replaced by a stand-in that records the command and writes empty frame
files, and ffprobe is replaced by a fixed probe result. No video is opened,
no registry is written, and no graphics card is touched.

Run from github_repo:  python3 tests/test_frame_window.py
"""
import importlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SRC = os.path.join(REPO, "src")
LIB_DIR = os.path.join(
    os.environ.get("VICARIUS_ROOT", "/mnt/rip/vicarius_drive/vicarius"), "_METADATA", "3d")
for path in (SRC, LIB_DIR):
    if path not in sys.path:
        sys.path.insert(0, path)

PARAMS_HEAD = """
project:
  name: "frame window test"
  notes: ""
processing:
  tcrmp: false
  frames_per_transect: {frames}
  chunk_size: 1000
  use_gpu: false
  max_chunks_per_psx: 4
{window_lines}  metashape:
    defaults:
      downscale: 1
      keypoint_limit: 40000
      tiepoint_limit: 0
      reconstruction_uncertainty: 15
      projection_accuracy: 5
      reprojection_error: 0.5
      depth_downscale: 1
  step1_products:
    decimation_factor: 10
    smooth_strength: 4
"""

VIDEO_NAME = "TCRMP20231015_3D_TST_T1.MP4"
VIDEO_SECONDS = 61.2
VIDEO_FRAMES = 1836          # 30 frames a second over 61.2 s
READABLE_ID = "TCRMP20231015_3D_TST_T1"


def params_text(frames=150, start=None, length=None):
    """An analysis_params.yaml body. A window key whose value is None is left
    out of the file entirely, the shape of every folder made before the window
    existed; any other value is written as the given YAML text."""
    lines = ""
    if start is not None:
        lines += f"  frame_window_start_s: {start}\n"
    if length is not None:
        lines += f"  frame_window_s: {length}\n"
    return PARAMS_HEAD.format(frames=frames, window_lines=lines)


def load_step0(project_dir):
    """Import (or re-import) config and step0 against `project_dir`: config.py
    reads the project directory from argv at import time."""
    if "Metashape" not in sys.modules:
        sys.modules["Metashape"] = types.ModuleType("Metashape")
    saved_argv = sys.argv[:]
    sys.argv = ["step0", project_dir]
    try:
        if "config" in sys.modules:
            importlib.reload(sys.modules["config"])
        else:
            import config  # noqa: F401  (import-time side effects are the point)
        if "step0" in sys.modules:
            return importlib.reload(sys.modules["step0"])
        return importlib.import_module("step0")
    finally:
        sys.argv = saved_argv


class FakeFfmpeg:
    """Stands in for subprocess.Popen in step 0. Records each command and, on
    success, writes `frames` empty frame files through the command's output
    pattern, as ffmpeg would. `fail_first` makes the first call exit 1 (the
    hardware decode failing), so the software retry can be checked."""

    def __init__(self, frames, fail_first=False):
        self.frames = frames
        self.fail_first = fail_first
        self.commands = []

    def __call__(self, cmd, stdout=None, stderr=None):
        self.commands.append(list(cmd))
        failing = self.fail_first and len(self.commands) == 1
        outer = self

        class Proc:
            returncode = 1 if failing else 0

            def communicate(self, timeout=None):
                if failing:
                    return b"", b"cuda decode failed"
                outer._write_frames(cmd)
                return b"", b""

        return Proc()

    def _write_frames(self, cmd):
        pattern = cmd[-1]
        start = int(cmd[cmd.index("-start_number") + 1])
        for n in range(start, start + self.frames):
            with open(pattern % n, "wb"):
                pass


class FrameWindowCase(unittest.TestCase):
    """One throwaway project folder and one video stand-in per test."""

    def stage(self, **params):
        """Write the parameter file and import step 0 against it."""
        self.project_dir = tempfile.mkdtemp(prefix="frame_window_")
        self.addCleanup(shutil.rmtree, self.project_dir, ignore_errors=True)
        with open(os.path.join(self.project_dir, "analysis_params.yaml"), "w") as fh:
            fh.write(params_text(**params))
        self.step0 = load_step0(self.project_dir)
        self.video = os.path.join(self.project_dir, VIDEO_NAME)
        client = self.step0.registry_client
        for name, value in (("enabled", False), ("stage", None), ("update", None),
                            ("row", None)):
            patcher = mock.patch.object(client, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(self.step0.manifest, "append_event")
        patcher.start()
        self.addCleanup(patcher.stop)
        return self.step0

    def probe(self, duration=VIDEO_SECONDS, nb_frames=VIDEO_FRAMES):
        """A fixed ffprobe answer for the stand-in video."""
        return {"codec": "h264", "container": "mov,mp4", "width": 3840, "height": 2160,
                "fps": 30.0, "duration_s": duration, "nb_frames": nb_frames}

    def run_timepoint(self, fake, paths=None, probe=None, hw=()):
        """process_timepoint on the stand-in video(s); returns its result."""
        paths = paths or [self.video]
        with mock.patch.object(self.step0.subprocess, "Popen", side_effect=fake), \
                mock.patch.object(self.step0.videos, "probe", return_value=probe or self.probe()), \
                mock.patch.object(self.step0.videos, "hwaccel_args", return_value=list(hw)):
            return self.step0.process_timepoint(READABLE_ID, paths, tcrmp=False)

    def notes(self):
        """The status.csv Notes cell step 0 wrote for the timepoint."""
        return self.step0.get_transect_status(READABLE_ID).get("Notes", "")

    def fps_of(self, cmd):
        """The fps value of one ffmpeg command's -vf argument, as a float."""
        match = re.fullmatch(r"fps=(.+)", cmd[cmd.index("-vf") + 1])
        self.assertIsNotNone(match, cmd)
        return float(match.group(1))


class WholeVideo(FrameWindowCase):
    def test_window_zero_is_whole_video(self):
        step0 = self.stage(frames=150, start=0, length=0)
        self.assertEqual((step0.FRAME_WINDOW_START_S, step0.FRAME_WINDOW_S), (0.0, 0.0))
        self.assertIsNone(step0.frame_window(VIDEO_SECONDS, VIDEO_NAME, 0, 0))
        fake = FakeFfmpeg(150)
        self.assertEqual(self.run_timepoint(fake), (READABLE_ID, True))
        cmd = fake.commands[0]
        self.assertNotIn("-ss", cmd)
        self.assertNotIn("-t", cmd)
        self.assertAlmostEqual(self.fps_of(cmd), 150 / VIDEO_SECONDS)
        self.assertNotIn("window", self.notes())

    def test_params_without_window_keys_keep_todays_command(self):
        # Every processing folder made before the window existed: no key at all.
        step0 = self.stage(frames=150)
        self.assertEqual((step0.FRAME_WINDOW_START_S, step0.FRAME_WINDOW_S), (0.0, 0.0))
        fake = FakeFfmpeg(150)
        self.assertEqual(self.run_timepoint(fake, hw=("-hwaccel", "cuda")), (READABLE_ID, True))
        frames_dir = os.path.join(self.project_dir, "frames", READABLE_ID)
        pattern = os.path.join(frames_dir, "TCRMP20231015_3D_TST_T1_%05d.tiff")
        todays = ["ffmpeg", "-hwaccel", "cuda", "-i", self.video,
                  "-vf", f"fps={150 / VIDEO_SECONDS}",
                  "-c:v", "tiff", "-pix_fmt", "rgb48le", "-compression_level", "0",
                  "-start_number", "1", pattern]
        self.assertEqual(fake.commands, [todays])
        self.assertEqual(self.notes(),
                         f"Extracted 150 frames from {VIDEO_SECONDS:.2f}s of video across 1 part(s).")


class WindowedVideo(FrameWindowCase):
    def test_window_rate_over_window(self):
        step0 = self.stage(frames=150, start=26, length=35)
        self.assertEqual(step0.frame_window(VIDEO_SECONDS, VIDEO_NAME, 26, 35), (26.0, 35.0))
        fake = FakeFfmpeg(150)
        self.assertEqual(self.run_timepoint(fake, hw=("-hwaccel", "cuda")), (READABLE_ID, True))
        cmd = fake.commands[0]
        # -ss and -t are input options: both sit before -i, the seek is ffmpeg's fast one.
        self.assertLess(cmd.index("-ss"), cmd.index("-i"))
        self.assertLess(cmd.index("-t"), cmd.index("-i"))
        self.assertEqual(float(cmd[cmd.index("-ss") + 1]), 26.0)
        self.assertEqual(float(cmd[cmd.index("-t") + 1]), 35.0)
        self.assertAlmostEqual(self.fps_of(cmd), 150 / 35)
        self.assertEqual(self.step0.get_transect_status(READABLE_ID)["Frames Extracted"], "150")
        self.assertIn("35.00 s window from 26.00 s", self.notes())

    def test_window_from_the_start_needs_no_start_value(self):
        self.stage(frames=100, length=20)
        fake = FakeFfmpeg(100)
        self.assertEqual(self.run_timepoint(fake), (READABLE_ID, True))
        cmd = fake.commands[0]
        self.assertEqual(float(cmd[cmd.index("-ss") + 1]), 0.0)
        self.assertEqual(float(cmd[cmd.index("-t") + 1]), 20.0)
        self.assertAlmostEqual(self.fps_of(cmd), 100 / 20)

    def test_window_ending_exactly_at_the_end_is_accepted(self):
        step0 = self.stage(frames=150, start=26.2, length=35)
        self.assertEqual(step0.frame_window(VIDEO_SECONDS, VIDEO_NAME, 26.2, 35), (26.2, 35.0))
        # Within a millisecond of the end counts as the end; past that is refused.
        self.assertEqual(step0.frame_window(VIDEO_SECONDS, VIDEO_NAME, 26.2005, 35), (26.2005, 35.0))
        with self.assertRaises(ValueError):
            step0.frame_window(VIDEO_SECONDS, VIDEO_NAME, 26.21, 35)

    def test_software_retry_keeps_the_window(self):
        self.stage(frames=150, start=26, length=35)
        fake = FakeFfmpeg(150, fail_first=True)
        self.assertEqual(self.run_timepoint(fake, hw=("-hwaccel", "cuda")), (READABLE_ID, True))
        self.assertEqual(len(fake.commands), 2)
        hardware, software = fake.commands
        self.assertIn("-hwaccel", hardware)
        self.assertNotIn("-hwaccel", software)
        for cmd in (hardware, software):
            self.assertEqual(float(cmd[cmd.index("-ss") + 1]), 26.0)
            self.assertEqual(float(cmd[cmd.index("-t") + 1]), 35.0)

    def test_window_clamps_to_frames_inside_window(self):
        # 10 s of a 30 frames a second video holds 300 frames; asking for 1000
        # would make ffmpeg duplicate frames, so the request is cut to 300.
        self.stage(frames=1000, start=5, length=10)
        fake = FakeFfmpeg(300)
        with self.assertLogs(level="WARNING") as logged:
            self.assertEqual(self.run_timepoint(fake), (READABLE_ID, True))
        self.assertAlmostEqual(self.fps_of(fake.commands[0]), 300 / 10)
        self.assertTrue(any("300" in line for line in logged.output), logged.output)


class Refusals(FrameWindowCase):
    def assert_refused_before_ffmpeg(self, fake, *words):
        """The timepoint failed, ffmpeg never ran, no frame folder was made,
        and the reason in status.csv carries every word given."""
        self.assertEqual(self.run_timepoint(fake), (READABLE_ID, False))
        self.assertEqual(fake.commands, [])
        self.assertFalse(os.path.exists(os.path.join(self.project_dir, "frames", READABLE_ID)))
        status = self.step0.get_transect_status(READABLE_ID)
        self.assertEqual(status["Step 0 complete"], "False")
        for word in words:
            self.assertIn(word, status["Notes"])

    def test_window_past_end_refused(self):
        step0 = self.stage(frames=150, start=30, length=35)
        with self.assertRaises(ValueError) as caught:
            step0.frame_window(VIDEO_SECONDS, VIDEO_NAME, 30, 35)
        sentence = str(caught.exception)
        for word in (VIDEO_NAME, "30.00", "65.00", "61.20", "nothing was extracted"):
            self.assertIn(word, sentence)
        self.assert_refused_before_ffmpeg(FakeFfmpeg(150), VIDEO_NAME, "past the end")

    def test_window_starting_after_the_end_refused(self):
        step0 = self.stage(frames=150, start=90, length=5)
        with self.assertRaises(ValueError):
            step0.frame_window(VIDEO_SECONDS, VIDEO_NAME, 90, 5)
        self.assert_refused_before_ffmpeg(FakeFfmpeg(150), "past the end")

    def test_negative_window_refused(self):
        for key, start, length in (("frame_window_s", 0, -5), ("frame_window_start_s", -1, 10)):
            with self.subTest(key=key):
                with self.assertRaises(ValueError) as caught:
                    self.stage(frames=150, start=start, length=length)
                self.assertIn(f"processing.{key}", str(caught.exception))
                self.assertIn("analysis_params.yaml", str(caught.exception))
        # The same rule holds when frame_window is called directly.
        self.stage(frames=150)
        for start, length in ((0, -5), (-1, 10)):
            with self.subTest(start=start, length=length), self.assertRaises(ValueError):
                self.step0.frame_window(VIDEO_SECONDS, VIDEO_NAME, start, length)

    def test_hostile_window_values_refused(self):
        for text in ('"35"', "1e3", "true", ".nan", ".inf", "-.inf", "[35]", "{a: 1}", "null",
                     '"35; rm -rf /"', '"35\\u0000"'):
            with self.subTest(value=text):
                with self.assertRaises(ValueError) as caught:
                    self.stage(frames=150, start=0, length=text)
                self.assertIn("processing.frame_window_s", str(caught.exception))

    def test_start_without_length_refused(self):
        step0 = self.stage(frames=150, start=10, length=0)
        with self.assertRaises(ValueError) as caught:
            step0.frame_window(VIDEO_SECONDS, VIDEO_NAME, 10, 0)
        self.assertIn("processing.frame_window_s", str(caught.exception))
        self.assert_refused_before_ffmpeg(FakeFfmpeg(150), "processing.frame_window_s")

    def test_huge_window_refused(self):
        self.stage(frames=150, start=0, length="1.0e+300")
        self.assert_refused_before_ffmpeg(FakeFfmpeg(150), "past the end")

    def test_window_holding_no_frame_refused(self):
        # 0.01 s of a 30 frames a second video holds no whole frame.
        self.stage(frames=150, start=5, length=0.01)
        self.assert_refused_before_ffmpeg(FakeFfmpeg(150), "no whole frame")

    def test_window_refused_for_multi_part(self):
        self.stage(frames=150, start=0, length=35)
        second = os.path.join(self.project_dir, "TCRMP20231015_3D_TST_T1_2.MP4")
        fake = FakeFfmpeg(150)
        self.assertEqual(self.run_timepoint(fake, paths=[self.video, second]), (READABLE_ID, False))
        self.assertEqual(fake.commands, [])
        self.assertIn("2 parts", self.notes())

    def test_unknown_duration_refused_with_window(self):
        step0 = self.stage(frames=150, start=0, length=35)
        for bad in (None, 0, -1.0, float("nan")):
            with self.subTest(duration=bad), self.assertRaises(ValueError):
                step0.frame_window(bad, VIDEO_NAME, 0, 35)


class ModuleDeclaresTheWindow(unittest.TestCase):
    def test_module_yaml_declares_both_window_parameters(self):
        with open(os.path.join(REPO, "module.yaml")) as fh:
            parameters = {p["name"]: p for p in yaml.safe_load(fh)["parameters"]}
        for name in ("frame_window_start_s", "frame_window_s"):
            with self.subTest(name=name):
                self.assertIn(name, parameters)
                declared = parameters[name]
                self.assertEqual(declared["analysis_path"], f"processing.{name}")
                self.assertEqual(declared["type"], "float")
                self.assertEqual(declared["default"], 0)
                self.assertTrue(declared.get("description", "").strip())
                for banned in ("\u2014", "\u2013", " la" + "nd", "U" + "VI"):
                    self.assertNotIn(banned, declared["description"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

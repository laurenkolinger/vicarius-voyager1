"""
Module:  tests/test_room.py
Purpose: Pin src/room.py, the classifier that tells a write that failed for want of room from every other failure,
         and the reading of the room a folder's disk has left. The error shapes are real ones: Metashape 2.2's
         full temp disk of 2026-05-02 (vicarius/_DOCS/archive/incidents/INCIDENT_2026-05_parallel_step1_flc_t6.md),
         Python's OSError, and ffmpeg 6.1.1's output when its frames filled a 200 KiB volume (captured in the
         read-only sandbox on 2026-12-31, exit status 228).
Inputs:  none; a throwaway folder for the room readings.
Outputs: unittest results.

Run from github_repo:  python3 tests/test_room.py
"""
import errno
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))

import room  # noqa: E402

METASHAPE_FULL_TEMP = "No space left on device (28): /tmp/tmp.Q1w2/depth_maps_pyramids/pyramids2.data"
FFMPEG_FULL_VOLUME = (
    "frame=    0 fps=0.0 q=0.0 size=       0kB time=N/A bitrate=N/A speed=N/A    "
    "[vost#0:0/tiff @ 0x64e4e457c5c0] Error submitting a packet to the muxer: No space left on device\n"
    "[out#0/image2 @ 0x64e4e4504000] Error muxing a packet\n"
    "frame=   13 fps=0.0 q=-0.0 Lsize=N/A time=00:00:02.90 bitrate=N/A speed=66.8x\n"
    "Conversion failed!")
NOT_ROOM = (
    RuntimeError("no tie points after alignment for TST_T1_2023ann: alignment produced nothing to filter"),
    RuntimeError("Allocation error : not enough memory"),
    RuntimeError("cannot get free space"),
    RuntimeError("stand-in failure at buildModel"),
    RuntimeError("Can't open project: stand-in refuses to open it"),
    ValueError("Frames directory not found: /x/frames/TST_T1_2023ann"),
    PermissionError(errno.EACCES, "Permission denied", "/x/status.csv"),
    FileNotFoundError(errno.ENOENT, "No such file or directory", "/x/y"),
    OSError(errno.EIO, "Input/output error"),
    OSError(errno.EFBIG, "File too large"),
    MemoryError(),
    "Hardware-accelerated ffmpeg failed: Invalid data found when processing input",
    "", None, 42, b"\xff\xfe")
GIB = 1024 ** 3


class RoomFailureTests(unittest.TestCase):
    """is_room_failure() says True for a write that failed for want of room and False for anything else."""

    def test_metashape_full_temp_disk_text_is_room(self):
        self.assertTrue(room.is_room_failure(RuntimeError(METASHAPE_FULL_TEMP)))

    def test_python_enospc_is_room_by_its_number(self):
        self.assertTrue(room.is_room_failure(OSError(errno.ENOSPC, "No space left on device", "/x/status.csv")))

    def test_a_quota_is_room_too(self):
        self.assertTrue(room.is_room_failure(OSError(errno.EDQUOT, "Disk quota exceeded")))

    def test_an_enospc_with_another_sentence_is_room_by_its_number(self):
        self.assertTrue(room.is_room_failure(OSError(errno.ENOSPC, "write failed")))

    def test_ffmpeg_full_volume_output_is_room(self):
        self.assertTrue(room.is_room_failure(FFMPEG_FULL_VOLUME))
        self.assertTrue(room.is_room_failure(FFMPEG_FULL_VOLUME.encode()))

    def test_a_room_failure_wrapped_in_another_error_is_room(self):
        try:
            try:
                raise OSError(errno.ENOSPC, "No space left on device")
            except OSError as inner:
                raise RuntimeError("Can't save document: write error") from inner
        except RuntimeError as outer:
            self.assertTrue(room.is_room_failure(outer))

    def test_a_room_failure_met_while_handling_another_is_room(self):
        try:
            try:
                raise ValueError("first")
            except ValueError:
                raise OSError(errno.ENOSPC, "No space left on device")
        except OSError as outer:
            self.assertTrue(room.is_room_failure(outer))

    def test_every_other_failure_is_not_room(self):
        for failure in NOT_ROOM:
            with self.subTest(failure=repr(failure)):
                self.assertFalse(room.is_room_failure(failure))

    def test_a_cycle_of_causes_ends(self):
        first, second = RuntimeError("a"), RuntimeError("b")
        first.__cause__, second.__cause__ = second, first
        self.assertFalse(room.is_room_failure(first))

    def test_an_error_whose_text_cannot_be_read_is_not_room(self):
        class Hostile(Exception):
            def __str__(self):
                raise RuntimeError("no text")
        self.assertFalse(room.is_room_failure(Hostile()))

    def test_a_huge_text_is_read_only_to_its_bound_from_its_end(self):
        # ffmpeg says why it failed in its last lines, so the end of a long output is the part that is read.
        filler = "x" * (room.MAX_TEXT_CHARS * 3)
        self.assertFalse(room.is_room_failure("No space left on device " + filler))
        self.assertTrue(room.is_room_failure(filler + " No space left on device"))

    def test_the_words_are_matched_whatever_their_case(self):
        self.assertTrue(room.is_room_failure("write: NO SPACE LEFT ON DEVICE"))


class PathInTextTests(unittest.TestCase):
    """path_in_text() finds the first absolute path an error names."""

    def test_the_metashape_path(self):
        self.assertEqual(room.path_in_text(METASHAPE_FULL_TEMP), "/tmp/tmp.Q1w2/depth_maps_pyramids/pyramids2.data")

    def test_the_python_path(self):
        text = str(OSError(errno.ENOSPC, "No space left on device", "/mnt/x/status.csv"))
        self.assertEqual(room.path_in_text(text), "/mnt/x/status.csv")

    def test_no_path(self):
        self.assertIsNone(room.path_in_text("Conversion failed!"))
        self.assertIsNone(room.path_in_text(None))


class RoomReadingTests(unittest.TestCase):
    """read_room() reads the free bytes of a folder's disk once and compares them with the floor."""

    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="room_test_")
        self.addCleanup(shutil.rmtree, self.folder, True)

    def _free(self, free_bytes):
        return mock.patch.object(room.os, "statvfs", return_value=mock.Mock(f_bavail=free_bytes, f_frsize=1))

    def test_enough_room(self):
        with self._free(300 * GIB):
            reading = room.read_room(self.folder, 200)
        self.assertFalse(reading.short)
        self.assertEqual(reading.free, 300 * GIB)

    def test_under_the_floor(self):
        with self._free(150 * GIB):
            self.assertTrue(room.read_room(self.folder, 200).short)

    def test_a_floor_of_zero_is_off(self):
        with self._free(0):
            self.assertFalse(room.read_room(self.folder, 0).short)

    def test_the_bytes_free_to_a_user_are_read_not_the_disk_size_or_the_reserved_blocks(self):
        # A real statvfs result: 10 TiB in all, 250 GiB free counting the blocks kept for root, 150 GiB free to
        # a user. Only the last is room a build can use, so a reading of either of the others would pass the floor.
        block = 4096
        stats = os.statvfs_result((block, block, 10 * 1024 * GIB // block, 250 * GIB // block,
                                   150 * GIB // block, 1000, 1000, 1000, 0, 255))
        with mock.patch.object(room.os, "statvfs", return_value=stats):
            reading = room.read_room(self.folder, 200)
        self.assertEqual(reading.free, 150 * GIB)
        self.assertTrue(reading.short)

    def test_a_missing_folder_is_read_on_its_nearest_folder(self):
        with self._free(5 * GIB) as statvfs:
            reading = room.read_room(os.path.join(self.folder, "not", "made", "yet"), 200)
        statvfs.assert_called_once_with(self.folder)
        self.assertEqual(reading.free, 5 * GIB)

    def test_a_disk_that_cannot_be_read_is_short_and_says_why(self):
        with mock.patch.object(room.os, "statvfs", side_effect=OSError(errno.EIO, "Input/output error")):
            reading = room.read_room(self.folder, 200)
        self.assertTrue(reading.short)
        self.assertIsNone(reading.free)
        self.assertIn("Input/output error", reading.error)

    def test_the_real_disk_is_read(self):
        reading = room.read_room(self.folder, 0)
        self.assertIsInstance(reading.free, int)
        self.assertGreaterEqual(reading.free, 0)

    def test_a_bad_floor_is_refused(self):
        for floor in (-1, "200", None, float("nan")):
            with self.subTest(floor=floor):
                with self.assertRaises(ValueError):
                    room.read_room(self.folder, floor)


class FloorFromParamsTests(unittest.TestCase):
    """floor_gib() reads processing.min_free_disk_gb, the one floor the launcher and the steps share."""

    def test_the_setting(self):
        self.assertEqual(room.floor_gib({"processing": {"min_free_disk_gb": 350}}), 350.0)

    def test_the_default_when_missing(self):
        self.assertEqual(room.floor_gib({}), room.DEFAULT_FLOOR_GIB)
        self.assertEqual(room.floor_gib({"processing": None}), room.DEFAULT_FLOOR_GIB)

    def test_zero_turns_it_off(self):
        self.assertEqual(room.floor_gib({"processing": {"min_free_disk_gb": 0}}), 0.0)

    def test_a_setting_that_is_not_a_number_gives_the_default_and_says_so(self):
        said = []
        for value in ("lots", -5, [1], float("inf")):
            with self.subTest(value=value):
                floor = room.floor_gib({"processing": {"min_free_disk_gb": value}}, say=said.append)
                self.assertEqual(floor, room.DEFAULT_FLOOR_GIB)
        self.assertEqual(len(said), 4)
        self.assertIn("min_free_disk_gb", said[0])


class PauseSentenceTests(unittest.TestCase):
    """pause_sentence() is one plain sentence that names the folder, the free bytes read and what to do."""

    def test_the_floor_sentence(self):
        reading = room.RoomReading("/mnt/tear/3d/processing/TST_T1_3D", 12345678, 200.0, "")
        sentence = room.pause_sentence(reading, "before the build of TST_T1_2024ann")
        self.assertEqual(
            sentence,
            "Voyager 1 paused for room before the build of TST_T1_2024ann: /mnt/tear/3d/processing/TST_T1_3D has "
            "12,345,678 bytes free (0.0 GiB), under its floor of 200 GiB; make room on that disk, then press Resume.")

    def test_the_write_sentence_names_the_failed_write(self):
        reading = room.RoomReading("/tmp/tmp.Q1w2", 0, 200.0, "")
        sentence = room.pause_sentence(reading, "in the build of TST_T1_2024ann", cause=METASHAPE_FULL_TEMP)
        self.assertIn("a write failed for want of room (" + METASHAPE_FULL_TEMP + ")", sentence)
        self.assertIn("/tmp/tmp.Q1w2 has 0 bytes free (0.0 GiB)", sentence)
        self.assertTrue(sentence.endswith("make room on that disk, then press Resume."))

    def test_an_unread_disk_says_so(self):
        reading = room.RoomReading("/mnt/tear/x", None, 200.0, "OSError: [Errno 5] Input/output error")
        sentence = room.pause_sentence(reading, "before the extraction of TST_T1_2024ann")
        self.assertIn("the free room of /mnt/tear/x could not be read (OSError: [Errno 5] Input/output error)",
                      sentence)

    def test_one_sentence_without_dashes_or_line_breaks(self):
        cause = "line one\nline two " + "y" * 2000
        sentence = room.pause_sentence(room.RoomReading("/x", 1, 200.0, ""), "in the extraction of A", cause=cause)
        self.assertEqual(sentence.count("\n"), 0)
        self.assertLessEqual(len(sentence), room.MAX_SENTENCE_CHARS)
        self.assertEqual(sentence.count(". "), 0)
        for dash in ("—", "–"):
            self.assertNotIn(dash, sentence)

    def test_where_a_write_failed_is_the_folder_of_the_path_it_names(self):
        existing = tempfile.mkdtemp(prefix="room_where_")
        self.addCleanup(shutil.rmtree, existing, True)
        failure = OSError(errno.ENOSPC, "No space left on device", os.path.join(existing, "a", "b.data"))
        self.assertEqual(room.failed_folder(failure, "/fallback"), existing)
        self.assertEqual(room.failed_folder(RuntimeError("Conversion failed!"), "/fallback"), "/fallback")


if __name__ == "__main__":
    unittest.main()

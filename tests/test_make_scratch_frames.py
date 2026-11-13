"""
Module:  tests/test_make_scratch_frames.py
Purpose: Pin tests/headless/make_scratch_frames.py on a few tiny generated images: the middle consecutive
         frames, the reduced size, nothing written into the source, and the refusals.
Run from github_repo:  python3 tests/test_make_scratch_frames.py
"""
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "headless"))

import make_scratch_frames as msf  # noqa: E402

SIZE = (40, 20)


def make_source(folder, total):
    """`total` tiny jpg frames named frame_000.jpg upward, plus a text file that must be ignored."""
    from PIL import Image
    for index in range(total):
        Image.new("RGB", SIZE, (index, 0, 0)).save(os.path.join(folder, "frame_%03d.jpg" % index))
    with open(os.path.join(folder, "notes.txt"), "w") as fh:
        fh.write("x")


class FramesTests(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="frames-")
        self.addCleanup(shutil.rmtree, self.base, True)
        self.source = os.path.join(self.base, "src")
        os.makedirs(self.source)
        make_source(self.source, 10)
        self.dest = os.path.join(self.base, "dest")

    def test_the_middle_consecutive_frames_at_quarter_size(self):
        from PIL import Image
        written, tool = msf.make_frames(self.source, self.dest, count=4)
        self.assertEqual([p.name for p in written], ["frame_003.jpg", "frame_004.jpg", "frame_005.jpg", "frame_006.jpg"])
        with Image.open(written[0]) as image:
            self.assertEqual(image.size, (10, 5))
        self.assertIn(tool, ("pillow", "convert"))

    def test_tiff_frames_are_read_and_written_as_jpg(self):
        """Edit bench frames are tiff; the reduced copies carry the jpg ending and are jpg inside."""
        from PIL import Image
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        source, dest = os.path.join(base, "src"), os.path.join(base, "out")
        os.mkdir(source)
        for index in range(6):
            Image.new("RGB", SIZE, (0, index, 0)).save(os.path.join(source, "frame_%03d.tiff" % index))
        written, _tool = msf.make_frames(source, dest, count=4, scale=0.5)
        self.assertEqual([os.path.basename(str(w)) for w in written],
                         ["frame_001.jpg", "frame_002.jpg", "frame_003.jpg", "frame_004.jpg"])
        with Image.open(str(written[0])) as image:
            self.assertEqual((image.format, image.size), ("JPEG", (20, 10)))


    def test_the_source_is_never_written(self):
        before = sorted((n, os.stat(os.path.join(self.source, n)).st_mtime_ns) for n in os.listdir(self.source))
        msf.make_frames(self.source, self.dest, count=4)
        after = sorted((n, os.stat(os.path.join(self.source, n)).st_mtime_ns) for n in os.listdir(self.source))
        self.assertEqual(before, after)

    def test_an_existing_non_empty_dest_is_refused(self):
        os.makedirs(self.dest)
        with open(os.path.join(self.dest, "keep.jpg"), "w") as fh:
            fh.write("x")
        with self.assertRaises(msf.Refused):
            msf.make_frames(self.source, self.dest, count=4)
        self.assertEqual(os.listdir(self.dest), ["keep.jpg"])

    def test_an_empty_existing_dest_is_used(self):
        os.makedirs(self.dest)
        written, _ = msf.make_frames(self.source, self.dest, count=2)
        self.assertEqual(len(written), 2)

    def test_dests_under_refused_roots_are_refused(self):
        for root in msf.REFUSED_ROOTS:
            with self.subTest(root=root):
                with self.assertRaises(msf.Refused):
                    msf.checked_dest(os.path.join(root, "scratch_frames_never_made"))

    def test_too_few_frames_and_bad_arguments_are_refused(self):
        for kwargs in ({"count": 11}, {"count": 0}, {"count": 2, "scale": 0}, {"count": 2, "scale": 2}):
            with self.subTest(**kwargs):
                with self.assertRaises(msf.Refused):
                    msf.make_frames(self.source, self.dest, **kwargs)
        with self.assertRaises(msf.Refused):
            msf.make_frames(os.path.join(self.base, "missing"), self.dest, count=1)
        self.assertFalse(os.path.exists(self.dest))

    def test_main_returns_the_exit_codes(self):
        self.assertEqual(msf.main(["--source", self.source, "--dest", self.dest, "--count", "3"]), 0)
        self.assertEqual(msf.main(["--source", self.source, "--dest", self.dest, "--count", "3"]), 2)

    def test_a_corrupt_frame_is_a_refusal_not_a_crash(self):
        with open(os.path.join(self.source, "frame_004.jpg"), "w") as fh:
            fh.write("not a jpeg")
        self.assertEqual(msf.main(["--source", self.source, "--dest", self.dest, "--count", "4"]), 2)


if __name__ == "__main__":
    unittest.main()

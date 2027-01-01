"""Tests for tests/headless/synthetic_frames.py: the made-up photos R20 builds its tiny project from."""
import hashlib
import os
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent / "headless"))
import synthetic_frames  # noqa: E402

MIN = synthetic_frames.MIN_COUNT


def digest(path):
    """SHA-256 of a file."""
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


class SyntheticFramesTest(unittest.TestCase):
    """make_frames: same seed same bytes, other seed other photos, bad input refused, nothing written over."""

    def test_count_names_and_size(self):
        """The folder gets `count` jpg photos named in order, each 640 x 480."""
        from PIL import Image
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as tmp:
            paths = synthetic_frames.make_frames(pathlib.Path(tmp) / "a", 1, MIN)
            self.assertEqual([os.path.basename(p) for p in paths], ["frame_%06d.jpg" % i for i in range(1, MIN + 1)])
            self.assertEqual(Image.open(paths[0]).size, (synthetic_frames.WIDTH, synthetic_frames.HEIGHT))

    def test_same_seed_same_bytes_other_seed_other_photos(self):
        """A seed fixes every photo byte for byte; another seed gives a different scene."""
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as tmp:
            root = pathlib.Path(tmp)
            first = synthetic_frames.make_frames(root / "a", 3, MIN)
            again = synthetic_frames.make_frames(root / "b", 3, MIN)
            other = synthetic_frames.make_frames(root / "c", 4, MIN)
            self.assertEqual([digest(p) for p in first], [digest(p) for p in again])
            self.assertNotEqual(digest(first[0]), digest(other[0]))

    def test_refuses_bad_input_and_a_folder_with_files(self):
        """A bad count or seed raises ValueError; a folder that holds a file raises FileExistsError and keeps it."""
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as tmp:
            root = pathlib.Path(tmp)
            for count in (MIN - 1, synthetic_frames.MAX_COUNT + 1, "6", 6.0, True, None):
                with self.assertRaises(ValueError):
                    synthetic_frames.make_frames(root / "x", 1, count)
            for seed in ("1", 1.5, True, None):
                with self.assertRaises(ValueError):
                    synthetic_frames.make_frames(root / "x", seed, MIN)
            self.assertFalse((root / "x").exists())
            (root / "held").mkdir()
            (root / "held" / "keep.txt").write_text("mine")
            with self.assertRaises(FileExistsError):
                synthetic_frames.make_frames(root / "held", 1, MIN)
            self.assertEqual((root / "held" / "keep.txt").read_text(), "mine")


if __name__ == "__main__":
    unittest.main()

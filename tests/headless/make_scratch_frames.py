#!/usr/bin/python3
"""
Module:  tests/headless/make_scratch_frames.py
Purpose: Make the frames folder the real rebuild check reads: `count` consecutive frames from the middle of
         a folder of jpg or tiff frames, reduced to a quarter of their size, written into a scratch folder.
Inputs:  --source <folder of jpg or tiff frames, read only> --dest <new or empty scratch folder>
         [--count 60] [--scale 0.25]
Outputs: `count` jpg files in <dest>, named for the source frames, always with the jpg ending. Nothing is written into the source.
         Pillow does the resizing when /usr/bin/python3 has it; otherwise ImageMagick's `convert`.
         Exit 0 made, 2 refused (a dest under a refused root, a dest that is not empty, too few frames).

Run: /usr/bin/python3 tests/headless/make_scratch_frames.py --source <frames> --dest <scratch> --count 60
"""
import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

REFUSED_ROOTS = ("/mnt/rip/driver_staging", "/mnt/rip/vicarius_drive", "/mnt/tear", "/volume")
DEFAULT_COUNT = 60
DEFAULT_SCALE = 0.25
# Voyager 1 frames on the edit bench are tiff; a reduced copy is always written as jpg.
FRAME_SUFFIXES = (".jpg", ".jpeg", ".tif", ".tiff")
CONVERT_TIMEOUT_S = 120
EXIT_OK, EXIT_REFUSED = 0, 2


class Refused(Exception):
    """The frames cannot be made; the message is the one sentence that says why."""


def middle_frames(source, count):
    """`count` consecutive jpg or tiff files from the middle of the sorted list in folder `source`.

    Raises:
        Refused: the source is not a folder or holds fewer than `count` frames.
    """
    folder = Path(source)
    if not folder.is_dir():
        raise Refused("The source %s is not a folder." % source)
    files = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in FRAME_SUFFIXES)
    if len(files) < count:
        raise Refused("The source %s holds %d jpg or tiff frames, fewer than the %d asked for." % (source, len(files), count))
    start = (len(files) - count) // 2
    return files[start:start + count]


def checked_dest(dest):
    """The destination as a Path: not under a refused root, and missing or empty.

    Raises:
        Refused: otherwise.
    """
    real = os.path.realpath(dest)
    if real.startswith(REFUSED_ROOTS):
        raise Refused("%s is a live, bench, Workbench or network path; scratch frames go elsewhere." % real)
    path = Path(real)
    if path.exists() and (not path.is_dir() or any(path.iterdir())):
        raise Refused("%s exists and is not an empty folder." % real)
    return path


def resizer():
    """Which tool resizes: "pillow", "convert", or None."""
    try:
        import PIL  # noqa: F401
        return "pillow"
    except ImportError:
        return "convert" if shutil.which("convert") else None


def write_resized(tool, source, target, scale):
    """Write a jpg copy of image `source` at `scale` times its size to `target` with `tool`."""
    if tool == "pillow":
        from PIL import Image
        with Image.open(source) as image:
            size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
            image.convert("RGB").resize(size, Image.LANCZOS).save(target, "JPEG", quality=92)
        return
    subprocess.run(["convert", str(source), "-resize", "%d%%" % round(scale * 100), str(target)],
                   check=True, timeout=CONVERT_TIMEOUT_S, capture_output=True)


def make_frames(source, dest, count=DEFAULT_COUNT, scale=DEFAULT_SCALE):
    """Write the reduced middle frames into `dest`; return (list of written paths, tool used).

    Raises:
        Refused: a bad destination, too few frames, a scale outside 0..1, or no resizing tool.
    """
    if not 0 < scale <= 1 or count < 1:
        raise Refused("The scale must be above 0 and at most 1, and the count at least 1.")
    target = checked_dest(dest)
    frames = middle_frames(source, count)
    tool = resizer()
    if tool is None:
        raise Refused("Neither Pillow nor ImageMagick convert is installed here.")
    target.mkdir(parents=True, exist_ok=True)
    written = []
    for frame in frames:
        out = target / (frame.stem + ".jpg")
        write_resized(tool, frame, out, scale)
        written.append(out)
    return written, tool


def main(argv=None):
    """Parse the arguments, make the frames, print what was done; return the exit code."""
    parser = argparse.ArgumentParser(description="Reduced middle frames for the real rebuild check.")
    parser.add_argument("--source", required=True)
    parser.add_argument("--dest", required=True)
    parser.add_argument("--count", type=int, default=DEFAULT_COUNT)
    parser.add_argument("--scale", type=float, default=DEFAULT_SCALE)
    args = parser.parse_args(argv)
    try:
        written, tool = make_frames(args.source, args.dest, args.count, args.scale)
    except (Refused, OSError, subprocess.SubprocessError) as exc:
        print("refused: %s" % exc)
        return EXIT_REFUSED
    print("made %d frames in %s with %s (first %s, last %s)" % (len(written), args.dest, tool,
                                                              written[0].name, written[-1].name))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())

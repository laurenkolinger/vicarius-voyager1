"""
Module:  tests/test_tracking_write_whole.py
Purpose: Pin that config.update_tracking writes status.csv whole or not at all. The file says which time points
         are extracted and built; it was rewritten in place (opened for writing, so emptied first), and a write that
         ran out of room left it cut short, so a Resume read finished time points as unfinished and rebuilt them.
         A failure for want of room is raised so the step can pause; any other write failure is said, as before.
Inputs:  a throwaway project folder; for the real fill, a 64 KiB memory volume mounted in a private namespace
         (unshare), where the kernel itself refuses the write.
Outputs: unittest results.

Run from github_repo:  python3 tests/test_tracking_write_whole.py
"""
import csv
import errno
import importlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SRC = os.path.join(REPO, "src")
sys.path.insert(0, SRC)
TEMPLATE = os.path.join(REPO, "analysis_params.yaml")
UNSHARE = "/usr/bin/unshare"
SMALL_VOLUME = "64k"
CHILD_FLAG = "--child-on-small-volume"
IDS = ("TST_T1_2023ann", "TST_T1_2024ann")


def load_config(project):
    """Import (or re-import) config against `project`."""
    saved = sys.argv[:]
    sys.argv = ["x", project]
    try:
        import config
        return importlib.reload(config)
    finally:
        sys.argv = saved


def make_project(parent):
    """A project folder with the template parameters and a status.csv holding two finished time points."""
    project = os.path.join(parent, "TST_T1_3D")
    os.makedirs(project)
    shutil.copy(TEMPLATE, os.path.join(project, "analysis_params.yaml"))
    config = load_config(project)
    with redirect_stdout(io.StringIO()):
        for readable_id in IDS:
            config.initialize_tracking(readable_id)
            config.update_tracking(readable_id, {"Status": "Step 1 complete", "Step 0 complete": "True",
                                                 "Step 1 complete": "True"})
    return project, config


def read_rows(config):
    """status.csv as a list of rows."""
    with open(config.get_tracking_file(), newline="") as fh:
        return list(csv.reader(fh))


class WrittenWholeTests(unittest.TestCase):
    """A failed write leaves status.csv as it was; a good one replaces it whole and leaves nothing beside it."""

    def setUp(self):
        self.parent = tempfile.mkdtemp(prefix="tracking_whole_")
        self.addCleanup(shutil.rmtree, self.parent, True)
        self.project, self.config = make_project(self.parent)
        self.before = read_rows(self.config)

    def _fail_after_the_first_row(self, error):
        real_writer = csv.writer

        def writer(fh, *args, **kwargs):
            inner = real_writer(fh, *args, **kwargs)

            class Cut(object):
                def writerows(self, rows):
                    inner.writerow(rows[0])
                    fh.flush()
                    raise error
            return Cut()
        return mock.patch.object(self.config.csv, "writer", writer)

    def test_a_write_out_of_room_leaves_the_file_as_it_was_and_is_raised(self):
        with self._fail_after_the_first_row(OSError(errno.ENOSPC, "No space left on device")):
            with self.assertRaises(OSError) as raised, redirect_stdout(io.StringIO()):
                self.config.update_tracking(IDS[0], {"Notes": "a longer note than before"})
        self.assertEqual(raised.exception.errno, errno.ENOSPC)
        self.assertEqual(read_rows(self.config), self.before)

    def test_another_write_failure_leaves_the_file_as_it_was_and_is_said(self):
        out = io.StringIO()
        with self._fail_after_the_first_row(OSError(errno.EIO, "Input/output error")), redirect_stdout(out):
            self.config.update_tracking(IDS[0], {"Notes": "a longer note than before"})
        self.assertEqual(read_rows(self.config), self.before)
        self.assertIn("Input/output error", out.getvalue())

    def test_a_good_write_replaces_the_file_whole_and_leaves_nothing_beside_it(self):
        with redirect_stdout(io.StringIO()):
            self.config.update_tracking(IDS[1], {"Notes": "rebuilt"})
        rows = read_rows(self.config)
        header = rows[0]
        self.assertEqual(rows[2][header.index("Notes")], "rebuilt")
        self.assertEqual(rows[1], self.before[1])
        self.assertEqual(sorted(n for n in os.listdir(self.project) if n.startswith("status")), ["status.csv"])


def child_fill_and_update(project):
    """In the child on the small volume: fill the volume, then ask for an update that needs more room."""
    config = load_config(project)
    filler = os.path.join(project, "filler.bin")
    try:
        with open(filler, "wb") as fh:
            while True:
                fh.write(b"\0" * 1024)
                fh.flush()
    except OSError:  # silent-ok: the volume is full, which is the point
        pass
    outcome = {"raised": None}
    try:
        with redirect_stdout(io.StringIO()):
            config.update_tracking(IDS[0], {"Notes": "n" * 8192})
    except OSError as exc:
        outcome["raised"] = exc.errno
    outcome["rows"] = read_rows(config)
    print(json.dumps(outcome))


@unittest.skipUnless(os.path.exists(UNSHARE), "unshare is not installed")
class RealFullVolumeTests(unittest.TestCase):
    """The kernel refuses the write on a full 64 KiB volume: status.csv stays whole and readable."""

    def test_status_csv_survives_a_real_full_disk(self):
        parent = tempfile.mkdtemp(prefix="tracking_volume_")
        self.addCleanup(shutil.rmtree, parent, True)
        volume = os.path.join(parent, "volume")
        os.makedirs(volume)
        script = (f"mount -t tmpfs -o size={SMALL_VOLUME} tmpfs '{volume}' && "
                  f"'{sys.executable}' -B '{os.path.abspath(__file__)}' {CHILD_FLAG} '{volume}'")
        done = subprocess.run([UNSHARE, "-rm", "/bin/sh", "-c", script], capture_output=True, text=True,
                              timeout=120, env={**os.environ, "PYTHONPATH": SRC})
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        outcome = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(outcome["raised"], errno.ENOSPC)
        header = outcome["rows"][0]
        self.assertEqual([r[header.index("Step 1 complete")] for r in outcome["rows"][1:]], ["True", "True"])


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == CHILD_FLAG:
        made, _ = make_project(sys.argv[2])
        child_fill_and_update(made)
        sys.exit(0)
    unittest.main()

"""A registry row step 0 cannot start must be counted, not dropped.

On 2026-09-07 a Voyager 1 turn was given four timepoints of one transect. One
of them still held its video in unmerged parts, so `identity_for` refused it.
step0 skipped that row with `continue`, which took it out of the run's own
denominator: it extracted three, logged "3/3", exited zero, left the registry
row sitting on its "extracting" stage, and the Carousel moved on. Nothing
anywhere counted the fourth, so nothing downstream could have known.

These tests hold the count. They also hold the rule that a lone part is the
whole recording (Lauren, 2026-09-11): a row naming a single part-numbered file
is worked, not refused, and the part number is noted. They stage step0 against
a throwaway project folder and a throwaway registry exactly as
tests/test_progress_logging.py does; no ffmpeg runs and no video file is ever
opened.

Run from github_repo:  python3 tests/test_step0_counts_refused_rows.py
"""
import contextlib
import importlib
import io
import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SRC = os.path.join(REPO, "src")
LIB_DIR = os.path.join(
    os.environ.get("VICARIUS_ROOT", "/mnt/rip/vicarius_drive/vicarius"), "_METADATA", "3d")
for path in (SRC, LIB_DIR):
    if path not in sys.path:
        sys.path.insert(0, path)

MINIMAL_PARAMS = """
project:
  name: "refused row test"
  notes: ""
processing:
  tcrmp: true
  frames_per_transect: 10
  chunk_size: 1000
  use_gpu: false
  max_chunks_per_psx: 4
  # The room floor is off: a test disk is far smaller than a real one (tests/test_step0_room_pause.py sets it).
  min_free_disk_gb: 0
  metashape:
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

MERGED = "TCRMP20231015_3D_MRS_T1.MOV"
UNMERGED = "TCRMP20240412_3D_MRS_T1_1.MOV;TCRMP20240412_3D_MRS_T1_2.MOV"
# Meri Shoal transect 3, 2023 annual: the only readable archive file of
# that recording carries a part number. A lone part is the whole recording
# (Lauren, 2026-09-11), so this row is worked, not refused.
LONE_PART = "TCRMP20231207_demo_MRS_T3_part1.MP4"


def load_step0(project_dir):
    """Import (or re-import) step0 against `project_dir`, the way this module's
    other suites stage it: config.py reads the project directory from argv at
    import time, and step1's Metashape import is stubbed."""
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


class RefusedRowTestCase(unittest.TestCase):
    """One throwaway project folder and one fake registry per test."""

    def setUp(self):
        self.project_dir = tempfile.mkdtemp(prefix="refused_rows_")
        self.addCleanup(shutil.rmtree, self.project_dir, ignore_errors=True)
        with open(os.path.join(self.project_dir, "analysis_params.yaml"), "w") as fh:
            fh.write(MINIMAL_PARAMS)
        self.step0 = load_step0(self.project_dir)
        self.updates = []

    def _row(self, readable_id, original_videos):
        return {"readable_id": readable_id, "original_videos": original_videos,
                "processing_location": self.project_dir,
                "video_location": self.project_dir}

    def _stub_registry(self, rows):
        """Point step0's registry client at `rows` and record every update."""
        client = self.step0.registry_client
        patches = [
            mock.patch.object(client, "rows_for", return_value=rows),
            mock.patch.object(client, "enabled", return_value=True),
            mock.patch.object(client, "update",
                              side_effect=lambda rid, **kw: self.updates.append((rid, kw))),
            mock.patch.object(client, "configure", return_value=None),
            mock.patch.object(client, "row", side_effect=lambda rid: next(
                (r for r in rows if r["readable_id"] == rid), None)),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)


class WorkItemsKeepRefusedRows(RefusedRowTestCase):
    def test_an_unmerged_row_comes_back_as_refused_not_dropped(self):
        self._stub_registry([self._row("MRS_T1_2024_pbl", UNMERGED)])
        items, refused = self.step0._tcrmp_work_items()
        self.assertEqual(items, [])
        self.assertEqual(len(refused), 1, refused)
        self.assertEqual(refused[0][0], "MRS_T1_2024_pbl")
        self.assertTrue(refused[0][1].startswith("[recording_in_parts] "), refused[0][1])
        self.assertIn("its recording is in 2 parts", refused[0][1])

    def test_good_rows_still_come_back_as_work(self):
        self._stub_registry([self._row("MRS_T1_2023ann", MERGED)])
        items, refused = self.step0._tcrmp_work_items()
        self.assertEqual(refused, [])
        self.assertEqual(len(items), 1, items)
        self.assertEqual(items[0][0], "MRS_T1_2023ann")

    def test_a_mixed_folder_splits_without_losing_anyone(self):
        self._stub_registry([self._row("MRS_T1_2023ann", MERGED),
                             self._row("MRS_T1_2024_pbl", UNMERGED)])
        items, refused = self.step0._tcrmp_work_items()
        self.assertEqual([i[0] for i in items], ["MRS_T1_2023ann"])
        self.assertEqual([r[0] for r in refused], ["MRS_T1_2024_pbl"])

    def test_a_lone_part_row_is_worked_and_the_part_number_is_noted(self):
        # Until 2026-09-11 step 0 refused this row too. The refusal that paused
        # the first Carousel batch (four timepoints of Meri Shoal transect
        # 3, all for this one file) was prep's, at the ingest stage before
        # step 0 ran. Now the row is worked like any other, and the part
        # number goes to the step 0 log (a WARNING) and the console (a NOTE
        # line) so the fact is never lost.
        self._stub_registry([self._row("MRS_T3_2023ann", LONE_PART)])
        console = io.StringIO()
        with contextlib.redirect_stdout(console), \
             self.assertLogs(level="WARNING") as logged:
            items, refused = self.step0._tcrmp_work_items()
        self.assertEqual(refused, [])
        self.assertEqual([i[0] for i in items], ["MRS_T3_2023ann"])
        self.assertEqual(items[0][1], [os.path.join(self.project_dir, LONE_PART)])
        note = self.step0.lone_part_note(LONE_PART, "MRS_T3_2023ann")
        self.assertIn(f"NOTE: {note}", console.getvalue())
        self.assertTrue(any(note in line for line in logged.output), logged.output)

    def test_a_standard_named_row_gets_no_note(self):
        self._stub_registry([self._row("MRS_T1_2023ann", MERGED)])
        console = io.StringIO()
        with contextlib.redirect_stdout(console):
            items, refused = self.step0._tcrmp_work_items()
        self.assertEqual(len(items), 1)
        self.assertNotIn("NOTE:", console.getvalue())
        self.assertNotIn("lone part", console.getvalue())

    def test_a_folder_with_all_three_kinds_splits_by_the_rule(self):
        # Merged: worked. Lone part: worked and noted. ";"-joined parts: refused.
        self._stub_registry([self._row("MRS_T3_2023ann", LONE_PART),
                             self._row("MRS_T3_2024_pbl", UNMERGED),
                             self._row("MRS_T3_2025_pbl", MERGED)])
        console = io.StringIO()
        with contextlib.redirect_stdout(console):
            items, refused = self.step0._tcrmp_work_items()
        self.assertEqual([i[0] for i in items], ["MRS_T3_2023ann", "MRS_T3_2025_pbl"])
        self.assertEqual([r[0] for r in refused], ["MRS_T3_2024_pbl"])
        self.assertTrue(refused[0][1].startswith("[recording_in_parts] "), refused[0][1])
        self.assertIn("its recording is in 2 parts", refused[0][1])
        self.assertEqual(console.getvalue().count("NOTE:"), 1, console.getvalue())

    def test_rows_of_another_processing_folder_are_not_this_run_s_problem(self):
        other = dict(self._row("BPT_T3_2023ann", UNMERGED), processing_location="/somewhere/else_3d")
        self._stub_registry([other])
        items, refused = self.step0._tcrmp_work_items()
        self.assertEqual((items, refused), ([], []))


class TheRunCountsWhatItWasGiven(RefusedRowTestCase):
    def _run_main(self, rows, per_timepoint):
        """main() with process_timepoint stubbed. Returns the SystemExit code
        (None when main returned normally) and everything it printed."""
        self._stub_registry(rows)
        printed = []
        code = None
        with mock.patch.object(self.step0, "process_timepoint",
                               side_effect=lambda rid, paths, row=None, tcrmp=False:
                                   (rid, per_timepoint)), \
             mock.patch.object(self.step0, "checkpoint_pause", return_value=None), \
             mock.patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(str(x) for x in a))):
            try:
                self.step0.main()
            except SystemExit as exc:
                code = exc.code
        return code, "\n".join(printed)

    def test_three_good_and_one_refused_is_reported_as_one_of_four_failing(self):
        rows = [self._row(f"MRS_T1_{y}ann", MERGED) for y in (2021, 2022, 2023)]
        rows.append(self._row("MRS_T1_2024_pbl", UNMERGED))
        code, printed = self._run_main(rows, per_timepoint=True)
        # A partial run still succeeds (the three that extracted are real work
        # step 1 can pick up), but it says so, and it says out of FOUR.
        self.assertIsNone(code, printed)
        self.assertIn("1 of 4 timepoint(s) failed", printed)
        self.assertIn("MRS_T1_2024_pbl", printed)

    def test_the_refused_row_is_closed_out_in_the_registry(self):
        rows = [self._row("MRS_T1_2023ann", MERGED), self._row("MRS_T1_2024_pbl", UNMERGED)]
        self._run_main(rows, per_timepoint=True)
        stages = [(rid, kw.get("stage")) for rid, kw in self.updates if "stage" in kw]
        self.assertIn(("MRS_T1_2024_pbl", "failed"), stages,
                      "the refused row keeps its live stage, so the atlas shows a run that never ends")

    def test_every_row_refused_fails_the_run_without_blaming_the_videos(self):
        rows = [self._row("MRS_T1_2024_pbl", UNMERGED)]
        code, printed = self._run_main(rows, per_timepoint=True)
        self.assertEqual(code, 1, printed)
        self.assertNotIn("no videos to extract frames from", printed,
                         "the videos are on the disk; the row is unmerged, and saying otherwise "
                         "sends the reader to look in the wrong place")
        self.assertIn("its recording is in 2 parts", printed)

    def test_an_empty_folder_still_reports_nothing_to_do(self):
        code, printed = self._run_main([], per_timepoint=True)
        self.assertEqual(code, 1, printed)
        self.assertIn("no videos to extract frames from", printed)



class AMissingRecordingIsRefusedWithWhatToDo(RefusedRowTestCase):
    def test_a_recording_that_is_not_in_its_folder_is_refused_with_what_to_do(self):
        row = self._row("MRS_T1_2023ann", MERGED)
        self._stub_registry([row])
        notes = []
        with mock.patch.object(self.step0, "registry_note", side_effect=lambda rid, text: notes.append(text)), \
                mock.patch.object(self.step0.registry_client, "stage", return_value=None), \
                mock.patch.object(self.step0.videos, "probe", side_effect=RuntimeError("ffprobe exited 1")):
            with contextlib.redirect_stdout(io.StringIO()):
                readable_id, success = self.step0.process_timepoint("MRS_T1_2023ann",
                                                                    [os.path.join(self.project_dir, MERGED)], row=row)
        self.assertEqual((readable_id, success), ("MRS_T1_2023ann", False))
        self.assertEqual(len(notes), 1, notes)
        self.assertTrue(notes[0].startswith("step 0 could not start: [recording_missing] MRS_T1_2023ann was not "
                                            f"extracted because its recording {MERGED} is not in "), notes[0])
        self.assertTrue(notes[0].endswith("so copy that recording into the folder and run this time point again."))
        self.assertIn((("MRS_T1_2023ann", {"stage": "failed"})), self.updates)

    def _refuse(self, path):
        """process_timepoint on one recording whose probe fails; returns (success, registry notes)."""
        row = self._row("MRS_T1_2023ann", MERGED)
        self._stub_registry([row])
        notes = []
        with mock.patch.object(self.step0, "registry_note", side_effect=lambda rid, text: notes.append(text)), \
                mock.patch.object(self.step0.registry_client, "stage", return_value=None), \
                mock.patch.object(self.step0.videos, "probe", side_effect=RuntimeError("ffprobe exited 1")):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                _, success = self.step0.process_timepoint("MRS_T1_2023ann", [path], row=row)
        return success, notes

    def test_a_folder_that_cannot_be_reached_is_said_as_such(self):
        """A storage link that is gone: a link in the path that points nowhere, or a folder that errors."""
        share = os.path.join(self.project_dir, "unmounted_share")
        os.symlink(os.path.join(self.project_dir, "share_that_is_gone"), share)
        gone = os.path.join(share, "MRS_T1_2023ann")
        success, notes = self._refuse(os.path.join(gone, MERGED))
        self.assertFalse(success)
        self.assertEqual(notes, [f"step 0 could not start: [recording_folder_unreachable] MRS_T1_2023ann was not "
                                 f"extracted because the folder {gone}, which should hold its recording {MERGED}, "
                                 "cannot be reached, so reconnect the storage that holds it and run this time point "
                                 "again."])
        real_stat = os.stat

        def stale(path, *args, **kwargs):
            if str(path).startswith(os.path.join(self.project_dir, "nfs")):
                raise OSError(107, "Transport endpoint is not connected", str(path))
            return real_stat(path, *args, **kwargs)

        with mock.patch.object(self.step0.os, "stat", side_effect=stale):
            success, notes = self._refuse(os.path.join(self.project_dir, "nfs", "MRS_T1_2023ann", MERGED))
        self.assertIn("[recording_folder_unreachable]", notes[0])

    def _mounts(self, fstab, mounted):
        """Give step 0 a made-up /etc/fstab (mount points) and /proc/self/mountinfo (the ones mounted now)."""
        fstab_text = "".join(f"UUID=x {point} ext4 defaults,nofail 0 2\n" for point in fstab)
        info_text = "".join(f"{n} 1 8:{n} / {point} rw,relatime shared:{n} - ext4 /dev/sd{n} rw\n"
                            for n, point in enumerate(["/"] + list(mounted), start=20))
        for name, text in (("_read_fstab", fstab_text), ("_read_mountinfo", info_text)):
            patcher = mock.patch.object(self.step0, name, return_value=text)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_disk_that_is_not_mounted_is_storage_gone_and_never_a_folder_to_fill(self):
        """K1: with its disk unmounted, the empty mount folder must never be offered as the place for the recording."""
        disk = os.path.join(self.project_dir, "tear")
        os.makedirs(disk)
        self._mounts(fstab=[disk], mounted=[])
        folder = os.path.join(disk, "3d", "MRS_T1_2023ann")
        success, notes = self._refuse(os.path.join(folder, MERGED))
        self.assertFalse(success)
        self.assertEqual(notes, [f"step 0 could not start: [recording_folder_unreachable] MRS_T1_2023ann was not "
                                 f"extracted because the disk that holds its recording {MERGED}, {disk}, is not "
                                 f"connected, so connect that disk at {disk} and run this time point again."])
        os.makedirs(folder)
        success, notes = self._refuse(os.path.join(folder, MERGED))
        self.assertIn(f"the disk that holds its recording {MERGED}, {disk}, is not connected", notes[0])
        for wrong in ("put the recording", "copy that recording", ";"):
            self.assertNotIn(wrong, notes[0].split("] ", 1)[1])

    def test_a_disk_that_is_mounted_changes_nothing(self):
        disk = os.path.join(self.project_dir, "tear")
        os.makedirs(disk)
        self._mounts(fstab=[disk, os.path.join(self.project_dir, "other")], mounted=[disk])
        success, notes = self._refuse(os.path.join(disk, "3d", "MRS_T1_2023ann", MERGED))
        self.assertIn("[recording_folder_missing]", notes[0])

    def test_the_deepest_mount_point_of_the_path_is_the_one_named(self):
        outer = os.path.join(self.project_dir, "rip")
        inner = os.path.join(outer, "nas")
        os.makedirs(inner)
        self._mounts(fstab=[outer, inner], mounted=[outer])
        success, notes = self._refuse(os.path.join(inner, "MRS_T1_2023ann", MERGED))
        self.assertIn(f", {inner}, is not connected", notes[0])

    def test_mount_tables_that_cannot_be_read_change_nothing(self):
        for name in ("_read_fstab", "_read_mountinfo"):
            with self.subTest(name=name):
                with mock.patch.object(self.step0, name, side_effect=OSError(13, "Permission denied")):
                    success, notes = self._refuse(os.path.join(self.project_dir, "nowhere", "MRS_T1_2023ann", MERGED))
                self.assertIn("[recording_folder_missing]", notes[0])

    def test_hostile_mount_tables_never_raise(self):
        for fstab, info in (("\x00\n#\n  \n/dev/a\n", "garbage\n1 2 3\n"), ("a " * 5000, "\\040" * 99),
                            ("UUID=x relative/path ext4 d 0 0\n", "")):
            with self.subTest(fstab=fstab[:20]):
                with mock.patch.object(self.step0, "_read_fstab", return_value=fstab), \
                        mock.patch.object(self.step0, "_read_mountinfo", return_value=info):
                    success, notes = self._refuse(os.path.join(self.project_dir, "nowhere", "MRS_T1_2023ann", MERGED))
                self.assertIn("[recording_folder_missing]", notes[0])

    def test_a_mount_point_with_a_space_in_its_name_is_read(self):
        disk = os.path.join(self.project_dir, "my disk")
        os.makedirs(disk)
        escaped = disk.replace(" ", "\\040")
        with mock.patch.object(self.step0, "_read_fstab", return_value=f"UUID=x {escaped} ext4 d 0 2\n"), \
                mock.patch.object(self.step0, "_read_mountinfo", return_value="20 1 8:1 / / rw - ext4 /dev/a rw\n"):
            success, notes = self._refuse(os.path.join(disk, "MRS_T1_2023ann", MERGED))
        self.assertIn(f", {disk}, is not connected", notes[0])

    def test_a_link_that_points_to_itself_names_the_link(self):
        """K2: a link loop is a wrong link, never storage to reconnect."""
        link = os.path.join(self.project_dir, "loop")
        os.symlink(link, link)
        success, notes = self._refuse(os.path.join(link, "MRS_T1_2023ann", MERGED))
        self.assertFalse(success)
        self.assertEqual(notes, [f"step 0 could not start: [recording_folder_link_loop] MRS_T1_2023ann was not "
                                 f"extracted because the link {link}, on the way to its recording {MERGED}, points "
                                 "back to itself, so correct that link and run this time point again."])
        first, second = os.path.join(self.project_dir, "a"), os.path.join(self.project_dir, "b")
        os.symlink(second, first)
        os.symlink(first, second)
        success, notes = self._refuse(os.path.join(first, "x", MERGED))
        self.assertIn(f"because the link {first}, on the way", notes[0])
        self.assertNotIn("reconnect", notes[0])

    def _locked(self, folder, mode=0o000):
        """chmod folder (or file) to mode for this test, put back to 0o755 before the folder is removed."""
        os.chmod(folder, mode)
        self.addCleanup(os.chmod, folder, 0o755)

    def _account(self):
        import pwd
        return pwd.getpwuid(os.geteuid()).pw_name

    def test_a_folder_voyager_1_may_not_read_is_named_with_the_account(self):
        """J1: the folder is there, its permissions are 000, and the recording is inside it."""
        folder = os.path.join(self.project_dir, "videos", "MRS_T1_2023ann")
        os.makedirs(folder)
        open(os.path.join(folder, MERGED), "wb").close()
        self._locked(folder)
        success, notes = self._refuse(os.path.join(folder, MERGED))
        self.assertFalse(success)
        account = self._account()
        self.assertEqual(notes, [f"step 0 could not start: [recording_folder_not_readable] MRS_T1_2023ann was not "
                                 f"extracted because the account {account} that Voyager 1 runs as may not read the "
                                 f"folder {folder}, which holds its recording {MERGED}, so give {account} read access "
                                 "to that folder and run this time point again."])
        for wrong in ("copy", "reconnect", "does not exist"):
            self.assertNotIn(wrong, notes[0])

    def test_a_folder_above_the_recording_that_may_not_be_read_is_the_one_named(self):
        """J2: a folder above the recording lets nobody in; nothing is disconnected."""
        above = os.path.join(self.project_dir, "share")
        folder = os.path.join(above, "MRS_T1_2023ann")
        os.makedirs(folder)
        open(os.path.join(folder, MERGED), "wb").close()
        self._locked(above)
        success, notes = self._refuse(os.path.join(folder, MERGED))
        self.assertFalse(success)
        account = self._account()
        self.assertEqual(notes, [f"step 0 could not start: [recording_folder_not_readable] MRS_T1_2023ann was not "
                                 f"extracted because the account {account} that Voyager 1 runs as may not read the "
                                 f"folder {above}, on the way to its recording {MERGED} in {folder}, so give "
                                 f"{account} read access to that folder and run this time point again."])

    def test_a_recording_that_is_there_but_may_not_be_read_is_its_own_case(self):
        folder = os.path.join(self.project_dir, "videos", "MRS_T1_2023ann")
        os.makedirs(folder)
        recording = os.path.join(folder, MERGED)
        open(recording, "wb").close()
        self._locked(recording)
        success, notes = self._refuse(recording)
        self.assertFalse(success)
        account = self._account()
        self.assertEqual(notes, [f"step 0 could not start: [recording_not_readable] MRS_T1_2023ann was not extracted "
                                 f"because the account {account} that Voyager 1 runs as may not read its recording "
                                 f"{MERGED} in {folder}, so give {account} read access to that file and run this "
                                 "time point again."])

    def test_a_folder_that_was_never_made_is_said_as_such(self):
        never = os.path.join(self.project_dir, "no_such_folder", "MRS_T1_2023ann")
        success, notes = self._refuse(os.path.join(never, MERGED))
        self.assertFalse(success)
        self.assertEqual(notes, [f"step 0 could not start: [recording_folder_missing] MRS_T1_2023ann was not "
                                 f"extracted because the folder {never}, which should hold its recording {MERGED}, "
                                 "does not exist, so put the recording in that folder or correct the time point's "
                                 "video folder, and run this time point again."])

    def _linked_disk(self):
        """L1: a mount folder /etc/fstab names that is itself a link; the kernel lists the mount at the link's target."""
        target = os.path.join(self.project_dir, "disks", "tear_target")
        os.makedirs(target)
        mount = os.path.join(self.project_dir, "tear")
        os.symlink(target, mount)
        return mount, target

    def test_a_mount_folder_that_is_a_link_reads_as_mounted_when_its_target_is(self):
        """L1, probe C1: the disk is connected and the folder is missing, so the folder is named, never the disk."""
        mount, target = self._linked_disk()
        self._mounts(fstab=[mount], mounted=[target])
        folder = os.path.join(mount, "3d", "MRS_T1_2023ann")
        success, notes = self._refuse(os.path.join(folder, MERGED))
        self.assertFalse(success)
        self.assertEqual(notes, [f"step 0 could not start: [recording_folder_missing] MRS_T1_2023ann was not "
                                 f"extracted because the folder {folder}, which should hold its recording {MERGED}, "
                                 "does not exist, so put the recording in that folder or correct the time point's "
                                 "video folder, and run this time point again."])

    def test_a_recording_on_a_linked_mount_that_ffprobe_cannot_read_keeps_ffprobe_s_error(self):
        """L1, probe C2: the recording is there and readable, so ffprobe's own error goes out, never 'not connected'."""
        mount, target = self._linked_disk()
        self._mounts(fstab=[mount], mounted=[target])
        folder = os.path.join(mount, "3d", "MRS_T1_2023ann")
        os.makedirs(folder)
        open(os.path.join(folder, MERGED), "wb").close()
        success, notes = self._refuse(os.path.join(folder, MERGED))
        self.assertFalse(success)
        self.assertEqual(notes, ["step 0 failed: ffprobe exited 1"])

    def test_a_linked_mount_folder_whose_disk_is_not_connected_is_named_as_fstab_writes_it(self):
        mount, _target = self._linked_disk()
        self._mounts(fstab=[mount], mounted=[])
        success, notes = self._refuse(os.path.join(mount, "3d", "MRS_T1_2023ann", MERGED))
        self.assertIn(f"the disk that holds its recording {MERGED}, {mount}, is not connected", notes[0])

    def _link_to_other_disk(self, make_folder):
        """L2: a mounted disk holds a link into another disk /etc/fstab names that is not mounted now."""
        mounted, other = os.path.join(self.project_dir, "rip"), os.path.join(self.project_dir, "nas")
        os.makedirs(mounted)
        os.makedirs(other)
        os.symlink(os.path.join(other, "videos"), os.path.join(mounted, "videos"))
        self._mounts(fstab=[mounted, other], mounted=[mounted])
        if make_folder:
            os.makedirs(os.path.join(other, "videos", "MRS_T1_2023ann"))
        return mounted, other

    def test_a_path_that_reaches_an_unmounted_disk_through_a_link_names_that_disk(self):
        """L2, probes C3 and C4: never 'put the recording in that folder' or 'copy that recording' (the old K1)."""
        for make_folder in (False, True):
            with self.subTest(folder_on_the_empty_mount_folder=make_folder):
                self.tearDown_links()
                mounted, other = self._link_to_other_disk(make_folder)
                success, notes = self._refuse(os.path.join(mounted, "videos", "MRS_T1_2023ann", MERGED))
                self.assertFalse(success)
                self.assertIn("[recording_folder_unreachable]", notes[0])
                self.assertIn(f"the disk that holds its recording {MERGED}, {other}, is not connected, so connect "
                              f"that disk at {other}", notes[0])
                for wrong in ("put the recording", "copy that recording"):
                    self.assertNotIn(wrong, notes[0])

    def tearDown_links(self):
        """Clear what _link_to_other_disk made, so each subtest starts on an empty project folder."""
        for name in ("rip", "nas"):
            shutil.rmtree(os.path.join(self.project_dir, name), ignore_errors=True)

    def test_ffprobe_s_own_error_is_in_the_log_whatever_the_refusal(self):
        """When ffprobe ran, its own words are shown: in the log beside every refusal."""
        never = os.path.join(self.project_dir, "no_such_folder", "MRS_T1_2023ann")
        with self.assertLogs(level="INFO") as logs:
            success, notes = self._refuse(os.path.join(never, MERGED))
        self.assertIn("[recording_folder_missing]", notes[0])
        said = [record.getMessage() for record in logs.records
                if "ffprobe exited 1" in record.getMessage() and MERGED in record.getMessage()]
        self.assertEqual(len(said), 1, [record.getMessage() for record in logs.records])

    def test_ffprobe_s_own_text_reaches_the_note_when_the_recording_is_there(self):
        """A CalledProcessError's str() names only the command; ffprobe's text is in its stderr."""
        import subprocess
        row = self._row("MRS_T1_2023ann", MERGED)
        self._stub_registry([row])
        recording = os.path.join(self.project_dir, MERGED)
        open(recording, "wb").close()
        failure = subprocess.CalledProcessError(1, ["ffprobe", "-v", "error", recording], output=b"",
                                                stderr=f"{recording}: moov atom not found\n".encode())
        notes = []
        with mock.patch.object(self.step0, "registry_note", side_effect=lambda rid, text: notes.append(text)), \
                mock.patch.object(self.step0.registry_client, "stage", return_value=None), \
                mock.patch.object(self.step0.videos, "probe", side_effect=failure):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                _, success = self.step0.process_timepoint("MRS_T1_2023ann", [recording], row=row)
        self.assertFalse(success)
        self.assertEqual(len(notes), 1, notes)
        self.assertTrue(notes[0].startswith("step 0 failed: "), notes[0])
        self.assertIn("moov atom not found", notes[0])

    def test_a_probe_that_fails_on_a_recording_that_is_there_keeps_its_own_error(self):
        row = self._row("MRS_T1_2023ann", MERGED)
        self._stub_registry([row])
        open(os.path.join(self.project_dir, MERGED), "wb").close()
        notes = []
        with mock.patch.object(self.step0, "registry_note", side_effect=lambda rid, text: notes.append(text)), \
                mock.patch.object(self.step0.registry_client, "stage", return_value=None), \
                mock.patch.object(self.step0.videos, "probe", side_effect=RuntimeError("ffprobe exited 1")):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                _, success = self.step0.process_timepoint("MRS_T1_2023ann",
                                                          [os.path.join(self.project_dir, MERGED)], row=row)
        self.assertFalse(success)
        self.assertEqual(notes, ["step 0 failed: ffprobe exited 1"])

if __name__ == "__main__":
    unittest.main(verbosity=2)

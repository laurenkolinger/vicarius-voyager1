"""Tests for src/step0_naming.py (Task 10): pure frame-naming, identity, and
frame-count helpers used by step0.py before any ffmpeg call. No config import
(config.py has import-time argv/filesystem side effects), no Metashape.
"""
import os, sys, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
sys.path.insert(0, SRC)
import step0_naming  # noqa: E402


class FrameOutputPatternTests(unittest.TestCase):
    def test_basic_pattern(self):
        pattern = step0_naming.frame_output_pattern(
            "TCRMP20231015_3D_MRS_T1.MOV", "frames/MRS_T1_2023ann"
        )
        self.assertEqual(pattern, "frames/MRS_T1_2023ann/TCRMP20231015_3D_MRS_T1_%05d.tiff")

    def test_ignores_source_directory_component(self):
        # video_path may be an absolute path elsewhere on disk (never copied);
        # only its base name feeds the frame file name.
        pattern = step0_naming.frame_output_pattern(
            "/mnt/videos/2023/TCRMP20231015_3D_MRS_T1.MOV", "/proj/frames/MRS_T1_2023ann"
        )
        self.assertEqual(pattern, "/proj/frames/MRS_T1_2023ann/TCRMP20231015_3D_MRS_T1_%05d.tiff")

    def test_non_tcrmp_video_name(self):
        pattern = step0_naming.frame_output_pattern("GOPR0001.MP4", "frames/GOPR0001")
        self.assertEqual(pattern, "frames/GOPR0001/GOPR0001_%05d.tiff")


class IdentityForTests(unittest.TestCase):
    def test_tcrmp_row_identity(self):
        row = {"original_videos": "TCRMP20231015_3D_MRS_T1.MOV", "readable_id": "MRS_T1_2023ann"}
        original_videos, readable_id = step0_naming.identity_for(row=row, tcrmp=True)
        self.assertEqual(original_videos, "TCRMP20231015_3D_MRS_T1.MOV")
        self.assertEqual(readable_id, "MRS_T1_2023ann")

    def test_a_row_naming_one_part_is_the_whole_recording(self):
        # A lone part is the whole recording (Lauren, 2026-09-11). Mermaid's
        # Chair transect 3, 2023 annual, is the real case: its only readable
        # archive file is part1 (its sibling has a question mark in its name
        # and no parser can read it). Prep's refusal of that one file, at
        # ingest before step 0 ran, paused four timepoints of that transect
        # in the first Carousel batch; step 0 refused such a row too until
        # 2026-09-11. Prep now renames such a file to the standard name
        # before a Carousel run; a row that still names the part comes back
        # exactly as it is, and the caller notes the fact.
        for original in ("TCRMP20240307_demo_SHR_T5_pt1.MP4",
                         "TCRMP20231207_demo_MRS_T3_part1.MP4",
                         "TCRMP20240422_demo_MRS_T1_3.MP4",
                         "TCRMP20241113_3D_JKB_T2_2_Proxy.MOV"):
            with self.subTest(original):
                row = {"original_videos": original, "readable_id": "SHR_T5_2024_pbl"}
                self.assertEqual(step0_naming.identity_for(row=row, tcrmp=True),
                                 (original, "SHR_T5_2024_pbl"))

    def test_a_whole_recording_is_not_mistaken_for_a_part(self):
        for original in ("TCRMP20240307_3D_SHR_T5.MP4",
                         "TCRMP20241122_3D_MRS_T1_Proxy.MOV",
                         "TCRMP20250321_3D_MRS_T1.MOV",
                         "TCRMP20231207_3D_MRS_T2.MP4"):
            with self.subTest(original):
                row = {"original_videos": original, "readable_id": "MRS_T1_2025_pbl"}
                got, rid = step0_naming.identity_for(row=row, tcrmp=True)
                self.assertEqual(got, original)
                self.assertEqual(rid, "MRS_T1_2025_pbl")

    def test_names_a_single_part_on_its_own(self):
        self.assertTrue(step0_naming.names_a_single_part("X_pt1.MP4"))
        self.assertTrue(step0_naming.names_a_single_part("X_part12.MP4"))
        self.assertTrue(step0_naming.names_a_single_part("X_7.MOV"))
        self.assertFalse(step0_naming.names_a_single_part("TCRMP20240307_3D_SHR_T5.MP4"))
        self.assertFalse(step0_naming.names_a_single_part(""))
        self.assertFalse(step0_naming.names_a_single_part(None))

    def test_lone_part_note_names_the_id_the_file_and_the_rule(self):
        note = step0_naming.lone_part_note(
            "TCRMP20231207_demo_MRS_T3_part1.MP4", "MRS_T3_2023ann")
        self.assertIn("MRS_T3_2023ann", note)
        self.assertIn("TCRMP20231207_demo_MRS_T3_part1.MP4", note)
        self.assertIn("lone part", note)
        self.assertIn("whole recording", note)
        # One plain sentence: it goes into a log line and a console line as is.
        self.assertNotIn("\n", note)
        self.assertEqual(
            note,
            "MRS_T3_2023ann: TCRMP20231207_demo_MRS_T3_part1.MP4 is lone part 1, "
            "taken as the whole recording (Lauren, 2026-09-11)")

    def test_lone_part_note_keeps_the_part_number_however_it_is_spelled(self):
        for original, number in (("TCRMP20240307_demo_SHR_T5_pt1.MP4", 1),
                                 ("TCRMP20240422_demo_MRS_T1_3.MP4", 3),
                                 ("TCRMP20241113_3D_JKB_T2_2_Proxy.MOV", 2),
                                 ("  TCRMP20240307_demo_SHR_T5_pt1.MP4  ", 1)):
            with self.subTest(original):
                note = step0_naming.lone_part_note(original, "SHR_T5_2024_pbl")
                self.assertIn(original.strip(), note)
                self.assertIn(f"lone part {number}", note)
                self.assertNotIn("  ", note)

    def test_part_number_reads_every_spelling_and_refuses_zero(self):
        self.assertEqual(step0_naming.part_number("X_pt1.MP4"), 1)
        self.assertEqual(step0_naming.part_number("X_part12.MP4"), 12)
        self.assertEqual(step0_naming.part_number("X_7.MOV"), 7)
        self.assertEqual(step0_naming.part_number("X_2_Proxy.MOV"), 2)
        self.assertIsNone(step0_naming.part_number("X_0.MP4"))
        self.assertIsNone(step0_naming.part_number("TCRMP20240307_3D_SHR_T5.MP4"))

    def test_lone_part_note_refuses_a_name_that_is_not_a_part(self):
        # The note exists to keep a part number on record; writing one for a
        # standard-named file (or nothing at all) would record a fact that is
        # not true.
        for original in ("TCRMP20240307_3D_SHR_T5.MP4", "", None):
            with self.subTest(original):
                with self.assertRaises(ValueError):
                    step0_naming.lone_part_note(original, "SHR_T5_2024_pbl")

    def test_tcrmp_multi_part_raises_value_error(self):
        row = {
            "original_videos": "TCRMP20231015_3D_MRS_T1_1.MOV;TCRMP20231015_3D_MRS_T1_2.MOV",
            "readable_id": "MRS_T1_2023ann",
        }
        with self.assertRaises(ValueError):
            step0_naming.identity_for(row=row, tcrmp=True)

    def test_multi_part_refusal_is_one_plain_sentence(self):
        # Seen on 2026-12-29 for BTY_T2_2024_pbl: the old text said
        # "multi-part original_videos not supported at step0", which named a
        # column and a stage instead of what is wrong and who puts it right.
        row = {
            "original_videos": "TCRMP20240417_demo_BTY_T2_1.MP4;TCRMP20240417_demo_BTY_T2_2.MP4;"
                               "TCRMP20240417_demo_BTY_T2_3.MP4;TCRMP20240417_demo_BTY_T2_4.MP4",
            "readable_id": "BTY_T2_2024_pbl",
        }
        with self.assertRaises(ValueError) as caught:
            step0_naming.identity_for(row=row, tcrmp=True, environ={})
        text = str(caught.exception)
        self.assertEqual(
            text,
            "BTY_T2_2024_pbl was not extracted because its recording is in 4 parts "
            "(TCRMP20240417_demo_BTY_T2_1.MP4 to TCRMP20240417_demo_BTY_T2_4.MP4) that have not been "
            "joined into one file, and Voyager 1 does not build from parts, so join them by hand into one "
            "recording and run this time point again.")
        self.assertEqual(text.count(". "), 0)
        for jargon in ("original_videos", "step0", "multi-part", "atlasprep", ";", "driver", "intake", "will"):
            self.assertNotIn(jargon, text)
        self.assertEqual(caught.exception.code, "recording_in_parts")

    def test_a_run_the_driver_started_is_told_the_driver_s_merge_step_joins_the_parts(self):
        row = {"original_videos": "A_1.MP4;A_2.MP4", "readable_id": "MRS_T1_2023ann"}
        from_driver = {"VOYAGER1_STARTED_BY": "driver", "VOYAGER1_RUN_ID": "batch_20261228-172213-turn006"}
        with self.assertRaises(ValueError) as caught:
            step0_naming.identity_for(row=row, tcrmp=True, environ=from_driver)
        self.assertEqual(str(caught.exception),
                         "MRS_T1_2023ann was not extracted because its recording is in 2 parts (A_1.MP4 to "
                         "A_2.MP4) that the driver's merge step did not join into one file in this turn, and "
                         "Voyager 1 does not build from parts (the driver's window shows why the merge did not "
                         "join them).")
        for promise in ("by hand", "joins them", "before this time point is built", "will", ";"):
            self.assertNotIn(promise, str(caught.exception))
        for caller in ({"VOYAGER1_STARTED_BY": "driver"}, {"VOYAGER1_RUN_ID": "batch_20261228-172213-turn006"},
                       {"VOYAGER1_RUN_ID": "turn006"}):
            with self.subTest(caller=caller):
                self.assertTrue(step0_naming.started_by_driver(caller))
        for caller in ({"VOYAGER1_RUN_ID": "run_20261231_055000"}, {"VOYAGER1_RUN_ID": ""}, {},
                       {"VOYAGER1_STARTED_BY": "", "VOYAGER1_RUN_ID": "run_x"}, {"VOYAGER1_RUN_ID": "xturn006"},
                       {"VOYAGER1_STARTED_BY": "hand", "VOYAGER1_RUN_ID": "batch_x-turn006"}):
            with self.subTest(caller=caller):
                with self.assertRaises(ValueError) as other:
                    step0_naming.identity_for(row=row, tcrmp=True, environ=caller)
                self.assertIn("so join them by hand into one recording", str(other.exception))
        with mock.patch.dict(os.environ, from_driver):
            with self.assertRaises(ValueError) as read_from_process:
                step0_naming.identity_for(row=row, tcrmp=True)
        self.assertIn("the driver's merge step did not join", str(read_from_process.exception))

    def test_the_refusal_note_carries_a_stable_reason_code_beside_the_sentence(self):
        row = {"original_videos": "A_1.MP4;A_2.MP4", "readable_id": "MRS_T1_2023ann"}
        with self.assertRaises(ValueError) as caught:
            step0_naming.identity_for(row=row, tcrmp=True)
        note = step0_naming.refusal_reason(caught.exception)
        self.assertTrue(note.startswith("[recording_in_parts] MRS_T1_2023ann was not extracted"), note)
        self.assertEqual(step0_naming.refusal_reason(ValueError("plain")), "plain")

    def test_multi_part_refusal_ignores_empty_parts(self):
        row = {"original_videos": "A_1.MP4;;A_2.MP4; ", "readable_id": "MRS_T1_2023ann"}
        with self.assertRaises(ValueError) as caught:
            step0_naming.identity_for(row=row, tcrmp=True)
        self.assertIn("in 2 parts (A_1.MP4 to A_2.MP4) that have not been joined", str(caught.exception))

    def test_tcrmp_requires_row(self):
        with self.assertRaises(ValueError):
            step0_naming.identity_for(row=None, tcrmp=True)

    def test_non_tcrmp_identity_from_video_path(self):
        original_videos, readable_id = step0_naming.identity_for(
            video_path="GOPR0001.MP4", tcrmp=False
        )
        self.assertEqual(original_videos, "GOPR0001.MP4")
        self.assertEqual(readable_id, "GOPR0001")

    def test_non_tcrmp_identity_ignores_source_directory(self):
        original_videos, readable_id = step0_naming.identity_for(
            video_path="/mnt/videos/2024/GOPR0002.mp4", tcrmp=False
        )
        self.assertEqual(original_videos, "GOPR0002.mp4")
        self.assertEqual(readable_id, "GOPR0002")

    def test_non_tcrmp_requires_video_path(self):
        with self.assertRaises(ValueError):
            step0_naming.identity_for(video_path=None, tcrmp=False)


class EffectiveFrameCountTests(unittest.TestCase):
    # pass2 fix: a requested extraction count above the source video's own
    # frame count must clamp, not silently ask ffmpeg to duplicate frames
    # (which later surfaces as an opaque tie-point failure in step1).

    def test_requested_below_source_count_passes_through_unchanged(self):
        self.assertEqual(step0_naming.effective_frame_count(200, 1000), 200)

    def test_requested_above_source_count_clamps_to_source_count(self):
        # The pass2 reproduction: 1000 frames requested from a 200-frame source.
        self.assertEqual(step0_naming.effective_frame_count(1000, 200), 200)

    def test_requested_equal_to_source_count_passes_through(self):
        self.assertEqual(step0_naming.effective_frame_count(200, 200), 200)

    def test_unknown_source_count_skips_the_clamp(self):
        # ffprobe could not report nb_frames for this container/codec; there
        # is nothing reliable to compare against, so the request is honored
        # as-is rather than guessed at.
        self.assertEqual(step0_naming.effective_frame_count(1000, None), 1000)

    def test_zero_source_count_clamps_to_zero(self):
        self.assertEqual(step0_naming.effective_frame_count(1000, 0), 0)



class MissingRecordingTests(unittest.TestCase):
    """A recording that is not in its folder: what is missing, where, and what to do."""

    def test_the_sentence_says_what_is_missing_where_and_what_to_do(self):
        sentence = step0_naming.missing_recording_refusal(
            "MRS_T1_2023ann", "/mnt/tear/3d/processing/voyager1/MRS_T1_2023ann/TCRMP20231015_3D_MRS_T1.MOV")
        self.assertEqual(sentence, "MRS_T1_2023ann was not extracted because its recording "
                                   "TCRMP20231015_3D_MRS_T1.MOV is not in /mnt/tear/3d/processing/voyager1/"
                                   "MRS_T1_2023ann, so copy that recording into the folder and run this time point "
                                   "again.")
        for word in ("driver", "intake", ";", ". "):
            self.assertNotIn(word, sentence[:-1])
        exc = step0_naming.RecordingMissing(sentence)
        gone = step0_naming.unreachable_folder_refusal("MRS_T1_2023ann", "/mnt/tear/gone/MRS_T1_2023ann/X.MOV")
        self.assertEqual(gone, "MRS_T1_2023ann was not extracted because the folder /mnt/tear/gone/MRS_T1_2023ann, "
                               "which should hold its recording X.MOV, cannot be reached, so reconnect the storage "
                               "that holds it and run this time point again.")
        self.assertNotIn("copy", gone)
        never = step0_naming.missing_folder_refusal("MRS_T1_2023ann", "/mnt/tear/3d/never/MRS_T1_2023ann/X.MOV")
        self.assertEqual(never, "MRS_T1_2023ann was not extracted because the folder /mnt/tear/3d/never/MRS_T1_2023ann, "
                                "which should hold its recording X.MOV, does not exist, so put the recording in that "
                                "folder or correct the time point's video folder, and run this time point again.")
        self.assertNotIn("reconnect", never)
        self.assertEqual(step0_naming.refusal_reason(step0_naming.RecordingFolderMissing(never)),
                         "[recording_folder_missing] " + never)
        held = step0_naming.folder_not_readable_refusal("MRS_T1_2023ann", "/mnt/tear/3d/v/MRS_T1_2023ann/X.MOV",
                                                        "/mnt/tear/3d", "driver_svc")
        self.assertEqual(held, "MRS_T1_2023ann was not extracted because the account driver_svc that Voyager 1 runs "
                               "as may not read the folder /mnt/tear/3d, on the way to its recording X.MOV in "
                               "/mnt/tear/3d/v/MRS_T1_2023ann, so give driver_svc read access to that folder and run "
                               "this time point again.")
        here = step0_naming.folder_not_readable_refusal("MRS_T1_2023ann", "/mnt/tear/3d/v/X.MOV", "/mnt/tear/3d/v",
                                                        "bizon")
        self.assertIn("may not read the folder /mnt/tear/3d/v, which holds its recording X.MOV, so give bizon", here)
        file_held = step0_naming.recording_not_readable_refusal("MRS_T1_2023ann", "/mnt/tear/3d/v/X.MOV", "bizon")
        self.assertEqual(file_held, "MRS_T1_2023ann was not extracted because the account bizon that Voyager 1 runs as "
                                    "may not read its recording X.MOV in /mnt/tear/3d/v, so give bizon read access to "
                                    "that file and run this time point again.")
        unmounted = step0_naming.disk_not_connected_refusal("MRS_T1_2023ann", "/mnt/tear/3d/v/X.MOV", "/mnt/tear")
        self.assertEqual(unmounted, "MRS_T1_2023ann was not extracted because the disk that holds its recording "
                                    "X.MOV, /mnt/tear, is not connected, so connect that disk at /mnt/tear and run "
                                    "this time point again.")
        loop = step0_naming.link_loop_refusal("MRS_T1_2023ann", "/mnt/tear/3d/v/X.MOV", "/mnt/tear/3d")
        self.assertEqual(loop, "MRS_T1_2023ann was not extracted because the link /mnt/tear/3d, on the way to its "
                               "recording X.MOV, points back to itself, so correct that link and run this time point "
                               "again.")
        self.assertEqual(step0_naming.refusal_reason(step0_naming.RecordingFolderLinkLoop(loop)),
                         "[recording_folder_link_loop] " + loop)
        for other_sentence in (unmounted, loop):
            for wrong in ("put the recording", "reconnect", ";"):
                self.assertNotIn(wrong, other_sentence)
        for permission_sentence in (held, here, file_held):
            for wrong in ("copy", "reconnect", ";"):
                self.assertNotIn(wrong, permission_sentence)
        self.assertEqual(step0_naming.refusal_reason(step0_naming.RecordingFolderNotReadable(held)),
                         "[recording_folder_not_readable] " + held)
        self.assertEqual(step0_naming.refusal_reason(step0_naming.RecordingNotReadable(file_held)),
                         "[recording_not_readable] " + file_held)
        self.assertEqual(step0_naming.refusal_reason(step0_naming.RecordingFolderUnreachable(gone)),
                         "[recording_folder_unreachable] " + gone)
        self.assertEqual(step0_naming.refusal_reason(exc), "[recording_missing] " + sentence)
        self.assertEqual(step0_naming.RECORDING_MISSING, "recording_missing")

if __name__ == "__main__":
    unittest.main()

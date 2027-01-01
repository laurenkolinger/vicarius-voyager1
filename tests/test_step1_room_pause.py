"""
Module:  tests/test_step1_room_pause.py
Purpose: Pin that step 1 pauses for room, and never goes on to the next time point, when a write fails for want of
         room in the middle of a build, or the floor (processing.min_free_disk_gb) is not met before a time point:
         exit 42 (the pause the launcher and the driver already read), the time point not marked failed, nothing
         saved on the way out, no later time point started, one sentence naming the folder and the free bytes
         noted against the time point; and that the next run after room is made carries on from that time point.
         A failure that is not for room still fails its time point and the run goes on, as before.
Inputs:  the recording Metashape stand-in (tests/metashape_standin.py) and throwaway project folders; for the real
         fill, a small memory volume mounted in a private namespace (unshare), where the kernel refuses the write.
Outputs: unittest results. Nothing starts Metashape or a graphics card.

Run from github_repo:  python3 tests/test_step1_room_pause.py
"""
import contextlib
import csv
import errno
import gc
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import warnings
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import metashape_standin as standin  # noqa: E402
import test_step1_characterization as pin  # noqa: E402

IDS = pin.IDS_THREE
PAUSED = 42
METASHAPE_FULL = "No space left on device (28): /tmp/tmp.Q1w2/depth_maps_pyramids/pyramids2.data"
UNSHARE = "/usr/bin/unshare"
CHILD_FLAG = "--child-on-small-volume"
SMALL_VOLUME = "2m"
BIG_VOLUME = "64m"
PRODUCT_BYTES = 4 * 1024 * 1024   # more than the small volume holds, far less than the big one


class Run(object):
    """One stand-in kept across runs of step1.main() on one project, as the disk keeps a project between runs."""

    def __init__(self, parent, floor=0):
        self.log = []
        self.project = pin.make_project(parent, pin.template_params(), IDS, floor=floor)
        self.meta = standin.install(self.log)

    def main(self, scripts=None, patches=()):
        """Run step1.main() once; returns (exit code or None, the calls this run recorded, console text)."""
        start = len(self.log)
        self.meta.scripts.clear()
        # A real exit releases the project lock; here the ended run's frames (held by the error a script raised)
        # hold it until they are collected.
        gc.collect()
        self.meta.scripts.update(scripts or {})
        out = io.StringIO()
        saved_env = {k: os.environ.get(k) for k in ("CUDA_VISIBLE_DEVICES", "STEP1_MIN_TEMP_FREE_GB")}
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        os.environ["STEP1_MIN_TEMP_FREE_GB"] = "0"
        code = None
        try:
            with contextlib.redirect_stdout(out):
                step1 = pin.load_step1(self.project)
            with standin.record_side_effects(step1, self.log, self.project, self.meta), contextlib.ExitStack() as st:
                for make in patches:
                    st.enter_context(make(step1))
                with contextlib.redirect_stdout(out), warnings.catch_warnings():
                    warnings.simplefilter("ignore", ResourceWarning)
                    try:
                        step1.main()
                    except SystemExit as stop:
                        code = stop.code
        finally:
            for key, value in saved_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        return code, self.log[start:], out.getvalue()

    def tracking(self):
        """{readable id: status.csv row as a dict}."""
        with open(os.path.join(self.project, "status.csv"), newline="") as fh:
            rows = list(csv.reader(fh))
        header = rows[0]
        return {row[header.index("Model ID")]: dict(zip(header, row)) for row in rows[1:] if row}


def registry_updates(calls, readable_id):
    """The keyword sets of every registry update of `readable_id` in `calls`."""
    return [kw for name, args, kw in calls if name == "registry_client.update" and args[:1] == [readable_id]]


def built_labels(calls):
    """The labels chunks were given, in order."""
    return [args[0] for name, args, kw in calls if name == "chunk.label="]


def saves_after(calls, name):
    """How many document saves come after the last call named `name`."""
    last = max(i for i, call in enumerate(calls) if call[0] == name)
    return sum(1 for call in calls[last + 1:] if call[0] == "document.save")


class PausedForRoomMixin(object):
    """The checks every pause for room in the middle of the second of three time points shares."""

    def assert_paused_on_the_second(self, run, code, calls):
        self.assertEqual(code, PAUSED)
        second, third = IDS[1], IDS[2]
        for kw in registry_updates(calls, second):
            self.assertNotEqual(kw.get("step1_status"), "failed", kw)
            self.assertNotEqual(kw.get("stage"), "failed", kw)
        notes = [kw["notes"] for kw in registry_updates(calls, second) if "notes" in kw]
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("Voyager 1 paused for room in the build of " + second, notes[0])
        self.assertIn("bytes free", notes[0])
        self.assertNotIn(third, built_labels(calls))
        self.assertEqual(registry_updates(calls, third), [])
        rows = run.tracking()
        self.assertEqual(rows[IDS[0]]["Step 1 complete"], "True")
        self.assertNotEqual(rows.get(second, {}).get("Step 1 complete"), "True")
        self.assertNotIn("Error", rows.get(second, {}).get("Status", ""))


class WriteFailsForRoomTests(PausedForRoomMixin, unittest.TestCase):
    """A write that fails for want of room inside a build stops step 1 as paused."""

    def setUp(self):
        self.parent = tempfile.mkdtemp(prefix="step1_room_")
        self.addCleanup(shutil.rmtree, self.parent, True)
        self.run = Run(self.parent)

    def test_metashape_full_disk_in_the_mesh_pauses_and_saves_nothing_after_it(self):
        scripts = {IDS[1]: standin.ChunkScript(fail_at="mesh", fail_with=RuntimeError(METASHAPE_FULL))}
        code, calls, _ = self.run.main(scripts)
        self.assert_paused_on_the_second(self.run, code, calls)
        self.assertEqual(saves_after(calls, "chunk.buildModel"), 0)

    def test_a_python_enospc_in_the_depth_maps_pauses(self):
        failure = OSError(errno.ENOSPC, "write failed")
        code, calls, _ = self.run.main({IDS[1]: standin.ChunkScript(fail_at="depth_maps", fail_with=failure)})
        self.assert_paused_on_the_second(self.run, code, calls)

    def test_a_full_disk_while_saving_a_built_chunk_pauses(self):
        real_save = standin.Document.save
        saves = []

        def save(document, path=None):
            saves.append(path)
            if len(saves) == 4:   # the first time point's initial, built and final saves, then the second's built
                raise RuntimeError("Can't save document: No space left on device (28): " + (path or ""))
            return real_save(document, path)
        code, calls, _ = self.run.main(patches=(lambda s: mock.patch.object(standin.Document, "save", save),))
        self.assert_paused_on_the_second(self.run, code, calls)
        self.assertEqual(len(saves), 4)

    def test_the_sentence_is_on_the_console(self):
        scripts = {IDS[1]: standin.ChunkScript(fail_at="mesh", fail_with=RuntimeError(METASHAPE_FULL))}
        _, _, said = self.run.main(scripts)
        self.assertIn("Voyager 1 paused for room in the build of " + IDS[1], said)
        self.assertIn("make room on that disk, then press Resume.", said)

    def test_a_failure_that_is_not_for_room_still_fails_and_the_run_goes_on(self):
        code, calls, _ = self.run.main({IDS[1]: standin.ChunkScript(fail_at="mesh")})
        self.assertNotEqual(code, PAUSED)
        self.assertIn({"step1_status": "failed", "stage": "failed"}, registry_updates(calls, IDS[1]))
        self.assertIn(IDS[2], built_labels(calls))
        self.assertEqual(self.run.tracking()[IDS[2]]["Step 1 complete"], "True")


class FullDiskAtTheRegistryWriteTests(unittest.TestCase):
    """A full disk in the write-back after every time point of the project is built and proven on disk."""

    def test_it_pauses_marks_nothing_failed_and_status_csv_keeps_the_builds(self):
        parent = tempfile.mkdtemp(prefix="room_finish_")
        self.addCleanup(shutil.rmtree, parent, True)
        run = Run(parent)

        def full(*args, **kwargs):
            raise OSError(errno.ENOSPC, "No space left on device", os.path.join(run.project, "results"))
        code, calls, said = run.main(patches=(lambda s: mock.patch.object(s, "registry_success", full),))
        self.assertEqual(code, PAUSED, said[-2000:])
        built = built_labels(calls)
        self.assertTrue(built)
        for readable_id in IDS:
            if readable_id not in built:
                # A time point of a later project: never started.
                self.assertEqual(registry_updates(calls, readable_id), [], readable_id)
                continue
            for kw in registry_updates(calls, readable_id):
                self.assertNotEqual(kw.get("step1_status"), "failed", (readable_id, kw))
                self.assertNotEqual(kw.get("stage"), "failed", (readable_id, kw))
                self.assertNotEqual(kw.get("step1_status"), "complete", (readable_id, kw))
            self.assertEqual(run.tracking()[readable_id]["Step 1 complete"], "True", readable_id)
        self.assertIn("Voyager 1 paused for room in the registry write-back of", said)


class EntryGuardTests(unittest.TestCase):
    """A write out of room anywhere in step 1, outside the guarded build, still pauses it: run_main."""

    def _entry(self, failure):
        parent = tempfile.mkdtemp(prefix="room_entry_")
        self.addCleanup(shutil.rmtree, parent, True)
        project = pin.make_project(parent, pin.template_params(), IDS)
        with contextlib.redirect_stdout(io.StringIO()):
            step1 = pin.load_step1(project)
        with mock.patch.object(step1, "main", side_effect=failure), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(BaseException) as caught:
                step1.run_main()
        return caught.exception

    def test_a_room_failure_anywhere_pauses(self):
        stop = self._entry(OSError(errno.ENOSPC, "No space left on device", tempfile.gettempdir()))
        self.assertIsInstance(stop, SystemExit)
        self.assertEqual(stop.code, PAUSED)

    def test_any_other_failure_is_raised_as_it_was(self):
        self.assertIsInstance(self._entry(RuntimeError("something else")), RuntimeError)


class ResumeAfterRoomTests(unittest.TestCase):
    """The next run, once room is made, carries on from the time point that paused; finished work is kept."""

    def test_resume_builds_the_paused_and_the_later_time_points_and_keeps_the_first(self):
        parent = tempfile.mkdtemp(prefix="step1_room_resume_")
        self.addCleanup(shutil.rmtree, parent, True)
        run = Run(parent)
        code, _, _ = run.main({IDS[1]: standin.ChunkScript(fail_at="mesh", fail_with=RuntimeError(METASHAPE_FULL))})
        self.assertEqual(code, PAUSED)
        code, calls, _ = run.main()
        self.assertIn(code, (None, 0))
        self.assertEqual(built_labels(calls), [IDS[1], IDS[2]])
        self.assertEqual([r["Step 1 complete"] for r in run.tracking().values()], ["True", "True", "True"])
        for readable_id in IDS:
            for kw in registry_updates(calls, readable_id):
                self.assertNotEqual(kw.get("step1_status"), "failed", kw)


class FloorBeforeEachTimePointTests(unittest.TestCase):
    """The floor is read before each time point inside step 1, not only before step 1 starts."""

    def test_under_the_floor_after_the_first_time_point_pauses_before_the_second(self):
        parent = tempfile.mkdtemp(prefix="step1_room_floor_")
        self.addCleanup(shutil.rmtree, parent, True)
        run = Run(parent, floor=200)
        readings = []

        def short_once_the_first_is_built(step1):
            real = step1.room.read_room

            def read(folder, floor):
                built = step1.get_transect_status(IDS[0]).get("Step 1 complete") == "True"
                readings.append((folder, floor, built))
                free = (150 if built else 300) * step1.room.GIB
                return step1.room.RoomReading(real(folder, 0).folder, free, float(floor), "")
            return mock.patch.object(step1.room, "read_room", read)
        code, calls, said = run.main(patches=(short_once_the_first_is_built,))
        self.assertEqual(code, PAUSED)
        self.assertEqual(built_labels(calls), [IDS[0]])
        self.assertEqual(run.tracking()[IDS[0]]["Step 1 complete"], "True")
        self.assertIn("Voyager 1 paused for room before the build of " + IDS[1], said)
        self.assertIn("under its floor of 200 GiB", said)
        # The reading that stopped the run is the floor's, taken once the first time point was built; the
        # readings before each save ask for the save headroom instead (step1.SAVE_HEADROOM_GIB).
        self.assertIn((200, True), [(floor, built) for _, floor, built in readings])
        self.assertEqual({floor for _, floor, _ in readings}, {200, 20})

    def test_a_short_temp_disk_pauses_before_anything_is_built(self):
        parent = tempfile.mkdtemp(prefix="step1_room_temp_")
        self.addCleanup(shutil.rmtree, parent, True)
        run = Run(parent)

        def refuse(step1):
            return mock.patch.object(step1, "check_temp_free_space",
                                     side_effect=RuntimeError("Refusing to start: only 1.0 GiB free at /tmp"))
        code, calls, said = run.main(patches=(refuse,))
        self.assertEqual(code, PAUSED)
        self.assertEqual(built_labels(calls), [])
        self.assertIn("Voyager 1 paused for room before step 1 started", said)


def child_on_small_volume(volume):
    """In the child: three time points on a 2 MiB volume; the second writes 4 MiB of products and fills it.

    Then the volume is grown, as a person making room would, and step 1 runs again. Prints one JSON line.
    """
    run = Run(volume)
    write = {IDS[1]: standin.ChunkScript(write_at="depth_maps", write_bytes=PRODUCT_BYTES)}
    first_code, first_calls, first_said = run.main(write)
    first_rows = run.tracking()
    subprocess.run(["mount", "-t", "tmpfs", "-o", "remount,size=" + BIG_VOLUME, "tmpfs", volume], check=True)
    second_code, second_calls, _ = run.main(write)
    print(json.dumps({
        "first": {"code": first_code, "labels": built_labels(first_calls),
                  "failed": [kw for i in IDS for kw in registry_updates(first_calls, i)
                             if kw.get("step1_status") == "failed"],
                  "notes": [kw["notes"] for kw in registry_updates(first_calls, IDS[1]) if "notes" in kw],
                  "saves_after": saves_after(first_calls, "chunk.buildDepthMaps"),
                  "complete": {k: v["Step 1 complete"] for k, v in first_rows.items()},
                  "said": first_said[-3000:]},
        "second": {"code": second_code, "labels": built_labels(second_calls),
                   "complete": {k: v["Step 1 complete"] for k, v in run.tracking().items()}}}))


@unittest.skipUnless(os.path.exists(UNSHARE), "unshare is not installed")
class RealFullVolumeTests(unittest.TestCase):
    """A real disk fills in the middle of the second build: the kernel refuses the write, step 1 pauses; after
    room is made the next run carries on from it."""

    def test_a_real_full_disk_pauses_and_the_run_after_room_is_made_finishes(self):
        parent = tempfile.mkdtemp(prefix="step1_room_volume_")
        self.addCleanup(shutil.rmtree, parent, True)
        volume = os.path.join(parent, "volume")
        os.makedirs(volume)
        script = (f"mount -t tmpfs -o size={SMALL_VOLUME} tmpfs '{volume}' && "
                  f"'{sys.executable}' -B '{os.path.abspath(__file__)}' {CHILD_FLAG} '{volume}'")
        done = subprocess.run([UNSHARE, "-rm", "/bin/sh", "-c", script], capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stderr[-3000:])
        outcome = json.loads(done.stdout.strip().splitlines()[-1])
        first, second = outcome["first"], outcome["second"]
        self.assertEqual(first["code"], PAUSED, first["said"])
        self.assertEqual(first["labels"], [IDS[0], IDS[1]])
        self.assertEqual(first["failed"], [])
        self.assertEqual(len(first["notes"]), 1)
        self.assertIn("a write failed for want of room", first["notes"][0])
        self.assertEqual(first["saves_after"], 0)
        self.assertEqual(first["complete"][IDS[0]], "True")
        self.assertNotEqual(first["complete"].get(IDS[1]), "True")
        self.assertIn(second["code"], (None, 0))
        self.assertEqual(second["labels"], [IDS[1], IDS[2]])
        self.assertEqual(sorted(second["complete"].values()), ["True", "True", "True"])


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == CHILD_FLAG:
        child_on_small_volume(sys.argv[2])
        sys.exit(0)
    unittest.main()

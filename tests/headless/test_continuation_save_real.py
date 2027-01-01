#!/usr/bin/env python3
"""
Module:  tests/headless/test_continuation_save_real.py (case R20, a real Metashape)
Purpose: Prove, with a real Metashape, that Voyager 1's continuation leaves the chunks already built in a project
         as they were. The test makes a tiny project of its own from made-up photos (synthetic_frames.py),
         never a real or copied one: three chunks, each taken through the steps Voyager 1 counts as built
         (photos, matching, alignment, depth maps, model, elevation model, texture) and saved. It records every
         file of the project folder with its size and SHA-256, grouped by chunk, then runs Voyager 1's own
         continuation (step1._build with a Continuation: open the project, add and build a fourth chunk, save
         in place, reopen to prove it; continue_r20.py), records every file again, and compares.

         What "untouched" means here. Metashape's save rewrites the project file and the project index on
         every save, and Voyager 1 writes its own status.csv; the project folder changes there and only
         there (REWRITTEN_EACH_SAVE, BOOKKEEPING). For each of the three built chunks the test fails unless:
           1. every file under the chunk's own folder in <project>.files is byte for byte the same, with no
              file added or removed, and no exception list;
           2. the chunk, reopened from the saved project, reports the same counts and settings as before
              (cameras, aligned cameras, tie points, faces, models, textures, depth maps, elevation model,
              transform, region, markers, scale bars);
           3. every other file of the project that changed is on a named list below, each with what it is.
         What it does not cover is in the notes of the run and in tests/headless/README.md.

Inputs:  VOYAGER1_REBUILD_REAL=1 to run at all (the switch every real Metashape case here uses; skipped
         otherwise); R20_WORK, a new or empty folder under /mnt/rip/vicarius_scratch for the project and its
         photos (kept at the end so a red run can be read; the caller removes it); METASHAPE_PATH for the
         binary; R20_LISTS, a file to write the before and after lists to (default <work>/file_lists.txt).
Outputs: unittest results; <work>/starts.log (the card and process reading before each start),
         <work>/runs/<step>.console.log, <work>/chunks_before.json and chunks_after.json, the file lists.

Every Metashape starts with every card switched off (CUDA_VISIBLE_DEVICES empty, gpu_mask 0) at nice 19, one at
a time, only when no Metashape or Voyager 1 process that this test did not start is alive. Run it from the
clone root, outside the read-only sandbox, with a writable R20_WORK.
"""
import datetime
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import time
import unittest

HERE = pathlib.Path(__file__).resolve().parent
CLONE = HERE.parent.parent
sys.path.insert(0, str(HERE))

from make_scratch_frames import REFUSED_ROOTS  # noqa: E402
import synthetic_frames  # noqa: E402

ENABLE_ENV = "VOYAGER1_REBUILD_REAL"
WORK_ENV = "R20_WORK"
LISTS_ENV = "R20_LISTS"
SCRATCH_HOME = "/mnt/rip/vicarius_scratch"
METASHAPE_DEFAULT = "/home/bizon/applications/metashape-pro_2_2_2_amd64/metashape-pro/metashape"
NETWORK_FS = ("nfs", "nfs4", "cifs", "smb", "smb2", "smb3", "fuse.sshfs", "fuse.cifs", "ceph")
LABELS = ("TST_T1_2023ann", "TST_T1_2024ann", "TST_T1_2025ann")
GAP_LABEL = "TST_T1_2026ann"
FOLDER_NAME = "TST_T1_3D"
PSX_NAME = "TST_T1_2023_2025.psx"
PHOTOS_PER_CHUNK = 12
NICE = "19"
MAKE_TIMEOUT_S, READ_TIMEOUT_S, CONTINUE_TIMEOUT_S = 1800, 600, 1800
END_TIMEOUT_S = 40
LIVE_PATTERN = "metashape|run_phase1"
NVIDIA_APPS = ["nvidia-smi", "--query-compute-apps=pid,gpu_uuid,used_memory", "--format=csv,noheader"]
HASH_BLOCK = 1 << 20
AST = datetime.timezone(datetime.timedelta(hours=-4))

# Files of the project folder that a continuation may rewrite, each with what it is. Anything else that changes
# outside a new chunk's own folder fails the test.
REWRITTEN_EACH_SAVE = {
    # The project file: a 106 byte XML pointer to the index below; Metashape writes it again at every save
    # (the bytes came out the same in the run that made this list, but a save may change them).
    PSX_NAME: "the project file (a small XML pointer to the index), rewritten at every save",
    # The project index: a zip holding the table of chunks, rewritten at every save (the driver's saved
    # copies name this file and the project file as the two a build rewrites, continuation.SAVED_FILES).
    PSX_NAME[:-4] + ".files/project.zip": "the project index Metashape rewrites at every save",
}
BOOKKEEPING = {
    # Voyager 1's own tracking table: step 1 writes the new time point's row into it.
    "status.csv": "Voyager 1's status table, written by step 1 for the new time point",
}
# Folders where Voyager 1 adds files for the new time point (a report, a console log, a result file).
NEW_FILE_FOLDERS = ("reports/", "console/", "results/", "frames/" + GAP_LABEL + "/")


def sha256(path):
    """SHA-256 of a file, read in blocks."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(HASH_BLOCK), b""):
            digest.update(block)
    return digest.hexdigest()


def listing(folder):
    """{path relative to `folder`: (size, sha256)} of every file under it (links are read as what they point at)."""
    found = {}
    for root, _dirs, names in os.walk(folder):
        for name in names:
            path = os.path.join(root, name)
            found[os.path.relpath(path, folder)] = (os.stat(path).st_size, sha256(path))
    return found


def chunk_folder_of(relative, keys, stem):
    """The chunk key a file of `<stem>.files/<key>/...` belongs to, or None for any other file."""
    parts = relative.split("/")
    if len(parts) >= 3 and parts[0] == stem + ".files" and parts[1] in keys:
        return parts[1]
    return None


def fs_type(path):
    """The file system type name of the folder holding `path` (stat -f), or ""."""
    done = subprocess.run(["stat", "-f", "-c", "%T", str(path)], capture_output=True, text=True)
    return done.stdout.strip()


def ancestors(pid):
    """The pids of the parents of `pid`, up to the first process."""
    found = set()
    while pid > 1:
        try:
            with open("/proc/%d/stat" % pid) as fh:
                pid = int(fh.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
        found.add(pid)
    return found


@unittest.skipUnless(os.environ.get(ENABLE_ENV) == "1", "set %s=1 to start a real Metashape" % ENABLE_ENV)
class ContinuationSaveReal(unittest.TestCase):
    """R20: the continuation's save in a real Metashape, on a tiny made-up project."""

    @classmethod
    def setUpClass(cls):
        """Guard, make the photos and the project, record, continue, record again."""
        named = os.environ.get(WORK_ENV)
        if not named:
            raise RuntimeError("set %s to a new folder under %s" % (WORK_ENV, SCRATCH_HOME))
        cls.work = pathlib.Path(named).resolve()
        cls.metashape = os.environ.get("METASHAPE_PATH", METASHAPE_DEFAULT)
        cls.started = []
        cls.guard()
        cls.project = cls.work / FOLDER_NAME
        cls.psx = cls.project / PSX_NAME
        cls.make_photos()
        cls.run_metashape("make", "make_r20_project.py", [str(cls.work), str(cls.work / "photos")], MAKE_TIMEOUT_S)
        cls.before = cls.read_chunks("before")
        cls.listing_before = listing(cls.project)
        cls.exit_code = cls.run_metashape(
            "continue", "continue_r20.py",
            [str(cls.project), str(cls.psx), GAP_LABEL, ",".join(LABELS)], CONTINUE_TIMEOUT_S, check=False)
        cls.after = cls.read_chunks("after")
        cls.listing_after = listing(cls.project)
        cls.write_lists()

    @classmethod
    def tearDownClass(cls):
        """End anything this test started that still runs, by its own handle. The work folder stays."""
        for process in cls.started:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(END_TIMEOUT_S)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(END_TIMEOUT_S)

    @classmethod
    def guard(cls):
        """Refuse a work folder outside scratch or on a live, bench or network path, or a live Metashape or Voyager run."""
        work = str(cls.work)
        if not work.startswith(SCRATCH_HOME + "/") or work.startswith(REFUSED_ROOTS) or "/tear" in work:
            raise RuntimeError("%s is not a folder under %s; the real run is scratch only" % (work, SCRATCH_HOME))
        cls.work.mkdir(parents=True, exist_ok=True)
        if any(cls.work.iterdir()):
            raise RuntimeError("%s is not empty; R20 never writes over anything" % work)
        if fs_type(work) in NETWORK_FS:
            raise RuntimeError("%s is on a network mount" % work)
        if not os.access(cls.metashape, os.X_OK):
            raise RuntimeError("no Metashape at %s; set METASHAPE_PATH" % cls.metashape)
        cls.reading("guard")

    @classmethod
    def live_processes(cls):
        """Lines of pgrep for Metashape or Voyager 1 processes that are not this test's own or its parents'."""
        done = subprocess.run(["pgrep", "-af", LIVE_PATTERN], capture_output=True, text=True)
        mine = {str(p.pid) for p in cls.started} | {str(os.getpid())} | {str(p) for p in ancestors(os.getpid())}
        return [line for line in done.stdout.splitlines() if line.split(" ", 1)[0] not in mine]

    @classmethod
    def reading(cls, label):
        """Log the card and process reading for one start and refuse to go on when anything else is live."""
        apps = subprocess.run(NVIDIA_APPS, capture_output=True, text=True, timeout=30).stdout.strip().splitlines()
        live = cls.live_processes()
        with open(cls.work / "starts.log", "a", encoding="utf-8") as log:
            log.write(json.dumps({"at": datetime.datetime.now(AST).isoformat(timespec="seconds"),
                                  "label": label, "compute_apps": apps, "live": live}) + "\n")
        if live:
            raise RuntimeError("a Metashape or Voyager 1 process is live (%s); this test stands aside" % live[0][:120])

    @classmethod
    def make_photos(cls):
        """Made-up photos: one folder per chunk label and one for the time point the continuation adds."""
        for seed, label in enumerate(LABELS + (GAP_LABEL,), start=1):
            synthetic_frames.make_frames(cls.work / "photos" / label, seed, PHOTOS_PER_CHUNK)

    @classmethod
    def run_metashape(cls, label, script, args, timeout, check=True):
        """Run one script in a real headless Metashape, cards off, nice 19, after the reading; return its exit code."""
        cls.reading(label)
        env = {k: v for k, v in os.environ.items() if k != "DISPLAY"}
        env.update(CUDA_VISIBLE_DEVICES="", QT_QPA_PLATFORM="offscreen", PYTHONDONTWRITEBYTECODE="1",
                   XDG_CONFIG_HOME=str(cls.work / "xdg" / "config"), XDG_DATA_HOME=str(cls.work / "xdg" / "data"),
                   R20_SRC=str(CLONE / "src"), TMPDIR=str(cls.work / "tmp"))
        (cls.work / "tmp").mkdir(exist_ok=True)
        (cls.work / "runs").mkdir(exist_ok=True)
        command = ["nice", "-n", NICE, cls.metashape, "-r", str(HERE / script)] + args + ["-platform", "offscreen"]
        began = time.time()
        with open(cls.work / "runs" / (label + ".console.log"), "w", encoding="utf-8") as console:
            process = subprocess.Popen(command, env=env, stdout=console, stderr=subprocess.STDOUT,
                                       start_new_session=True)
            cls.started.append(process)
            try:
                code = process.wait(timeout)
            except subprocess.TimeoutExpired:
                process.terminate()
                process.wait(END_TIMEOUT_S)
                raise RuntimeError("%s did not finish in %d s; it was ended" % (label, timeout))
        with open(cls.work / "starts.log", "a", encoding="utf-8") as log:
            log.write(json.dumps({"label": label, "exit_code": code, "seconds": round(time.time() - began)}) + "\n")
        if check and code != 0:
            raise RuntimeError("%s ended with exit code %d; see runs/%s.console.log" % (label, code, label))
        return code

    @classmethod
    def read_chunks(cls, which):
        """What every chunk of the project holds, read in a real Metashape, read only (read_chunks.py)."""
        out = cls.work / ("chunks_%s.json" % which)
        cls.run_metashape("read_" + which, "read_chunks.py", [str(cls.psx), str(out)], READ_TIMEOUT_S)
        return json.loads(out.read_text(encoding="utf-8"))["chunks"]

    @classmethod
    def write_lists(cls):
        """Write the before and after file lists (path, size, SHA-256) to R20_LISTS or <work>/file_lists.txt."""
        target = pathlib.Path(os.environ.get(LISTS_ENV) or cls.work / "file_lists.txt")
        keys = {str(c["key"]) for c in cls.before}
        stem = PSX_NAME[:-4]
        lines = []
        for name, table in (("BEFORE", cls.listing_before), ("AFTER", cls.listing_after)):
            lines.append("== %s the continuation: %d files" % (name, len(table)))
            for relative in sorted(table):
                size, digest = table[relative]
                group = chunk_folder_of(relative, keys, stem)
                lines.append("%s\t%s\t%d\t%s" % ("chunk " + group if group else "project", relative, size, digest))
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # -- the claims ----------------------------------------------------------------

    def built_keys(self):
        """Keys of the three chunks that were built before the continuation, as strings."""
        return {str(c["key"]) for c in self.before}

    def test_continuation_built_and_proved_the_fourth_chunk(self):
        """The continuation ran to the end: exit 0, the new label in the project as a fourth chunk after the three."""
        answer = json.loads((self.work / "r20_continuation_answer.json").read_text(encoding="utf-8"))
        self.assertEqual(answer["built"], [GAP_LABEL])
        self.assertEqual(self.exit_code, 0)
        self.assertEqual([c["label"] for c in self.after], list(LABELS) + [GAP_LABEL])
        self.assertEqual([c["label"] for c in self.before], list(LABELS))

    def test_the_three_built_chunks_were_built_products_and_all(self):
        """The tiny project really was built: every chunk holds a model with a texture, depth maps and an elevation model."""
        for chunk in self.before:
            self.assertEqual(chunk["aligned"], chunk["cameras"], chunk["label"])
            self.assertTrue(chunk["faces"] and chunk["textures"] >= 1, chunk["label"])
            self.assertTrue(chunk["elevation"], chunk["label"])

    def test_every_file_of_each_built_chunk_is_byte_identical(self):
        """No file under a built chunk's own folder changed, vanished or appeared (no exception list)."""
        stem = PSX_NAME[:-4]
        keys = self.built_keys()
        problems = []
        for relative in sorted(set(self.listing_before) | set(self.listing_after)):
            if chunk_folder_of(relative, keys, stem) is None:
                continue
            before, after = self.listing_before.get(relative), self.listing_after.get(relative)
            if before != after:
                problems.append("%s: before %s, after %s" % (relative, before, after))
        checked = [r for r in self.listing_before if chunk_folder_of(r, keys, stem)]
        self.assertGreater(len(checked), len(keys), "the chunk folders hold data files to compare")
        self.assertEqual(problems, [], "files of a built chunk changed:\n" + "\n".join(problems))

    def test_the_built_chunks_report_the_same_counts_after(self):
        """Reopened from the saved project, each of the three chunks reads exactly as it did before."""
        for before, after in zip(self.before, self.after[:len(self.before)]):
            self.assertEqual(before, after, "chunk %s reads differently after the continuation" % before["label"])

    def test_any_other_change_is_on_the_named_lists(self):
        """Outside the built chunks, only the named rewritten files change, and new files appear only for the new time point."""
        stem, keys = PSX_NAME[:-4], self.built_keys()
        allowed = set(REWRITTEN_EACH_SAVE) | set(BOOKKEEPING)
        new_chunk_keys = {str(c["key"]) for c in self.after} - keys
        unexpected = []
        for relative in sorted(set(self.listing_before) | set(self.listing_after)):
            if chunk_folder_of(relative, keys, stem) is not None:
                continue
            before, after = self.listing_before.get(relative), self.listing_after.get(relative)
            if before == after or relative in allowed:
                continue
            group = relative.split("/")
            is_new_chunk_file = len(group) >= 3 and group[0] == stem + ".files" and group[1] in new_chunk_keys
            is_new_bookkeeping = before is None and relative.startswith(NEW_FILE_FOLDERS)
            if not (before is None and is_new_chunk_file) and not is_new_bookkeeping:
                unexpected.append("%s: before %s, after %s" % (relative, before, after))
        self.assertEqual(unexpected, [], "files changed that no list names:\n" + "\n".join(unexpected))
        for relative in REWRITTEN_EACH_SAVE:
            self.assertIn(relative, self.listing_after)

    def test_no_process_of_this_test_is_left(self):
        """Every Metashape this test started has ended."""
        self.assertEqual([p.pid for p in self.started if p.poll() is None], [])


if __name__ == "__main__":
    unittest.main()

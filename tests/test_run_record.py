"""
Module:  tests/test_run_record.py
Purpose: Pin what a new run record says about the code that made it, and where the two run
         scripts look for the platform when VICARIUS_ROOT is not set.
         init_run.init_run writes analysis_params.yaml into a new run folder. Its `version` block
         keeps the six keys it always had; a `code` block beside it names the repository, the
         branch, the full commit, whether tracked files carried uncommitted changes, and the
         module version. init_run.py and shelve_run.py both fall back to the platform tree every
         other file of the module uses, and their optional note to the VICARIUS log can neither
         wait on a question nor stop a run.
Inputs:  none. Each test builds a throwaway module folder with its own small git checkout under
         the system temp folder; `git` and `python3` must be on PATH.
Outputs: the unittest result. Nothing outside the temp folder is written: every test that could
         reach the platform tree points VICARIUS_ROOT, or the default it falls back to, at a temp
         folder first.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import yaml

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
SRC = REPO / "src"
sys.path.insert(0, str(SRC))

import init_run  # noqa: E402
import shelve_run  # noqa: E402

REAL_DEFAULT_ROOT = "/mnt/rip/vicarius_drive/vicarius"
STALE_ROOT = "/mnt/" + "vicarius_drive"          # split so this file never matches its own sweep
VERSION_KEYS = ["git_commit_hash", "git_commit_short", "git_branch", "git_remote_url", "git_tag", "is_clean"]
CODE_KEYS = ["repository", "branch", "commit", "dirty", "module_version", "desktop_commit"]
FULL_COMMIT_LENGTH = 40
MODULE_VERSION = "9.8.7"
# A made-up name and word in front of a made-up host, joined here so that no scanner reads the
# line as a real sign-in.
REMOTE_WITH_CREDENTIALS = "https://" + "someone" + ":" + "made-up-word" + "@" + "example.invalid/owner/code.git"
REMOTE_WITHOUT_CREDENTIALS = "https://example.invalid/owner/code.git"
TEMPLATE = {"run": {}, "version": {}, "temporal": {}, "context": {}}
GIT_IDENTITY = ["-c", "user.name=test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false"]
NOTE_SCRIPT_THAT_ASKS = "import sys\nanswer = sys.stdin.readline()\nsys.exit(0 if answer else 1)\n"
NOTE_SCRIPT_THAT_WORKS = "import sys\nsys.exit(0)\n"
NOTE_SCRIPT_THAT_HANGS = "import time\ntime.sleep(60)\n"
PROMPT_LIMIT_S = 20
AST_OFFSET = "-04:00"
# The manual's header line ("- Tags: 3D | Version: 1.2.0 | Status: ...") and its version label.
README_HEADER_START = "- Tags:"
README_VERSION_LABEL = "Version:"
# A log a preview server once left at the top of the clone; git check-ignore exits 128 outside a checkout.
STRAY_LOG = "preview_5098.log"
GIT_NOT_A_CHECKOUT = 128


def git(folder, *args):
    """Run one git command in `folder` with a fixed identity; returns its trimmed output."""
    done = subprocess.run(["git", *GIT_IDENTITY, *args], cwd=folder, capture_output=True, text=True, check=True)
    return done.stdout.strip()


class ModuleFolderTestCase(unittest.TestCase):
    """Base: a throwaway module folder (inprocess/ with the template, github_repo/ as a checkout)."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="run_record_"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.module = self.root / "some_module"
        self.code = self.module / "github_repo"
        (self.module / "inprocess").mkdir(parents=True)
        self.code.mkdir()
        with open(self.module / "inprocess" / "_analysis_params_template.yaml", "w", encoding="utf-8") as fh:
            yaml.safe_dump(TEMPLATE, fh)
        # No test here may reach the real platform tree or a real home.
        patcher = mock.patch.dict(os.environ, {"VICARIUS_ROOT": str(self.root / "platform"),
                                               "HOME": str(self.root / "home"),
                                               "GIT_CONFIG_NOSYSTEM": "1",
                                               # git never looks above the throwaway folder for a checkout
                                               "GIT_CEILING_DIRECTORIES": str(self.root)})
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.root / "home").mkdir()

    def make_checkout(self, remote=REMOTE_WITH_CREDENTIALS):
        """Turn github_repo/ into a checkout with one commit, a module.yaml and an origin remote."""
        git(self.code, "init", "-q", "-b", "main")
        (self.code / "module.yaml").write_text(f'name: some_module\nversion: "{MODULE_VERSION}"\n', encoding="utf-8")
        (self.code / "program.py").write_text("print('one')\n", encoding="utf-8")
        git(self.code, "add", "module.yaml", "program.py")
        git(self.code, "commit", "-q", "-m", "first")
        if remote:
            git(self.code, "remote", "add", "origin", remote)
        return git(self.code, "rev-parse", "HEAD")

    def record(self, name="run_one"):
        """Make a run and return its analysis_params.yaml as a mapping."""
        run_dir = init_run.init_run(run_name=name, module_path=self.module, purpose="a test run")
        with open(run_dir / "analysis_params.yaml", encoding="utf-8") as fh:
            return yaml.safe_load(fh)


class TheCodeBlock(ModuleFolderTestCase):
    def test_a_clean_checkout_is_named_in_full(self):
        commit = self.make_checkout()
        record = self.record()
        self.assertEqual(list(record["code"]), CODE_KEYS)
        self.assertEqual(record["code"], {
            "repository": REMOTE_WITHOUT_CREDENTIALS, "branch": "main", "commit": commit,
            "dirty": False, "module_version": MODULE_VERSION, "desktop_commit": ""})
        self.assertEqual(len(record["code"]["commit"]), FULL_COMMIT_LENGTH)

    def test_the_desktops_commit_is_recorded_only_when_it_is_a_full_id(self):
        self.make_checkout()
        full = "ab" * 20
        cases = [(full, full), (" " + full.upper() + "\n", full), ("6adc401", ""), ("", ""),
                 ("g" * 40, ""), ("$(rm -rf /)", "")]
        for number, (value, kept) in enumerate(cases):
            with mock.patch.dict(os.environ, {init_run.DESKTOP_COMMIT_ENV: value}):
                self.assertEqual(self.record(f"run_{number}")["code"]["desktop_commit"], kept, value)

    def test_the_version_block_keeps_its_keys_and_agrees_with_the_code_block(self):
        commit = self.make_checkout()
        record = self.record()
        self.assertEqual(list(record["version"]), VERSION_KEYS)
        self.assertEqual(record["version"]["git_commit_hash"], commit)
        self.assertEqual(record["version"]["git_commit_short"], commit[:7])
        self.assertEqual(record["version"]["git_branch"], record["code"]["branch"])
        self.assertIs(record["version"]["is_clean"], True)

    def test_a_changed_tracked_file_is_reported(self):
        self.make_checkout()
        (self.code / "program.py").write_text("print('two')\n", encoding="utf-8")
        record = self.record()
        self.assertIs(record["code"]["dirty"], True)
        self.assertIs(record["version"]["is_clean"], False)

    def test_a_staged_change_is_reported(self):
        self.make_checkout()
        (self.code / "program.py").write_text("print('three')\n", encoding="utf-8")
        git(self.code, "add", "program.py")
        self.assertIs(self.record()["code"]["dirty"], True)

    def test_a_stray_untracked_file_is_not_a_change_to_the_code(self):
        self.make_checkout()
        (self.code / "preview.log").write_text("a log beside the code\n", encoding="utf-8")
        record = self.record()
        self.assertIs(record["code"]["dirty"], False)
        self.assertIs(record["version"]["is_clean"], False)   # the older key counts untracked files, as before

    def test_the_creation_time_carries_the_atlantic_offset(self):
        self.make_checkout()
        created_at = str(self.record()["run"]["created_at"])
        self.assertTrue(created_at.endswith(AST_OFFSET), created_at)

    def test_a_branch_other_than_main_is_named(self):
        self.make_checkout()
        git(self.code, "switch", "-q", "-c", "work/side")
        self.assertEqual(self.record()["code"]["branch"], "work/side")

    def test_no_remote_gives_no_repository(self):
        self.make_checkout(remote=None)
        self.assertIsNone(self.record()["code"]["repository"])

    def test_a_folder_that_is_not_a_checkout_still_gets_a_record(self):
        (self.code / "module.yaml").write_text(f"version: {MODULE_VERSION}\n", encoding="utf-8")
        with mock.patch("sys.stderr"):
            record = self.record()
        self.assertEqual(record["code"], {"repository": None, "branch": None, "commit": None,
                                          "dirty": None, "module_version": MODULE_VERSION,
                                          "desktop_commit": ""})
        self.assertEqual(record["run"]["name"], "run_one")

    def test_git_missing_or_slow_never_stops_the_record(self):
        self.make_checkout()
        for failure in (FileNotFoundError("git"), subprocess.TimeoutExpired("git", 1)):
            with self.subTest(failure=type(failure).__name__):
                with mock.patch.object(init_run.subprocess, "run", side_effect=failure):
                    with mock.patch("sys.stderr"):
                        self.assertIsNone(init_run.tracked_changes(self.code))


class TheModuleVersion(ModuleFolderTestCase):
    def test_hostile_or_missing_contract_files_give_no_version(self):
        contents = {"missing": None, "empty": b"", "a list": b"- 1\n- 2\n", "no version": b"name: x\n",
                    "a mapping as version": b"version: {a: 1}\n", "true as version": b"version: true\n",
                    "not yaml": b"version: [unclosed\n", "not text": b"\xff\xfe\x00version: 1\n"}
        for label, content in contents.items():
            with self.subTest(contract=label):
                target = self.code / "module.yaml"
                if target.exists():
                    target.unlink()
                if content is not None:
                    target.write_bytes(content)
                with mock.patch("sys.stderr"):
                    self.assertIsNone(init_run.read_module_version(self.code))

    def test_a_number_is_returned_as_text(self):
        (self.code / "module.yaml").write_text("version: 2\n", encoding="utf-8")
        self.assertEqual(init_run.read_module_version(self.code), "2")

    def test_this_module_names_its_own_version(self):
        with open(REPO / "module.yaml", encoding="utf-8") as fh:
            expected = str(yaml.safe_load(fh)["version"])
        self.assertEqual(init_run.read_module_version(REPO), expected)

    def test_the_manual_header_names_the_module_version(self):
        header = next(line for line in (REPO / "README.md").read_text(encoding="utf-8").splitlines()
                      if line.startswith(README_HEADER_START))
        stated = header.split(README_VERSION_LABEL, 1)[1].split("|", 1)[0].strip()
        self.assertEqual(stated, init_run.read_module_version(REPO))


class TheDefaultPlatformRoot(unittest.TestCase):
    def test_both_run_scripts_fall_back_to_the_real_platform_tree(self):
        self.assertEqual(init_run.DEFAULT_VICARIUS_ROOT, REAL_DEFAULT_ROOT)
        self.assertEqual(shelve_run.DEFAULT_VICARIUS_ROOT, REAL_DEFAULT_ROOT)

    def test_no_program_file_names_the_old_tree(self):
        offenders = []
        for folder in (SRC, REPO / "tools"):
            for path in sorted(folder.rglob("*.py")):
                for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                    if STALE_ROOT in line:
                        offenders.append(f"{path.relative_to(REPO)}:{number}")
        self.assertEqual(offenders, [])


class TheCloneIgnoresLogs(unittest.TestCase):
    def test_a_log_beside_the_code_is_ignored_so_the_record_reads_clean(self):
        done = subprocess.run(["git", "--no-optional-locks", "check-ignore", "-q", STRAY_LOG],
                              cwd=REPO, capture_output=True, text=True)
        if done.returncode == GIT_NOT_A_CHECKOUT:
            self.skipTest("this copy of the module is not a git checkout")
        self.assertEqual(done.returncode, 0, f"{STRAY_LOG} is not ignored by {REPO / '.gitignore'}")


class TheArchiveOfAShelvedRun(ModuleFolderTestCase):
    PARAMS = {"run": {"module_name": "some_module", "name": "run_one"}}

    def test_without_the_variable_the_archive_goes_under_the_default_tree(self):
        fallback = self.root / "fallback_platform"
        os.environ.pop("VICARIUS_ROOT")
        with mock.patch.object(shelve_run, "DEFAULT_VICARIUS_ROOT", str(fallback)):
            written = shelve_run.archive_params_to_metadata(self.module, self.PARAMS)
        self.assertTrue(written.is_file())
        self.assertEqual(written.parent, fallback / "_METADATA" / "logs" / "runs" / "shelved" / "some_module")

    def test_the_variable_wins_over_the_default(self):
        written = shelve_run.archive_params_to_metadata(self.module, self.PARAMS)
        self.assertTrue(str(written).startswith(str(self.root / "platform")))


class TheOptionalNote(ModuleFolderTestCase):
    def install_note_command(self, body):
        """Put a stand-in logging command where both scripts look for it."""
        folder = self.root / "platform" / "_logging" / "src"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "vicarius_cli.py").write_text(body, encoding="utf-8")

    def test_no_command_installed_is_a_quiet_false(self):
        for script in (init_run, shelve_run):
            with self.subTest(script=script.__name__):
                self.assertFalse(script.log_to_vicarius("a note"))

    def test_a_command_that_succeeds_is_true(self):
        self.install_note_command(NOTE_SCRIPT_THAT_WORKS)
        for script in (init_run, shelve_run):
            with self.subTest(script=script.__name__):
                self.assertTrue(script.log_to_vicarius("a note"))

    def test_a_command_that_asks_a_question_gets_no_keyboard_and_does_not_wait(self):
        self.install_note_command(NOTE_SCRIPT_THAT_ASKS)
        for script in (init_run, shelve_run):
            with self.subTest(script=script.__name__):
                started = time.monotonic()
                self.assertFalse(script.log_to_vicarius("a note"))
                self.assertLess(time.monotonic() - started, PROMPT_LIMIT_S)

    def test_a_command_that_hangs_is_given_up(self):
        self.install_note_command(NOTE_SCRIPT_THAT_HANGS)
        for script in (init_run, shelve_run):
            with self.subTest(script=script.__name__):
                with mock.patch.object(script, "NOTE_TIMEOUT_S", 1):
                    started = time.monotonic()
                    self.assertFalse(script.log_to_vicarius("a note"))
                    self.assertLess(time.monotonic() - started, PROMPT_LIMIT_S)

    def test_an_interpreter_that_cannot_be_started_is_a_quiet_false(self):
        self.install_note_command(NOTE_SCRIPT_THAT_WORKS)
        for script in (init_run, shelve_run):
            with self.subTest(script=script.__name__):
                with mock.patch.object(script.subprocess, "run", side_effect=FileNotFoundError("python3")):
                    self.assertFalse(script.log_to_vicarius("a note"))

    def test_a_run_is_made_whether_or_not_the_note_goes_through(self):
        self.make_checkout()
        self.install_note_command(NOTE_SCRIPT_THAT_ASKS)
        record = self.record("run_with_a_refused_note")
        self.assertEqual(record["run"]["name"], "run_with_a_refused_note")


if __name__ == "__main__":
    unittest.main()

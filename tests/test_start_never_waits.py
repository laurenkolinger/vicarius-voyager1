"""
Module:  tests/test_start_never_waits.py
Purpose: A run started from the desktop or by the driver runs under a terminal that nobody types
         on, so nothing at its start may wait for a key. Three things are pinned here.
         1. The real start path (run_phase1.run_non_tcrmp_mode, up to project setup) is run in a
            child process under a terminal, with VICARIUS_ROOT naming a tree whose logging command
            blocks on reading its keyboard: the start goes on at once, says in one line that the
            note was not written, and still makes the run record. The registry mode reaches the
            same call (run_phase1.create_vicarius_run) the same way.
         2. With the flags the desktop always sends (--purpose, --yes, --skip-vim) no prompt of the
            launcher is reached, even when its standard input is a terminal.
         3. Every child process the launcher files start names its standard input, except the
            three that keep the terminal on purpose (the editor, step 0 and step 1).
Inputs:  none. `python3` must be on PATH (the note command is started through it).
Outputs: the unittest result. Everything is made under the system temp folder; VICARIUS_ROOT and
         the module folder are throwaway ones, so no real log, registry or run folder is touched.
         No Metashape, no card, no request to the desktop.
"""
import ast
import os
import pty
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
SRC = REPO / "src"
sys.path.insert(0, str(SRC))

import init_run  # noqa: E402
import run_phase1  # noqa: E402
import shelve_run  # noqa: E402

LOGGER_THAT_WAITS_FOR_A_KEY = (
    "import sys\n"
    "answer = sys.stdin.readline()   # the question the old logger asks; nothing is shown\n"
    "sys.exit(0 if answer else 1)\n"
)
# The start path, run as its own process: the real run_phase1 functions, with the module folder
# pointed at a throwaway one and the run stopped where project setup would begin.
START_PATH = r'''
import sys
from pathlib import Path
src, module_dir, frames, project = sys.argv[1:5]
sys.path.insert(0, src)
import run_phase1


def stop_at_project_setup(*args, **kwargs):
    print("REACHED PROJECT SETUP", flush=True)
    raise SystemExit(0)


run_phase1.MODULE_DIR = Path(module_dir)
run_phase1.setup_project = stop_at_project_setup
parser = run_phase1.build_parser()
args = parser.parse_args(["--input", frames, "--project", project,
                          "--purpose", "start path test", "--yes", "--skip-vim"])
run_phase1.finalize_args(parser, args)
run_phase1.run_non_tcrmp_mode(args, "/no/metashape/is/started/here")
'''
REACHED = "REACHED PROJECT SETUP"
RUN_MADE = "VICARIUS run created"
NOTE_NOT_WRITTEN = "Note to the VICARIUS log not written"
START_LIMIT_S = 30          # far above what a start needs, far below "waits until a key is pressed"
STILL_WAITING_AFTER_S = 3   # how long the stand-in logger is watched to show that it does wait
LONGEST_SHORT_LIMIT_S = 15
LAUNCHER_FILES = ("run_phase1.py", "init_run.py", "shelve_run.py")
# Children that keep the terminal on purpose, by the function that starts them.
KEEPS_THE_TERMINAL = {
    "open_params_for_editing": "the editor needs the keyboard; reached only without --skip-vim",
    "run_step0": "step 0 prints its progress to the run's terminal and asks nothing",
    "run_step1": "Metashape prints its progress to the run's terminal and asks nothing",
}
# Every function of the launcher that may ask a question, and the flag that closes it.
ASKS_ONLY_WITHOUT = {
    "resolve_purpose": "--purpose or --yes",
    "_confirm_proceed": "--yes",
    "detect_metashape": "--yes",
    "open_params_for_editing": "--skip-vim",
    "prompt_inputs": "--yes, or --input with --project",
}


def a_terminal_nobody_types_on():
    """An open terminal pair, or a pipe that never gets a byte where no terminal can be made.

    Returns:
        (reader, keeper): `reader` is given to a child as its standard input; `keeper` is held
        open by the test so that a read on `reader` never ends by itself.
    """
    try:
        keeper, reader = pty.openpty()
    except OSError:
        reader, keeper = os.pipe()
    return reader, keeper


def end_group(proc):
    """End a child this test started, with everything it started, and collect its output."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # silent-ok: the child ended between the time limit and this line
    return proc.communicate()[0]


class StartPathTestCase(unittest.TestCase):
    """Base: a throwaway platform tree, module folder, frames folder and environment."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="start_never_waits_"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.platform = self.root / "platform"
        self.logger = self.platform / "_logging" / "src" / "vicarius_cli.py"
        self.logger.parent.mkdir(parents=True)
        self.logger.write_text(LOGGER_THAT_WAITS_FOR_A_KEY, encoding="utf-8")
        self.module = self.root / "some_module"
        (self.module / "inprocess").mkdir(parents=True)
        (self.module / "github_repo").mkdir()
        (self.module / "inprocess" / "_analysis_params_template.yaml").write_text(
            "run: {}\nversion: {}\ntemporal: {}\ncontext: {}\n", encoding="utf-8")
        self.frames = self.root / "frames_in"
        (self.frames / "MODEL_A").mkdir(parents=True)
        (self.frames / "MODEL_A" / "frame_000001.jpg").write_bytes(b"x")
        (self.root / "home").mkdir()
        self.env = dict(os.environ, VICARIUS_ROOT=str(self.platform), HOME=str(self.root / "home"),
                        VICARIUS_GPU_BYPASS="1", CUDA_VISIBLE_DEVICES="", PYTHONDONTWRITEBYTECODE="1",
                        GIT_CEILING_DIRECTORIES=str(self.root))

    def start(self, command):
        """Start `command` under a terminal nobody types on; returns (process, keeper)."""
        reader, keeper = a_terminal_nobody_types_on()
        self.addCleanup(os.close, keeper)
        try:
            proc = subprocess.Popen(command, stdin=reader, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    env=self.env, text=True, start_new_session=True)
        finally:
            os.close(reader)
        return proc


class TheStartUnderATerminal(StartPathTestCase):
    def test_the_stand_in_logger_does_wait_when_it_is_given_the_terminal(self):
        proc = self.start([sys.executable, "-B", str(self.logger), "note", "a note"])
        try:
            proc.communicate(timeout=STILL_WAITING_AFTER_S)
        except subprocess.TimeoutExpired:
            end_group(proc)
            return
        self.fail(f"the stand-in logger ended by itself (exit {proc.returncode}); it no longer shows the wait")

    def test_a_start_with_the_variable_set_goes_on_and_makes_the_run_record(self):
        started = time.monotonic()
        proc = self.start([sys.executable, "-B", "-c", START_PATH, str(SRC), str(self.module),
                           str(self.frames), str(self.root / "project_out")])
        try:
            output = proc.communicate(timeout=START_LIMIT_S)[0]
        except subprocess.TimeoutExpired:
            output = end_group(proc)
            self.fail(f"the start was still waiting after {START_LIMIT_S} s; its output:\n{output}")
        took = time.monotonic() - started
        self.assertEqual(proc.returncode, 0, output)
        self.assertLess(took, START_LIMIT_S)
        self.assertIn(RUN_MADE, output)
        self.assertIn(REACHED, output)
        note_lines = [line for line in output.splitlines() if NOTE_NOT_WRITTEN in line]
        self.assertEqual(len(note_lines), 1, output)
        records = list((self.module / "inprocess").glob("run_*/analysis_params.yaml"))
        self.assertEqual(len(records), 1, output)
        self.assertIn("code:", records[0].read_text(encoding="utf-8"))

    def test_both_run_modes_reach_the_run_record_through_the_same_call(self):
        tree = ast.parse((SRC / "run_phase1.py").read_text(encoding="utf-8"))
        callers = set()
        for function in (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)):
            for node in ast.walk(function):
                if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "create_vicarius_run":
                    callers.add(function.name)
        self.assertEqual(callers, {"run_tcrmp_mode", "run_non_tcrmp_mode"})


class TheNoteCommand(unittest.TestCase):
    def test_the_time_limit_is_short(self):
        for script in (init_run, shelve_run):
            with self.subTest(script=script.__name__):
                self.assertLessEqual(script.NOTE_TIMEOUT_S, LONGEST_SHORT_LIMIT_S)

    def test_it_gets_no_keyboard_and_the_time_limit(self):
        for script in (init_run, shelve_run):
            with self.subTest(script=script.__name__):
                root = Path(tempfile.mkdtemp(prefix="note_command_"))
                self.addCleanup(shutil.rmtree, root, True)
                logger = root / "_logging" / "src" / "vicarius_cli.py"
                logger.parent.mkdir(parents=True)
                logger.write_text("", encoding="utf-8")
                with mock.patch.dict(os.environ, {"VICARIUS_ROOT": str(root)}):
                    with mock.patch.object(script.subprocess, "run") as run:
                        self.assertTrue(script.log_to_vicarius("a note"))
                kwargs = run.call_args.kwargs
                self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
                self.assertEqual(kwargs["timeout"], script.NOTE_TIMEOUT_S)

    def test_each_failure_is_one_line_and_never_an_error(self):
        failures = {
            "exit code 1": subprocess.CalledProcessError(1, "python3"),
            "no answer within": subprocess.TimeoutExpired("python3", 1),
            "could not be run": FileNotFoundError("python3\nwith a second line"),
        }
        for script in (init_run, shelve_run):
            for words, failure in failures.items():
                with self.subTest(script=script.__name__, failure=words):
                    root = Path(tempfile.mkdtemp(prefix="note_command_"))
                    self.addCleanup(shutil.rmtree, root, True)
                    logger = root / "_logging" / "src" / "vicarius_cli.py"
                    logger.parent.mkdir(parents=True)
                    logger.write_text("", encoding="utf-8")
                    with mock.patch.dict(os.environ, {"VICARIUS_ROOT": str(root)}):
                        with mock.patch.object(script.subprocess, "run", side_effect=failure):
                            with mock.patch("sys.stderr") as err:
                                self.assertFalse(script.log_to_vicarius("a note"))
                    said = "".join(call.args[0] for call in err.write.call_args_list)
                    self.assertEqual(said.count("\n"), 1, said)
                    self.assertIn(NOTE_NOT_WRITTEN, said)
                    self.assertIn(words, said)


class NoPromptWithTheDesktopsFlags(unittest.TestCase):
    """The desktop's runner always adds --yes and --skip-vim, and --purpose when one was typed."""

    def setUp(self):
        asked = AssertionError("a run started from the desktop must never ask a question")
        for patcher in (mock.patch("builtins.input", side_effect=asked),
                        mock.patch.object(run_phase1, "_interactive", return_value=True),
                        mock.patch("sys.stdout")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def args(self, *extra):
        parser = run_phase1.build_parser()
        return parser.parse_args(["--yes", "--skip-vim", *extra])

    def test_the_purpose_is_never_asked_for(self):
        self.assertEqual(run_phase1.resolve_purpose(self.args("--purpose", "a batch turn")), "a batch turn")
        self.assertEqual(run_phase1.resolve_purpose(self.args()), run_phase1.DEFAULT_PURPOSE)

    def test_the_summary_is_never_confirmed_by_hand(self):
        self.assertIsNone(run_phase1._confirm_proceed(self.args()))

    def test_a_missing_metashape_is_an_error_not_a_question(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("METASHAPE_PATH", None)
            with mock.patch.object(run_phase1, "METASHAPE_SEARCH_PATHS", []):
                with mock.patch.object(run_phase1.shutil, "which", return_value=None):
                    with self.assertRaises(RuntimeError):
                        run_phase1.detect_metashape(True)

    def test_missing_folders_are_an_error_not_a_question(self):
        with self.assertRaises((RuntimeError, SystemExit)):
            run_phase1.prompt_inputs(True)

    def test_the_editor_is_opened_only_without_skip_vim(self):
        tree = ast.parse((SRC / "run_phase1.py").read_text(encoding="utf-8"))
        guarded, calls = 0, 0
        for branch in (node for node in ast.walk(tree) if isinstance(node, ast.If)):
            opens = [node for node in ast.walk(branch) if isinstance(node, ast.Call)
                     and getattr(node.func, "id", None) == "open_params_for_editing"]
            if opens and "skip_vim" in ast.unparse(branch.test):
                guarded += len(opens)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "open_params_for_editing":
                calls += 1
        self.assertGreater(calls, 0)
        self.assertEqual(guarded, calls)


class EveryChildNamesItsStandardInput(unittest.TestCase):
    def functions_with(self, wanted):
        """{(file, function): count} of the calls `wanted` accepts, per enclosing function."""
        found = {}
        for name in LAUNCHER_FILES:
            tree = ast.parse((SRC / name).read_text(encoding="utf-8"))
            for function in (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)):
                count = sum(1 for node in ast.walk(function) if isinstance(node, ast.Call) and wanted(node))
                if count:
                    found[(name, function.name)] = count
        return found

    @staticmethod
    def starts_a_child(node):
        func = node.func
        return (isinstance(func, ast.Attribute) and func.attr in ("run", "Popen", "call", "check_output", "check_call")
                and getattr(func.value, "id", None) == "subprocess")

    def test_a_child_without_a_named_standard_input_is_one_of_the_three_that_keep_the_terminal(self):
        def inherits(node):
            return self.starts_a_child(node) and not any(kw.arg == "stdin" for kw in node.keywords)
        inheriting = {function for (name, function) in self.functions_with(inherits)}
        self.assertEqual(inheriting, set(KEEPS_THE_TERMINAL))

    def test_the_launcher_does_start_children(self):
        self.assertGreaterEqual(sum(self.functions_with(self.starts_a_child).values()), 10)

    def test_a_question_is_asked_only_where_a_flag_closes_it(self):
        def asks(node):
            return getattr(node.func, "id", None) == "input"
        asking = {function for (name, function) in self.functions_with(asks)}
        self.assertEqual(asking, set(ASKS_ONLY_WITHOUT))


if __name__ == "__main__":
    unittest.main()

"""
Module:  tests/test_metashape_python.py
Purpose: Prove that every file under src/ compiles, and that the tests of
         the files step 1 imports pass, under the Python that Metashape
         ships (3.9 in Metashape 2.2), the interpreter step 1 runs in. A
         grammar check run by a newer Python (ast.parse with
         feature_version=(3, 9)) lets through forms only a newer Python
         reads, such as a line break inside the braces of an f-string
         (Python 3.12), so this runs the real interpreter.
Inputs:  the Metashape the launcher finds (run_phase1.detect_metashape:
         METASHAPE_PATH, the known install paths, then PATH), the Python in
         its python/bin/python3.9, every file under src/, and the test files
         in STEP1_SIDE_TESTS.
Outputs: unittest results. Compiled files go to a throwaway folder that is
         removed at the end; Metashape itself never starts.

On a machine without Metashape (a portable copy of this module) set
VICARIUS_TEST_PORTABLE_COPY=1 and the checks are skipped; anywhere else an
interpreter that cannot be found fails them.

Run from github_repo: python3 tests/test_metashape_python.py
"""
import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Mapping, Optional
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
SRC = REPO / "src"
sys.path.insert(0, str(SRC))

import run_phase1  # noqa: E402

PORTABLE_ENV = "VICARIUS_TEST_PORTABLE_COPY"
BUNDLED_PYTHON = Path("python", "bin", "python3.9")
# The folders Metashape's own start script (metashape.sh) puts on LD_LIBRARY_PATH.
BUNDLED_LIBRARY_FOLDERS = (Path("lib"), Path("python", "lib"))
METASHAPE_PYTHON = "3.9"
# The tests of the files step 1 imports that run without Metashape (each stands in for it).
STEP1_SIDE_TESTS = ("tests/test_continuation_check.py", "tests/test_gap_fill_time_limit.py",
                    "tests/test_heartbeat.py", "tests/test_card_check.py", "tests/test_both_cards.py")
RUN_TIMEOUT_S = 900
OUTPUT_TAIL_CHARS = 3000
VERDICT_FAIL, VERDICT_SKIP = "fail", "skip"

# Compiles each file named after the output folder; prints [[file, error], ...] as JSON. Run with -I, so no
# setting of this shell's environment reaches the interpreter.
COMPILE_SCRIPT = """
import json, os, py_compile, sys
out, failures = sys.argv[1], []
for index, name in enumerate(sys.argv[2:]):
    try:
        py_compile.compile(name, cfile=os.path.join(out, "%d.pyc" % index), doraise=True)
    except py_compile.PyCompileError as exc:
        failures.append([name, str(exc).strip().splitlines()[-1]])
print(json.dumps(failures))
"""

# The line that broke step 1: a line break inside the braces of an f-string, which only Python 3.12 reads.
NEWER_ONLY = ('hold = ""\n'
              'text = (f"so the hold {hold or \'of this \'\n'
              '        f\'turn\'} on the rows")\n')


def bundled_python() -> tuple:
    """(the Python Metashape ships, "") for the Metashape the launcher would run, or (None, why it is not there)."""
    try:
        metashape = run_phase1.detect_metashape(assume_yes=True)
    except RuntimeError as exc:
        return None, str(exc)
    python = Path(os.path.realpath(metashape)).parent / BUNDLED_PYTHON
    if not (python.is_file() and os.access(str(python), os.X_OK)):
        return None, f"Metashape {metashape} has no Python at {python}"
    return str(python), ""


def verdict(python: Optional[str], environ: Mapping) -> str:
    """"" when the interpreter is there; else VERDICT_SKIP in a portable copy and VERDICT_FAIL anywhere else."""
    if python:
        return ""
    return VERDICT_SKIP if environ.get(PORTABLE_ENV) == "1" else VERDICT_FAIL


def bundled_environ(python: str) -> dict:
    """This process's environment with the library folders Metashape's start script sets for its Python."""
    root = Path(python).parent.parent.parent
    folders = [str(root / folder) for folder in BUNDLED_LIBRARY_FOLDERS]
    environ = dict(os.environ)
    environ["LD_LIBRARY_PATH"] = os.pathsep.join(folders + [environ.get("LD_LIBRARY_PATH", "")]).rstrip(os.pathsep)
    return environ


def compile_failures(python: str, files: list) -> list:
    """[[file, error]] for each of `files` the interpreter `python` cannot compile, in a throwaway folder."""
    with tempfile.TemporaryDirectory() as out:
        done = subprocess.run([python, "-I", "-c", COMPILE_SCRIPT, out] + [str(f) for f in files],
                              capture_output=True, text=True, env=bundled_environ(python), timeout=RUN_TIMEOUT_S,
                              check=False)
    if done.returncode != 0:
        raise AssertionError(f"{python} could not run the compile step: {done.stderr[-OUTPUT_TAIL_CHARS:]}")
    return json.loads(done.stdout)


class MetashapePythonTests(unittest.TestCase):
    """The code and the tests of the step 1 side, under the interpreter step 1 really runs in."""

    def setUp(self):
        self.python, why = bundled_python()
        found = verdict(self.python, os.environ)
        if found == VERDICT_SKIP:
            self.skipTest(f"{PORTABLE_ENV}=1 and the Python Metashape ships is not here: {why}")
        if found == VERDICT_FAIL:
            self.fail(f"The Python Metashape ships could not be found ({why}); set {PORTABLE_ENV}=1 only in a "
                      "copy of this module on a machine without Metashape.")

    def test_the_interpreter_is_metashape_s_own_python_3_9(self):
        self.assertTrue(self.python.endswith(str(BUNDLED_PYTHON)), self.python)
        done = subprocess.run([self.python, "-I", "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
                              capture_output=True, text=True, env=bundled_environ(self.python), check=True)
        self.assertEqual(done.stdout.strip(), METASHAPE_PYTHON)

    def test_every_source_file_compiles_under_it(self):
        files = sorted(SRC.rglob("*.py"))
        self.assertTrue(files)
        self.assertEqual(compile_failures(self.python, files), [])

    def test_a_form_only_a_newer_python_reads_is_caught(self):
        with tempfile.TemporaryDirectory() as folder:
            probe = Path(folder) / "probe.py"
            probe.write_text(NEWER_ONLY, encoding="utf-8")
            self.assertEqual(len(compile_failures(self.python, [probe])), 1)
        if sys.version_info >= (3, 12):
            # Why the grammar check under a newer Python is not the guard: it accepts this line.
            ast.parse(NEWER_ONLY, feature_version=(3, 9))

    def test_the_tests_of_the_step1_side_pass_under_it(self):
        environ = dict(bundled_environ(self.python), PYTHONPATH=str(REPO), CUDA_VISIBLE_DEVICES="",
                       VICARIUS_GPU_BYPASS="1")
        for name in STEP1_SIDE_TESTS:
            with self.subTest(name=name):
                done = subprocess.run([self.python, name], cwd=str(REPO), capture_output=True, text=True,
                                      env=environ, timeout=RUN_TIMEOUT_S, check=False)
                self.assertEqual(done.returncode, 0, (done.stdout + done.stderr)[-OUTPUT_TAIL_CHARS:])


class VerdictTests(unittest.TestCase):
    """A missing interpreter fails the checks, except in a copy marked portable."""

    def test_a_missing_interpreter_fails(self):
        with mock.patch.object(run_phase1, "detect_metashape", side_effect=RuntimeError("Metashape Pro not found")):
            python, why = bundled_python()
        self.assertIsNone(python)
        self.assertIn("not found", why)
        self.assertEqual(verdict(python, {}), VERDICT_FAIL)
        self.assertEqual(verdict(python, {PORTABLE_ENV: "0"}), VERDICT_FAIL)

    def test_a_portable_copy_skips(self):
        self.assertEqual(verdict(None, {PORTABLE_ENV: "1"}), VERDICT_SKIP)

    def test_a_metashape_without_its_python_is_missing(self):
        with tempfile.TemporaryDirectory() as folder:
            fake = Path(folder) / "metashape"
            fake.write_text("#!/bin/sh\nexit 1\n")
            fake.chmod(0o700)
            with mock.patch.object(run_phase1, "detect_metashape", return_value=str(fake)):
                python, why = bundled_python()
        self.assertIsNone(python)
        self.assertIn("has no Python", why)

    def test_the_interpreter_found_is_never_metashape_itself(self):
        python, _why = bundled_python()
        if python is None:
            self.skipTest("no Metashape on this machine")
        self.assertNotEqual(os.path.basename(python), "metashape")


if __name__ == "__main__":
    unittest.main()

"""Command-line contract of VOYAGER 1 (module 3D_phase_1).

This module has no page of its own, so this file stands in for an API kit. It
reads `cli.flag_map` from module.yaml, builds the argument parser of
src/run_phase1.py and checks, without starting a run or opening Metashape:

* the contract is version 2 and names the script that exists;
* every flag the flag_map names is an option of the parser;
* a command line carrying every one of those flags parses and validates with
  `input()` and `getpass()` patched to fail, so a launch from the VICARIUS
  form can never stop at a prompt;
* a bad run id and a missing parameter file are refused (exit 2) with a
  message that names the flag;
* every flag of the parser's continuation group is declared in the flag
  map as a hidden blank text parameter with no analysis_path, so the
  ordinary form never sends one, and a continuation from a launch the
  driver did not start is refused (exit 2).

`main()` is never called. Run it as a script or through pytest.
"""
import argparse
import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "src"))

import run_phase1  # noqa: E402

GOOD_RUN_ID = "TCRMP_3sep26_LO_MRS3_23ann-25pbl"
GOOD_PARAMS_VERSION = "v1.2.0"
GOOD_PARAM_PAIR = "processing.frames_per_transect=300"
EXIT_USAGE = 2


GOOD_REFERENCE_PROJECTS = ('[{"short_id": "MRS_T1_2023ann", "copy_id": "c-1", '
                           '"psx": "/nonexistent/references/MRS_T1_2023ann/MRS_T1_2023ann.psx", '
                           '"place": "finished_test"}]')


def load_contract() -> dict:
    """Return module.yaml parsed; fails the test run if it cannot be read."""
    return yaml.safe_load((REPO / "module.yaml").read_text(encoding="utf-8"))


def flag_map_flags(contract: dict) -> list:
    """Every command-line flag string the contract's cli.flag_map names, in file order."""
    flag_map = contract["cli"]["flag_map"]
    return [value for key, value in flag_map.items() if key.endswith("_flag")]


def _must_not_prompt(*_args, **_kwargs):
    """Stand-in for input() and getpass(): any call is a prompt a UI launch cannot answer."""
    raise AssertionError("the command line asked for input at a prompt")


CONTINUATION_VALUES = {
    "--continue-project": "/nonexistent/BTY_T2_3D/BTY_T2_2023_2025.psx",
    "--expect-chunks": "BTY_T2_2023ann,BTY_T2_2024ann,BTY_T2_2025_pbl",
    "--before-manifest": "/nonexistent/BTY_T2/record/continuation_20261231-090000/before_manifest.json",
    "--hold-id": "batch_20261231-090000/turn001",
}
STARTED_BY_ENV = "VOYAGER1_STARTED_BY"
RUN_ID_ENV = "VOYAGER1_RUN_ID"


def continuation_actions(parser: argparse.ArgumentParser) -> list:
    """The argparse actions of the parser's continuation group (run_phase1.CONTINUATION_GROUP)."""
    groups = [g for g in parser._action_groups if g.title == run_phase1.CONTINUATION_GROUP]
    if len(groups) != 1:
        raise AssertionError(f"the parser has {len(groups)} groups titled {run_phase1.CONTINUATION_GROUP!r}")
    return list(groups[0]._group_actions)


def continuation_argv() -> list:
    """A continuation's command line as the driver's turn sends it."""
    argv = ["--tcrmp", "--yes", "--purpose", "contract test", "--ids", "BTY_T2_2024_pbl"]
    for flag, value in CONTINUATION_VALUES.items():
        argv += [flag, value]
    return argv


def option_table(parser: argparse.ArgumentParser) -> dict:
    """Map each option string of the parser to its argparse action."""
    return {opt: action for action in parser._actions for opt in action.option_strings}


def value_for(flag: str, params_file: Path):
    """A valid value for a flag that takes one, or None when the flag is a switch."""
    values = {
        "--ids": "MRS_T1_2023ann,MRS_T1_2024_pbl",
        "--site": "MRS",
        "--transect": "T1",
        "--input": "/nonexistent/input",
        "--project": "/nonexistent/project",
        "--purpose": "contract test",
        "--param": GOOD_PARAM_PAIR,
        "--run-id": GOOD_RUN_ID,
        "--params-version": GOOD_PARAMS_VERSION,
        "--params-file": str(params_file),
        "--reference-projects": GOOD_REFERENCE_PROJECTS,
    }
    return values.get(flag)


def run_parse(argv: list):
    """Parse and finalize `argv` with prompts forbidden; return (args, exit code, stderr text)."""
    parser = run_phase1.build_parser()
    err = io.StringIO()
    with mock.patch("builtins.input", _must_not_prompt), \
            mock.patch("getpass.getpass", _must_not_prompt), \
            contextlib.redirect_stderr(err):
        try:
            args = parser.parse_args(argv)
            run_phase1.finalize_args(parser, args)
        except SystemExit as exc:
            return None, exc.code, err.getvalue()
    return args, 0, err.getvalue()


class CliContractTest(unittest.TestCase):
    """The flag map in module.yaml and the parser of run_phase1.py agree."""

    @classmethod
    def setUpClass(cls):
        cls.contract = load_contract()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.params_file = Path(cls.tmp.name) / "params.yaml"
        cls.params_file.write_text("processing:\n  frames_per_transect: 300\n", encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_contract_version_is_2(self):
        self.assertEqual(self.contract.get("contract"), 2)

    def test_main_script_exists(self):
        self.assertTrue((REPO / self.contract["cli"]["main_script"]).is_file())

    def test_every_flag_map_flag_is_a_parser_option(self):
        options = option_table(run_phase1.build_parser())
        missing = [f for f in flag_map_flags(self.contract) if f not in options]
        self.assertEqual(missing, [], f"flag_map flags the parser does not know: {missing}")

    def test_all_flags_together_parse_without_a_prompt(self):
        options = option_table(run_phase1.build_parser())
        argv = []
        continuing = {opt for action in continuation_actions(run_phase1.build_parser())
                      for opt in action.option_strings}
        for flag in flag_map_flags(self.contract):
            if flag == "--no-tcrmp":
                continue  # the opposite of --tcrmp; the two never travel together
            if flag in continuing:
                continue  # a continuation never travels with --force or --own-project-per-job
            if options[flag].nargs == 0:
                argv.append(flag)
            else:
                value = value_for(flag, self.params_file)
                self.assertIsNotNone(value, f"no test value for {flag}")
                argv += [flag, value]
        args, code, err = run_parse(argv)
        self.assertEqual(code, 0, err)
        self.assertEqual(args.run_id, GOOD_RUN_ID)
        self.assertEqual(args.params_version, GOOD_PARAMS_VERSION)
        self.assertTrue(args.yes and args.skip_vim and args.force)

    def test_no_tcrmp_switch_parses_alone(self):
        args, code, err = run_parse(["--no-tcrmp", "--yes"])
        self.assertEqual(code, 0, err)
        self.assertFalse(args.tcrmp)

    def test_unknown_flag_is_refused(self):
        _, code, err = run_parse(["--nope"])
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("--nope", err)

    def test_bad_run_id_is_refused_naming_the_flag(self):
        for bad in ("../escape", "has space", "", "  ", "a" * 500, "-leading"):
            _, code, err = run_parse(["--run-id", bad])
            self.assertEqual(code, EXIT_USAGE, f"run id {bad!r} was accepted")
            self.assertIn("--run-id", err)

    def test_missing_params_file_is_refused_naming_the_flag(self):
        missing = Path(self.tmp.name) / "absent.yaml"
        _, code, err = run_parse(["--params-file", str(missing)])
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("--params-file", err)

    def test_empty_and_hostile_params_files_are_refused(self):
        empty = Path(self.tmp.name) / "empty.yaml"
        empty.write_text("", encoding="utf-8")
        hostile = Path(self.tmp.name) / "hostile.yaml"
        hostile.write_text("- not\n- a mapping\n", encoding="utf-8")
        binary = Path(self.tmp.name) / "binary.yaml"
        binary.write_bytes(b"\xff\xfe\x00\x01")
        for path in (empty, hostile, binary, Path(self.tmp.name)):
            _, code, err = run_parse(["--params-file", str(path)])
            self.assertEqual(code, EXIT_USAGE, f"{path.name} was accepted")
            self.assertIn("--params-file", err)

    def test_every_continuation_flag_of_the_parser_is_declared_in_the_flag_map(self):
        flag_map = self.contract["cli"]["flag_map"]
        params = {p["name"]: p for p in self.contract["parameters"]}
        actions = continuation_actions(run_phase1.build_parser())
        self.assertEqual(sorted(o for a in actions for o in a.option_strings), sorted(CONTINUATION_VALUES))
        for action in actions:
            (flag,) = action.option_strings
            self.assertEqual(flag_map.get(f"{action.dest}_flag"), flag, f"{flag} is not declared as {action.dest}_flag")
            self.assertIn(action.dest, params, f"{flag} has no parameter {action.dest} for the runner to send")
            self.assertEqual(params[action.dest]["type"], "string")

    def test_no_continuation_parameter_is_offered_or_sent_by_the_form(self):
        params = {p["name"]: p for p in self.contract["parameters"]}
        for action in continuation_actions(run_phase1.build_parser()):
            param = params[action.dest]
            # The desktop's runner sends a text flag only when its value is not blank, and a --param pair
            # only for a parameter that carries an analysis_path.
            self.assertTrue(param.get("hidden"), f"{action.dest} is not hidden")
            self.assertEqual(param.get("default"), "", f"{action.dest} is not blank by default")
            self.assertNotIn("analysis_path", param)
            self.assertTrue(" ".join(param["description"].split()).startswith("Leave this blank; the driver"),
                            param["description"])

    def test_a_continuation_the_driver_did_not_start_is_refused(self):
        for environ in ({}, {STARTED_BY_ENV: "desktop"}, {RUN_ID_ENV: "TCRMP_3sep26_LO_MRS3_23ann-25pbl"}):
            with self.subTest(environ=environ), mock.patch.dict("os.environ", environ, clear=False):
                for name in (STARTED_BY_ENV, RUN_ID_ENV):
                    if name not in environ:
                        os.environ.pop(name, None)
                args, code, err = run_parse(continuation_argv())
                self.assertEqual(code, EXIT_USAGE, err)
                self.assertIn("--continue-project is sent only by the driver", err)
                self.assertIn("not started by the driver", err)

    def test_a_continuation_the_driver_started_parses(self):
        with mock.patch.dict("os.environ", {STARTED_BY_ENV: "driver"}):
            args, code, err = run_parse(continuation_argv())
        self.assertEqual(code, 0, err)
        self.assertEqual(args.continuation.hold_id, CONTINUATION_VALUES["--hold-id"])
        self.assertEqual(args.continuation.psx, CONTINUATION_VALUES["--continue-project"])

    def test_prompt_guard_really_fails(self):
        with mock.patch("builtins.input", _must_not_prompt):
            with self.assertRaises(AssertionError):
                input("x")


if __name__ == "__main__":
    unittest.main(verbosity=2)

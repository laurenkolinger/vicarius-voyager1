"""
Module:  tests/test_switch_off_unchanged.py
Purpose: Prove that one project per job and the reference step are inert
         until the driver switches them on. With the switch off (no
         --own-project-per-job, no --reference-projects, which is what every
         launch from the desktop sends), step 1 asks the Metashape stand-in
         for exactly the calls recorded from main (the golden files under
         tests/fixtures/step1_calls/, written by main's step 1), whether the
         parameter file leaves the key out or says false; the step 1 tests
         and their golden files are byte for byte the ones on main and pass;
         and the module's declaration makes the desktop send nothing for
         either setting.
Inputs:  the clone's git history (main), the step 1 tests and golden files,
         module.yaml.
Outputs: unittest results. No Metashape, no card.

Run from github_repo: python3 tests/test_switch_off_unchanged.py
"""
import json
import os
import subprocess
import sys
import unittest

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
for path in (HERE, os.path.join(REPO, "src")):
    if path not in sys.path:
        sys.path.insert(0, path)

import test_step1_characterization as pin  # noqa: E402

MAIN = "main"
STEP1_TESTS = ("tests/test_step1_characterization.py", "tests/test_step1_subdivide.py")
GOLDEN_FOLDER = "tests/fixtures/step1_calls"
SWITCH = "own_project_per_job"
REFERENCES = "reference_projects"
GIT = "/usr/bin/git"


def main_bytes(relative):
    """The bytes of `relative` as committed on main, or None when main has no such file."""
    done = subprocess.run([GIT, "-C", REPO, "show", f"{MAIN}:{relative}"], capture_output=True, check=False)
    return done.stdout if done.returncode == 0 else None


def switched_off(params, explicit):
    """The template parameters with the switch left out, or written as false when `explicit`."""
    if explicit:
        params["processing"][SWITCH] = False
    return params


class SwitchOffUnchangedTests(unittest.TestCase):
    """Off means main."""

    def check_against_main(self, golden_name, ids, explicit):
        """step1.main() with the switch off makes main's recorded calls for this case."""
        recorded = json.loads(json.dumps(pin.run_case(switched_off(pin.template_params(), explicit), ids)))
        golden = main_bytes(f"{GOLDEN_FOLDER}/{golden_name}.json")
        self.assertIsNotNone(golden, f"main has no golden record {golden_name}")
        self.assertEqual(recorded, json.loads(golden))

    def test_switch_off_calls_equal_main_recording(self):
        for explicit in (False, True):
            for golden_name, ids in (("one_timepoint", pin.IDS_ONE), ("three_timepoints", pin.IDS_THREE)):
                with self.subTest(explicit=explicit, case=golden_name):
                    self.check_against_main(golden_name, ids, explicit)

    def test_step1_tests_and_goldens_are_mains_and_pass(self):
        names = list(STEP1_TESTS) + [f"{GOLDEN_FOLDER}/{name}" for name in
                                     sorted(os.listdir(os.path.join(REPO, GOLDEN_FOLDER)))]
        for relative in names:
            with self.subTest(file=relative):
                with open(os.path.join(REPO, relative), "rb") as fh:
                    self.assertEqual(fh.read(), main_bytes(relative), f"{relative} differs from main")
        for relative in STEP1_TESTS:
            with self.subTest(run=relative):
                done = subprocess.run([sys.executable, "-B", os.path.join(REPO, relative)], cwd=REPO,
                                      capture_output=True, text=True, check=False)
                self.assertEqual(done.returncode, 0, done.stdout[-2000:] + done.stderr[-2000:])

    def test_desktop_sends_nothing_for_either_setting(self):
        with open(os.path.join(REPO, "module.yaml"), encoding="utf-8") as fh:
            contract = yaml.safe_load(fh)
        params = {p["name"]: p for p in contract["parameters"]}
        flags = contract["cli"]["flag_map"]
        # The desktop's runner (vicarius_ui_os/runner.py, _build_generic_flags and
        # _build_writethrough_params) sends a boolean flag only when true (an off
        # flag only when one is declared), a string flag only when not blank, and a
        # --param pair only for a parameter that carries an analysis_path.
        self.assertEqual((params[SWITCH]["type"], params[SWITCH]["default"]), ("boolean", False))
        self.assertEqual((params[REFERENCES]["type"], params[REFERENCES]["default"]), ("string", ""))
        for name in (SWITCH, REFERENCES):
            self.assertNotIn("analysis_path", params[name])
            self.assertTrue(params[name].get("hidden"))
            self.assertIn(f"{name}_flag", flags)
        self.assertNotIn(f"{SWITCH}_off_flag", flags)


if __name__ == "__main__":
    unittest.main()

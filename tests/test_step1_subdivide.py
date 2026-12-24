"""
Module:  tests/test_step1_subdivide.py
Purpose: Pin how step 1 sets Metashape's fine-level task subdivision
         (subdivide_task on buildDepthMaps and buildModel). config.py reads
         processing.metashape.defaults.subdivide_task: true when the
         parameter file leaves it out, so every existing parameter version
         builds as before; refused at import, before step 0 extracts a
         frame, when it is not true or false. Both step 1 build calls pass
         that one setting.
Inputs:  temporary analysis_params.yaml files made from the module's own
         template; the Voyager 1 parameter version v1.0.0 when it is on this
         machine; src/step1.py read as source.
Outputs: unittest results. Nothing starts Metashape: step 1 is imported
         against a stand-in Metashape module, as tests/test_progress_logging.py
         does.

Run from github_repo:  python3 tests/test_step1_subdivide.py
"""
import ast
import importlib
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SRC = os.path.join(REPO, "src")
LIB_DIR = os.path.join(
    os.environ.get("VICARIUS_ROOT", "/mnt/rip/vicarius_drive/vicarius"), "_METADATA", "3d")
for path in (SRC, LIB_DIR):
    if path not in sys.path:
        sys.path.insert(0, path)

import run_phase1  # noqa: E402  (its --param writer is the launcher's path into the file)

TEMPLATE = os.path.join(REPO, "analysis_params.yaml")
VOYAGER1_V1 = os.path.join(
    os.environ.get("VICARIUS_ROOT", "/mnt/rip/vicarius_drive/vicarius"),
    "modules", "voyagerparams", "github_repo", "voyager1", "versions", "v1.0.0.yaml")
KEY = "subdivide_task"
DOTTED_KEY = "processing.metashape.defaults." + KEY
SETTING = "SUBDIVIDE_TASK"
BUILD_CALLS = ("buildDepthMaps", "buildModel")
PHASE1_PYTHON = "python3.9"   # what step 0 runs on, because Metashape ships it
STEP0_TIMEOUT_S = 120


def _template_params():
    """The module's own analysis_params.yaml as a mapping."""
    with open(TEMPLATE, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _write_project(params):
    """A throwaway project folder holding `params` as analysis_params.yaml (text or mapping)."""
    folder = tempfile.mkdtemp(prefix="subdivide_")
    text = params if isinstance(params, str) else yaml.safe_dump(params, sort_keys=False)
    with open(os.path.join(folder, "analysis_params.yaml"), "w", encoding="utf-8") as fh:
        fh.write(text)
    return folder


def _with_subdivide(value):
    """The template with processing.metashape.defaults.subdivide_task set to `value`."""
    params = _template_params()
    params["processing"]["metashape"]["defaults"][KEY] = value
    return params


def _load(module_name, project_dir):
    """Import (or re-import) config and then `module_name` against `project_dir`."""
    if "Metashape" not in sys.modules:
        sys.modules["Metashape"] = types.ModuleType("Metashape")
    saved_argv = sys.argv[:]
    sys.argv = [module_name, project_dir]
    try:
        if "config" in sys.modules:
            importlib.reload(sys.modules["config"])
        else:
            import config  # noqa: F401  (import-time side effects are the point)
        if module_name == "config":
            return sys.modules["config"]
        if module_name in sys.modules:
            return importlib.reload(sys.modules[module_name])
        return importlib.import_module(module_name)
    finally:
        sys.argv = saved_argv


class SubdivideSettingTests(unittest.TestCase):
    """config.SUBDIVIDE_TASK: the parameter file's value, true when absent, refused when not a bool."""

    def setUp(self):
        self.folders = []
        self.addCleanup(self._restore_config)

    def _project(self, params):
        folder = _write_project(params)
        self.folders.append(folder)
        return folder

    def _restore_config(self):
        """Leave config loaded against the template, then remove every folder made here."""
        _load("config", self._project(_template_params()))
        for folder in self.folders:
            shutil.rmtree(folder, ignore_errors=True)

    def test_absent_key_keeps_subdivision_on(self):
        config = _load("config", self._project(_template_params()))
        self.assertIs(config.SUBDIVIDE_TASK, True)

    def test_the_shipped_template_carries_no_key(self):
        self.assertNotIn(KEY, _template_params()["processing"]["metashape"]["defaults"])

    def test_false_turns_subdivision_off(self):
        config = _load("config", self._project(_with_subdivide(False)))
        self.assertIs(config.SUBDIVIDE_TASK, False)

    def test_true_is_read_as_true(self):
        config = _load("config", self._project(_with_subdivide(True)))
        self.assertIs(config.SUBDIVIDE_TASK, True)

    def test_the_launcher_param_writer_reaches_config(self):
        with open(TEMPLATE, encoding="utf-8") as fh:
            text = run_phase1.set_yaml_path(fh.read(), DOTTED_KEY, "false")
        config = _load("config", self._project(text))
        self.assertIs(config.SUBDIVIDE_TASK, False)

    def test_voyager1_v1_0_0_keeps_subdivision_on(self):
        if not os.path.isfile(VOYAGER1_V1):
            self.skipTest(f"{VOYAGER1_V1} is not on this machine")
        with open(VOYAGER1_V1, encoding="utf-8") as fh:
            text = fh.read()
        config = _load("config", self._project(text))
        self.assertIs(config.SUBDIVIDE_TASK, True)

    def test_values_that_are_not_true_or_false_are_refused_naming_the_file(self):
        for bad in ("false", "True", 0, 1, None, [True], {"on": True}, "x\nsubdivide_task: true"):
            with self.subTest(value=bad):
                folder = self._project(_with_subdivide(bad))
                with self.assertRaises(ValueError) as ctx:
                    _load("config", folder)
                message = str(ctx.exception)
                self.assertIn(DOTTED_KEY, message)
                self.assertIn(os.path.join(folder, "analysis_params.yaml"), message)
                self.assertIn(repr(bad), message)

    def test_an_empty_defaults_block_still_loads(self):
        params = _template_params()
        params["processing"]["metashape"]["defaults"] = None
        config = _load("config", self._project(params))
        self.assertIs(config.SUBDIVIDE_TASK, True)

    def test_step1_takes_the_setting_from_config(self):
        step1 = _load("step1", self._project(_with_subdivide(False)))
        self.assertIs(step1.SUBDIVIDE_TASK, False)
        step1 = _load("step1", self._project(_template_params()))
        self.assertIs(step1.SUBDIVIDE_TASK, True)


class StepZeroRefusesTests(unittest.TestCase):
    """A bad value stops step 0 at import, on the interpreter phase 1 runs it on."""

    def test_step0_exits_before_extracting_and_names_the_key(self):
        python39 = shutil.which(PHASE1_PYTHON)
        if not python39:
            self.skipTest(f"{PHASE1_PYTHON} is not installed")
        folder = _write_project(_with_subdivide("no"))
        self.addCleanup(shutil.rmtree, folder, True)
        env = dict(os.environ, PYTHONPATH=SRC)
        run = subprocess.run([python39, os.path.join(SRC, "step0.py"), folder], capture_output=True,
                             text=True, env=env, timeout=STEP0_TIMEOUT_S, cwd=REPO)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn(DOTTED_KEY, run.stderr)
        self.assertFalse(os.path.isdir(os.path.join(folder, "frames")))


class BuildCallTests(unittest.TestCase):
    """Every buildDepthMaps and buildModel call in step1.py passes SUBDIVIDE_TASK."""

    def _calls(self):
        """(call name, subdivide_task keyword value node or None) for every build call in step1.py."""
        with open(os.path.join(SRC, "step1.py"), encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        found = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr in BUILD_CALLS:
                keywords = {k.arg: k.value for k in node.keywords}
                found.append((node.func.attr, keywords.get(KEY)))
        return found

    def test_each_build_call_is_present(self):
        names = [name for name, _ in self._calls()]
        for call in BUILD_CALLS:
            self.assertIn(call, names)

    def test_each_build_call_passes_the_one_setting(self):
        for name, value in self._calls():
            with self.subTest(call=name):
                self.assertIsInstance(value, ast.Name, f"{name} does not pass {KEY}={SETTING}")
                self.assertEqual(value.id, SETTING)


if __name__ == "__main__":
    unittest.main()

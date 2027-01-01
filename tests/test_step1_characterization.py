"""
Module:  tests/test_step1_characterization.py
Purpose: Pin what step 1 asks Metashape to do, call by call, so the stages after
         the alignment can be lifted into one function (and later started part
         way) without changing a single call of an ordinary build. Each case runs
         step1.main() against the recording Metashape stand-in
         (tests/metashape_standin.py) and compares the whole ordered record with a
         golden file under tests/fixtures/step1_calls/.
Inputs:  the clone's analysis_params.yaml (and the newest Voyager 1 parameter
         version when it is on this machine), throwaway project folders holding
         three small files per timepoint under frames/.
Outputs: unittest results. Nothing starts Metashape, a graphics card or reads a
         real photo. Registry calls, status.csv writes and manifest events are
         recorded, not made against any real registry or manifest.

Run from github_repo:        python3 tests/test_step1_characterization.py
Rewrite the goldens (only from code known to be right):
                             STEP1_GOLDEN_WRITE=1 python3 tests/test_step1_characterization.py
"""
import contextlib
import importlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import warnings

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SRC = os.path.join(REPO, "src")
VICARIUS_ROOT = os.environ.get("VICARIUS_ROOT", "/mnt/rip/vicarius_drive/vicarius")
LIB_DIR = os.path.join(VICARIUS_ROOT, "_METADATA", "3d")
for path in (HERE, SRC, LIB_DIR):
    if path not in sys.path:
        sys.path.insert(0, path)

import metashape_standin as standin  # noqa: E402

GOLDEN_DIR = os.path.join(HERE, "fixtures", "step1_calls")
GOLDEN_WRITE_ENV = "STEP1_GOLDEN_WRITE"
TEMPLATE = os.path.join(REPO, "analysis_params.yaml")
VERSIONS_DIR = os.path.join(VICARIUS_ROOT, "modules", "voyagerparams", "github_repo", "voyager1", "versions")
PROJECT_FOLDER_NAME = "VOY1_PIN_3D"
FRAME_FILES = ("frame_000001.jpg", "frame_000002.jpg", "frame_000003.jpg")
IDS_ONE = ("TST_T1_2023ann",)
IDS_THREE = ("TST_T1_2023ann", "TST_T1_2024ann", "TST_T1_2025ann")
# processing.min_free_disk_gb of a test project: off, because a test disk is far smaller than the 200 GiB floor of
# a real one (tests/test_step1_room_pause.py sets the floor and the room it reads).
TEST_FLOOR_GIB = 0


def newest_voyager1_version():
    """Path of the newest parameter version file under voyagerparams, or None when it is not on this machine."""
    if not os.path.isdir(VERSIONS_DIR):
        return None
    names = sorted(n for n in os.listdir(VERSIONS_DIR) if n.endswith(".yaml"))
    return os.path.join(VERSIONS_DIR, names[-1]) if names else None


def template_params():
    """The clone's own analysis_params.yaml as a mapping."""
    with open(TEMPLATE, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def capped_params(mode):
    """The template with step1_products.gradual_selection_mode set to `mode`."""
    params = template_params()
    params["processing"]["step1_products"]["gradual_selection_mode"] = mode
    return params


def load_step1(project_dir):
    """Import (or re-import) config and step1 against `project_dir`, with Metashape already staged."""
    saved_argv = sys.argv[:]
    sys.argv = ["step1", project_dir]
    try:
        for name in ("config", "step1"):
            if name in sys.modules:
                importlib.reload(sys.modules[name])
            else:
                importlib.import_module(name)
        return sys.modules["step1"]
    finally:
        sys.argv = saved_argv


def make_project(parent, params, ids, floor=TEST_FLOOR_GIB):
    """A throwaway processing folder with the parameter file and three files per timepoint under frames/.

    Parameters:
        parent: the folder the project is made in.
        params: a mapping or the text of analysis_params.yaml.
        ids: the timepoint ids that get a frames/ folder.
        floor: processing.min_free_disk_gb written into parameters that hold a processing mapping; a text
            without one (malformed, empty or oversized on purpose) is written as it is.
    """
    project = os.path.join(parent, PROJECT_FOLDER_NAME)
    os.makedirs(project)
    text = params if isinstance(params, str) else yaml.safe_dump(dict(params), sort_keys=False)
    try:
        made = yaml.safe_load(text)
    except yaml.YAMLError:
        made = None
    if isinstance(made, dict) and isinstance(made.get("processing"), dict):
        made["processing"]["min_free_disk_gb"] = floor
        text = yaml.safe_dump(made, sort_keys=False)
    with open(os.path.join(project, "analysis_params.yaml"), "w", encoding="utf-8") as fh:
        fh.write(text)
    for readable_id in ids:
        folder = os.path.join(project, "frames", readable_id)
        os.makedirs(folder)
        for name in FRAME_FILES:
            with open(os.path.join(folder, name), "wb") as fh:
                fh.write(b"x")
    return project


def run_case(params, ids, scripts=None):
    """Run step1.main() against the stand-in and return the recorded calls.

    Parameters:
        params: a mapping or the text of analysis_params.yaml.
        ids: the timepoint ids that get a frames/ folder.
        scripts: {readable_id: ChunkScript}; a timepoint without one gets the default build.

    Returns:
        The ordered list of [name, args, kwargs], ending with ["exit", [code], {}] when main exited.
    """
    log = []
    parent = tempfile.mkdtemp(prefix="step1_pin_")
    saved_env = {k: os.environ.get(k) for k in ("CUDA_VISIBLE_DEVICES", "STEP1_MIN_TEMP_FREE_GB")}
    try:
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        os.environ["STEP1_MIN_TEMP_FREE_GB"] = "0"
        project = make_project(parent, params, ids)
        meta = standin.install(log)
        meta.scripts.update(scripts or {})
        with contextlib.redirect_stdout(io.StringIO()):
            step1 = load_step1(project)
        with standin.record_side_effects(step1, log, project, meta):
            with contextlib.redirect_stdout(io.StringIO()), warnings.catch_warnings():
                warnings.simplefilter("ignore", ResourceWarning)  # main() leaves its lock file to the collector
                try:
                    step1.main()
                except SystemExit as stop:
                    meta.rec.add("exit", [stop.code])
        return log
    finally:
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(parent, ignore_errors=True)


def golden_path(name):
    """Where the golden record of case `name` lives."""
    return os.path.join(GOLDEN_DIR, name + ".json")


class Step1CharacterizationTests(unittest.TestCase):
    """step1.main() makes exactly the recorded calls, in the recorded order, for each case."""

    def check(self, name, recorded):
        """Compare `recorded` with the golden file `name` (or rewrite it when STEP1_GOLDEN_WRITE is set)."""
        recorded = json.loads(json.dumps(recorded))
        path = golden_path(name)
        if os.environ.get(GOLDEN_WRITE_ENV):
            os.makedirs(GOLDEN_DIR, exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(recorded, fh, indent=1, sort_keys=True)
                fh.write("\n")
            return
        with open(path, encoding="utf-8") as fh:
            golden = json.load(fh)
        self.assertEqual(recorded, golden)

    def test_one_timepoint(self):
        self.check("one_timepoint", run_case(template_params(), IDS_ONE))

    def test_three_timepoints(self):
        self.check("three_timepoints", run_case(template_params(), IDS_THREE))

    def test_one_timepoint_capped(self):
        self.check("one_timepoint_capped", run_case(capped_params("capped"), IDS_ONE))

    def test_one_timepoint_legacy_selection(self):
        self.check("one_timepoint_legacy", run_case(capped_params("legacy"), IDS_ONE))

    def test_one_timepoint_manual_scale(self):
        scripts = {IDS_ONE[0]: standin.ChunkScript(markers=())}
        self.check("one_timepoint_manual_scale", run_case(template_params(), IDS_ONE, scripts))

    def test_one_timepoint_voyager1_params(self):
        newest = newest_voyager1_version()
        if newest is None:
            self.skipTest("no Voyager 1 parameter version on this machine: " + VERSIONS_DIR)
        with open(newest, encoding="utf-8") as fh:
            text = fh.read()
        self.check("one_timepoint_voyager1_params", run_case(text, IDS_ONE))

    def test_one_timepoint_mesh_fails(self):
        scripts = {IDS_ONE[0]: standin.ChunkScript(no_model=True)}
        self.check("one_timepoint_mesh_fails", run_case(template_params(), IDS_ONE, scripts))

    def test_three_timepoints_second_fails(self):
        scripts = {IDS_THREE[1]: standin.ChunkScript(fail_at="buildDepthMaps")}
        self.check("three_timepoints_second_fails", run_case(template_params(), IDS_THREE, scripts))

    def test_the_record_is_deterministic(self):
        first = json.loads(json.dumps(run_case(template_params(), IDS_ONE)))
        second = json.loads(json.dumps(run_case(template_params(), IDS_ONE)))
        self.assertEqual(first, second)

    def test_the_default_build_reaches_the_texture_and_the_facts(self):
        names = [entry[0] for entry in run_case(template_params(), IDS_ONE)]
        for expected in ("chunk.buildDepthMaps", "chunk.buildModel", "chunk.detectMarkers", "chunk.buildDem",
                         "chunk.decimateModel", "chunk.buildTexture", "chunk.exportReport"):
            self.assertIn(expected, names)


if __name__ == "__main__":
    unittest.main()

"""
Module:  tests/rebuild_fixture.py
Purpose: A throwaway edit-bench folder for the rebuild script's tests: a project
         file holding three timepoints (written with the Metashape stand-in), a
         parameter file, frames, a status.csv, and the registry rows the script
         reads. The rebuild script is run in process against it.
Inputs:  the stand-in (tests/metashape_standin.py) and the pin helpers of
         tests/test_step1_characterization.py.
Outputs: a Fixture whose run() returns (exit code, answer, recorded calls). Every
         path it makes is under one temporary folder that close() removes.
"""
import contextlib
import csv
import io
import json
import os
import shutil
import sys
import warnings

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import metashape_standin as standin  # noqa: E402
import test_step1_characterization as pin  # noqa: E402

PSX_NAME = "TST_T1_2023_2023.psx"
REBUILT = pin.IDS_ONE[0]                      # TST_T1_2023ann, the middle chunk of the project
OTHERS = ("TST_T1_2024ann", "TST_T1_2025ann")
CAMERAS = 3
ANSWER_NAME = "rebuild_answer.json"
FULL_FACES = 10000
DELIVERY_FACES = 1000
DEM_RESOLUTION = 0.0012
TIE_POINTS_FILTERED = 190
HAND_MARKERS = (("past", (9.0, 9.0, 9.0)), ("point 5", (8.0, 8.0, 8.0)))
TARGET_MARKERS = (("target 1000", (0.0, 0.0, 0.0)), ("target 1010", (0.75, 0.0, 0.0)),
                  ("target 1020", (0.0, 1.0, 0.0)), ("target 1030", (0.75, 1.0, 0.0)))
# What each start finds in the rebuilt chunk: the products of the stages before it.
HOLDS = {
    "filtering": dict(tie_points=200),
    "mesh": dict(tie_points=TIE_POINTS_FILTERED, depth_maps=True),
    "scaling": dict(tie_points=TIE_POINTS_FILTERED, depth_maps=True, model_faces=FULL_FACES),
    "texturing": dict(tie_points=TIE_POINTS_FILTERED, model_faces=DELIVERY_FACES, textures=1,
                      elevation_resolution=DEM_RESOLUTION),
}
# The registry row a review transect has.
ROW_CELLS = {"manual_edit_status": "review", "step1_status": "complete", "scale_status": "PASS",
             "scale_error_mm": "0.0", "scale_bars": "2", "faces_full": str(FULL_FACES)}
MUTATING_PREFIXES = ("chunk.", "document.save", "document.addChunk", "document.remove", "filter.", "tie_points.",
                     "model.", "update_tracking", "registry_client.record_rebuild", "registry_client.update",
                     "registry_client.stage", "registry_client.facts", "registry_client.snapshot",
                     "fill_alignment_gaps", "manifest.")


def mutating(log):
    """The recorded calls that change a document, a tracking file, the registry or the manifest."""
    return [e for e in log if e[0].startswith(MUTATING_PREFIXES) and e[0] != "chunk.label="]


class Fixture(object):
    """One bench folder and the stand-in world around it."""

    def __init__(self, start_stage="filtering", params=None, rebuilt_hand=True, row_cells=None, preload=True,
                 temp_floor_gb="0"):
        """Build the folder.

        Parameters:
            start_stage: which products the rebuilt chunk holds (a key of HOLDS).
            params: a mapping or text for analysis_params.yaml; the template when None.
            rebuilt_hand: give the rebuilt chunk hand markers and a hand scale bar.
            row_cells: cells to change in the registry rows.
            temp_floor_gb: the free space step 1's temp check asks for, as the environment text.
            preload: load step1 against the folder and patch its side effects (False leaves the import to
                the script, for the parameter file refusals).
        """
        self.parent = os.path.realpath(__import__("tempfile").mkdtemp(prefix="rebuild_"))
        self.log = []
        self.saved_env = {k: os.environ.get(k) for k in ("CUDA_VISIBLE_DEVICES", "STEP1_MIN_TEMP_FREE_GB")}
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        os.environ["STEP1_MIN_TEMP_FREE_GB"] = temp_floor_gb
        self.project = pin.make_project(self.parent, params if params is not None else pin.template_params(),
                                       (REBUILT,) + OTHERS)
        self.psx = os.path.join(self.project, PSX_NAME)
        self.answer = os.path.join(self.parent, ANSWER_NAME)
        self.meta = standin.install(self.log)
        self.start_stage = start_stage
        self._write_project(start_stage, rebuilt_hand)
        self.rows = {rid: dict(ROW_CELLS, **dict({"readable_id": rid, "processing_location": self.project},
                                                  **(row_cells or {}))) for rid in (REBUILT,) + OTHERS}
        self.stack = None
        self.step1 = None
        if preload:
            self.load()

    def _write_project(self, start_stage, rebuilt_hand):
        """Save a document of three chunks, the rebuilt one in the middle."""
        doc = self.meta.Document()
        full = dict(tie_points=TIE_POINTS_FILTERED, model_faces=DELIVERY_FACES, textures=1,
                    elevation_resolution=DEM_RESOLUTION, cameras=CAMERAS, aligned=CAMERAS)
        doc.adopt(self.meta.make_chunk(OTHERS[0], markers=HAND_MARKERS + TARGET_MARKERS, **full))
        hand = HAND_MARKERS if rebuilt_hand else ()
        middle = self.meta.make_chunk(REBUILT, markers=hand + TARGET_MARKERS, cameras=CAMERAS, aligned=CAMERAS,
                                      **HOLDS[start_stage])
        by_label = {m.label: m for m in middle.markers}
        if rebuilt_hand:
            hand_bar = standin.Scalebar(by_label["past"], by_label["point 5"])
            hand_bar.reference.distance = 3 ** 0.5     # exactly the distance between its two markers
            middle.scalebars.append(hand_bar)
        middle.scalebars.append(standin.Scalebar(by_label["target 1000"], by_label["target 1010"]))
        doc.adopt(middle)
        doc.adopt(self.meta.make_chunk(OTHERS[1], markers=TARGET_MARKERS, **full))
        doc.save(self.psx)
        self.keys = [c.key for c in doc.chunks]
        self.labels = [c.label for c in doc.chunks]
        self.log.clear()

    def load(self):
        """Load step1 against the folder, seed status.csv, and patch the side effects."""
        with contextlib.redirect_stdout(io.StringIO()):
            self.step1 = pin.load_step1(self.project)
            for rid in (REBUILT,) + OTHERS:
                sys.modules["config"].update_tracking(rid, {
                    "Status": "Step 1 complete", "Step 1 complete": "True", "PSX file": self.psx,
                    "Scale": "PASS", "Scale Bars": "2", "Notes": "seed"})
        self.stack = standin.record_side_effects(self.step1, self.log, self.project, self.meta,
                                                 registry_rows=self.rows)

    def argv(self, **over):
        """The script's command line for the rebuilt chunk, with any option replaced (None drops it)."""
        args = {"folder": self.project, "--psx": self.psx, "--chunk": REBUILT, "--start-stage": self.start_stage,
                "--answer": self.answer, "--by": "LO", "--job": "batch_rb_20261112-170000", "--cpu-only": True}
        args.update(over)
        out = [args.pop("folder")]
        for key, value in args.items():
            if value is None or value is False:
                continue
            out.append(key)
            if value is not True:
                out.append(value)
        return out

    def status_bytes(self):
        """The bytes of status.csv."""
        with open(os.path.join(self.project, "status.csv"), "rb") as fh:
            return fh.read()

    def status_rows(self):
        """status.csv as {Model ID: row dict}."""
        with open(os.path.join(self.project, "status.csv"), newline="") as fh:
            return {r["Model ID"]: r for r in csv.DictReader(fh)}

    def run(self, argv=None):
        """Run the script in process; return (exit code, answer dict or None, calls recorded during the run)."""
        import rebuild_timepoint
        before = len(self.log)
        with contextlib.redirect_stdout(io.StringIO()), warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            code = rebuild_timepoint.main(argv if argv is not None else self.argv())
        answer = None
        if os.path.exists(self.answer):
            with open(self.answer, encoding="utf-8") as fh:
                answer = json.load(fh)
        return code, answer, json.loads(json.dumps(self.log[before:]))

    def project_chunks(self):
        """[(label, key, faces, markers, scale bars)] of the saved project, read through the stand-in."""
        doc = self.meta.Document()
        doc.open(self.psx, read_only=True, ignore_lock=True)
        self.log.pop()   # the read is not part of the run
        return [(c.label, c.key, len(c.model.faces) if c.model else 0, sorted(m.label for m in c.markers),
                 len(c.scalebars)) for c in doc.chunks]

    def close(self):
        """Undo the patches, restore the environment, remove the folder."""
        if self.stack is not None:
            self.stack.close()
        for key, value in self.saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.parent, ignore_errors=True)

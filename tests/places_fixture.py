"""Made-up places settings for the tests that ask the 3D path library where the edit benches are.

Module: tests/places_fixture.py
Purpose: write a format 2 places settings file (the shape of
    vicarius/_METADATA/3d/places3d.json) whose local folders all sit inside a
    test's temporary folder, so a test of the edit bench check names real
    folders it made itself and never reads the platform's own settings file.
Inputs: the temporary folder a test owns.
Outputs: <folder>/places3d.json, and the paths the tests compare against.

Every server place here is invented (volumes 91 to 96); no place carries a
server address.
"""
import importlib
import json
import os
import sys

_LIBRARY = os.path.join(os.environ.get("VICARIUS_ROOT", "/mnt/rip/vicarius_drive/vicarius"), "_METADATA", "3d")
if _LIBRARY not in sys.path:
    sys.path.insert(0, _LIBRARY)
layout3d = importlib.import_module("layout3d")

# The made-up working share carries the name of the working tree's top folder, which is
# what a share "named for the tree" is (layout3d.store_top); read from the path library so
# that no file here types a real share name.
WORKING_SHARE = layout3d.TOP_BY_STORE["working"].format(program=layout3d.DEFAULT_PROGRAM)
WORKING_PLACE = WORKING_SHARE.lower()

SETTINGS_ENV = "VICARIUS_3D_PLACES_FILE"   # layout3d.SETTINGS_ENV
SETTINGS_NAME = "places3d.json"
PROCESSING = os.path.join("tear", "3d", "processing")
ANALYSIS = os.path.join("tear", "3d", "analysis")
OLD_STAGING = os.path.join("rip", "driver_staging")
OLD_BENCH_FOLDER = "editbench"
JOB_STAGE = "manual_edit"
VOYAGER1_STAGE = "voyager1"


def _document(folder):
    """The settings document with its local roots inside `folder`."""
    local = lambda name, rel: {"name": name, "kind": "local", "root": os.path.join(folder, rel),  # noqa: E731
                               "status": "active", "reserve_gb": 200}
    server = lambda name, share, volume: {"name": name, "kind": "server", "share": share,  # noqa: E731
                                          "root": f"/volume{volume}/{share}", "status": "active",
                                          "reserve_gb": 1000}
    return {
        "format_version": 2,
        "about": "Made-up places for the Voyager 1 edit bench tests.",
        "program": "TCRMP",
        "layout_version_for_new_batches": 2,
        "local": [local("tear_processing", PROCESSING), local("tear_analysis", ANALYSIS)],
        "places": [server(WORKING_PLACE, WORKING_SHARE, 91),
                   server("archivea_test", "ArchiveA_TEST", 92),
                   server("archivep_test", "ArchiveP_TEST", 94)],
        "stores": {"working": {"places": [WORKING_PLACE]}, "finished": {"places": ["archivea_test"]},
                   "products": {"places": ["archivep_test"]}, "dropbox": {"places": []}, "cold": {"places": []},
                   "sketchfab": {"places": []}},
        "raw_video": [{"name": "raw_archivr_test", "kind": "server", "share": "ArchiveR_TEST",
                       "root": "/volume96/ArchiveR_TEST", "status": "read_only", "reserve_gb": 0, "role": "raw"}],
        "old_places": [{"name": "staging_test", "kind": "local", "root": os.path.join(folder, OLD_STAGING),
                        "status": "old", "reserve_gb": 200, "role": "old_root_batches",
                        "roles": {"voyager1_stage": "voyager1_stage", "editbench": OLD_BENCH_FOLDER}}],
        "room_chips": {"amber_under_transects": 10, "red_under_transects": 3},
        "aliases": {},
        "saved_at": "2026-12-25 10:00:00 AST",
        "saved_by": "LO",
    }


def write_places(folder):
    """Write the made-up settings into `folder` and return the file's path.

    Raises:
        OSError: when the file cannot be written, naming the path.
    """
    path = os.path.join(folder, SETTINGS_NAME)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(_document(folder), fh, indent=1)
    except OSError as exc:
        raise OSError(f"the test places settings {path} could not be written: {exc}") from exc
    return path


def job_parent(folder):
    """The parent of every job bench of the made-up settings: <processing>/manual_edit."""
    return os.path.join(folder, PROCESSING, JOB_STAGE)


def voyager1_stage(folder):
    """The Voyager 1 stage of the made-up settings: <processing>/voyager1."""
    return os.path.join(folder, PROCESSING, VOYAGER1_STAGE)


def old_bench(folder):
    """The old edit bench the made-up settings name: <old staging>/editbench."""
    return os.path.join(folder, OLD_STAGING, OLD_BENCH_FOLDER)


def old_staging(folder):
    """The old stage root of the made-up settings (the old Workbench)."""
    return os.path.join(folder, OLD_STAGING)

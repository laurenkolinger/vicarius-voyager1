"""
Module:  tests/headless/make_r20_project.py (test harness; run by Metashape, never by VICARIUS)
Purpose: Make the tiny project test_continuation_save_real.py (R20) saves into: a processing folder holding a
         three chunk project, every chunk taken through the steps Voyager 1 counts as built (photos added,
         matched, aligned, depth maps, model, elevation model, texture), a frames folder for the fourth time
         point the continuation adds, and an analysis_params.yaml that keeps the registry off, the cards off and
         the disk floor at 1 GiB. It reuses build_chunk of make_rebuild_scratch.py, at the quality the made-up
         photos need.
Inputs:  argv: <work folder> <frames root>. The frames root holds one folder of photos per chunk label and one
         for the fourth time point (names in LABELS and GAP_LABEL).
Outputs: <work>/TST_T1_3D/{TST_T1_2023_2025.psx, .files, frames/, analysis_params.yaml}.
Launch:  metashape -r make_r20_project.py <work> <frames root> -platform offscreen, with CUDA_VISIBLE_DEVICES
         empty and its own XDG_CONFIG_HOME (see test_continuation_save_real.py).

Python 3.9 (Metashape's). Refuses a work folder on a live or bench path and a folder that already exists.
"""
import glob
import os
import shutil
import sys

import Metashape
import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import make_rebuild_scratch as base  # noqa: E402

LABELS = base.LABELS
GAP_LABEL = "TST_T1_2026ann"
FOLDER_NAME = base.FOLDER_NAME
PSX_NAME = base.PSX_NAME
MATCH_DOWNSCALE = 1                 # the made-up photos are 640 x 480, so matching runs on them whole
KEYPOINT_LIMIT = 8000
DEPTH_DOWNSCALE = 2
TEXTURE_SIZE = 1024
MIN_FREE_DISK_GB = 1                # the disk floor of the test project; the real floor is 200 GiB


def write_params(folder):
    """Write analysis_params.yaml: the clone's template with the registry off, the cards off and low quality."""
    with open(base.TEMPLATE, encoding="utf-8") as fh:
        params = yaml.safe_load(fh)
    proc = params["processing"]
    proc.update(tcrmp=False, use_gpu=False, min_free_disk_gb=MIN_FREE_DISK_GB)
    proc["metashape"]["defaults"].update(downscale=MATCH_DOWNSCALE, keypoint_limit=KEYPOINT_LIMIT,
                                         depth_downscale=DEPTH_DOWNSCALE, face_count="LowFaceCount")
    proc["step1_products"].update(unscaled_page_count=1, texture_pixel_size=0.05, dem_resolution=0)
    with open(os.path.join(folder, "analysis_params.yaml"), "w", encoding="utf-8") as fh:
        yaml.safe_dump(params, fh, sort_keys=False)


def main(argv):
    """Make the tiny project and print where it is.

    Raises:
        ValueError: for bad arguments, a work folder on a live or bench path, or a folder that exists.
    """
    if len(argv) != 3:
        raise ValueError("expected <work folder> <frames root>, got %r" % (argv[1:],))
    work, root = os.path.abspath(argv[1]), os.path.abspath(argv[2])
    if work.startswith(base.REFUSED_ROOTS):
        raise ValueError("%s is a live or bench path; the tiny project is made elsewhere" % work)
    folder = os.path.join(work, FOLDER_NAME)
    if os.path.exists(folder):
        raise ValueError("%s already exists; a project is never written over" % folder)
    base.MATCH_DOWNSCALE, base.KEYPOINT_LIMIT = MATCH_DOWNSCALE, KEYPOINT_LIMIT
    base.DEPTH_DOWNSCALE, base.TEXTURE_SIZE = DEPTH_DOWNSCALE, TEXTURE_SIZE
    Metashape.app.gpu_mask = 0
    os.makedirs(folder)
    for label in LABELS + (GAP_LABEL,):
        source = sorted(glob.glob(os.path.join(root, label, "*.jpg")))
        if not source:
            raise ValueError("no photos in %s" % os.path.join(root, label))
        target = os.path.join(folder, "frames", label)
        os.makedirs(target)
        for photo in source:
            shutil.copy2(photo, target)
    write_params(folder)
    psx = os.path.join(folder, PSX_NAME)
    doc = Metashape.Document()
    doc.save(psx)
    for label in LABELS:
        base.build_chunk(doc, psx, label, sorted(glob.glob(os.path.join(folder, "frames", label, "*.jpg"))))
    doc.save(psx)
    print("tiny project: %s" % psx)


if __name__ == "__main__":
    main(sys.argv)

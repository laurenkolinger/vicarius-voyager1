"""
Module:  tests/headless/make_rebuild_scratch.py (test harness; run by Metashape, never by VICARIUS)
Purpose: Build the scratch project the real rebuild test runs on: a folder named like a
         processing folder holding a three chunk project at low quality (every chunk with a
         model, a texture and an elevation model, so the rebuild proves they are replaced
         in place; the two outer chunks also get a hand marker pair, a scale bar, a cropped
         region and a transform), its frames, and an analysis_params.yaml at low depth map
         quality so the whole run takes minutes. By default it runs on the processor only; with
         REBUILD_REAL_USE_CARDS=1 the depth maps and the model are built on the cards the
         environment's CUDA_VISIBLE_DEVICES pins (every card when it is not set).
Inputs:  argv: <work folder> <frames folder>. The frames folder holds 40 to 80 quarter size
         photos (REBUILD_REAL_FRAMES); each chunk gets a copy of them under frames/<label>/.
         REBUILD_REAL_USE_CARDS=1 (see above).
Outputs: <work>/TST_T1_3D/{TST_T1_2023_2025.psx, .files, frames/, analysis_params.yaml}.
Launch:  metashape -r make_rebuild_scratch.py <work> <frames> -platform offscreen, with
         its own XDG_CONFIG_HOME (see test_rebuild_real.py); without REBUILD_REAL_USE_CARDS the
         environment hides every card (CUDA_VISIBLE_DEVICES empty).

Python 3.9 (Metashape's). Refuses a work folder on a live or bench path.
"""
import glob
import os
import shutil
import sys

import Metashape
import yaml

LABELS = ("TST_T1_2023ann", "TST_T1_2024ann", "TST_T1_2025ann")
FOLDER_NAME = "TST_T1_3D"
PSX_NAME = "TST_T1_2023_2025.psx"
REFUSED_ROOTS = ("/mnt/rip/driver_staging", "/mnt/rip/vicarius_drive", "/mnt/tear")
MIN_PHOTOS, MAX_PHOTOS = 40, 80
OUTER_LABELS = (LABELS[0], LABELS[2])
MATCH_DOWNSCALE = 4
KEYPOINT_LIMIT = 4000
DEPTH_DOWNSCALE = 8
TEXTURE_SIZE = 2048
REGION_CROP = 0.8
HAND_BAR_METRES = 1.0
TRANSFORM_SHIFT = (0.1, 0.2, 0.3)
HAND_MARKERS = ("past", "point 5")
USE_CARDS_ENV = "REBUILD_REAL_USE_CARDS"
HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                        "analysis_params.yaml")


def photos_in(frames):
    """The sorted jpg files of the frames folder, 40 to 80 of them.

    Raises:
        ValueError: when the count is outside MIN_PHOTOS..MAX_PHOTOS.
    """
    files = sorted(glob.glob(os.path.join(frames, "*.jpg")))
    if not MIN_PHOTOS <= len(files) <= MAX_PHOTOS:
        raise ValueError("%s holds %d jpg files; the scratch project needs %d to %d"
                         % (frames, len(files), MIN_PHOTOS, MAX_PHOTOS))
    return files


def use_cards():
    """True when REBUILD_REAL_USE_CARDS=1: the scratch project is built on the pinned cards."""
    return os.environ.get(USE_CARDS_ENV) == "1"


def set_gpu_mask():
    """Set Metashape's gpu_mask: 0 on the processor-only run, else the cards CUDA_VISIBLE_DEVICES pins.

    Raises:
        ValueError: a pinned card nvidia-smi or Metashape does not list, or no card at all with cards asked for.
        RuntimeError: nvidia-smi cannot be read.
    """
    if not use_cards():
        Metashape.app.gpu_mask = 0
        return
    sys.path.insert(0, HERE)
    import real_gpu
    devices = Metashape.app.enumGPUDevices()
    lines = real_gpu.nvidia_bus_lines()
    mask = real_gpu.pinned_gpu_mask(os.environ.get("CUDA_VISIBLE_DEVICES", ""), devices, lines)
    if not mask:
        raise ValueError("%s=1 but no graphics card is enabled" % USE_CARDS_ENV)
    Metashape.app.gpu_mask = mask
    Metashape.app.cpu_enable = False
    print("scratch project on the cards: gpu_mask %d of %d devices" % (mask, len(devices)))


def write_params(folder):
    """Write analysis_params.yaml: the clone's own template at low quality; on the cards only when asked."""
    with open(TEMPLATE, encoding="utf-8") as fh:
        params = yaml.safe_load(fh)
    proc = params["processing"]
    proc["use_gpu"] = use_cards()
    defaults = proc["metashape"]["defaults"]
    defaults.update(downscale=MATCH_DOWNSCALE, keypoint_limit=KEYPOINT_LIMIT, depth_downscale=DEPTH_DOWNSCALE,
                    face_count="LowFaceCount")
    proc["step1_products"].update(unscaled_page_count=1, texture_pixel_size=0.05)
    proc["step1_products"]["dem_resolution"] = 0
    with open(os.path.join(folder, "analysis_params.yaml"), "w", encoding="utf-8") as fh:
        yaml.safe_dump(params, fh, sort_keys=False)


def build_chunk(doc, psx, label, photos):
    """Add one chunk and build it to a model, an elevation model and a texture at low quality."""
    chunk = doc.addChunk()
    chunk.label = label
    chunk.addPhotos(photos)
    chunk.matchPhotos(downscale=MATCH_DOWNSCALE, keypoint_limit=KEYPOINT_LIMIT, generic_preselection=True)
    chunk.alignCameras()
    chunk.buildDepthMaps(downscale=DEPTH_DOWNSCALE, filter_mode=Metashape.MildFiltering)
    chunk.buildModel(source_data=Metashape.DepthMapsData, face_count=Metashape.LowFaceCount)
    chunk.buildDem(source_data=Metashape.DepthMapsData)
    chunk.buildUV(mapping_mode=Metashape.GenericMapping, texture_size=TEXTURE_SIZE, page_count=1)
    chunk.buildTexture(texture_size=TEXTURE_SIZE)
    doc.save(psx)
    return chunk


def add_hand_work(chunk):
    """Give a chunk what a person adds by hand: a marker pair, a scale bar, a cropped region, a transform."""
    centers = [camera.center for camera in chunk.cameras if camera.transform is not None][:2]
    markers = []
    for label, center in zip(HAND_MARKERS, centers):
        marker = chunk.addMarker(center)
        marker.label = label
        markers.append(marker)
    bar = chunk.addScalebar(markers[0], markers[1])
    bar.reference.distance = HAND_BAR_METRES
    region = chunk.region
    region.size = region.size * REGION_CROP
    chunk.region = region
    shift = TRANSFORM_SHIFT
    chunk.transform.matrix = Metashape.Matrix([[1, 0, 0, shift[0]], [0, 1, 0, shift[1]],
                                               [0, 0, 1, shift[2]], [0, 0, 0, 1]])


def main(argv):
    """Make the scratch project and print where it is.

    Raises:
        ValueError: for bad arguments, a work folder on a live or bench path, or a work folder that exists.
    """
    if len(argv) != 3:
        raise ValueError("expected <work folder> <frames folder>, got %r" % (argv[1:],))
    work, frames = os.path.abspath(argv[1]), os.path.abspath(argv[2])
    if work.startswith(REFUSED_ROOTS):
        raise ValueError("%s is a live or bench path; the scratch project is made elsewhere" % work)
    folder = os.path.join(work, FOLDER_NAME)
    if os.path.exists(folder):
        raise ValueError("%s already exists; a scratch project is never written over" % folder)
    photos = photos_in(frames)
    set_gpu_mask()
    os.makedirs(folder)
    for label in LABELS:
        target = os.path.join(folder, "frames", label)
        os.makedirs(target)
        for photo in photos:
            shutil.copy2(photo, target)
    write_params(folder)
    psx = os.path.join(folder, PSX_NAME)
    doc = Metashape.Document()
    doc.save(psx)
    for label in LABELS:
        chunk = build_chunk(doc, psx, label, sorted(glob.glob(os.path.join(folder, "frames", label, "*.jpg"))))
        if label in OUTER_LABELS:
            add_hand_work(chunk)
        doc.save(psx)
    print("scratch project: %s" % psx)


if __name__ == "__main__":
    main(sys.argv)

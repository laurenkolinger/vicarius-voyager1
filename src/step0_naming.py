"""Pure naming and frame-count helpers for step0.py (frame extraction). No
config import, no I/O, so tests can exercise these without Metashape or a
project directory on disk (config.py has import-time side effects: it reads
sys.argv and creates directories).
"""
import os
import re


def effective_frame_count(requested, nb_frames):
    """Clamp a requested extraction count to the source video's own frame count.

    `requested` is how many frames step0 is about to ask ffmpeg for (either
    FRAMES_PER_TRANSECT directly, or its per-part share of it for a
    multi-part video). `nb_frames` is what ffprobe reported for that part
    (videos.probe's "nb_frames"); it is None when ffprobe could not report a
    count for the container/codec, in which case there is nothing reliable
    to clamp against and `requested` passes through unchanged.

    Asking ffmpeg for more frames than a video has does not fail: ffmpeg
    raises its output fps above the source's native rate and duplicates
    frames to fill the gap. Metashape then has nothing distinct to align
    those duplicates on, which surfaces much later as an opaque tie-point
    failure (see selection_utils.capped_gradual_selection's guard and
    step1.py's post-alignment guard) instead of here, where the actual cause
    is knowable up front.

    The caller is responsible for logging a WARNING naming both numbers when
    clamping actually happens; this function only computes the clamped value.
    """
    if nb_frames is None:
        return requested
    return min(requested, nb_frames)


def frame_output_pattern(video_path, frames_dir):
    """Return the ffmpeg output pattern for frames extracted from
    `video_path` into `frames_dir`: `<frames_dir>/<source base name>_%05d.tiff`.
    Frames keep the source video's own base name (never the readable id),
    so multi-part recordings that still reach this step end up with each
    part's frames distinguishable by file name.
    """
    stem = os.path.splitext(os.path.basename(video_path))[0]
    return os.path.join(frames_dir, f"{stem}_%05d.tiff")


# A file name ending in a part number, however the diver spelled it: "_2",
# "_part2", "_pt2". The archive uses all three.
# Parts count from 1, as in naming3d.MIN_PART; "_0" is not a part.
PART_SUFFIX = re.compile(r"_(?:part|pt)?(?P<part>[1-9][0-9]*)(?:_proxy)?$", re.IGNORECASE)

# Who decided that a lone part is the whole recording, and when. Quoted in
# every note so the reader of a log can trace the rule.
LONE_PART_RULING = "Lauren, 2026-09-11"


def names_a_single_part(original_videos):
    """True when `original_videos` names one file that carries a part number.

    Parameters:
        original_videos: the registry cell, one file name (a ";"-joined list is
            the caller's separate refusal).

    Returns:
        True for "TCRMP20240307_demo_SHR_T5_pt1.MP4", False for
        "TCRMP20240307_3D_SHR_T5.MP4".

    This decides whether the fact is worth noting, not whether the row is
    worked. A lone part is the whole recording (Lauren, 2026-09-11): prep
    renames such a file to the standard name before a Carousel run, so a row
    that still names a part comes from a run outside the Carousel or a cell
    prep never rewrote. The caller writes lone_part_note for it so the part
    number is never lost once the file is processed under its timepoint.
    """
    return part_number(original_videos) is not None


def part_number(original_videos):
    """The part number a file name ends in, or None for a standard name.

    Parameters:
        original_videos: the registry cell, one file name.

    Returns:
        3 for "TCRMP20240422_demo_MRS_T1_3.MP4", 1 for "..._pt1.MP4" and
        "..._part1.MP4", 2 for "..._2_Proxy.MOV", None for "..._3D_SHR_T5.MP4".
    """
    stem = os.path.splitext((original_videos or "").strip())[0]
    match = PART_SUFFIX.search(stem)
    return int(match.group("part")) if match else None


def lone_part_note(original_videos, readable_id):
    """One plain sentence recording that a lone part was taken as the whole
    recording.

    Parameters:
        original_videos: the registry cell, one part-numbered file name.
        readable_id: the timepoint the row belongs to.

    Returns:
        A single line for the step 0 log and the console, so the part number
        stays on record. Example:

        >>> lone_part_note("TCRMP20231207_demo_MRS_T3_part1.MP4", "MRS_T3_2023ann")
        'MRS_T3_2023ann: TCRMP20231207_demo_MRS_T3_part1.MP4 is a lone part and is taken as the whole recording (Lauren, 2026-09-11)'

    Raises:
        ValueError when `original_videos` does not carry a part number: a
        note for a standard-named file would record a fact that is not true.
    """
    if not names_a_single_part(original_videos):
        raise ValueError(
            f"{readable_id}: {original_videos!r} does not name a lone part; "
            "there is no part number to note."
        )
    return (f"{readable_id}: {original_videos.strip()} is lone part "
            f"{part_number(original_videos)}, taken as the whole recording ({LONE_PART_RULING})")


# The stable code beside the refusal sentence, for a reader that matches on a word rather than a sentence.
RECORDING_IN_PARTS = "recording_in_parts"
RECORDING_MISSING = "recording_missing"
RECORDING_FOLDER_UNREACHABLE = "recording_folder_unreachable"
RECORDING_FOLDER_MISSING = "recording_folder_missing"
RECORDING_FOLDER_NOT_READABLE = "recording_folder_not_readable"
RECORDING_NOT_READABLE = "recording_not_readable"
RECORDING_FOLDER_LINK_LOOP = "recording_folder_link_loop"
# Who started the run: VOYAGER1_STARTED_BY=driver is the driver's own word for it.
STARTED_BY_ENV = "VOYAGER1_STARTED_BY"
DRIVER = "driver"
# Only when VOYAGER1_STARTED_BY is not set: the run ids the driver gives in VOYAGER1_RUN_ID,
# "<batch id>-turn<NNN>", or "turn<NNN>" when it cannot read its batch file.
RUN_ID_ENV = "VOYAGER1_RUN_ID"
DRIVER_RUN_ID = re.compile(r"(?:^|-)turn\d{3,}$")


class RecordingInParts(ValueError):
    """Step 0 refuses a time point whose recording is still in parts; `code` is RECORDING_IN_PARTS."""

    code = RECORDING_IN_PARTS


class RecordingMissing(ValueError):
    """Step 0 refuses a time point whose recording is not in its folder; `code` is RECORDING_MISSING."""

    code = RECORDING_MISSING


class RecordingFolderUnreachable(RecordingMissing):
    """Step 0 refuses a time point whose recording's folder cannot be reached; `code` is RECORDING_FOLDER_UNREACHABLE."""

    code = RECORDING_FOLDER_UNREACHABLE


class RecordingFolderMissing(RecordingMissing):
    """Step 0 refuses a time point whose recording's folder does not exist; `code` is RECORDING_FOLDER_MISSING."""

    code = RECORDING_FOLDER_MISSING


class RecordingFolderNotReadable(RecordingMissing):
    """Step 0 refuses a time point when a folder on the way to its recording may not be read; `code` names that."""

    code = RECORDING_FOLDER_NOT_READABLE


class RecordingNotReadable(RecordingMissing):
    """Step 0 refuses a time point whose recording is there but may not be read; `code` is RECORDING_NOT_READABLE."""

    code = RECORDING_NOT_READABLE


class RecordingFolderLinkLoop(RecordingMissing):
    """Step 0 refuses a time point when a link on the way to its recording points back to itself."""

    code = RECORDING_FOLDER_LINK_LOOP


def started_by_driver(environ=None):
    """True when the driver started this run.

    VOYAGER1_STARTED_BY decides when it is set: "driver" is a driver run,
    any other value is not. Only when it is not set, a run id in
    VOYAGER1_RUN_ID of the driver's form ("<batch id>-turn<NNN>", or
    "turn<NNN>") counts as a driver run. A run with neither is not.

    Parameters:
        environ: where both are read; os.environ when None.
    """
    environ = os.environ if environ is None else environ
    said = str(environ.get(STARTED_BY_ENV) or "").strip()
    if said:
        return said == DRIVER
    return bool(DRIVER_RUN_ID.search(str(environ.get(RUN_ID_ENV) or "").strip()))


def multi_part_refusal(readable_id, original_videos, environ=None):
    """The one sentence step 0 gives for a time point whose recording is still in parts.

    It says what is wrong (the recording is in several parts that have not
    been joined into one file, and Voyager 1 does not build from parts). In
    a run the driver started (started_by_driver) the driver's ingest has
    already tried to join them and has not, so the sentence says so and
    points to the driver's window for the reason; it promises no join.
    Otherwise it says to join them by hand.

    Parameters:
        readable_id: the time point, such as BTY_T2_2024_pbl.
        original_videos: its registry cell, the part names joined by ";".
        environ: where the run id is read; os.environ when None.

    Returns:
        A sentence naming the time point, how many parts its recording is in
        (first to last), that Voyager 1 does not build from parts, and what
        follows.

    Example:
        multi_part_refusal("BTY_T2_2024_pbl", "A_1.MP4;A_2.MP4", environ={})
        gives "BTY_T2_2024_pbl was not extracted because its recording is in
        2 parts (A_1.MP4 to A_2.MP4) that have not been joined into one file,
        and Voyager 1 does not build from parts, so join them by hand into
        one recording and run this time point again."
    """
    parts = [name.strip() for name in str(original_videos).split(";") if name.strip()]
    span = f" ({parts[0]} to {parts[-1]})" if parts else ""
    start = f"{readable_id} was not extracted because its recording is in {len(parts)} parts{span} "
    if started_by_driver(environ):
        return (start + "that the driver's merge step did not join into one file in this turn, and Voyager 1 does "
                "not build from parts (the driver's window shows why the merge did not join them).")
    return (start + "that have not been joined into one file, and Voyager 1 does not build from parts, so join them "
            "by hand into one recording and run this time point again.")


def missing_recording_refusal(readable_id, path):
    """The one sentence step 0 gives for a time point whose recording is not in its folder.

    Parameters:
        readable_id: the time point, such as MRS_T1_2023ann.
        path: the recording step 0 was given.

    Returns:
        A sentence naming the time point, the recording, the folder it should
        be in, and what to do.

    Example:
        missing_recording_refusal("MRS_T1_2023ann", "/a/b/X.MOV") gives
        "MRS_T1_2023ann was not extracted because its recording X.MOV is not
        in /a/b, so copy that recording into the folder and run this time
        point again."
    """
    folder, name = os.path.split(str(path))
    return (f"{readable_id} was not extracted because its recording {name} is not in {folder or '.'}, "
            "so copy that recording into the folder and run this time point again.")


def unreachable_folder_refusal(readable_id, path):
    """The one sentence step 0 gives when the folder that should hold a time point's recording cannot be reached.

    Example:
        unreachable_folder_refusal("MRS_T1_2023ann", "/a/b/X.MOV") gives
        "MRS_T1_2023ann was not extracted because the folder /a/b, which
        should hold its recording X.MOV, cannot be reached, so reconnect the
        storage that holds it and run this time point again."
    """
    folder, name = os.path.split(str(path))
    return (f"{readable_id} was not extracted because the folder {folder or '.'}, which should hold its recording "
            f"{name}, cannot be reached, so reconnect the storage that holds it and run this time point again.")


def missing_folder_refusal(readable_id, path):
    """The one sentence step 0 gives when the folder that should hold a time point's recording does not exist.

    Example:
        missing_folder_refusal("MRS_T1_2023ann", "/a/b/X.MOV") gives
        "MRS_T1_2023ann was not extracted because the folder /a/b, which
        should hold its recording X.MOV, does not exist, so put the
        recording in that folder or correct the time point's video folder,
        and run this time point again."
    """
    folder, name = os.path.split(str(path))
    return (f"{readable_id} was not extracted because the folder {folder or '.'}, which should hold its recording "
            f"{name}, does not exist, so put the recording in that folder or correct the time point's video folder, "
            "and run this time point again.")


def folder_not_readable_refusal(readable_id, path, blocked, account):
    """The one sentence step 0 gives when the account it runs as may not read a folder on the way to the recording.

    Parameters:
        readable_id: the time point.
        path: the recording step 0 was given.
        blocked: the first folder on the way to it that the account may not read.
        account: the name of the account Voyager 1 runs as.

    Example:
        folder_not_readable_refusal("MRS_T1_2023ann", "/a/b/X.MOV", "/a", "bizon")
        gives "MRS_T1_2023ann was not extracted because the account bizon
        that Voyager 1 runs as may not read the folder /a, on the way to its
        recording X.MOV in /a/b, so give bizon read access to that folder
        and run this time point again."
    """
    folder, name = os.path.split(str(path))
    where = (f"which holds its recording {name}" if os.path.normpath(str(blocked)) == os.path.normpath(folder)
             else f"on the way to its recording {name} in {folder}")
    return (f"{readable_id} was not extracted because the account {account} that Voyager 1 runs as may not read the "
            f"folder {blocked}, {where}, so give {account} read access to that folder and run this time point again.")


def recording_not_readable_refusal(readable_id, path, account):
    """The one sentence step 0 gives when the recording is there but the account it runs as may not read it.

    Example:
        recording_not_readable_refusal("MRS_T1_2023ann", "/a/b/X.MOV", "bizon")
        gives "MRS_T1_2023ann was not extracted because the account bizon
        that Voyager 1 runs as may not read its recording X.MOV in /a/b, so
        give bizon read access to that file and run this time point again."
    """
    folder, name = os.path.split(str(path))
    return (f"{readable_id} was not extracted because the account {account} that Voyager 1 runs as may not read its "
            f"recording {name} in {folder or '.'}, so give {account} read access to that file and run this time "
            "point again.")


def disk_not_connected_refusal(readable_id, path, mount):
    """The one sentence step 0 gives when the disk a recording sits on is not mounted.

    The mount folder of a disk that is not mounted is an empty folder on
    the system disk, so the sentence never offers it as a place for the
    recording.

    Example:
        disk_not_connected_refusal("MRS_T1_2023ann", "/mnt/tear/3d/v/X.MOV", "/mnt/tear") gives
        "MRS_T1_2023ann was not extracted because the disk that holds its recording X.MOV, /mnt/tear,
        is not connected, so connect that disk at /mnt/tear and run this time point again."
    """
    name = os.path.basename(str(path))
    return (f"{readable_id} was not extracted because the disk that holds its recording {name}, {mount}, is not "
            f"connected, so connect that disk at {mount} and run this time point again.")


def link_loop_refusal(readable_id, path, link):
    """The one sentence step 0 gives when a link on the way to a recording points back to itself (directly or in a loop)."""
    name = os.path.basename(str(path))
    return (f"{readable_id} was not extracted because the link {link}, on the way to its recording {name}, points "
            "back to itself, so correct that link and run this time point again.")


def refusal_reason(exc):
    """The reason step 0 writes after "step 0 could not start:": "[<code>] <sentence>", or the sentence alone.

    Example:
        refusal_reason(RecordingInParts("X was not extracted ...")) gives
        "[recording_in_parts] X was not extracted ...".
    """
    code = getattr(exc, "code", "")
    return f"[{code}] {exc}" if isinstance(code, str) and code else str(exc)


def identity_for(row=None, video_path=None, tcrmp=True, environ=None):
    """Return (original_videos, readable_id) for one timepoint.

    TCRMP mode (tcrmp=True): identity comes straight from the registry row
    (`row["original_videos"]`, `row["readable_id"]`). A row still carrying a
    ";"-joined list of parts raises ValueError so the caller can count and
    close the row out instead of extracting from a bogus path; a set of parts
    is merged by prep before it reaches a Carousel run.

    A lone part is the whole recording (Lauren, 2026-09-11): a single
    part-numbered file with nothing else of its recording beside it is the
    recording. Prep renames such a file to the standard name before a
    Carousel run, so step 0 normally sees the standard name here. A row that
    still names a part (a run outside the Carousel, or a cell prep never
    rewrote) is accepted as it is, and the caller notes the fact with
    lone_part_note. Until 2026-09-11 step 0 refused such a row too. The
    refusal that paused the first Carousel batch was prep's, at the ingest
    stage before step 0 ran: one lone part held four timepoints of one
    transect (Meri Shoal transect 3) and three more turns behind them.

    Non-TCRMP mode (tcrmp=False): identity comes from the video file itself:
    `original_videos` is its base name (with extension), `readable_id` is
    that name without the extension. No merging, no naming-pattern
    requirement (see videos.group_parts(tcrmp=False)).

    environ is where the run id is read for the parts sentence
    (multi_part_refusal); os.environ when None.
    """
    if tcrmp:
        if row is None:
            raise ValueError("identity_for(tcrmp=True) requires a registry row")
        original_videos = row["original_videos"]
        readable_id = row["readable_id"]
        if ";" in original_videos:
            raise RecordingInParts(multi_part_refusal(readable_id, original_videos, environ))
        return original_videos, readable_id

    if video_path is None:
        raise ValueError("identity_for(tcrmp=False) requires video_path")
    base = os.path.basename(video_path)
    readable_id = os.path.splitext(base)[0]
    return base, readable_id

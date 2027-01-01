#!/usr/bin/env python3
"""
Step 0: Frame Extraction

Extracts frames from the source video with FFmpeg (16-bit TIFF, rgb48le),
reading each video from its own local location - never copied, never
symlinked. Containers/codecs are always detected by probing with ffprobe
(src/videos.py), never by file extension.

TCRMP mode (processing.tcrmp: true): the timepoints to extract are the
registry rows whose processing_location is this project folder (a
site/transect's shared processing folder can hold several timepoints, up to
max_chunks_per_psx) - queried fresh from the registry each run, so a second
run_phase1.py pass over the same folder picks up any newly-added sibling
timepoint. Each row's video path is `video_location/original_videos`; a row
still holding a ";"-joined multi-part list is refused (_tcrmp_work_items); a
lone part-numbered file is the whole recording (Lauren, 2026-09-11), noted.

Non-TCRMP mode: videos come from processing.video_input_dir (read in place;
run_phase1.py never copies or symlinks video input into the project). The id
for each video is its file stem - no multi-part merging, no naming-pattern
requirement (src/videos.py's group_parts(tcrmp=False)).

Frame time window: processing.frame_window_start_s and
processing.frame_window_s (seconds; a length of 0 means the whole video)
choose one stretch of a single-part video. ffmpeg then seeks with -ss and -t
before -i and the frame rate is spread over the window (frame_window,
window_for_timepoint). A parameter file without either key extracts exactly
as before the window existed.

Identity (original_videos, readable_id) is logged to status.csv, the
registry (TCRMP; no-op otherwise), and the console before any ffmpeg call.

Frame record: after a timepoint's last part, and before the timepoint is
marked extracted, step 0 writes frames/<readable id>.frame_record.json beside
the frame folder (src/frame_record.py): every frame's name, bytes and SHA-256,
and the decode path (graphics card or software) of each part. The frame codec
proves compressed frames against it. A record that cannot be written is a
WARNING naming the command that writes it later; it never fails extraction.

Exit code: 0 when at least one timepoint extracted (a partial run prints a
WARNING naming the ones that failed), 1 when there was nothing to extract or
every timepoint failed. A timepoint that fails is closed out in the registry
with stage="failed" and a note, so the atlas stops counting it as live.
"""

import errno
import os
import pwd
import re
import sys
import math
import logging
import subprocess
import datetime
from config import (
    DIRECTORIES,
    FRAMES_PER_TRANSECT,
    FRAME_WINDOW_START_S,
    FRAME_WINDOW_S,
    PROJECT_NAME,
    PARAMS,
    YAML_PATH,
    update_tracking,
    get_transect_status,
    initialize_tracking,
    step_log_path,
    window_seconds,
)
import frame_record
import manifest
import registry_client
import room
import videos
from step0_naming import (RecordingFolderLinkLoop, RecordingFolderMissing, RecordingFolderNotReadable,
                         RecordingFolderUnreachable, RecordingMissing, RecordingNotReadable, disk_not_connected_refusal,
                         effective_frame_count, folder_not_readable_refusal, link_loop_refusal,
                         frame_output_pattern, identity_for, lone_part_note, missing_folder_refusal,
                         missing_recording_refusal, names_a_single_part, recording_not_readable_refusal,
                         refusal_reason, unreachable_folder_refusal)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(step_log_path("step0")),
        logging.StreamHandler()
    ]
)

# Cooperative-pause contract (see step1/step2/step3). A sentinel file in the
# project root requests a pause; we honor it between timepoints (after the
# prior timepoint's frames are extracted and the tracking CSV updated), then
# exit with PAUSE_EXIT_CODE so the orchestrator treats it as a clean pause.
# Re-running resumes (already-extracted timepoints are skipped by the
# per-timepoint status).
PAUSE_EXIT_CODE = 42
PAUSE_SENTINEL = ".pause_requested"


def pause_requested():
    """True when a pause sentinel file exists in the project root."""
    return os.path.exists(os.path.join(DIRECTORIES["base"], PAUSE_SENTINEL))


def checkpoint_pause(where):
    """Between timepoints: if a pause was requested, exit cleanly (no open state)."""
    if not pause_requested():
        return
    logging.info(f"PAUSE requested - stopping cleanly at boundary: {where}")
    logging.info(
        "Paused. Re-run this module on the same project to resume "
        "(already-extracted timepoints are skipped)."
    )
    sys.exit(PAUSE_EXIT_CODE)


class FramesOutOfRoom(OSError):
    """ffmpeg ran out of room writing a time point's frames (errno ENOSPC, the frames folder as its filename)."""

    def __init__(self, video_path, output_dir, ffmpeg_output):
        last = [line for line in ffmpeg_output.splitlines() if room.is_room_failure(line)][-1:]
        super().__init__(errno.ENOSPC, f"ffmpeg ran out of room writing the frames of {os.path.basename(video_path)}: "
                         f"{(last or [ffmpeg_output[-300:]])[0].strip()}", output_dir)


def pause_for_room(where, failure=None, readable_id=None):
    """Stop step 0 as paused for room: one sentence on the console, in the log and in the notes; exit 42.

    The time point is not marked failed or extracted, and the frames it wrote stay: the next run extracts it
    again from its first frame, writing over them.

    Parameters:
        where: where step 0 stopped, such as "in the extraction of MRS_T1_2024ann".
        failure: the write's error when a write failed for want of room, else None (a pause at the floor).
        readable_id: the time point the note goes to, or None.
    """
    base = DIRECTORIES["base"]
    folder = room.failed_folder(failure, base) if failure is not None else base
    reading = room.read_room(folder, room.floor_gib(PARAMS, say=logging.warning))
    sentence = room.pause_sentence(reading, where, cause=failure if failure is not None else "")
    logging.error(sentence)
    if readable_id:
        try:
            registry_note(readable_id, sentence)
        except Exception as exc:  # silent-ok: said; the pause never waits on the registry, on another disk
            logging.error(f"The note of {readable_id} could not be written ({type(exc).__name__}: {exc})")
    print(sentence, flush=True)
    sys.exit(PAUSE_EXIT_CODE)


def pause_if_short(where, readable_id=None):
    """Before a time point, pause for room when the processing folder is under its floor."""
    if room.read_room(DIRECTORIES["base"], room.floor_gib(PARAMS, say=logging.warning)).short:
        pause_for_room(where, readable_id=readable_id)


def frames_of_part(video_path, output_dir):
    """The frames in `output_dir` named after `video_path` (frame_output_pattern), sorted.

    Counted by name, not as the files that are new: a run after a pause for room writes over the frames the
    paused run left, and those are this part's frames too.
    """
    stem = re.escape(os.path.splitext(os.path.basename(video_path))[0])
    named = re.compile(stem + r"_[0-9]{5,}\.tiff\Z")
    return sorted(os.path.join(output_dir, f) for f in os.listdir(output_dir) if named.match(f))


# Longest note this step writes into the registry's operator-owned notes
# column (matches step1's cap).
NOTE_MAX_CHARS = 500


def registry_note(readable_id, text):
    """Append a note to the registry row without discarding what the operator
    wrote there. Idempotent and capped. No-op outside TCRMP mode."""
    if not registry_client.enabled():
        return
    existing = (registry_client.row(readable_id) or {}).get("notes", "") or ""
    if text in existing:
        return
    combined = f"{existing}; {text}" if existing else text
    if len(combined) > NOTE_MAX_CHARS:
        combined = combined[-NOTE_MAX_CHARS:]
    registry_client.update(readable_id, notes=combined)


def _probe_recording(readable_id, path):
    """videos.probe(path); when the probe fails because the recording is not there, a refusal that says so.

    ffprobe always fails on a file that does not exist; its own message
    names the path but not what to do. Checked in this order, each with
    its sentence from step0_naming: a disk the path sits on that is not
    mounted (RecordingFolderUnreachable, naming the mount, see
    _unmounted_mount), a link on the way that points back to itself
    (RecordingFolderLinkLoop, naming the link), a folder on the way that the account
    Voyager 1 runs as may not read (RecordingFolderNotReadable, naming that
    folder and the account), a recording that is there but may not be read
    (RecordingNotReadable), a folder that is there without the file
    (RecordingMissing), a folder whose storage is gone
    (RecordingFolderUnreachable, see _folder_unreachable), and a folder
    that does not exist (RecordingFolderMissing). A probe that fails on a
    file that is there and may be read raises its own error unchanged, or,
    when ffprobe wrote why, RecordingProbeFailed carrying ffprobe's words.
    Whatever follows, ffprobe's own error is one warning line first.
    """
    try:
        return videos.probe(path)
    except Exception as exc:
        said = _probe_error_text(exc)
        logging.warning(f"ffprobe could not read {path} for {readable_id}: {said}")
        folder = os.path.dirname(path) or "."
        mount = _unmounted_mount(folder)
        if mount is not None:
            raise RecordingFolderUnreachable(disk_not_connected_refusal(readable_id, path, mount)) from exc
        link = _looping_link(folder)
        if link is not None:
            raise RecordingFolderLinkLoop(link_loop_refusal(readable_id, path, link)) from exc
        blocked = _first_unreadable_folder(folder)
        if blocked is not None:
            raise RecordingFolderNotReadable(
                folder_not_readable_refusal(readable_id, path, blocked, _account())) from exc
        if os.path.isfile(path):
            if not os.access(path, os.R_OK):
                raise RecordingNotReadable(recording_not_readable_refusal(readable_id, path, _account())) from exc
            if _ffprobe_stderr(exc):
                raise RecordingProbeFailed(f"ffprobe could not read {path}: {_ffprobe_stderr(exc)}") from exc
            raise
        if os.path.isdir(folder):
            raise RecordingMissing(missing_recording_refusal(readable_id, path)) from exc
        if _folder_unreachable(folder):
            raise RecordingFolderUnreachable(unreachable_folder_refusal(readable_id, path)) from exc
        raise RecordingFolderMissing(missing_folder_refusal(readable_id, path)) from exc


FFPROBE_TEXT_MAX_CHARS = 400


class RecordingProbeFailed(RuntimeError):
    """ffprobe could not read a recording that is there and may be read; the text carries ffprobe's own words."""


def _ffprobe_stderr(exc):
    """What ffprobe wrote to its error stream, on one line and capped, or "" when the error carries none."""
    raw = getattr(exc, "stderr", None)
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    text = " ".join(str(raw or "").split())
    return text[-FFPROBE_TEXT_MAX_CHARS:]


def _probe_error_text(exc):
    """ffprobe's own error as one line: the exception's class and text, then ffprobe's error stream when it wrote one."""
    words = _ffprobe_stderr(exc)
    text = f"{type(exc).__name__}: {exc}"
    return f"{text} ffprobe said: {words}" if words else text


FSTAB_PATH = "/etc/fstab"
MOUNTINFO_PATH = "/proc/self/mountinfo"
# fstab fields: device, mount point, ...; mountinfo fields: id, parent, major:minor, root, mount point, ...
FSTAB_MOUNT_FIELD = 1
MOUNTINFO_MOUNT_FIELD = 4
MOUNT_TABLE_MAX_BYTES = 1024 * 1024


def _read_fstab():
    """The text of /etc/fstab (at most MOUNT_TABLE_MAX_BYTES)."""
    with open(FSTAB_PATH, encoding="utf-8", errors="replace") as handle:
        return handle.read(MOUNT_TABLE_MAX_BYTES)


def _read_mountinfo():
    """The text of /proc/self/mountinfo (at most MOUNT_TABLE_MAX_BYTES)."""
    with open(MOUNTINFO_PATH, encoding="utf-8", errors="replace") as handle:
        return handle.read(MOUNT_TABLE_MAX_BYTES)


def _unescape_mount(field):
    """A mount point as both tables write it, with a space, tab, newline or backslash as an octal escape (\\040)."""
    for code in ("040", "011", "012", "134"):
        field = field.replace("\\" + code, chr(int(code, 8)))
    return field


def _mount_points(text, field):
    """The absolute mount points in one table's text, column `field`; lines that do not read are skipped."""
    points = set()
    for line in str(text).splitlines():
        parts = line.split()
        if not parts or parts[0].startswith("#") or len(parts) <= field:
            continue
        point = _unescape_mount(parts[field])
        if os.path.isabs(point):
            points.add(os.path.normpath(point))
    return points


def _resolved(path):
    """The path with every link along it followed (os.path.realpath), or the path as written when that fails."""
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):  # silent-ok: a path that cannot be followed is compared as written
        return os.path.normpath(path)


def _unmounted_mount(folder):
    """The mount point /etc/fstab names for folder that is not mounted now, or None.

    Links are followed first, on the folder and on each mount folder
    /etc/fstab names, because the kernel lists a mount at the folder a link
    points to: a mount folder that is a link (L1) and a recording path that
    reaches another disk through a link (L2) are then both read where they
    really are. The deepest named mount point at or above the folder is
    looked up in /proc/self/mountinfo, at its followed place or as written;
    when it is in neither, its disk is not connected, and it is named as
    /etc/fstab writes it. Tables that cannot be read give None, and the
    other checks decide as before.
    """
    try:
        named, mounted = _mount_points(_read_fstab(), FSTAB_MOUNT_FIELD), _mount_points(
            _read_mountinfo(), MOUNTINFO_MOUNT_FIELD)
    except (OSError, ValueError) as exc:  # silent-ok: without the tables the other checks decide, and the line says why
        logging.info(f"Step 0 could not read the mount tables ({type(exc).__name__}: {exc}); "
                     "an unmounted disk is not looked for.")
        return None
    current = _resolved(os.path.abspath(folder))
    under = []
    for written in named:
        point = _resolved(written)
        if point != os.sep and (current == point or current.startswith(point.rstrip(os.sep) + os.sep)):
            under.append((point, written))
    if not under:
        return None
    point, written = max(under, key=lambda pair: len(pair[0]))
    return None if point in mounted or written in mounted else written


def _looping_link(folder):
    """The first link, from the top down, on the way into folder that points back to itself, or None."""
    current = os.path.abspath(folder)
    chain = []
    while True:
        chain.append(current)
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    for candidate in reversed(chain):
        if not os.path.islink(candidate):
            continue
        try:
            os.stat(candidate)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return candidate
    return None


def _account():
    """The name of the account this process runs as, or its number when the name cannot be read."""
    try:
        return pwd.getpwuid(os.geteuid()).pw_name
    except (KeyError, OSError):
        return str(os.geteuid())


def _first_unreadable_folder(folder):
    """The first folder, from the top down, on the way into folder that this account may not enter, or None.

    The walk stops with None at the first part that is not a folder (it is
    missing or its storage is gone; the other refusals say which), so only
    a folder that is there and refuses this account is ever named.
    """
    current = os.path.abspath(folder)
    parts = []
    while True:
        parts.append(current)
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    for candidate in reversed(parts):
        if not os.path.isdir(candidate):
            return None
        if not os.access(candidate, os.X_OK):
            return candidate
    return None


def _folder_unreachable(folder):
    """True when folder is not there because its storage is gone, False when it simply does not exist.

    Walking up from folder: a folder that errors other than "no such file"
    or "permission denied" (a dropped network share, an I/O error) or a
    link that points nowhere is storage gone; reaching a folder that is
    there, through ordinary "no such file" answers, means the folder was
    never made. A permission error is never storage gone: the caller names
    it first (_first_unreadable_folder).
    """
    current = os.path.abspath(folder)
    while True:
        if os.path.islink(current) and not os.path.exists(current):
            return True
        try:
            os.stat(current)
            return False
        except (FileNotFoundError, PermissionError):
            parent = os.path.dirname(current)
            if parent == current:
                return False
            current = parent
        except OSError:
            return True


def registry_failure(readable_id, message):
    """Close a failed timepoint out in the registry and record why.

    Without this the stage set at the top of process_timepoint ("extracting")
    stays on the row, and the atlas shows a run that never ends.
    """
    if not registry_client.enabled():
        return
    registry_client.update(readable_id, stage="failed")
    registry_note(readable_id, message)


# Atlantic Standard Time, the platform's clock for every new timestamp.
AST = datetime.timezone(datetime.timedelta(hours=-4))


def ast_stamp(moment):
    """ISO 8601 with the -04:00 offset for a naive local datetime, the form
    the registry sidecars carry (for example 2026-09-04T07:05:09-04:00).
    The naive value is read as this machine's local time and converted, so
    the stamp is right even on a box whose clock is not set to AST."""
    return moment.astimezone(AST).isoformat(timespec="seconds")


def record_step0_facts(readable_id, start_time, end_time, frames_extracted):
    """Write the step 0 facts the atlas drop-down shows for this timepoint
    into the registry's row_facts.csv (section voyager1): when extraction
    started and finished, how long it took, how many frames it wrote, and
    where its console log is. No-op outside TCRMP mode. A failure to write
    the facts is logged and never fails the extraction: the frames and the
    registry row are already on disk and are the work that matters.
    """
    if not registry_client.enabled():
        return
    log_path = step_log_path("step0")
    facts = {
        "step0_started": ast_stamp(start_time),
        "step0_finished": ast_stamp(end_time),
        "step0_seconds": round((end_time - start_time).total_seconds(), 1),
        "frames_extracted": int(frames_extracted),
        "console_log_step0": log_path,
    }
    try:
        registry_client.facts(
            readable_id, registry_client.VOYAGER1_SECTION, facts,
            links={"console_log_step0": log_path},
            units={"step0_seconds": "s", "frames_extracted": "count"},
        )
    except Exception as exc:
        logging.warning(f"Could not record the step 0 facts for {readable_id}: {exc}")


# How often the extraction loop reports progress while ffmpeg runs, in
# seconds. The report is one cheap directory listing per interval, so it
# never slows the extraction itself.
EXTRACT_PROGRESS_INTERVAL_S = 30


def _extraction_progress(video_path, output_dir, existing_files):
    """A callback that logs how many new frames this video has written so
    far: "extracting <video name>: <N> frames written". Counting is one
    os.listdir of the output directory; any error is swallowed so a progress
    line can never take down the extraction."""
    video_name = os.path.basename(video_path)

    def report():
        try:
            written = sum(
                1 for f in os.listdir(output_dir)
                if f.endswith(".tiff") and f not in existing_files
            )
            logging.info(f"extracting {video_name}: {written} frames written")
        except Exception:  # silent-ok: counting frames written so far, only for a progress line
            pass

    return report


# Frame time window (processing.frame_window_start_s, processing.frame_window_s).
# Seconds go to ffmpeg with millisecond precision; sentences name them to the
# hundredth, and in scientific form past SAY_SECONDS_PLAIN_MAX so a hostile
# value cannot fill a log line with digits.
FFMPEG_SECONDS_FORMAT = "{:.3f}"
SAY_SECONDS_PLAIN_MAX = 1e7
# A window's share of a video's frames is a product of two measured numbers;
# this slack keeps a share that is a whole number on paper (300.0) from
# rounding down to one frame fewer (299.99999).
FRAME_SHARE_SLACK = 1e-6
# A window may end up to one millisecond (ffmpeg's precision here) past the
# video's reported length, so a start and length that add up to the length on
# paper (26.2 + 35 = 61.2) are never refused for a rounding error.
WINDOW_END_SLACK_S = 0.001


def _say_seconds(seconds):
    """Seconds as a sentence names them: 26.00, or 1.000e+300 for a huge value."""
    if abs(seconds) < SAY_SECONDS_PLAIN_MAX:
        return f"{seconds:.2f}"
    return f"{seconds:.3e}"


def frame_window(duration_s, video_name, start_s, length_s):
    """The stretch of one video that step 0 takes its frames from.

    Parameters:
        duration_s: the video's length in seconds, as ffprobe reported it.
        video_name: the video's file name, for the refusal sentences.
        start_s: processing.frame_window_start_s, seconds from the start of
            the video where the window opens.
        length_s: processing.frame_window_s, the window's length in seconds;
            0 means the whole video.

    Returns:
        None when both settings are 0: the whole video, extracted exactly as
        before the window existed (no seek). Otherwise (start_s, length_s)
        as floats, for ffmpeg's -ss and -t.

    Raises:
        ValueError, one sentence ending "nothing was extracted", when a
        setting is not a finite number of seconds that is 0 or more, a start
        is set while the length is 0, the video's length is unknown, or the
        window runs past the end of the video.

    Example:
        frame_window(61.2, "clip.MP4", 26, 35) == (26.0, 35.0)
        frame_window(61.2, "clip.MP4", 0, 0) is None
    """
    start = window_seconds(start_s, "frame_window_start_s", YAML_PATH)
    length = window_seconds(length_s, "frame_window_s", YAML_PATH)
    if start == 0 and length == 0:
        return None
    if length == 0:
        raise ValueError(
            f"processing.frame_window_start_s is {_say_seconds(start)} s but "
            "processing.frame_window_s is 0, which means the whole video; set a window "
            f"length or set the start to 0. Nothing was extracted from {video_name}.")
    if (duration_s is None or isinstance(duration_s, bool)
            or not isinstance(duration_s, (int, float))
            or not math.isfinite(duration_s) or duration_s <= 0):
        raise ValueError(
            f"The frame time window needs the length of {video_name}, and ffprobe "
            f"reported {duration_s!r}; nothing was extracted.")
    end = start + length
    if end > duration_s + WINDOW_END_SLACK_S:
        raise ValueError(
            f"The frame time window {_say_seconds(start)} s to {_say_seconds(end)} s runs "
            f"past the end of {video_name}, which is {_say_seconds(duration_s)} s long; "
            "nothing was extracted. Set processing.frame_window_start_s and "
            f"processing.frame_window_s so the window ends by {_say_seconds(duration_s)} s.")
    return start, length


def frames_inside_window(nb_frames, duration_s, length_s):
    """How many of a video's `nb_frames` frames a window of `length_s`
    seconds holds, given the video lasts `duration_s` seconds (both from
    ffprobe). Rounded down: a frame the window only partly covers is not
    counted. Example: frames_inside_window(1836, 61.2, 10) == 300."""
    return int(math.floor(nb_frames * length_s / duration_s + FRAME_SHARE_SLACK))


def window_for_timepoint(readable_id, part_details):
    """The frame time window for one timepoint, from the parameter file's
    processing.frame_window_start_s and processing.frame_window_s.

    Parameters:
        readable_id: the timepoint, for the refusal sentences.
        part_details: process_timepoint's probed parts, each a dict with
            path, duration and nb_frames.

    Returns:
        None for the whole video (both settings 0, or neither in the file),
        else (start_s, length_s).

    Raises:
        ValueError when frame_window refuses the window, when the timepoint
        has more than one video part (a window is one stretch of one video),
        or when the window holds no whole frame of the video.
    """
    if FRAME_WINDOW_START_S == 0 and FRAME_WINDOW_S == 0:
        return None
    if len(part_details) != 1:
        raise ValueError(
            f"A frame time window works on a single video, and {readable_id} has "
            f"{len(part_details)} parts; nothing was extracted. Set "
            "processing.frame_window_start_s and processing.frame_window_s to 0 "
            "for this timepoint.")
    part = part_details[0]
    video_name = os.path.basename(part["path"])
    window = frame_window(part["duration"], video_name, FRAME_WINDOW_START_S, FRAME_WINDOW_S)
    nb_frames = part["nb_frames"]
    if nb_frames is not None and frames_inside_window(nb_frames, part["duration"], window[1]) < 1:
        raise ValueError(
            f"The frame time window of {_say_seconds(window[1])} s from "
            f"{_say_seconds(window[0])} s on {video_name} holds no whole frame of the "
            f"video ({nb_frames} frames over {_say_seconds(part['duration'])} s); "
            "nothing was extracted. Set processing.frame_window_s longer.")
    return window


def _window_args(window):
    """ffmpeg's input options for a window: ["-ss", start, "-t", length], or
    [] for the whole video. They go before -i, so ffmpeg seeks in the input
    and reads only the window."""
    if window is None:
        return []
    start, length = window
    return ["-ss", FFMPEG_SECONDS_FORMAT.format(start),
            "-t", FFMPEG_SECONDS_FORMAT.format(length)]


def _run_ffmpeg(video_path, out_pattern, rate, start_number, hwaccel_args,
                progress_cb=None, window=None):
    """Run one ffmpeg extraction. With progress_cb set, the wait is a
    timeout loop that calls progress_cb about every
    EXTRACT_PROGRESS_INTERVAL_S seconds while ffmpeg keeps working;
    subprocess.communicate(timeout=...) leaves the child running and keeps
    the partial pipe output, so the loop just retries until ffmpeg exits.
    `window` is None for the whole video or (start_s, length_s), which
    becomes -ss and -t before -i."""
    cmd = (
        ["ffmpeg"] + hwaccel_args + _window_args(window) + [
            "-i", video_path,
            "-vf", f"fps={rate}",
            "-c:v", "tiff",
            "-pix_fmt", "rgb48le",
            "-compression_level", "0",
            "-start_number", str(start_number),
            out_pattern,
        ]
    )
    if progress_cb is None:
        return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    while True:
        try:
            stdout, stderr = proc.communicate(timeout=EXTRACT_PROGRESS_INTERVAL_S)
            return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
        except subprocess.TimeoutExpired:
            try:
                progress_cb()
            except Exception:  # silent-ok: firing the progress callback between ffmpeg polls
                pass


def extract_frames_for_part(video_path, output_dir, frames_for_part, duration_s, codec, start_number=1,
                            window=None, decode_log=None):
    """Extract `frames_for_part` frames from one video (or video part) into
    `output_dir`, named after that video's own base name (frame_output_pattern).
    Tries hardware decode (videos.hwaccel_args) first, falls back to software
    decode on failure. Returns (frames_extracted, extracted_frame_paths).

    `window` is None for the whole video, or (start_s, length_s) from
    window_for_timepoint: ffmpeg then reads only that stretch and the frame
    rate is spread over the window's length instead of the video's.

    `decode_log`, when a list, gets one frame_record.decode_part line for a
    part that wrote frames: the decode path that wrote them (graphics card or
    software), the rate, the window and the ffmpeg version, for the frame
    record of extraction.
    """
    if frames_for_part <= 0:
        raise ValueError(f"frames_for_part must be > 0. Found {frames_for_part}")
    if not duration_s or duration_s <= 0:
        raise ValueError(
            f"Video duration must be > 0 seconds to extract {frames_for_part} frames. "
            f"Found {duration_s} for {video_path}"
        )
    if window is not None and not (len(window) == 2 and window[1] > 0):
        raise ValueError(
            f"The frame time window for {video_path} must be (start, length) with a "
            f"length over 0 seconds. Found {window!r}")

    os.makedirs(output_dir, exist_ok=True)
    existing_files = set(os.listdir(output_dir))

    span_s = duration_s if window is None else window[1]
    rate = frames_for_part / span_s
    out_pattern = frame_output_pattern(video_path, output_dir)

    where = "" if window is None else (
        f" over {_say_seconds(window[1])} s from {_say_seconds(window[0])} s")
    logging.info(f"Extracting {frames_for_part} frames from {video_path}{where} (fps={rate:.6f})")
    print(f"Extracting {frames_for_part} 16-bit TIFF frames from {os.path.basename(video_path)}{where} (fps={rate:.6f})...")

    progress_cb = _extraction_progress(video_path, output_dir, existing_files)
    hw_args = videos.hwaccel_args(codec)
    result = _run_ffmpeg(video_path, out_pattern, rate, start_number, hw_args,
                         progress_cb=progress_cb, window=window)
    graphics_card_failed = False

    if result.returncode != 0:
        graphics_card_failed = bool(hw_args)
        stderr = (result.stderr or b"").decode(errors="replace").strip()
        if room.is_room_failure(stderr):
            # A software retry would meet the same full disk and write more frames into it.
            raise FramesOutOfRoom(video_path, output_dir, stderr)
        logging.warning(f"Hardware-accelerated ffmpeg failed for {video_path}: {stderr[-1000:]}")
        print("Hardware-accelerated extraction failed, retrying with software decoding...")
        result = _run_ffmpeg(video_path, out_pattern, rate, start_number, [],
                             progress_cb=progress_cb, window=window)
        if result.returncode != 0:
            stderr2 = (result.stderr or b"").decode(errors="replace").strip()
            if room.is_room_failure(stderr2):
                raise FramesOutOfRoom(video_path, output_dir, stderr2)
            logging.error(f"Software ffmpeg extraction also failed for {video_path}: {stderr2[-1000:]}")
            print(f"ERROR: ffmpeg failed for {os.path.basename(video_path)}: {stderr2[-1000:]}")
            return 0, []

    extracted_frame_paths = frames_of_part(video_path, output_dir)
    frames_extracted = len(extracted_frame_paths)

    if frames_extracted == 0:
        logging.error(f"No frames were extracted from {video_path}")
        print(f"ERROR: No frames were extracted from {os.path.basename(video_path)}")
    else:
        size_mb = os.path.getsize(extracted_frame_paths[0]) / (1024 * 1024)
        logging.info(f"Extracted {frames_extracted} frames from {video_path}")
        print(f"SUCCESS: Extracted {frames_extracted} 16-bit TIFF frames "
              f"(first frame {size_mb:.2f} MB) to {output_dir}")
        if decode_log is not None:
            decode_log.append(frame_record.decode_part(
                video_path, hwaccel_args=hw_args, graphics_card_failed=graphics_card_failed,
                rate_fps=rate, window=window, start_number=start_number, frames=frames_extracted,
                ffmpeg_stderr=(result.stderr or b"").decode(errors="replace")))

    return frames_extracted, extracted_frame_paths


def write_frame_record(readable_id, frames_dir, decode_log):
    """Write frames/<readable id>.frame_record.json for a timepoint's frames.

    Parameters:
        readable_id: the timepoint, which is also the frame folder's name.
        frames_dir: the timepoint's frame folder, frames/<readable id>.
        decode_log: the decode lines extract_frames_for_part collected.

    Returns the record's path, or None when no record was written. A record
    that cannot be written never fails the extraction: the frames are the
    work, and the record can be written later by the command the WARNING
    names. When this run drew frames (decode_log is not empty) and a record
    of other frames is already there (a rewind before step 0 left it, or the
    frames were drawn again), that record is set aside beside itself as
    <readable id>.frame_record.superseded-<YYYYMMDD-HHMMSS>.json, a line
    names it, and the new record is written.
    """
    try:
        result = frame_record.write_record(frames_dir, readable_id, writer=frame_record.WRITER_STEP0,
                                           apply=True, decode_parts=decode_log, supersede=bool(decode_log))
    except Exception as exc:
        logging.warning(
            f"No frame record was written for {readable_id}: {exc} The frames are kept as they "
            f"are; write the record later with: {frame_record.backfill_command(frames_dir, readable_id)}")
        return None
    if result.superseded is not None:
        logging.info(f"The frame record of {readable_id} listed other frames than step 0 just drew; it was "
                     f"set aside as {result.superseded.name} beside the new one.")
    logging.info(f"Frame record of {readable_id} {result.action}: {result.path} "
                 f"({result.frames} frames, {result.seconds:.1f} s)")
    return result.path


def process_timepoint(readable_id, video_paths, row=None, tcrmp=True):
    """Process one timepoint (one or more video parts sharing a single
    readable id). Identity is logged - to status.csv, the registry (no-op
    when not TCRMP), and the console - before any ffmpeg call. Already-
    extracted timepoints (Step 0 complete == True in status.csv) are skipped
    before identity is re-logged, so a rerun over a shared processing folder
    only touches timepoints that still need frames.
    """
    output_dir_final = os.path.join(DIRECTORIES["frames"], readable_id)

    initialize_tracking(readable_id)

    status = get_transect_status(readable_id)
    if status.get("Step 0 complete", "False") == "True":
        logging.info(f"{readable_id} already has frames extracted, skipping...")
        return readable_id, True

    try:
        start_time = datetime.datetime.now()

        if tcrmp:
            original_videos, _ = identity_for(row=row, tcrmp=True)
        else:
            original_videos, _ = identity_for(video_path=video_paths[0], tcrmp=False)

        # Identity first: tracking + registry writes happen before we even
        # probe the video, so identity is on record whether or not the
        # probe/extraction that follows succeeds.
        update_tracking(readable_id, {
            "original_videos": original_videos,
            "readable_id": readable_id,
            "Status": "Extracting frames",
        })
        registry_client.stage(readable_id, 0, "extracting")
        # The atlas tails whatever console_log holds; pointing it at this
        # step's own log file makes the extraction output visible while it
        # runs (step 1 repoints the cell at its own log when it starts).
        registry_client.update(readable_id, console_log=step_log_path("step0"))

        first_path = video_paths[0]
        probe_info = _probe_recording(readable_id, first_path)

        width, height = probe_info.get("width"), probe_info.get("height")
        codec = probe_info.get("codec")
        duration = probe_info.get("duration_s")
        duration_str = f"{duration:.1f}" if duration is not None else "unknown"
        identity_line = (
            f"Timepoint {readable_id} from {os.path.basename(first_path)} "
            f"({width}x{height} {codec} {duration_str} s)"
        )
        logging.info(identity_line)
        print(identity_line)

        # Probe every part (the common case is a single part; the
        # allocation-by-duration split below only matters if more than one
        # part ever reaches this step - see module docstring).
        part_details = []
        total_duration = 0.0
        for path in video_paths:
            info = probe_info if path == first_path else _probe_recording(readable_id, path)
            part_duration = info.get("duration_s") or 0.0
            total_duration += part_duration
            part_details.append({
                "path": path,
                "duration": part_duration,
                "codec": info.get("codec"),
                "nb_frames": info.get("nb_frames"),
            })

        if FRAMES_PER_TRANSECT <= 0:
            logging.info(f"FRAMES_PER_TRANSECT is {FRAMES_PER_TRANSECT}. No frames extracted for {readable_id}.")
            os.makedirs(output_dir_final, exist_ok=True)
            end_time = datetime.datetime.now()
            nb_frames_values = [p["nb_frames"] for p in part_details if p["nb_frames"] is not None]
            update_tracking(readable_id, {
                "Status": "No frames requested",
                "Step 0 complete": "True",
                "Video Length (s)": f"{total_duration:.2f}",
                "Total Video Frames": str(sum(nb_frames_values)) if nb_frames_values else "",
                "Frames Extracted": "0",
                "Video Source": original_videos,
                "Extraction Timestamp": end_time.strftime("%Y-%m-%d %H:%M:%S"),
                "Step 0 start time": start_time.strftime("%Y-%m-%d %H:%M:%S"),
                "Step 0 end time": end_time.strftime("%Y-%m-%d %H:%M:%S"),
                "Step 0 processing time (s)": str((end_time - start_time).total_seconds()),
                "Frames directory": output_dir_final,
                "Notes": f"FRAMES_PER_TRANSECT set to {FRAMES_PER_TRANSECT}. No frames extracted.",
            })
            record_step0_facts(readable_id, start_time, end_time, 0)
            return readable_id, True

        if total_duration <= 0:
            raise ValueError(
                f"Total video duration for {readable_id} is zero or negative "
                f"({total_duration:.2f}s). Cannot extract frames."
            )

        # Refused here, before the frames folder is made, so a window that
        # cannot be used leaves nothing behind.
        window = window_for_timepoint(readable_id, part_details)

        os.makedirs(output_dir_final, exist_ok=True)
        global_start_number = 1
        cumulative_frames_extracted = 0
        multi_part = len(part_details) > 1
        decode_log = []

        for part in part_details:
            frames_for_part = (
                round(FRAMES_PER_TRANSECT * (part["duration"] / total_duration))
                if multi_part else FRAMES_PER_TRANSECT
            )
            if frames_for_part <= 0:
                logging.info(f"Skipping {part['path']}: 0 frames allocated by duration proportion.")
                continue

            frames_available = part["nb_frames"]
            held_by = "the source video reports only"
            if window is not None and frames_available is not None:
                frames_available = frames_inside_window(frames_available, part["duration"], window[1])
                held_by = "its frame time window holds only"
            clamped_frames_for_part = effective_frame_count(frames_for_part, frames_available)
            if clamped_frames_for_part < frames_for_part:
                logging.warning(
                    f"{readable_id}: requested {frames_for_part} frames from "
                    f"{os.path.basename(part['path'])} but {held_by} "
                    f"{frames_available} frames; ffmpeg would "
                    "duplicate frames to reach the requested count. Clamping "
                    f"extraction to {clamped_frames_for_part} frames."
                )
                frames_for_part = clamped_frames_for_part

            num_extracted, _ = extract_frames_for_part(
                part["path"], output_dir_final, frames_for_part,
                part["duration"], part["codec"], start_number=global_start_number,
                window=window, decode_log=decode_log,
            )
            if num_extracted > 0:
                global_start_number += num_extracted
            cumulative_frames_extracted += num_extracted

        # After the last part and before the timepoint is marked extracted, so
        # step 1 never starts on frames without their record.
        write_frame_record(readable_id, output_dir_final, decode_log)

        end_time = datetime.datetime.now()
        processing_time = (end_time - start_time).total_seconds()
        nb_frames_values = [p["nb_frames"] for p in part_details if p["nb_frames"] is not None]

        update_tracking(readable_id, {
            "Status": "Frames extracted",
            "Step 0 complete": "True",
            "Video Length (s)": f"{total_duration:.2f}",
            "Total Video Frames": str(sum(nb_frames_values)) if nb_frames_values else "",
            "Frames Extracted": str(cumulative_frames_extracted),
            "Video Source": original_videos,
            "Extraction Timestamp": end_time.strftime("%Y-%m-%d %H:%M:%S"),
            "Step 0 start time": start_time.strftime("%Y-%m-%d %H:%M:%S"),
            "Step 0 end time": end_time.strftime("%Y-%m-%d %H:%M:%S"),
            "Step 0 processing time (s)": f"{processing_time:.2f}",
            "Frames directory": output_dir_final,
            "Notes": f"Extracted {cumulative_frames_extracted} frames from "
                     + ("" if window is None else
                        f"a {_say_seconds(window[1])} s window from {_say_seconds(window[0])} s of ")
                     + f"{total_duration:.2f}s of video across {len(part_details)} part(s).",
        })

        manifest.append_event(PROJECT_NAME, readable_id, "frames", "created",
                               output_dir_final,
                               details=f"{cumulative_frames_extracted} frames from {original_videos}")

        # Registry facts, only where the registry doesn't already have them
        # (no-op when not TCRMP - registry_client.row()/update() return None).
        existing_row = registry_client.row(readable_id) or {}
        registry_fields = {}
        if not existing_row.get("video_size_gb"):
            try:
                size_gb = sum(os.path.getsize(p["path"]) for p in part_details) / 1e9
                registry_fields["video_size_gb"] = round(size_gb, 3)
            except OSError:
                pass
        if not existing_row.get("video_duration_s") and total_duration:
            registry_fields["video_duration_s"] = round(total_duration, 1)
        if not existing_row.get("video_format"):
            container = (probe_info.get("container") or "").split(",")[0]
            registry_fields["video_format"] = f"{container}/{codec}" if codec else container
        if registry_fields:
            registry_client.update(readable_id, **registry_fields)
        record_step0_facts(readable_id, start_time, end_time, cumulative_frames_extracted)

        logging.info(
            f"Successfully extracted {cumulative_frames_extracted} frames for {readable_id} "
            f"(total duration: {total_duration:.2f}s) in {processing_time:.1f} seconds. "
            f"Frames saved to {output_dir_final}"
        )
        return readable_id, True

    except Exception as e:
        # Step 0's writers, ffmpeg and Python, name a full disk every time (room.py), so the words decide here;
        # step 1 also pauses a failure under the floor, because Metashape's words are not known for every write.
        if room.is_room_failure(e):
            pause_for_room(f"in the extraction of {readable_id}", e, readable_id)
        error_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        error_msg = f"Error processing timepoint {readable_id}: {str(e)}"
        logging.error(error_msg, exc_info=True)

        update_tracking(readable_id, {
            "Status": "Error in frame extraction",
            "Step 0 complete": "False",
            "Step 0 error time": error_time,
            "Notes": f"Error: {str(e)}"
        })
        # The registry already says stage="extracting" from the top of this
        # function. Left there, the atlas counts this row as a live run for
        # ever. Writing the failure closes it out; a no-op outside TCRMP mode.
        if isinstance(e, RecordingMissing):
            registry_failure(readable_id, f"step 0 could not start: {refusal_reason(e)}")
        else:
            registry_failure(readable_id, f"step 0 failed: {str(e)}")
        return readable_id, False


def _tcrmp_work_items():
    """The registry rows this processing folder is responsible for, split into
    the ones that can be worked and the ones that cannot.

    Returns:
        (items, refused). `items` is [(readable_id, [video_path], row)] for
        every row whose identity resolves, including a row that names a single
        part-numbered file: a lone part is the whole recording (Lauren,
        2026-09-11), so the row is worked, and the part number goes to this
        step's log as a WARNING and to the console as a NOTE line so the fact
        is never lost. `refused` is [(readable_id, reason)] for every row whose
        identity does not resolve: a row still holding several video parts
        joined by ";" that were never merged.

    Rows are queried fresh from the registry every run, so a later sibling
    timepoint (same site and transect, added after this folder was first
    created) is picked up on a rerun.

    A refused row is returned, not dropped. Until 2026-09-08 it was skipped
    with `continue`, which took it out of the run's own denominator: a run
    given four timepoints, one of them unmerged, extracted three, reported
    "3/3", exited zero, and the Carousel moved on. Everything downstream had
    to believe it, because nothing anywhere counted the fourth.
    """
    rows = registry_client.rows_for() or []
    project_dir = os.path.abspath(DIRECTORIES["base"])

    items, refused = [], []
    for row in rows:
        location = os.path.abspath(row.get("processing_location") or "")
        if location != project_dir:
            continue
        try:
            original_videos, readable_id = identity_for(row=row, tcrmp=True)
        except ValueError as e:
            logging.error(str(e))
            print(f"ERROR: {e}")
            refused.append((row.get("readable_id") or "", refusal_reason(e)))
            continue
        if names_a_single_part(original_videos):
            note = lone_part_note(original_videos, readable_id)
            logging.warning(note)
            print(f"NOTE: {note}")
        video_path = os.path.join(row.get("video_location") or "", original_videos)
        items.append((readable_id, [video_path], row))
    return items, refused


def _non_tcrmp_work_items():
    """(readable_id, [video_path, ...], None) for every video group under
    processing.video_input_dir. id = file stem, no multi-part merging
    (videos.group_parts(tcrmp=False))."""
    video_input_dir = PARAMS.get("processing", {}).get("video_input_dir")
    if not video_input_dir:
        logging.error("processing.video_input_dir is not set in analysis_params.yaml; nothing to extract.")
        return []
    if not os.path.isdir(video_input_dir):
        logging.error(f"processing.video_input_dir does not exist: {video_input_dir}")
        return []

    names = videos.list_videos(video_input_dir)
    if not names:
        logging.error(f"No video files found in {video_input_dir}")
        return []

    groups = videos.group_parts(names, tcrmp=False)
    return [
        (readable_id, [os.path.join(video_input_dir, n) for n in group_names], None)
        for readable_id, group_names in groups.items()
    ]


def main():
    """Extract frames for every pending timepoint: registry rows sharing this
    processing folder (TCRMP) or videos under processing.video_input_dir
    (non-TCRMP)."""
    tcrmp = bool(PARAMS.get("processing", {}).get("tcrmp", False))
    registry_client.configure(PARAMS)

    if tcrmp:
        work_items, refused = _tcrmp_work_items()
    else:
        work_items, refused = _non_tcrmp_work_items(), []

    if not work_items and not refused:
        # Never blame the videos without first checking whether the registry
        # could be read at all. On 2026-09-06 the registry library would not
        # import on this module's Python 3.9 environment, every row went
        # invisible, and the run reported missing videos while all of them sat
        # on the disk. The reason comes first because it is the actual fault.
        reason = registry_client.unavailable_reason() if tcrmp else None
        if reason:
            logging.error("%s No timepoint could be read, so there is nothing to extract. "
                          "The videos themselves were not checked.", reason)
            print(f"ERROR: {reason}")
            print("ERROR: no registry rows could be read, so no timepoint was processed. "
                  "This is not a missing video.")
            sys.exit(1)
        where = ("this processing folder's registry rows" if tcrmp
                 else PARAMS.get("processing", {}).get("video_input_dir") or "the video input folder")
        logging.error("No videos to extract frames from (looked in %s).", where)
        print(f"ERROR: no videos to extract frames from in {where}; nothing was done.")
        sys.exit(1)

    total = len(work_items) + len(refused)
    logging.info(f"Found {total} timepoint(s) to potentially process.")

    results = []
    # Refused rows are counted and closed out first, so the registry stops
    # showing them as live and the run's own total matches what it was given.
    for readable_id, reason in refused:
        if readable_id:
            registry_failure(readable_id, f"step 0 could not start: {reason}")
        results.append((readable_id or "(row with no readable id)", False))

    for idx, (readable_id, video_paths, row) in enumerate(work_items, start=len(refused) + 1):
        # Pause boundary: the previous timepoint's frames are fully extracted
        # and its tracking row updated. Stop here before starting the next.
        checkpoint_pause(f"before timepoint {readable_id}")
        pause_if_short(f"before the extraction of {readable_id}", readable_id)

        logging.info(f"Processing timepoint {idx}/{total}: {readable_id} "
                     f"with {len(video_paths)} part(s)")
        processed_id, success = process_timepoint(readable_id, video_paths, row=row, tcrmp=tcrmp)
        results.append((processed_id, success))

    successful = sum(1 for _, success in results if success)
    logging.info(f"Frame extraction run complete. Successfully processed {successful}/{total} timepoint(s).")

    # Exit code is the only signal run_phase1 (and the VICARIUS runner behind
    # it) reads. Extracting nothing that was queued is a failed run; a partial
    # run is reported and still succeeds, because the timepoints that did
    # extract are real work step 1 can pick up.
    failed = [readable_id for readable_id, success in results if not success]
    if successful == 0:
        logging.error(
            f"Frame extraction failed for every timepoint: {', '.join(failed)}"
        )
        print(f"ERROR: frame extraction failed for all {total} timepoint(s).")
        sys.exit(1)
    if failed:
        logging.warning(f"Failed to process the following timepoint(s): {', '.join(failed)}")
        print(f"WARNING: {len(failed)} of {total} timepoint(s) failed: {', '.join(failed)}")


def run_main():
    """main(), with a write out of room anywhere in step 0 paused for room (exit 42), never a failed exit.

    The extraction and the build pause for room themselves; this catches a room error raised anywhere else,
    such as a status.csv write, so the driver reads a pause and Resume carries on. Any other failure is
    raised as it was.
    """
    try:
        main()
    except Exception as exc:
        if room.is_room_failure(exc):
            pause_for_room("in step 0", exc)
        raise


if __name__ == "__main__":
    run_main()

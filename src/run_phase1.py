#!/usr/bin/env python3
"""
run_phase1.py - Interactive CLI runner for 3D Phase 1 processing.

Two modes:

  TCRMP (default, --tcrmp): rows come from the shared TCRMP 3D registry
  (vicarius/_METADATA/3d), selected by --ids / --site+--transect / or, with
  none of those given, every pending timepoint. Each timepoint's processing
  folder lives as a SIBLING of its video's folder (never inside it; the
  video is never copied, never symlinked); all timepoints of the same
  site+transect share one folder and one growing psx, so the folder is
  only created once (beside the video folder of whichever timepoint is
  processed first) and every later timepoint reuses it.

  Plain (--no-tcrmp): the original --input/--project pair, minus copying.
  Video input is read in place from --input; frame-folder input is
  symlinked (read-only) into the project's frames/ directory. Non-TCRMP ids
  are the original file name without extension - no multi-part merging, no
  naming-pattern validation.

Parameter overrides arrive as repeatable `--param dotted.path=value` and are
written into the project's analysis_params.yaml before step 0 runs (TCRMP:
right after the processing folder is prepared; plain: right after project
setup). That is how the VICARIUS UI form reaches a TCRMP run, whose
processing folder does not exist yet at launch time.

Usage:
    python src/run_phase1.py                          # TCRMP, every pending timepoint
    python src/run_phase1.py --site MRS --transect T1  # TCRMP, one site/transect
    python src/run_phase1.py --param processing.frames_per_transect=300
    python src/run_phase1.py --no-tcrmp --input /path/to/input --project /path/to/project
"""

import argparse
import fcntl
import importlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import yaml

import both_cards
import continuation
import step0_naming
import damaged_files
import gap_fill
import gpu_claim
import reference_seasons
import registry_client
import status_rows
import time_point_result
import videos as videos_mod

# ---------------------------------------------------------------------------
# VICARIUS logging integration
# ---------------------------------------------------------------------------
VICARIUS_ROOT = os.environ.get("VICARIUS_ROOT", "/mnt/rip/vicarius_drive/vicarius")
sys.path.insert(0, os.path.join(VICARIUS_ROOT, "_logging", "src"))
try:
    from vicarius_log import get_log

    VICARIUS_LOGGING = True
except ImportError as exc:
    VICARIUS_LOGGING = False
    logging.warning(
        f"VICARIUS platform logging unavailable (could not import vicarius_log "
        f"from {VICARIUS_ROOT}/_logging/src): {exc}. Run events will not be "
        f"recorded to the platform log."
    )

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
SRC_DIR = Path(__file__).resolve().parent  # github_repo/src/
GITHUB_REPO_DIR = SRC_DIR.parent  # github_repo/
MODULE_DIR = GITHUB_REPO_DIR.parent  # modules/<module_name>/
MODULE_NAME = os.path.basename(MODULE_DIR)  # e.g. "3D_phase_1"; used for provenance/logging
TEMPLATE_PARAMS = GITHUB_REPO_DIR / "analysis_params.yaml"

# The edit bench: where the manual edit module keeps hand-edited copies. A
# new timepoint is never appended into a sibling's folder there (spec D
# section 5.4). The old bench is the manual edit settings' edit_bench_default,
# else <defaults.workbench_root>/editbench from the driver's nas.yaml, else
# the manual edit module's own documented fallback. Since 2026-12-25 a job
# on the new places works in its own job folder under
# <local processing>/manual_edit, which only the 3D path library (layout3d,
# reading places3d.json) names, so the hold asks it too (edit_bench_check).
MANUAL_EDIT_SETTINGS = ("manual_edit", "settings.json")
EDIT_BENCH_SETTING = "edit_bench_default"
EDIT_BENCH_FOLDER = "editbench"
DRIVER_NAS_YAML = Path(VICARIUS_ROOT) / "modules" / "driver" / "github_repo" / "config" / "nas.yaml"
FALLBACK_EDIT_BENCH = "/mnt/rip/driver_staging/editbench"
MANUAL_EDIT_STAGE = "manual_edit"   # layout3d.LOCAL_STAGES: the parent of every job bench
ON_EDIT_BENCH = "sits on the edit bench"
BENCH_NOT_PLAIN = ("has the processing location {path}, which holds a '.' or '..' part, so VICARIUS cannot tell "
                   "whether it sits on an edit bench")
BENCH_PATH_UNREADABLE = ("has the processing location {path}, which the 3D path library cannot read as a "
                         "path ({reason}), so VICARIUS cannot tell whether it sits on an edit bench")
BENCH_LIBRARY_UNREADABLE = ("Voyager 1 cannot tell which folders are edit benches, because the 3D path library "
                            "or its places settings could not be read ({reason}), so nothing was selected; fix "
                            "the places settings file and start again.")
# A processing location longer than this is shortened in a hold sentence.
LOCATION_SHOWN_MAX = 300
# Manual edit statuses a sibling may hold without holding the transect: the
# registry's MANUAL_EDIT_VOYAGER1_ELIGIBLE, copied because this runner reads
# the registry only through registry_client (a test pins the two equal).
SIBLING_FREE_STATUSES = ("", "awaiting")
# A hand-edited status longer than this is shortened in a hold sentence.
SIBLING_STATUS_SHOWN_MAX = 40
SHORTENED_MARK = "..."
VOYAGER2_SECTION = "voyager2"
RESERVED_BY_KEY = "reserved_by"
# The parameter file header line naming when that parameter version was saved.
PARAMS_SAVED_AT_KEY = "saved_at"
PARAMS_SAVED_AT_NONE = "none (the parameter file carries no saved_at header)"

# The manual edit checklist is one file with two readers: the manual edit
# module's checklist popout and this runner's console print. The reader
# (manualedit.checklist) lives in the manual edit module's clone.
MANUAL_EDIT_REPO = Path(VICARIUS_ROOT) / "modules" / "manual_edit" / "github_repo"
CHECKLIST_PATH = GITHUB_REPO_DIR / "manual_edit_checklist.yaml"

# Run identity flags (--run-id, --params-version, --params-file), validated
# at entry so a bad value is refused by the parser and never reaches a
# processing folder. The run id grammar matches the Carousel's (letters,
# digits, _ + -) plus the dot the voyagerparams custom set names allow; a
# params version is a voyagerparams ref such as v1.2.0, branches/<slug>/v1.2.0
# or custom/<run_id>, so it also allows a slash.
RUN_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]*")
RUN_ID_MAX_CHARS = 128
PARAMS_VERSION_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./+-]*")
PARAMS_VERSION_MAX_CHARS = 128
PARAMS_FILE_MAX_BYTES = 16 * 1024 * 1024

# Metashape detection paths (ordered)
METASHAPE_SEARCH_PATHS = [
    "/home/bizon/applications/metashape-pro_2_2_2_amd64/metashape-pro/metashape",
]

# Cooperative-pause contract. A step (step0/step1) that sees the pause sentinel
# exits with this code; we translate that into a PipelinePaused so main() can
# stop the pipeline gracefully and propagate PAUSE_EXIT_CODE to the VICARIUS
# runner (which records the run as "paused", not "failed"). Re-running resumes
# - already-extracted/reconstructed timepoints are skipped by step0/step1.
PAUSE_EXIT_CODE = 42


class PipelinePaused(Exception):
    """Raised when a step exits because a pause was requested."""


class StepFailed(RuntimeError):
    """A step ended with a non-zero exit code other than the pause code; returncode carries it."""

    def __init__(self, message: str, returncode: int):
        super().__init__(message)
        self.returncode = returncode


IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".tiff", ".tif", ".png"}

# The selection's reason for a row step 1 already finished; its result is judged on the evidence.
ALREADY_BUILT = "Step 1 already finished it in an earlier run"
# What step 1's process receives beside the launcher's own environment: the run's facts for the
# result files it writes (time_point_result.CONTEXT_ENV). Set once per run by _result_context.
_RESULT_ENV = {}
# A continuation (src/continuation.py) adds one missing time point to a project whose other time points
# are built. A refused one exits with this code, one sentence said, before Metashape starts; the hold is
# the registry facts section CONTINUATION_SECTION; step 1 gets the continuation through _CONTINUATION_ENV.
CONTINUATION_SECTION = continuation.HOLD_SECTION
CONTINUATION_REFUSED_EXIT = 2
# The parser's group of the flags a continuation takes; module.yaml declares each of them for the runner as a
# hidden parameter (tests/test_cli_contract.py), and only a run the driver started may use them.
CONTINUATION_GROUP = "continuation (sent only by the driver)"
DEFAULT_MAX_CHUNKS_PER_PSX = 4
_CONTINUATION_ENV = {}
RUN_RECORD = "analysis_params.yaml"

# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def banner(text: str) -> None:
    """Print a section banner."""
    print()
    print("=" * 60)
    print(f"  {text}")
    print("=" * 60)


def _interactive() -> bool:
    """True when a terminal is attached to stdin, so a console prompt would
    get an answer or wait for one. False for a piped stdin, a cron job, or a
    subprocess with stdin redirected from /dev/null, where input() would
    raise EOFError instead of waiting.

    A run started from the VICARIUS desktop or by the driver also runs under
    a terminal, one nobody types on, so this is True there too. What keeps
    such a run from waiting is the flags the desktop always sends (--yes,
    --skip-vim, and --purpose): every input() call in this module is closed
    by one of them (tests/test_start_never_waits.py).
    """
    try:
        return sys.stdin.isatty()
    except Exception:  # silent-ok: stdin.isatty() on a closed or exotic stdin; False is the answer and logging is not up yet
        return False


DEFAULT_PURPOSE = "3D Phase 1 processing"


def resolve_purpose(args, default: str = DEFAULT_PURPOSE) -> str:
    """Resolve the run purpose (Commandment VI) without ever calling input()
    when this process cannot safely wait on one.

    --purpose (the VICARIUS UI form field) always wins. Otherwise, under
    --yes or a non-interactive stdin, fall back to `default` instead of
    prompting - a launch with neither a purpose nor a keyboard behind it must
    still complete, not die with EOFError. Only prompts when a human is
    actually at the keyboard and did not pass --yes.
    """
    if getattr(args, "purpose", None):
        purpose = args.purpose.strip()
        print(f"  Purpose (from --purpose): {purpose}")
        return purpose or default

    if getattr(args, "yes", False) or not _interactive():
        print(f"  Purpose (default, no prompt under --yes/non-interactive stdin): {default}")
        return default

    purpose = input("  Why are you running this? ").strip()
    return purpose or default


def _confirm_proceed(args) -> None:
    """Gate the SUMMARY confirmation the same way every prompt in this module
    is gated: --yes proceeds outright; with neither --yes nor an interactive
    stdin, abort with a clear message instead of calling input() and dying
    with EOFError. Only prompts when a human is actually at the keyboard.
    """
    if args.yes:
        print("  Proceeding (--yes).")
        return
    if not _interactive():
        print(
            "  Aborted: no --yes and stdin is not a terminal, so the SUMMARY "
            "confirmation cannot be prompted. Pass --yes to run hands-free."
        )
        sys.exit(1)
    confirm = input("  Proceed? (y/n): ").strip().lower()
    if confirm != "y":
        print("Aborted.")
        sys.exit(0)


# The shared vicarius/_METADATA/3d modules this runner imports itself: the
# naming rules, the registry for its clock, and the path library for the
# edit benches of the places settings. Every registry write still goes
# through registry_client.
SHARED_LIBRARY_MODULES = ("naming3d", "registry", "layout3d")


def _shared_library(name: str):
    """Lazy import of one module of the shared vicarius/_METADATA/3d library
    (same sys.path convention already used by registry_client.py and
    videos.py).

    Parameters:
        name: one of SHARED_LIBRARY_MODULES.

    Returns:
        The imported module.

    Raises:
        ValueError: when `name` is not one of SHARED_LIBRARY_MODULES.
    """
    if name not in SHARED_LIBRARY_MODULES:
        raise ValueError(
            f"run_phase1 imports only {', '.join(SHARED_LIBRARY_MODULES)} from the shared 3D "
            f"library, not {name!r}")
    root = os.environ.get("VICARIUS_ROOT", "/mnt/rip/vicarius_drive/vicarius")
    lib_dir = os.path.join(root, "_METADATA", "3d")
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    return importlib.import_module(name)


def _naming3d():
    """The shared naming rules (naming3d)."""
    return _shared_library("naming3d")


# ---------------------------------------------------------------------------
# Section-aware analysis_params.yaml editing
# ---------------------------------------------------------------------------
# A targeted text edit, not a YAML load/dump round trip, so the comments in
# the human-editable file (the one `open_params_for_editing` hands the user in
# vim) survive untouched, along with key order and every key nobody asked to
# change. Every lookup is scoped to the block its parent key opens, so
# processing.metashape.defaults.smooth_strength and
# processing.step1_products.smooth_strength are different keys and setting one
# never touches the other.

_NUMBER_RE = re.compile(r"^-?\d+(\.\d+)?([eE][+-]?\d+)?$")


def yaml_scalar(value) -> str:
    """The YAML literal for a value that arrived as a command-line string.

    true/false and plain numbers are written bare, so config.py reads them
    back as booleans and numbers rather than strings. Everything else is
    JSON-quoted, so a path with a space, a colon or a "#" cannot break the
    file it is written into.
    """
    text = str(value).strip()
    if text.lower() in ("true", "false"):
        return text.lower()
    if _NUMBER_RE.match(text):
        return text
    return json.dumps(text)


def _significant(line: str) -> bool:
    """False for a blank line or a whole-line comment: either can sit at any
    indent, so neither may be mistaken for a key when bounding a block."""
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#")


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _split_trailing_comment(value_text: str):
    """(value, comment) for the text after "key:" on one line. A "#" inside a
    quoted scalar is part of the value, not the start of a comment."""
    quote = None
    for i, ch in enumerate(value_text):
        if quote:
            if ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch
            continue
        if ch == "#" and (i == 0 or value_text[i - 1] in " \t"):
            return value_text[:i], value_text[i:]
    return value_text, ""


def _find_key(lines, start: int, end: int, key: str):
    """(index, indent) of the line opening `key` at the top level of the block
    spanning [start, end), or (None, None). The block's top level is its
    shallowest significant indent, so a nested key of the same name deeper in
    the block is never matched."""
    base = None
    for i in range(start, end):
        if not _significant(lines[i]):
            continue
        indent = _indent_of(lines[i])
        if base is None or indent < base:
            base = indent
    if base is None:
        return None, None
    opener = re.compile(rf"^\s*{re.escape(key)}\s*:(\s|$)")
    for i in range(start, end):
        if not _significant(lines[i]):
            continue
        if _indent_of(lines[i]) != base:
            continue
        if opener.match(lines[i]):
            return i, base
    return None, None


def _block_end(lines, key_index: int, indent: int, end: int) -> int:
    """End (exclusive) of the block the key at `key_index` owns."""
    for i in range(key_index + 1, end):
        if not _significant(lines[i]):
            continue
        if _indent_of(lines[i]) <= indent:
            return i
    return end


def set_yaml_path(text: str, dotted_path: str, value: str) -> str:
    """Return `text` with `dotted_path` set to `value`.

    `value` must already be a valid YAML scalar (see yaml_scalar). A key that
    is missing is created, together with any missing parents, at the top of
    its parent's block; a key that exists has its value replaced in place,
    keeping its trailing comment.
    """
    lines = text.split("\n")
    parts = [p for p in dotted_path.split(".") if p]
    if not parts:
        raise ValueError(f"empty parameter path: {dotted_path!r}")

    start, end, parent_indent = 0, len(lines), -1
    for depth, key in enumerate(parts):
        index, key_indent = _find_key(lines, start, end, key)

        if index is None:
            child_indent = parent_indent + 2 if parent_indent >= 0 else 0
            created = []
            indent = child_indent
            for missing in parts[depth:-1]:
                created.append(" " * indent + missing + ":")
                indent += 2
            created.append(" " * indent + parts[-1] + ": " + value)
            if parent_indent < 0:
                # A missing top-level section goes at the end of the document,
                # after the sections that are already there.
                while lines and not lines[-1].strip():
                    lines.pop()
                lines.extend([""] + created + [""])
            else:
                lines[start:start] = created
            return "\n".join(lines)

        if depth == len(parts) - 1:
            head, _, tail = lines[index].partition(":")
            _, comment = _split_trailing_comment(tail)
            replaced = f"{' ' * key_indent}{key}: {value}"
            if comment.strip():
                replaced += " " + comment.strip()
            lines[index] = replaced
            return "\n".join(lines)

        parent_indent = key_indent
        start = index + 1
        end = _block_end(lines, index, key_indent, end)

    return "\n".join(lines)


def set_params_path(params_path: Path, dotted_path: str, value: str) -> None:
    """Apply set_yaml_path to a project's analysis_params.yaml on disk."""
    params_path.write_text(set_yaml_path(params_path.read_text(), dotted_path, value))


def parse_param_pairs(pairs):
    """[(dotted_path, yaml scalar)] from repeatable --param dotted.path=value."""
    parsed = []
    for pair in pairs or []:
        if "=" not in pair:
            raise ValueError(f"--param must be dotted.path=value, got: {pair!r}")
        key, _, raw = pair.partition("=")
        key = key.strip()
        if not key:
            raise ValueError(f"--param has an empty key: {pair!r}")
        parsed.append((key, yaml_scalar(raw)))
    return parsed


def apply_param_overrides(project_dir: Path, pairs) -> None:
    """Write every --param override into this project's analysis_params.yaml.

    This is how the VICARIUS UI form reaches a TCRMP run: the processing
    folder is minted mid-run from the module template, so the runner cannot
    edit a file that does not exist yet at launch and sends the values on the
    command line instead.
    """
    if not pairs:
        return
    params_path = Path(project_dir) / "analysis_params.yaml"
    for dotted_path, value in pairs:
        set_params_path(params_path, dotted_path, value)
        print(f"    Set {dotted_path}: {value} in {params_path.name}")


def _set_force_rerun(project_dir: Path, on: bool) -> None:
    """Record whether step 1 is running under --force, in the one file step 1
    reads. step1's stale-chunk swap consults it before removing a chunk from a
    timepoint the registry records as manually edited, so the operator's
    straightening and cropping is only rebuilt when the rebuild was asked for.
    Set right before step 1 launches and cleared right after, so the flag can
    never outlive the run that set it.
    """
    params_path = Path(project_dir) / "analysis_params.yaml"
    if not params_path.exists():
        return
    set_params_path(params_path, "processing.force_rerun", "true" if on else "false")


# ---------------------------------------------------------------------------
# Run identity flags: --run-id, --params-version, --params-file
# ---------------------------------------------------------------------------


def _validate_token(value, flag: str, pattern, max_chars: int, allowed: str):
    """Shared check for --run-id and --params-version: None stays None; a
    string must be non-blank, at most `max_chars` long, and match `pattern`
    in full, surrounding whitespace included (a trailing newline is a sign
    of a malformed launch, not something to trim). `allowed` names the
    punctuation the pattern accepts, for the error message. Raises TypeError
    for a non-string and ValueError (naming the flag) for anything else."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"{flag} must be a string, got {type(value).__name__}")
    if not value.strip():
        raise ValueError(f"{flag} is blank")
    if len(value) > max_chars:
        raise ValueError(f"{flag} is longer than {max_chars} characters")
    if not pattern.fullmatch(value):
        raise ValueError(
            f"{flag} must start with a letter or digit and hold only letters, "
            f"digits and {allowed}; got {value!r}"
        )
    return value


def validate_run_id(value):
    """The run id written as a voyager1 fact (for example
    TCRMP_3sep26_LO_MRS3_23ann-25pbl), or None when the flag was not given.
    Raises ValueError naming --run-id for a blank, over-long or ill-formed id."""
    return _validate_token(value, "--run-id", RUN_ID_PATTERN, RUN_ID_MAX_CHARS,
                           "the characters _ . + -")


def validate_params_version(value):
    """The voyagerparams version ref written as a voyager1 fact (for example
    v1.2.0 or branches/coral/v1.2.0), or None when the flag was not given.
    Raises ValueError naming --params-version for a blank, over-long or
    ill-formed ref."""
    return _validate_token(value, "--params-version", PARAMS_VERSION_PATTERN,
                           PARAMS_VERSION_MAX_CHARS, "the characters _ . / + -")


def _read_params_file_text(path: Path) -> str:
    """The text of a candidate parameter file, refused (ValueError naming
    --params-file) when it is missing, a directory, empty, over the size cap,
    unreadable, or not UTF-8."""
    if not path.exists():
        raise ValueError(f"--params-file {path} does not exist")
    if path.is_dir():
        raise ValueError(f"--params-file {path} is a directory, not a YAML file")
    if not path.is_file():
        raise ValueError(f"--params-file {path} is not a regular file")
    size = path.stat().st_size
    if size == 0:
        raise ValueError(f"--params-file {path} is empty")
    if size > PARAMS_FILE_MAX_BYTES:
        raise ValueError(
            f"--params-file {path} is larger than {PARAMS_FILE_MAX_BYTES} bytes "
            f"({size} bytes); a parameter file is a few kilobytes"
        )
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"--params-file {path} is not UTF-8 text: {exc}") from exc
    except OSError as exc:
        raise ValueError(f"--params-file {path} cannot be read: {exc}") from exc


def validate_params_file(value):
    """The absolute path of a parameter file that can seed a new processing
    folder's analysis_params.yaml, or None when the flag was not given.

    The file must exist, be a regular UTF-8 file under PARAMS_FILE_MAX_BYTES,
    parse as YAML, and hold a top-level mapping whose `processing` key is a
    mapping (the block config.py reads), with a gap fill time limit that
    reads (gap_fill.round_time_limit_minutes). Raises TypeError for a value
    that is not a path and ValueError naming --params-file for everything else.
    """
    if value is None:
        return None
    if not isinstance(value, (str, os.PathLike)):
        raise TypeError(f"--params-file must be a path, got {type(value).__name__}")
    path = Path(os.path.abspath(Path(value).expanduser()))
    text = _read_params_file_text(path)
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"--params-file {path} is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(
            f"--params-file {path} must hold a mapping with a processing key at the top level"
        )
    if not isinstance(data.get("processing"), dict):
        raise ValueError(
            f"--params-file {path} has no processing mapping "
            "(the block analysis_params.yaml keeps every reconstruction setting in)"
        )
    try:
        gap_fill.round_time_limit_minutes(data)
    except ValueError as exc:
        raise ValueError(f"--params-file {path}: {exc}") from exc
    return path


def seed_analysis_params(project_dir: Path, params_file=None):
    """Create <project_dir>/analysis_params.yaml when it is missing, from
    `params_file` (a validated --params-file) or else the module template.

    Returns the source path that was copied, or None when the folder already
    had the file (nothing is written then: a folder's parameters belong to
    the folder once it exists, and the caller prints that the seed was
    ignored). Raises RuntimeError naming both paths when the copy fails.
    """
    params_dst = Path(project_dir) / "analysis_params.yaml"
    if params_dst.exists():
        return None
    source = Path(params_file) if params_file is not None else TEMPLATE_PARAMS
    try:
        shutil.copy2(str(source), str(params_dst))
    except OSError as exc:
        raise RuntimeError(
            f"cannot seed {params_dst} from {source}: {exc}"
        ) from exc
    return source


def seed_folder_params(project_dir: Path, params_file=None, indent: str = "    ") -> bool:
    """seed_analysis_params plus the console line that says what happened:
    where the new file came from, or that an existing file kept its place
    and the --params-file was ignored for this folder. Returns True when the
    file was created. Silent when the folder already had the file and no
    seed was offered (the caller may say so in its own words)."""
    seeded_from = seed_analysis_params(project_dir, params_file)
    if seeded_from is not None:
        origin = f" from {seeded_from}" if params_file is not None else ""
        print(f"{indent}Copied analysis_params.yaml to {project_dir}{origin}")
        return True
    if params_file is not None:
        print(
            f"{indent}analysis_params.yaml already exists in {project_dir}; "
            f"--params-file {params_file} ignored for this folder"
        )
    return False


def params_file_saved_at(path) -> str:
    """The saved_at value of a parameter file's leading "# key: value" header lines.

    Reads only the comment lines at the top of the file and stops at the
    first other line, so a saved_at further down is never taken.

    Parameters:
        path: the parameter file (str or Path), or None.

    Returns:
        The saved_at value, or PARAMS_SAVED_AT_NONE when there is no file,
        it cannot be read, or its header carries no saved_at.
    """
    if path is None:
        return PARAMS_SAVED_AT_NONE
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if not line.startswith("#"):
                    break
                key, sep, value = line[1:].partition(":")
                if sep and key.strip() == PARAMS_SAVED_AT_KEY and value.strip():
                    return value.strip()
    except (OSError, UnicodeDecodeError):
        return PARAMS_SAVED_AT_NONE
    return PARAMS_SAVED_AT_NONE


def record_run_facts(readable_id: str, run_id=None, params_version=None, params_path=None):
    """Write the run identity (voyager1 facts run_id, params_version and
    params_saved_at) for one registry row, so the atlas can name the run,
    link its parameter version and say when that version was saved. Only the
    values given are written (params_saved_at whenever params_path is given,
    as the none sentence when the file has no saved_at header); with none,
    nothing is written. Returns what registry_client.facts returns (None
    outside TCRMP mode)."""
    facts = {}
    if run_id:
        facts["run_id"] = run_id
    if params_version:
        facts["params_version"] = params_version
    if params_path is not None:
        facts["params_saved_at"] = params_file_saved_at(params_path)
    if not facts:
        return None
    return registry_client.facts(readable_id, registry_client.VOYAGER1_SECTION, facts)


# Longest note this driver writes into the registry's operator-owned notes
# column (matches step0/step1's cap).
NOTE_MAX_CHARS = 500


def registry_note(readable_id: str, text: str) -> None:
    """Append a note to the registry row without discarding what the operator
    wrote there (notes is an operator-owned column). Idempotent: a note
    already present is not repeated, and the column is capped so repeated
    reruns cannot grow it without bound. No-op outside TCRMP mode. Same
    contract as step0/step1's registry_note.
    """
    if not registry_client.enabled():
        return
    existing = (registry_client.row(readable_id) or {}).get("notes", "") or ""
    if text in existing:
        return
    combined = f"{existing}; {text}" if existing else text
    if len(combined) > NOTE_MAX_CHARS:
        combined = combined[-NOTE_MAX_CHARS:]
    registry_client.update(readable_id, notes=combined)


def processing_lock_held(processing_location) -> bool:
    """True when some process currently holds the flock on
    <processing_location>/.processing.lock, i.e. a step is really running in
    that folder right now.

    Probes without ever creating the lock file and without blocking. A
    missing location or missing lock file means nothing is running there. A
    hard-killed run leaves the file behind with the flock already released
    by the OS, so the file merely existing never counts as held: only a
    currently held flock does (stage active + lock held = RUNNING; stage
    active + lock free = INTERRUPTED).
    """
    if not processing_location:
        return False
    lock_path = os.path.join(str(processing_location), ".processing.lock")
    try:
        fp = open(lock_path, "r")
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return False
        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        return False
    finally:
        fp.close()


def acquire_processing_lock(project_dir):
    """Hold <project_dir>/.processing.lock for the prepare-and-extract window.

    step1.py takes this same exclusive flock for the Metashape build, but
    nothing held it during folder preparation and frame extraction, so for
    that whole window (minutes to over an hour) an actively running
    timepoint read as interrupted: the atlas would have allowed edits and a
    concurrent driver would not have skipped it. This closes that window:
    the driver holds the lock from right after the folder exists until just
    before step 1 launches (step 1, a separate process, takes its own).

    Non-blocking, with two quick retries so a liveness probe touching the
    lock at the same moment can never fail the acquisition. Returns the open
    file object (closing it releases the lock), or None when another process
    genuinely holds it. Mirrors step1.acquire_project_lock's stamp so a
    blocked run can name the holder.
    """
    lock_path = os.path.join(str(project_dir), ".processing.lock")
    lock_fp = open(lock_path, "a")
    for attempt in range(3):
        try:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if attempt == 2:
                lock_fp.close()
                return None
            time.sleep(0.2)
    lock_fp.truncate(0)
    lock_fp.write(
        f"pid={os.getpid()} step=prepare+step0 "
        f"host={os.uname().nodename} "
        f"started={time.strftime('%Y-%m-%d %H:%M:%S')}\n"
    )
    lock_fp.flush()
    return lock_fp


def release_processing_lock(lock_fp) -> None:
    """Release a lock from acquire_processing_lock (safe on None)."""
    if lock_fp is None:
        return
    try:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    lock_fp.close()


# ---------------------------------------------------------------------------
# Disk-space failsafe
# ---------------------------------------------------------------------------
# A third-party sync driver is expected to manage space as the primary
# mechanism; this is only the last line of defense so a step never starts on
# a drive about to fill (a full drive mid-project usually forces restarting
# the whole project). One statvfs call per check point, no polling, no
# waiting, and a skipped timepoint never stalls the rest of the run.

DEFAULT_MIN_FREE_DISK_GB = 200


def read_min_free_disk_gb(project_dir: Path) -> float:
    """The processing.min_free_disk_gb threshold for this project, read from
    its analysis_params.yaml. Default 200 when the file or the key is missing
    or unreadable; 0 disables the disk failsafe."""
    params_path = Path(project_dir) / "analysis_params.yaml"
    try:
        params = yaml.safe_load(params_path.read_text()) or {}
        value = (params.get("processing") or {}).get(
            "min_free_disk_gb", DEFAULT_MIN_FREE_DISK_GB
        )
        return float(value)
    except Exception as exc:
        # Say which floor is actually in force. A params file that cannot be
        # read silently reverted to the default before, so a run configured to
        # stop at 500 GiB would happily fill the disk to the built-in figure
        # instead. Same shape as the 2026-09-06 registry failure: a caught
        # error became a wrong answer with nobody told.
        logging.warning("The disk floor could not be read from %s (%s: %s), so this run uses the "
                        "built-in default of %s GiB.", params_path, type(exc).__name__, exc,
                        DEFAULT_MIN_FREE_DISK_GB)
        return float(DEFAULT_MIN_FREE_DISK_GB)


def check_free_disk(project_dir: Path):
    """Disk failsafe: a single os.statvfs call on the processing folder.

    Returns None when there is enough free space (or the check is disabled
    with processing.min_free_disk_gb 0), else the message describing the
    shortfall. The caller decides what to do with the message (TCRMP mode
    records it in the registry and skips the row; plain mode stops the run).
    """
    min_gb = read_min_free_disk_gb(project_dir)
    if min_gb <= 0:
        return None
    try:
        st = os.statvfs(str(project_dir))
    except OSError as exc:
        # An unreachable folder (unmounted drive, permissions) is exactly the
        # situation the failsafe exists for: refuse to start rather than
        # write into the void.
        return f"cannot check free disk space for {project_dir}: {exc}"
    free_gb = (st.f_bavail * st.f_frsize) / (1024 ** 3)
    if free_gb >= min_gb:
        return None
    return (
        f"not enough free disk space for {project_dir}: {free_gb:.1f} GiB "
        f"free, at least {min_gb:g} GiB required (processing.min_free_disk_gb)"
    )


def _reconcile_stage_after_step1(readable_id: str) -> None:
    """Never leave a finished row wearing an active stage word.

    Step 1 normally ends a row at stage "done" (success) or "failed". But a
    run can end with nothing for step 1 to do (for example a forced rerun of
    a timepoint whose frames subfolder no longer exists): the registry then
    keeps prepare's "starting" while step1_status stays "complete", and
    because the lock is now free the atlas would badge the row interrupted
    forever. When step 1 exits cleanly and the row reads complete but its
    stage is still an active word, settle the stage to "done"."""
    try:
        row = registry_client.row(readable_id) or {}
    except Exception as exc:
        # An unreachable registry here left the row badged interrupted forever
        # with no word anywhere. Report it: on 2026-09-06 exactly this silence,
        # one layer down, cost an evening.
        logging.warning("The stage of %s could not be settled because the registry could not be "
                        "read (%s: %s); the row may read interrupted until the next run.",
                        readable_id, type(exc).__name__, exc)
        return
    stage = (row.get("stage") or "").strip()
    if stage not in ("", "done", "failed") and row.get("step1_status") == "complete":
        registry_client.stage(readable_id, 1, "done")


def _run_code_block(vicarius_run_dir) -> dict:
    """The code block (commit, dirty) of this run's record, or {} when the run has no record.

    A record that does not read (not UTF-8, deeply nested, broken YAML) is
    set aside under a name that keeps it, a fresh record carrying the code
    block is written in its place, one line says so, and the run goes on.
    """
    if not vicarius_run_dir:
        return {}
    params_file = Path(vicarius_run_dir) / RUN_RECORD
    try:
        params = yaml.safe_load(params_file.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return {}
    except Exception as exc:  # silent-ok: _replace_damaged_run_record says it in one line
        return _replace_damaged_run_record(params_file, exc)
    code = params.get("code") if isinstance(params, dict) else None
    return code if isinstance(code, dict) else {}


def _replace_damaged_run_record(params_file: Path, error: Exception) -> dict:
    """Set a run record that does not read aside, write a fresh one with the code block, and say it in one line.

    Returns:
        the fresh record's code block, or {} when none could be made.
    """
    try:
        kept = damaged_files.set_aside(str(params_file))
    except OSError as exc:
        print(f"  Warning: the run record {params_file} could not be read ({type(error).__name__}) and could "
              f"not be set aside ({exc}); the results of this run carry no commit, and the run goes on.")
        return {}
    code = {}
    try:
        from init_run import code_record, get_git_info
        code = code_record(GITHUB_REPO_DIR, get_git_info(GITHUB_REPO_DIR))
        fresh = {"run": {"name": params_file.parent.name, "status": "active",
                         "note": f"Written afresh; the record that did not read is {Path(kept).name}"},
                 "code": code}
        params_file.write_text(yaml.safe_dump(fresh, sort_keys=False), encoding="utf-8")
        written = "a fresh one was written"
    except Exception as exc:  # silent-ok: the cause goes into the one warning line printed below
        written = f"no fresh one could be written ({type(exc).__name__}: {exc})"
    print(f"  Warning: the run record {params_file} could not be read ({type(error).__name__}) and was set "
          f"aside as {kept}; {written}, and the run goes on.")
    return code


def _result_context(args, vicarius_run_dir, started_at: str) -> dict:
    """The run facts every result of this run carries, and the folders it may write results into.

    Returns:
        {"run": {id, started_at}, "run_folder", "setup_run_id", "code",
         "home": the run's record folder (where a skipped time point's
         result goes) or None, "owned": the processing folders this run
         prepared and locked, "recorded": time points with a result,
         "step1_exit": {folder: step 1's exit code in this run}}.
        Also sets _RESULT_ENV, so step 1's process writes its built results
        with the same run block.
    """
    code = _run_code_block(vicarius_run_dir)
    try:
        run = time_point_result.run_identity(vicarius_run_dir, started_at)
    except Exception as exc:  # the run id is never a reason for a run to stop
        print(f"  Warning: this run's id could not be read from {vicarius_run_dir} ({exc}); one is made from "
              "its start time.")
        run = time_point_result.run_identity(None, started_at, environ={})
    context = {"run": run, "run_folder": vicarius_run_dir.name if vicarius_run_dir else "",
               "setup_run_id": getattr(args, "run_id", None) or "", "code": code,
               "home": Path(vicarius_run_dir) if vicarius_run_dir else None,
               "owned": set(), "recorded": set(), "step1_exit": {}}
    continuing = getattr(args, "continuation", None)
    if continuing is not None:
        context["continuation"] = time_point_result.continuation_block(
            continuing.psx, continuing.manifest, continuation.saved_copies(continuing))
    _RESULT_ENV.clear()
    _RESULT_ENV[time_point_result.CONTEXT_ENV] = time_point_result.context_to_env(context)
    home = f"{context['home']}/results/" if context["home"] else "nowhere (this run has no run folder)"
    print(f"  Results of run {run['id']}: each time point's file goes to results/ in the processing folder "
          f"this run prepared; a skipped one's goes to {home}")
    return context


def _record_result(readable_id: str, context: dict, folder=None, step1_exit=None, refusal: str = "",
                   refusal_stage: str = "preparation", failure: str = "", not_reached: str = ""):
    """Write results/<short id>.json for a time point whose outcome is now final, and say it.

    The outcome is decided from the registry row and the files on disk by
    time_point_result.decide(). The file is written only into a folder this
    run owns: `folder` when it is a processing folder this run prepared and
    locked, otherwise the run's own record folder; never into a folder of
    another job (an edit bench, an old staging folder, a folder whose lock
    another process holds). A built result this run already wrote stays
    built. A result that cannot be written is said and the run goes on.

    Returns:
        the result as recorded on disk, or None when none could be written.
    """
    try:
        row = registry_client.row(readable_id) or {}
        evidence = folder or row.get("processing_location") or ""
        extraction = time_point_result.extraction_facts(evidence, readable_id)
        result = time_point_result.decide(
            readable_id, row, evidence, extraction, step1_exit, refusal=refusal, refusal_stage=refusal_stage,
            failure=failure, not_reached=not_reached, run=context["run"], setup_run_id=context["setup_run_id"],
            run_folder=context["run_folder"], code=context.get("code"), continuation=context.get("continuation"))
        target = folder if folder and str(folder) in context["owned"] else context.get("home")
        if target is None:
            print(f"  RESULT {readable_id}: {result['outcome']} at {result['stage']}"
                  + (f": {result['reason']}" if result["reason"] else "")
                  + " (no file: this run has no folder of its own to write it in)")
            return None
        path = time_point_result.write_result(target, result)
        recorded = time_point_result.read_result(path)
        context["recorded"].add(readable_id)
    except Exception as exc:
        # Broad on purpose: a record of the outcome must never become the
        # reason a build stops. Said, so the missing file is visible.
        print(f"  Warning: the result of {readable_id} could not be written "
              f"({type(exc).__name__}: {exc}); its file is missing, which reads as no result.")
        return None
    said = f"  RESULT {readable_id}: {recorded['outcome']} at {recorded['stage']}"
    if recorded["outcome"] != result["outcome"]:
        said += (f", proven at {time_point_result.as_ast_text(recorded['written_at'])} and kept; this run's "
                 f"later {result['outcome']} at {result['stage']} is not written over it ({result['reason']})")
    elif recorded["reason"]:
        said += f": {recorded['reason']}"
    print(said + f" ({path})")
    return recorded


def _record_not_reached(rows: list, context: dict, folders: dict, stopped_on: str, error) -> None:
    """Give every selected time point without a result its own before the run exits.

    Parameters:
        rows: the selected registry rows.
        context: the run's result context.
        folders: {(site, transect): processing folder} of the folders this run
            prepared; a row whose transect has none gets its result in the
            run's own record folder.
        stopped_on: the time point the run stopped on.
        error: what stopped it.

    A row in a folder where step 1 ran in this run is judged on the evidence
    first, so a time point step 1 already built reads built.
    """
    for row in rows:
        readable_id = row["readable_id"]
        if readable_id in context["recorded"]:
            continue
        folder = folders.get((row.get("site"), row.get("transect")))
        why = (f"The run stopped on {readable_id} with an error ({error})" if readable_id == stopped_on
               else f"The run stopped on {stopped_on} ({error}) before {readable_id} began")
        _record_result(readable_id, context, folder=folder,
                       step1_exit=context["step1_exit"].get(str(folder)) if folder else None, not_reached=why)


def _skip_for_low_disk(readable_id: str, message: str) -> None:
    """Console + registry record for a TCRMP timepoint the disk failsafe
    skipped: the row is marked failed with the reason in its notes, and the
    run moves on to the remaining timepoints."""
    print(f"  {message}")
    print(
        f"  Skipping {readable_id} and continuing with the remaining "
        "timepoints. Free space on the processing drive (or lower "
        "processing.min_free_disk_gb) and run again."
    )
    registry_note(readable_id, message)
    registry_client.stage(readable_id, 1, "failed")
    # set_stage writes only step/stage/stage_started; without this, a
    # previously interrupted row would keep step1_status "running" and the
    # next run would wrongly try to resume a row that failed on disk space.
    registry_client.update(readable_id, step1_status="failed")


def detect_metashape(assume_yes: bool = False) -> str:
    """Find the Metashape executable. Returns path or raises RuntimeError.

    `assume_yes` is the run's --yes flag: paired with a non-interactive
    stdin check, it keeps step 4 (prompt for the path by hand) from ever
    running under --yes or off a terminal, where input() would raise
    EOFError instead of waiting - a clear RuntimeError takes its place.
    """
    # 1. Environment variable override
    env_path = os.environ.get("METASHAPE_PATH")
    if env_path and os.path.isfile(env_path) and os.access(env_path, os.X_OK):
        return env_path

    # 2. Known paths
    for path in METASHAPE_SEARCH_PATHS:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path

    # 3. Search $PATH
    found = shutil.which("metashape")
    if found:
        return found

    # 4. Prompt user - only when a human is actually at the keyboard.
    if assume_yes or not _interactive():
        raise RuntimeError(
            "Metashape Pro not found. Install it, set $METASHAPE_PATH, or add it "
            "to $PATH. Cannot prompt for its path under --yes or a "
            "non-interactive stdin."
        )
    print("\nMetashape Pro executable not found automatically.")
    print("Set $METASHAPE_PATH or provide the path below.")
    user_path = input("Metashape executable path: ").strip().strip("'\"")
    if user_path and os.path.isfile(user_path):
        return user_path

    raise RuntimeError(
        "Metashape Pro not found. Install it or set $METASHAPE_PATH."
    )


def create_venv(project_dir: Path) -> None:
    """Create Python 3.9 venv and install requirements."""
    venv_dir = project_dir / ".venv"
    if (venv_dir / "bin" / "python").exists():
        print("  venv present, reusing.")
        return

    python39 = shutil.which("python3.9")
    if not python39:
        raise RuntimeError(
            "python3.9 not found on PATH.\n"
            "Install with: sudo apt install python3.9 python3.9-venv python3.9-dev"
        )

    print(f"  Creating venv with {python39}...")
    # Neither command needs the keyboard; a run started from the desktop runs under a
    # terminal nobody types on, so a question from either must fail, never wait.
    subprocess.run([python39, "-m", "venv", str(venv_dir)], check=True, stdin=subprocess.DEVNULL)

    requirements_file = GITHUB_REPO_DIR / "requirements.txt"
    pip = venv_dir / "bin" / "pip"

    print("  Installing requirements...")
    subprocess.run([str(pip), "install", "-r", str(requirements_file)], check=True,
                   stdin=subprocess.DEVNULL)


def ensure_project_ready(project_dir: Path) -> None:
    """One-time-per-folder setup a processing folder needs before step0/step1
    can run: the .venv. Checks for <project>/.venv/bin/python itself, ahead
    of calling create_venv, so a TCRMP folder shared across several
    timepoints in one run only pays for venv setup once - the check has to
    live here rather than solely inside create_venv so it still holds when
    create_venv is swapped out (e.g. tests)."""
    if (project_dir / ".venv" / "bin" / "python").exists():
        return
    create_venv(project_dir)


def open_params_for_editing(project_dir: Path) -> None:
    """Open analysis_params.yaml in vim with instructions.

    Callers already skip this entirely under --skip-vim (the flag the UI
    always sends). This is the second line of defense: a bare-shell call
    that forgot --skip-vim off a non-interactive stdin gets the file path
    printed and moves on instead of dying with EOFError on the "Press
    Enter" prompt.
    """
    params_file = project_dir / "analysis_params.yaml"

    if not _interactive():
        print("  Stdin is not a terminal; skipping the interactive vim edit step.")
        print(f"  Edit {params_file} directly if you need to change parameters.")
        return

    banner("EDIT ANALYSIS PARAMETERS")
    print()
    print(f"  File: {params_file}")
    print()
    print("  Key settings to review/edit:")
    print("    processing.frames_per_transect  (default: 1000)")
    print("    processing.max_chunks_per_psx   (default: 4)")
    print("    processing.use_gpu              (default: true)")
    print("    processing.tcrmp                (default: true)")
    print("    model_processing.scale_bars     (set your scale bar markers/distances)")
    print()
    print("  Vim quick reference:")
    print("    i          - Enter insert mode (to edit text)")
    print("    Esc        - Exit insert mode")
    print("    :wq Enter  - Save and quit")
    print("    :q! Enter  - Quit without saving")
    print("    /text      - Search for 'text'")
    print()

    input("  Press Enter to open in vim...")
    subprocess.run(["vim", str(params_file)])


def run_step0(project_dir: Path) -> None:
    """Run frame extraction (step 0)."""
    banner("STEP 0: Frame Extraction")
    print()

    venv_python = project_dir / ".venv" / "bin" / "python"
    step0_script = SRC_DIR / "step0.py"

    cmd = [str(venv_python), str(step0_script), str(project_dir)]
    print(f"  Running: {' '.join(cmd)}")
    print()

    process = subprocess.run(cmd, cwd=str(GITHUB_REPO_DIR))

    if process.returncode == PAUSE_EXIT_CODE:
        raise PipelinePaused("Step 0 paused at a transect boundary")
    if process.returncode != 0:
        raise StepFailed(f"Step 0 failed with return code {process.returncode}", process.returncode)

    print("\n  Step 0 complete.")


def run_step1(project_dir: Path, metashape_path: str) -> None:
    """Run initial 3D processing via Metashape (step 1)."""
    banner("STEP 1: Initial 3D Processing (Metashape)")
    print()

    venv_packages = project_dir / ".venv" / "lib" / "python3.9" / "site-packages"
    step1_script = SRC_DIR / "step1.py"

    env = os.environ.copy()
    env["PYTHONPATH"] = str(venv_packages)
    env.update(_RESULT_ENV)
    env.update(_CONTINUATION_ENV)

    cmd = [metashape_path, "-r", str(step1_script), str(project_dir)]
    print(f"  Running: {' '.join(cmd)}")
    print()

    process = subprocess.run(cmd, env=env, cwd=str(GITHUB_REPO_DIR))

    if process.returncode == PAUSE_EXIT_CODE:
        raise PipelinePaused("Step 1 paused at a model boundary")
    if process.returncode != 0:
        raise StepFailed(f"Step 1 failed with return code {process.returncode}", process.returncode)

    print("\n  Step 1 complete.")


def _checklist_console(project_dir: Path) -> str:
    """The manual edit checklist rendered for the console by the manual edit
    module's reader (manualedit.checklist in MANUAL_EDIT_REPO) from
    CHECKLIST_PATH, the one file both readers share. Raises ImportError when
    the reader is not installed, FileNotFoundError when the YAML is missing,
    and ValueError (ChecklistError) when it is malformed."""
    repo = str(MANUAL_EDIT_REPO)
    if repo not in sys.path:
        sys.path.append(repo)
    from manualedit import checklist

    return checklist.render_console(project_dir, path=CHECKLIST_PATH)


def print_manual_instructions(project_dir: Path) -> None:
    """Print the manual edit checklist for the Metashape GUI step.

    The text comes from manual_edit_checklist.yaml through the manual edit
    module's reader, so the console and the checklist popout can never
    drift apart. When that reader or the file is unavailable, a note says
    so and the built-in copy of the same text is printed instead.
    """
    try:
        text = _checklist_console(project_dir)
    except (ImportError, OSError, ValueError) as exc:
        reason = " ".join(str(exc).split())
        print(
            f"  Note: the shared manual edit checklist could not be read "
            f"({reason}); printing the built-in copy."
        )
        _print_builtin_manual_instructions(project_dir)
        return
    print(text, end="")


def _print_builtin_manual_instructions(project_dir: Path) -> None:
    """Print the checklist text exactly as manual_edit_checklist.yaml renders
    it; the fallback when the shared reader is unavailable.

    Parameters:
        project_dir: the processing folder, printed as the PSX file location.
    """
    banner("PHASE 1 COMPLETE - MANUAL STEP REQUIRED")
    print()
    print("  Before running Phase 2, you must manually straighten and prepare")
    print("  each model in the Metashape GUI.")
    print()
    print(f"  PSX file location: {project_dir}/")
    print()
    print("  For each chunk in each PSX file:")
    print()
    print("  STRAIGHTENING (always required):")
    print("    1. Load the textured model")
    print("    2. Auto-adjust brightness/contrast on an image to improve texture")
    print("    3. Switch to rotate model view")
    print("    4. Rotate the model so it aligns horizontally at the top of the view")
    print("    5. Use 'Model > Region > Rotate Region to View' to set alignment")
    print("    6. Resize the region to crop to the model area (use top XY & side views)")
    print("    7. Use the rectangular crop tool to crop within the region bounds")
    print()
    print("  SCALING PREPARATION:")
    print("    1. Ensure coded targets are visible and properly positioned")
    print("    2. Verify at least 2 scale bars worth of targets are clearly visible")
    print()
    print("  3. Save the project and quit Metashape")
    print()
    print("  When done with all models, finish each transect in Start manual")
    print("  edit to return it to the server; a driver batch then runs VOYAGER 2")
    print("  (3D_phase2) on it for the measurements and exports.")
    print()
    print("=" * 60)


def create_vicarius_run(purpose: str, study: str) -> Path:
    """Create a VICARIUS run in inprocess/ for metadata tracking."""
    sys.path.insert(0, str(SRC_DIR))
    from init_run import init_run

    run_name = f"run_{time.strftime('%Y%m%d_%H%M%S')}"
    run_dir = init_run(
        run_name=run_name,
        module_path=MODULE_DIR,
        purpose=purpose,
        study=study,
    )
    return run_dir


def _link_output(vicarius_run_dir: Path, name: str, target: Path) -> None:
    """Best-effort symlink of a project dir into the VICARIUS run's outputs/."""
    if not vicarius_run_dir:
        return
    try:
        outputs_dir = vicarius_run_dir / "outputs"
        link = outputs_dir / name
        if not link.exists():
            os.symlink(str(target), str(link))
    except Exception:  # silent-ok: a convenience symlink into the outputs folder; its absence changes nothing
        pass  # Non-critical


# ---------------------------------------------------------------------------
# TCRMP mode: registry-driven, processing folder beside the video's folder
# ---------------------------------------------------------------------------


def _warn_run_not_logged(outcome, exc):
    """Say that the VICARIUS processing log could not record how this run ended.

    Parameters:
        outcome: the run's own outcome, "paused", "failed" or "success".
        exc: whatever the log write raised.

    The run is over either way, so a log write failing never changes the exit
    code. It must not be silent either: a run missing from the processing log
    is indistinguishable from a run that never happened, and this module's
    whole audit trail is that log.
    """
    logging.warning(
        "This run ended %s, but the VICARIUS processing log could not record it "
        "(%s: %s). The run itself is unaffected; its row in the log is missing.",
        outcome, type(exc).__name__, exc)


def _processing_folder_stamp(sibling_rows, readable_id: str, location: str) -> dict:
    """The processing_location_verified cell for the folder this run just confirmed, or {}.

    prepare_tcrmp_folder has just made or found `location` on this machine.
    The stamp goes with the folder the row names: it is refreshed when the
    row names `location` or no folder yet (the same write fills the
    location), and left alone when the row's protected processing_location
    names another folder. The time is registry.now() (naive AST,
    "YYYY-MM-DD HH:MM:SS"), the clock every registry writer stamps with.

    Parameters:
        sibling_rows: the transect's registry rows as prepare_tcrmp_folder read them.
        readable_id: the row being prepared.
        location: the processing folder just confirmed to exist.

    Returns:
        {"processing_location_verified": stamp}, or {} when the row is not
        among sibling_rows or names another folder.
    """
    named = next((r.get("processing_location") or "" for r in sibling_rows
                  if r.get("readable_id") == readable_id), None)
    if named is None or (named and os.path.normpath(named) != os.path.normpath(location)):
        return {}
    return {"processing_location_verified": _shared_library("registry").now()}


OWN_PROJECT_KEY = "processing.own_project_per_job"
_OWN_PROJECT_LINE = re.compile(r"^\s*own_project_per_job\s*:", re.MULTILINE)


def _set_own_project_flag(params_path: Path, own: bool) -> None:
    """Write processing.own_project_per_job into a folder's parameters only when it matters.

    True for a job of its own. False only when the file already names the
    key (a folder once built as a job of its own), so a folder that never
    was keeps the file it would have had before the setting existed.
    """
    if own:
        set_params_path(params_path, OWN_PROJECT_KEY, "true")
    elif _OWN_PROJECT_LINE.search(params_path.read_text(encoding="utf-8")):
        set_params_path(params_path, OWN_PROJECT_KEY, "false")


def prepare_tcrmp_folder(row: dict, run_id=None, params_version=None, params_file=None,
                         job_ids=None, project_dir=None) -> Path:
    """Ensure the processing folder for a TCRMP registry row exists as a
    SIBLING of its video's folder, has a ready .venv, and has its location
    recorded back into the registry - all before step 0 runs. Returns the
    project directory.

    `run_id` and `params_version` (the validated --run-id and
    --params-version) are written as voyager1 facts for the row. `params_file`
    (the validated --params-file) seeds a folder created here in place of
    the module template; a folder that already has analysis_params.yaml
    keeps it and a printed note says the file was ignored.

    Placement rule: the folder is created beside the folder that holds the
    video (video_location's parent), never inside it, so video folders and
    processing folders stay cleanly separated. When a transect's season
    folders (2023_annual/, 2024_pbl/, ...) share one parent, every
    timepoint resolves to the same spot beside them.

    All timepoints of the same site+transect share one processing folder
    and one growing psx: if any row of that site/transect already has a
    processing_location, this reuses it (even if THIS row's video sits
    under a different parent); a new folder is only created, beside THIS
    row's video folder, when no row of that site/transect has one yet -
    named {SITE}_{T#}_3d, which carries no season and so does not depend
    on which timepoint is processed first. venv setup
    (ensure_project_ready) is per-folder, not per-row, so a shared folder
    only pays for it once even when several timepoints are processed in the
    same run.

    `job_ids` (a set of readable ids) is given only for a job of its own
    (--own-project-per-job): then only a row of this job lends its folder,
    and only a folder that exists on this machine, so a sibling of another
    season set (its working copy in server form, an older project) is never
    reused, and processing.own_project_per_job is written true into the
    folder's parameters. Without it the rule above holds, and the parameter
    file is left as it was (a folder made for a job of its own reads false).

    `project_dir` is given only by a continuation: the folder of the project
    it continues, which must be an absolute folder on this machine; the
    siblings' locations are not read then. In every other case a sibling's
    processing_location that is not an absolute path (a server form such as
    host:/volume1/..., or a relative path) is refused with one sentence
    before any folder is made, never made as a folder beside the working
    directory.
    """
    registry_client.configure({"processing": {"tcrmp": True}})
    readable_id = row["readable_id"]
    site, transect = row["site"], row["transect"]
    video_location = row.get("video_location") or ""
    if not os.path.isdir(video_location):
        raise RuntimeError(
            f"{readable_id}: video_location is not a local directory: {video_location!r}"
        )

    sibling_rows = registry_client.rows_for(site=site, transect=transect) or []
    if project_dir is not None:
        existing = str(project_dir)
        if not os.path.isabs(existing) or not os.path.isdir(existing):
            raise RuntimeError(f"{readable_id}: the project folder {existing!r} it continues is not a folder on "
                               "this machine")
    elif job_ids is None:
        existing = next((r["processing_location"] for r in sibling_rows if r.get("processing_location")), None)
    else:
        existing = next((r["processing_location"] for r in sibling_rows if r.get("readable_id") in job_ids
                         and r.get("processing_location") and os.path.isdir(r["processing_location"])), None)

    if existing and not os.path.isabs(str(existing)):
        raise RuntimeError(f"{readable_id}: its transect's registry row names the processing folder "
                           f"{existing!r}, which is not a folder on this machine, so Voyager 1 does not make "
                           "one under that name here")
    if existing:
        project_dir = Path(existing)
    else:
        folder_name = _naming3d().processing_folder_name(site, transect)
        # abspath, not resolve(): normalize without following symlinks, so
        # the folder is placed beside the video folder as the operator sees
        # it (consistent with step0's abspath comparisons).
        video_dir = Path(os.path.abspath(video_location))
        if video_dir.parent == video_dir:
            raise RuntimeError(
                f"{readable_id}: video_location {video_location!r} has no parent "
                "directory to place the processing folder beside it"
            )
        project_dir = video_dir.parent / folder_name

    try:
        for sub in ("console", "frames", "reports"):
            (project_dir / sub).mkdir(parents=True, exist_ok=True)
    except PermissionError as exc:
        raise RuntimeError(
            f"{readable_id}: cannot create processing folder {project_dir} "
            f"(is the directory above the video folder writable?): {exc}"
        ) from exc

    params_dst = project_dir / "analysis_params.yaml"
    seed_folder_params(project_dir, params_file)
    set_params_path(params_dst, "processing.tcrmp", "true")
    _set_own_project_flag(params_dst, job_ids is not None)

    # protect_operator keeps any value a person or the sync driver already
    # put in an operator cell (processing_location is one): the module fills
    # blanks and otherwise leaves the operator's word alone, which is the
    # contract STEP2_HANDOFF holds step 2 to as well. The verified stamp is
    # not an operator cell; it goes with the folder the row names.
    location = str(project_dir)
    registry_client.update(
        readable_id,
        protect_operator=True,
        processing_folder=project_dir.name,
        processing_location=location,
        console_log=str(project_dir / "console"),
        **_processing_folder_stamp(sibling_rows, readable_id, location),
    )
    registry_client.stage(readable_id, 1, "starting")
    record_run_facts(readable_id, run_id, params_version, params_path=params_dst)

    status_rows.write_identity_row(project_dir, row.get("original_videos", ""), readable_id)

    print("  Ensuring Python environment...")
    ensure_project_ready(project_dir)

    return project_dir


def select_rows(args, skipped=None) -> list:
    """Select the TCRMP registry rows this run should process, in
    chronological order grouped by site/transect (the order the shared psx
    needs, per naming3d.sort_key).

    Reads only through registry_client, so process=false rows are already
    excluded (registry_client.rows_for filters to process=="true"). --ids
    (comma-separated) or --site/--transect narrow the selection; with none
    of those given, every pending row is eligible. A row is skipped (with a
    console note, never a prompt) when its video_location is not a local
    directory that currently exists; when the registry records a manual edit
    that Voyager 1 may not rebuild (registry_client.manual_edit_rebuild_refusal:
    editing, review, upload or an unknown status always, done without
    --force); when a sibling timepoint of its transect is held
    (_sibling_hold), because a new timepoint is appended into a sibling's
    processing folder; or when its step1_status is already "complete" and
    --force was not passed. Every skip happens before any folder is prepared.
    When `skipped` is a list, each skipped row is appended to it as
    (row, reason sentence), so the caller can write that time point's result.
    """
    registry_client.configure({"processing": {"tcrmp": True}})
    if not registry_client.enabled():
        raise RuntimeError(
            "TCRMP registry unavailable (shared library import failed at "
            f"{os.environ.get('VICARIUS_ROOT', '/mnt/rip/vicarius_drive/vicarius')}/_METADATA/3d). "
            "Pass --no-tcrmp to process a plain --input/--project pair instead."
        )

    ids = None
    if getattr(args, "ids", None):
        ids = [i.strip() for i in args.ids.split(",") if i.strip()]

    rows = registry_client.rows_for(
        site=getattr(args, "site", None), transect=getattr(args, "transect", None), ids=ids
    ) or []
    n3d = _naming3d()
    rows = sorted(rows, key=lambda r: n3d.sort_key(r["readable_id"]))

    force = bool(getattr(args, "force", False))
    siblings = _rows_by_transect(registry_client.all_rows() or [])
    facts_by_id = _hold_facts()
    hold_id = getattr(args, "hold_id", None)
    bench_check = edit_bench_check()
    selected = []
    for r in rows:
        video_location = r.get("video_location") or ""
        if not os.path.isdir(video_location):
            print(f"    Skipping {r['readable_id']}: video_location is not a local directory ({video_location!r})")
            _note_skip(skipped, r, f"Its video folder {video_location!r} is not a folder on this machine")
            continue
        refusal = registry_client.manual_edit_rebuild_refusal(r.get("manual_edit_status"), force)
        if refusal:
            print(f"    Skipping {r['readable_id']}: {refusal}.")
            _note_skip(skipped, r, refusal)
            continue
        hold = _sibling_hold(r, siblings.get((r.get("site"), r.get("transect")), []), facts_by_id, bench_check,
                             hold_id=hold_id)
        if hold:
            print(f"    Skipping {r['readable_id']}: {hold}.")
            _note_skip(skipped, r, hold)
            continue
        if (r.get("manual_edit_status") or "").strip() == "done":
            print(f"    {r['readable_id']}: rebuilding a finished manual edit because --force was passed; "
                  f"the hand edits in its chunk will be lost.")
        if r.get("step1_status") == "complete" and not force:
            print(f"    Skipping {r['readable_id']}: step1_status already complete (pass --force to reprocess)")
            _note_skip(skipped, r, ALREADY_BUILT)
            continue
        selected.append(r)
    return selected


def _note_skip(skipped, row: dict, reason: str) -> None:
    """Append (row, reason) to `skipped` when the caller passed a list."""
    if skipped is not None:
        skipped.append((row, reason))


def _asked_by_name(args) -> bool:
    """True when the caller named its time points (--ids) or narrowed to a site or transect."""
    return any(getattr(args, flag, None) for flag in ("ids", "site", "transect"))


def _record_skipped_results(skipped: list, context: dict, args) -> None:
    """Write the result of every time point the caller asked for that the selection skipped.

    The record goes to the run's own record folder, never to the skipped
    row's processing folder, which may be an edit bench or another job's
    folder. A row skipped because step 1 already finished it is judged on
    the evidence (built when its chunk is in the saved project), and a copy
    of its record also goes to its processing folder's results/, where a
    reader that follows the registry looks, when that folder is free
    (_copy_built_skip). Every other skip is a refusal at preparation with
    the selection's reason. A run that named nothing (every pending row
    eligible) records no skip: it never asked for those rows, and they are
    said on the console.
    """
    if not _asked_by_name(args):
        return
    for row, reason in skipped:
        if reason == ALREADY_BUILT:
            recorded = _record_result(row["readable_id"], context, step1_exit=0)
            if recorded is not None:
                _copy_built_skip(row, recorded)
        else:
            _record_result(row["readable_id"], context, refusal=reason)


def _copy_refusal(folder: str) -> str:
    """Why a skipped time point's record may not be copied into folder, or "" when it may."""
    if not folder or not os.path.isdir(folder):
        return "it is not a folder on this machine"
    try:
        bench = edit_bench_check()(folder)
    except RuntimeError as exc:
        return f"the edit bench places could not be read ({_one_line(exc)})"
    return f"it {bench}" if bench else ""


def _copy_built_skip(row: dict, recorded: dict) -> None:
    """Copy an already-built skip's record into its processing folder's results/, said in one line.

    The copy is written only into a folder on this machine that is not an
    edit bench and whose processing lock no process holds; the lock is
    tried without waiting and without writing to it, and released at once.
    The record in the run's own folder stands whatever happens here.
    """
    readable_id, folder = row["readable_id"], str(row.get("processing_location") or "")
    reason = _copy_refusal(folder)
    lock_fp = None
    try:
        if not reason:
            lock_path = os.path.join(folder, ".processing.lock")
            if os.path.exists(lock_path):
                lock_fp = open(lock_path, "r")
                try:
                    fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    reason = "another process holds its lock"
        if reason:
            print(f"  RESULT {readable_id}: no copy in its processing folder ({reason}); the record is in "
                  f"this run's folder")
            return
        path = time_point_result.write_result(folder, recorded)
        print(f"  RESULT {readable_id}: copied to {path}")
    except Exception as exc:
        # Broad on purpose: the copy is for a reader's convenience, and the
        # record in the run's folder already stands. Said, never fatal.
        print(f"  RESULT {readable_id}: no copy in its processing folder ({type(exc).__name__}: {exc}); the "
              "record is in this run's folder")
    finally:
        if lock_fp is not None:
            lock_fp.close()


def edit_bench_root() -> str:
    """The edit bench root: manual edit settings, else the driver's workbench root, else the fallback.

    A source that is absent is skipped quietly (both are optional); one that
    exists but cannot be read or parsed is skipped with a warning naming the
    file, because it silently moves the root the sibling hold compares
    against. Reaching FALLBACK_EDIT_BENCH is warned about too.

    Returns:
        edit_bench_default from <registry root>/manual_edit/settings.json;
        else <defaults.workbench_root>/editbench from the driver's nas.yaml;
        else FALLBACK_EDIT_BENCH (the manual edit module's documented default).
    """
    root = registry_client.registry_root()
    settings = os.path.join(root, *MANUAL_EDIT_SETTINGS) if root else ""
    if settings and os.path.exists(settings):
        try:
            with open(settings, encoding="utf-8") as fh:
                value = json.load(fh).get(EDIT_BENCH_SETTING)
            if isinstance(value, str) and value.strip():
                return value.strip()
        except (OSError, ValueError, AttributeError) as exc:
            logging.warning(f"Could not read {EDIT_BENCH_SETTING} from {settings} ({exc}); "
                            f"trying the driver's workbench root for the edit bench.")
    if DRIVER_NAS_YAML.exists():
        try:
            defaults = (yaml.safe_load(DRIVER_NAS_YAML.read_text(encoding="utf-8")) or {}).get("defaults") or {}
            workbench = defaults.get("workbench_root") if isinstance(defaults, dict) else None
            if isinstance(workbench, str) and workbench.strip():
                return os.path.join(workbench.strip(), EDIT_BENCH_FOLDER)
        except (OSError, yaml.YAMLError, AttributeError) as exc:
            logging.warning(f"Could not read defaults.workbench_root from {DRIVER_NAS_YAML} ({exc}).")
    logging.warning(f"No edit bench root is configured; the sibling hold uses {FALLBACK_EDIT_BENCH}.")
    return FALLBACK_EDIT_BENCH


class _BenchPlaces:
    """The edit benches one selection compares processing locations with.

    Attributes:
        old: the old bench folders, edit_bench_root()'s first, then each one
            the places settings name (layout3d.edit_bench_roots without the
            job bench parent).
        job_parent: <local processing>/manual_edit, the parent of every job
            bench of the new places.
        is_on_bench: layout3d.is_on_edit_bench bound to the places settings.
    """

    def __init__(self, old, job_parent, is_on_bench):
        self.old = tuple(old)
        self.job_parent = job_parent
        self.is_on_bench = is_on_bench


def _one_line(exc) -> str:
    """An exception's message on one line, without a closing full stop."""
    return " ".join(str(exc).split()).rstrip(".")


def _shown_location(location: str) -> str:
    """A processing location as a hold sentence quotes it, shortened past LOCATION_SHOWN_MAX characters."""
    if len(location) <= LOCATION_SHOWN_MAX:
        return location
    return location[:LOCATION_SHOWN_MAX] + SHORTENED_MARK


def edit_bench_check():
    """The question the sibling hold asks of a processing location: which edit bench is it on?

    The benches are the old bench edit_bench_root() names and every bench
    the 3D path library's places settings name: each old bench folder, and
    each job folder directly inside <local processing>/manual_edit, where a
    manual edit job on the new places works (layout3d.is_on_edit_bench). A
    location is compared as written and with its links resolved, so a link
    into a bench is held too; one holding a '.' or '..' part is held as
    written, never compared.

    Returns:
        A function of one processing location that gives the words after
        "<sibling id> " in a hold sentence ("sits on the edit bench
        /mnt/tear/3d/processing/manual_edit/<job folder>", or why the
        location cannot be compared), or None when it is on no bench. A
        blank location or a server copy ("host:/volume...") is on no bench.

    Raises:
        RuntimeError: one whole sentence (BENCH_LIBRARY_UNREADABLE) when the
            path library cannot be imported or its places settings cannot be
            read. The selection stops before any folder is prepared, as when
            the registry library is missing, so a project on a job bench is
            never let through for want of the settings that name it.
    """
    old_root = edit_bench_root()
    try:
        layout = _shared_library("layout3d")
        settings = layout.load_settings()
        job_parent = layout.local_stage_folder(settings, MANUAL_EDIT_STAGE).path
        library_old = [root for root in layout.edit_bench_roots(settings) if root != job_parent]
    except (ImportError, OSError, ValueError) as exc:   # layout3d.LayoutError is a ValueError
        raise RuntimeError(BENCH_LIBRARY_UNREADABLE.format(reason=_one_line(exc))) from exc
    places = _BenchPlaces([old_root] + library_old, job_parent, lambda path: layout.is_on_edit_bench(settings, path))
    return lambda location: _bench_words(location, places)


def _bench_words(location, places: _BenchPlaces):
    """The hold words for one processing location (see edit_bench_check), or None when it is on no bench."""
    location = "" if location is None else str(location).strip()
    if not location.startswith("/"):
        return None
    if any(part in (".", "..") for part in location.split("/")):
        return BENCH_NOT_PLAIN.format(path=_shown_location(location))
    try:
        for form in dict.fromkeys((location, os.path.realpath(location))):
            bench = _bench_folder(form, places)
            if bench:
                return f"{ON_EDIT_BENCH} {bench}"
    except ValueError as exc:   # a NUL byte, or text the library refuses as a stored path (LayoutError)
        return BENCH_PATH_UNREADABLE.format(path=_shown_location(location), reason=_one_line(exc))
    return None


def _bench_folder(form: str, places: _BenchPlaces):
    """The bench folder a normalised local path sits on: an old bench, or the job folder under the job parent."""
    for bench in places.old:
        if _under(form, bench):
            return os.path.normpath(bench)
    if not places.is_on_bench(form):
        return None
    prefix = places.job_parent.rstrip("/") + "/"
    if form.startswith(prefix):
        return prefix + form[len(prefix):].split("/", 1)[0]
    return form


def _rows_by_transect(rows) -> dict:
    """{(site, transect): [rows]} over every registry row, the process box ticked or not."""
    grouped = {}
    for r in rows:
        grouped.setdefault((r.get("site"), r.get("transect")), []).append(r)
    return grouped


def _under(path: str, root: str) -> bool:
    """True when the local `path` is `root` or sits inside it (a prefix alone is not enough)."""
    if not path.startswith("/") or not root:
        return False
    path, root = os.path.normpath(path), os.path.normpath(root)
    return path == root or path.startswith(root.rstrip("/") + "/")


def _hold_facts() -> dict:
    """Every row's registry facts, every section, as {readable_id: {section: {key: {"value": ...}}}}; {} outside
    TCRMP mode. The voyager2 reservation and the continuation hold are both read from it."""
    return registry_client.all_fact_sections_by_id() or {}


def _continuation_hold(row, siblings, facts_by_id, hold_id):
    """The hold sentence when a row of the transect, this row included, carries a continuation hold that is not
    `hold_id`, else None."""
    label = f"{row.get('site')}_{row.get('transect')}"
    ids = [sib.get("readable_id") for sib in siblings]
    if row.get("readable_id") not in ids:
        ids.append(row.get("readable_id"))
    for short_id in ids:
        held_by, copy = continuation.hold_of(facts_by_id, short_id)
        if held_by and held_by != hold_id:
            return continuation.held_sentence(label, held_by, copy)
    return None


def _sibling_hold(row, siblings, facts_by_id, edit_bench_root, hold_id=None):
    """Why a sibling holds this row's transect, or None when none does.

    A copy of the Voyager setup window's sibling rule (spec D section 5.4;
    Voyager 1 does not import from the desktop). A sibling (same site and
    transect, the process box ticked or not) holds the transect when its
    manual_edit_status (stripped, never case-folded, as the registry's rule)
    is not blank or awaiting, when it carries a non-blank
    voyager2.reserved_by fact, or when its processing_location is on an
    edit bench. A status longer than SIBLING_STATUS_SHOWN_MAX is shortened
    in the sentence. The desktop test test_voyager_sibling_hold.py keeps
    this copy's sentences identical to voyager_setup.sibling_hold and the
    driver's wiring._sibling_hold, which take one bench folder as text; a
    selection passes edit_bench_check() instead, which also knows the job
    benches of the new places and names the bench in the sentence.

    First, a continuation hold (registry facts section CONTINUATION_SECTION,
    key held_by) on any row of the transect, this row included, holds it
    unless it is `hold_id`, the hold of the caller's own turn; a matching
    hold never lets anything else through.

    Parameters:
        row: the registry row being selected.
        siblings: the rows of its transect (the row itself is ignored).
        facts_by_id: {readable_id: {"voyager2": {"reserved_by": {"value": ...}},
            "continuation": {"held_by": ..., "copy": ...}}}.
        edit_bench_root: one edit bench folder as text (the shared sentence
            "sits on the edit bench"), or the function edit_bench_check()
            returns (the sentence names the bench folder).
        hold_id: the --hold-id of this run, or None.

    Returns:
        "MRS_T1 is held: MRS_T1_2024ann is in manual edit (editing)", or a
        sentence naming the reservation or the edit bench, or None.
    """
    held = _continuation_hold(row, siblings, facts_by_id, hold_id)
    if held:
        return held
    label = f"{row.get('site')}_{row.get('transect')}"
    for sib in siblings:
        sid = sib.get("readable_id")
        if sid == row.get("readable_id"):
            continue
        status = "" if sib.get("manual_edit_status") is None else str(sib.get("manual_edit_status")).strip()
        if status not in SIBLING_FREE_STATUSES:
            shown = (status if len(status) <= SIBLING_STATUS_SHOWN_MAX
                     else status[:SIBLING_STATUS_SHOWN_MAX] + SHORTENED_MARK)
            return f"{label} is held: {sid} is in manual edit ({shown})"
        owner = ((facts_by_id.get(sid) or {}).get(VOYAGER2_SECTION) or {}).get(RESERVED_BY_KEY) or {}
        owner = str(owner.get("value") or "").strip() if isinstance(owner, dict) else ""
        if owner:
            return f"{label} is held: {sid} is reserved by Voyager 2 turn {owner}"
        words = _bench_hold_words(sib.get("processing_location"), edit_bench_root)
        if words:
            return f"{label} is held: {sid} {words}"
    return None


def _bench_hold_words(location, edit_bench_root):
    """The hold words for a sibling's processing location, or None: see _sibling_hold's edit_bench_root."""
    if callable(edit_bench_root):
        return edit_bench_root(location)
    return ON_EDIT_BENCH if _under(str(location or "").strip(), edit_bench_root) else None


# ---------------------------------------------------------------------------
# The reference step: finished seasons appended into a job's own project
# ---------------------------------------------------------------------------
REFERENCE_SCRIPT = "reference_seasons.py"
REFERENCE_INPUT_SUFFIX = "_reference_seasons_in.json"
REFERENCE_REPORT_SUFFIX = "_reference_seasons.json"
RUN_RECORD_FILE = "analysis_params.yaml"
RUN_RECORD_REFERENCES_KEY = "reference_seasons"


def reference_project_paths(references) -> dict:
    """{short id: where its finished season and project live}, built through the 3D path library.

    Each entry: short_id, copy_id, place, season_folder (the season's folder
    on its place), project (<short id>.psx in it) and fetched_psx (the copy
    on this machine the step appends). Read before any Metashape start, so a
    reference whose place is not a finished place stops the run first.

    Raises:
        RuntimeError: naming the season, when the places settings cannot be
            read or the place is not a finished (or cold) place.
    """
    layout3d = _shared_library("layout3d")
    naming = _naming3d()
    try:
        settings = layout3d.load_settings()
        out = {}
        for entry in references:
            short_id = entry["short_id"]
            parts = naming.id_parts(short_id)
            place = layout3d.place_named(settings, entry["place"])
            folder = layout3d.season_folder(place, f"{parts['year']}{parts['token']}", short_id)
            project = layout3d.Located(place, f"{folder.relative}/{short_id}.psx")
            out[short_id] = {"short_id": short_id, "copy_id": entry["copy_id"], "place": place.name,
                             "season_folder": folder.path, "project": project.path, "fetched_psx": entry["psx"]}
    except ValueError as exc:
        raise RuntimeError(f"A reference season could not be placed through the places settings: {exc}") from exc
    return out


def _job_psx(project_dir: Path, job_ids) -> tuple:
    """(the psx step 1 built for this job in `project_dir`, its transect name), or (None, None).

    Raises:
        RuntimeError: when the job's complete rows name more than one psx in the folder.
    """
    rows = [r for r in (registry_client.all_rows() or []) if r.get("readable_id") in job_ids
            and r.get("step1_status") == "complete" and r.get("psx_file")
            and os.path.normpath(os.path.dirname(r["psx_file"])) == os.path.normpath(str(project_dir))]
    found = sorted({r["psx_file"] for r in rows})
    if not found:
        return None, None
    if len(found) > 1:
        raise RuntimeError(f"The job's seasons in {project_dir} sit in {len(found)} projects "
                           f"({', '.join(os.path.basename(f) for f in found)}); the reference step appends "
                           "into one project of the job's own.")
    return found[0], f"{rows[0]['site']}_{rows[0]['transect']}"


def _run_reference_step(project_dir: Path, psx: str, references: list, metashape_path: str,
                        transect: str) -> dict:
    """Run src/reference_seasons.py under Metashape on `psx` while holding the folder's lock; return its report.

    Raises:
        RuntimeError: when the lock is held elsewhere, or the step stopped (its reason quoted).
    """
    reports = project_dir / "reports"
    listing = reports / f"{transect}{REFERENCE_INPUT_SUFFIX}"
    report_path = reports / f"{transect}{REFERENCE_REPORT_SUFFIX}"
    lock = acquire_processing_lock(project_dir)
    if lock is None:
        raise RuntimeError(f"{transect}: the reference step cannot start, because another process holds the "
                           f"lock of {project_dir}.")
    try:
        listing.write_text(json.dumps(references, indent=1) + "\n", encoding="utf-8")
        # A report left by an earlier run is never read as this run's answer.
        report_path.unlink(missing_ok=True)
        cmd = [metashape_path, "-r", str(SRC_DIR / REFERENCE_SCRIPT), "--psx", psx,
               "--references", str(listing), "--report", str(report_path)]
        print(f"  Running: {' '.join(cmd)}")
        # The step asks nothing, so it never holds the run's keyboard.
        done = subprocess.run(cmd, env=os.environ.copy(), cwd=str(GITHUB_REPO_DIR), stdin=subprocess.DEVNULL)
    finally:
        release_processing_lock(lock)
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        report = {"ok": False, "error": f"it wrote no readable report at {report_path} ({exc})"}
    if done.returncode != 0 or not report.get("ok"):
        raise RuntimeError(f"{transect}: the reference step stopped (exit {done.returncode}): "
                           f"{report.get('error') or 'no reason given'}")
    return report


def record_reference_seasons(run_dir, entries: list) -> None:
    """Add the reference seasons used to the run record (inprocess/run_*/analysis_params.yaml), keeping the rest.

    A run without a record (its creation failed earlier) gets a printed line instead.
    """
    if not run_dir:
        print("  Warning: this run has no run record, so the reference seasons used are not written into one.")
        return
    path = Path(run_dir) / RUN_RECORD_FILE
    try:
        record = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        record.setdefault(RUN_RECORD_REFERENCES_KEY, []).extend(entries)
        path.write_text(yaml.dump(record, default_flow_style=False, sort_keys=False, allow_unicode=True),
                        encoding="utf-8")
    except (OSError, yaml.YAMLError) as exc:
        print(f"  Warning: the reference seasons used could not be written into {path}: {exc}")


def _job_ids(args, rows) -> set:
    """The readable ids of this job: every --ids entry (finished seasons included), plus the rows selected."""
    named = {i.strip() for i in (getattr(args, "ids", None) or "").split(",") if i.strip()}
    return named | {r["readable_id"] for r in rows}


def _finished_job_folders(job_ids) -> list:
    """The processing folders of this job's seasons that finished step 1 before this run (a resumed job)."""
    return [Path(r["processing_location"]) for r in (registry_client.all_rows() or [])
            if r.get("readable_id") in job_ids and r.get("step1_status") == "complete"
            and r.get("processing_location") and os.path.isdir(r["processing_location"])]


def _reference_step_alone(args, references: list, metashape_path: str) -> None:
    """The reference step for a job whose every season finished step 1 earlier (a run stopped before it).

    Exits 1 with the reason when the step stops, as a failed run does.
    """
    job_ids = _job_ids(args, [])
    if not job_ids:
        return
    try:
        append_reference_seasons(_finished_job_folders(job_ids), job_ids, references, metashape_path, None)
    except RuntimeError as exc:
        print(f"\nERROR: {exc}")
        sys.exit(1)


def append_reference_seasons(project_dirs, job_ids, references: list, metashape_path: str, run_dir) -> None:
    """The reference step for every processing folder this run built: once per folder, after step 1.

    A folder whose job has no complete season, or whose transect has no
    reference, is passed with one line. The seasons used go into the run record.

    Raises:
        RuntimeError: from reference_project_paths, _job_psx or _run_reference_step.
    """
    banner("REFERENCE SEASONS")
    paths = reference_project_paths(references)
    by_transect = {}
    for entry in references:
        by_transect.setdefault(reference_seasons.transect_of(entry["short_id"]), []).append(entry)
    for project_dir in dict.fromkeys(project_dirs):
        psx, transect = _job_psx(Path(project_dir), job_ids)
        if psx is None:
            print(f"  {project_dir}: no season of this job finished step 1, so no reference is appended.")
            continue
        chosen = by_transect.get(transect, [])
        if not chosen:
            print(f"  {transect}: no reference season was fetched; the build goes on without one.")
            continue
        report = _run_reference_step(Path(project_dir), psx, chosen, metashape_path, transect)
        used = [entry["short_id"] for entry in report.get("appended", [])] + list(report.get("already", []))
        print(f"  {transect}: {', '.join(used)} in {os.path.basename(psx)} as reference chunks.")
        record_reference_seasons(run_dir, [dict(paths[sid], appended_into=psx) for sid in used])


def read_max_chunks_per_psx(project_dir) -> int:
    """processing.max_chunks_per_psx of a processing folder's analysis_params.yaml; the default when the file or
    the key is missing, said in one line when the file cannot be read."""
    params_path = Path(project_dir) / "analysis_params.yaml"
    if not params_path.is_file():
        return DEFAULT_MAX_CHUNKS_PER_PSX
    try:
        params = yaml.safe_load(params_path.read_text()) or {}
        return int((params.get("processing") or {}).get("max_chunks_per_psx", DEFAULT_MAX_CHUNKS_PER_PSX))
    except Exception as exc:  # silent-ok: said below; the cap only bounds the chunk count the check allows
        print(f"  Warning: the chunk limit could not be read from {params_path} ({type(exc).__name__}: {exc}); "
              f"the continuation check uses {DEFAULT_MAX_CHUNKS_PER_PSX}.")
        return DEFAULT_MAX_CHUNKS_PER_PSX


def continuation_refusal(c, rows: list, skipped: list, hold_id: str) -> str:
    """The one sentence refusing a continuation before anything is touched, or "" when it may build.

    In order: a time point the selection skipped (held by another turn,
    already built, no video folder, in manual edit) gives its reason; an
    asked time point missing from the registry is named; every row of the
    transect must carry this turn's hold (continuation.hold_refusal); then
    continuation.check_continuation reads the project and its before record.
    Nothing is written by any of them.
    """
    for row, reason in skipped:
        return f"{row['readable_id']} cannot be added: {reason}."
    selected = [r["readable_id"] for r in rows]
    missing = [short_id for short_id in c.new_ids if short_id not in selected]
    if missing:
        return f"{', '.join(missing)} is not a row of the registry, so nothing was built."
    first = rows[0]
    transect_rows = _rows_by_transect(registry_client.all_rows() or []).get(
        (first.get("site"), first.get("transect")), [])
    sentence = continuation.hold_refusal(f"{first.get('site')}_{first.get('transect')}", transect_rows,
                                         _hold_facts(), hold_id)
    if sentence:
        return sentence
    try:
        psx = continuation.checked_path(c.psx, "The project")
        folder = os.path.dirname(psx)
        continuation.check_continuation(c, cap=read_max_chunks_per_psx(folder),
                                        frames_dir=os.path.join(folder, "frames"),
                                        say=lambda line: print(f"  {line}", flush=True))
    except continuation.ContinuationRefused as exc:
        return str(exc)
    except (OSError, ValueError) as exc:
        # A file that vanished or could not be read while the folder was read: nothing was touched, so it is a
        # refusal like any other difference, with its result, never a crash without one.
        return (f"The continuation check could not finish ({type(exc).__name__}: {exc}), so nothing was "
                "built.")
    return ""


def _refuse_continuation(args, c, sentence: str, run_dir, started_at: str) -> None:
    """Write a refused result for every time point the continuation asked for, in the run's own folder
    `run_dir` (None: said on the console only), say the sentence, and exit with CONTINUATION_REFUSED_EXIT; the
    project folder is never written."""
    context = _result_context(args, run_dir, started_at)
    for short_id in c.new_ids:
        _record_result(short_id, context, refusal=sentence)
    print(f"\nREFUSED: the continuation of {c.psx} was refused before anything was touched: {sentence}")
    sys.exit(CONTINUATION_REFUSED_EXIT)


def run_tcrmp_mode(args, metashape_path: str) -> None:
    start_time = time.time()

    print("\nSelecting TCRMP timepoints from the registry...")
    skipped = []
    rows = select_rows(args, skipped=skipped)
    _CONTINUATION_ENV.clear()
    continuing = getattr(args, "continuation", None)
    if continuing is not None:
        print(f"  Checking the continuation of {continuing.psx} against its before record {continuing.manifest}...")
        sentence = continuation_refusal(continuing, rows, skipped, getattr(args, "hold_id", None))
        if sentence:
            refused_run_dir = None
            try:
                refused_run_dir = create_vicarius_run(resolve_purpose(args), "")
                print(f"\n  VICARIUS run created: {refused_run_dir.name}")
            except Exception as e:  # silent-ok: said; without a run folder the refusal is said on the console only
                print(f"\n  Warning: Could not create VICARIUS run: {e}")
            _refuse_continuation(args, continuing, sentence, refused_run_dir, time_point_result.now_ast())
        print(f"  The continuation may build: the project's chunks are {', '.join(continuing.expect)} as "
              "expected, and every file matches its before record.")
        _CONTINUATION_ENV[continuation.ENV_NAME] = continuation.to_env(continuing)
    own_project = bool(getattr(args, "own_project_per_job", False))
    references = getattr(args, "reference_list", None) or []
    started_at = time_point_result.now_ast()
    if not rows:
        print("  No TCRMP timepoints selected (nothing pending, or the filters matched nothing).")
        if skipped and _asked_by_name(args):
            # The time points the caller named were all skipped: their results
            # need a folder this run owns, so the run makes its record folder.
            skip_run_dir = None
            try:
                skip_run_dir = create_vicarius_run(resolve_purpose(args), "")
                print(f"\n  VICARIUS run created: {skip_run_dir.name}")
            except Exception as e:
                print(f"\n  Warning: Could not create VICARIUS run: {e}")
            _record_skipped_results(skipped, _result_context(args, skip_run_dir, started_at), args)
        if own_project and references:
            _reference_step_alone(args, references, metashape_path)
        return
    print(f"  Selected {len(rows)} timepoint(s):")
    for r in rows:
        print(f"    {r['readable_id']}  ({r.get('original_videos', '')})")

    banner("PURPOSE (Commandment VI)")
    purpose = resolve_purpose(args)

    vicarius_run_dir = None
    try:
        vicarius_run_dir = create_vicarius_run(purpose, "")
        print(f"\n  VICARIUS run created: {vicarius_run_dir.name}")
    except Exception as e:
        print(f"\n  Warning: Could not create VICARIUS run: {e}")
        print("  Continuing without VICARIUS run tracking.")

    start_event = None
    if VICARIUS_LOGGING:
        try:
            log = get_log()
            start_event = log.process_start(
                module=MODULE_NAME,
                purpose=purpose,
                inputs=[r["readable_id"] for r in rows],
                notes=_gpu_traffic_notes(),
            )
        except Exception as e:
            print(f"  Warning: VICARIUS logging failed: {e}")

    banner("SUMMARY")
    print(f"  Mode:        TCRMP registry")
    print(f"  Timepoints:  {len(rows)}")
    for r in rows:
        print(f"    {r['readable_id']}")
    print(f"  Purpose:     {purpose}")
    print()
    _confirm_proceed(args)

    opened_params_for = set()
    processed_dirs = []
    disk_failed = []
    result_context = _result_context(args, vicarius_run_dir, started_at)
    _record_skipped_results(skipped, result_context, args)
    prepared_folders = {}
    readable_id = ""
    job_ids = _job_ids(args, rows) if own_project else None
    try:
        for row in rows:
            readable_id = row["readable_id"]
            banner(f"TIMEPOINT: {readable_id}")

            pending_resume_note = None
            if row.get("step1_status") == "running":
                # The registry thinks this row is mid-run. The flock on the
                # processing folder tells the truth: held means another
                # process really is working there (skip, never queue behind
                # it); free means the previous run was hard-killed and this
                # run resumes it from the latest stopping point.
                if processing_lock_held(row.get("processing_location")):
                    print(
                        f"  Skipping {readable_id}: another process is working "
                        "on this timepoint right now (its processing folder's "
                        "lock is held). This run will not wait for it; run "
                        "again later if the timepoint still needs processing."
                    )
                    _record_result(readable_id, result_context,
                                   refusal=f"Another process was working on {readable_id} "
                                           "(its processing folder's lock was held)")
                    continue
                stage = row.get("stage") or "unknown stage"
                stage_started = row.get("stage_started") or "unknown time"
                print(
                    f"  {readable_id}: the previous run was interrupted "
                    f"(stopped during {stage}, {stage_started}) and its lock "
                    "is free. Resuming; finished work is kept and processing "
                    "continues from the latest stopping point."
                )
                # Recorded only once processing actually starts (after the
                # disk check), so the registry never says "resumed" about a
                # run that was skipped before doing anything.
                pending_resume_note = (
                    f"resumed after interrupted run (stopped during {stage}, {stage_started})"
                )

            project_dir = prepare_tcrmp_folder(
                row,
                run_id=getattr(args, "run_id", None),
                params_version=getattr(args, "params_version", None),
                params_file=getattr(args, "params_file", None),
                job_ids=job_ids,
                project_dir=Path(os.path.dirname(continuing.psx)) if continuing is not None else None,
            )
            prepared_folders[(row.get("site"), row.get("transect"))] = project_dir

            # Hold the processing lock from here until step 1 launches, so
            # the whole prepare-and-extract window reads as RUNNING to the
            # atlas and to any concurrent driver (step 1 takes its own lock
            # in its own process).
            proc_lock = acquire_processing_lock(project_dir)
            if proc_lock is None:
                print(
                    f"  Skipping {readable_id}: another process is working "
                    "on this timepoint right now (its processing folder's "
                    "lock is held)."
                )
                _record_result(readable_id, result_context,
                               refusal=f"Another process was working on {readable_id} "
                                       "(its processing folder's lock was held)")
                continue
            result_context["owned"].add(str(project_dir))
            try:
                apply_param_overrides(project_dir, getattr(args, "param_pairs", None))
                print(f"  Processing folder: {project_dir}")
                _link_output(vicarius_run_dir, readable_id, project_dir)

                if not getattr(args, "force", False):
                    # A hard-killed --force run never reaches the finally that
                    # clears processing.force_rerun, so a stale true could make
                    # this normal run rebuild a manually edited chunk. Pin it
                    # false at the start of every non-force timepoint.
                    _set_force_rerun(project_dir, False)

                if not args.skip_vim and project_dir not in opened_params_for:
                    open_params_for_editing(project_dir)
                opened_params_for.add(project_dir)

                free_message = check_free_disk(project_dir)
                if free_message:
                    _skip_for_low_disk(readable_id, free_message)
                    disk_failed.append(readable_id)
                    _record_result(readable_id, result_context, folder=project_dir, refusal=free_message)
                    continue

                if pending_resume_note:
                    registry_note(readable_id, pending_resume_note)

                try:
                    run_step0(project_dir)
                except StepFailed as exc:
                    _record_result(readable_id, result_context, folder=project_dir, failure=str(exc))
                    raise
                if getattr(args, "force", False):
                    # select_rows let this row through on step1_status alone;
                    # step1.py skips on its own status.csv cell, so clear that
                    # too or the forced rerun would do nothing.
                    status_rows.reset_step1(project_dir, readable_id)
                    print(f"  --force: cleared the step 1 verdict for {readable_id} in status.csv")

                free_message = check_free_disk(project_dir)
                if free_message:
                    _skip_for_low_disk(readable_id, free_message)
                    disk_failed.append(readable_id)
                    _record_result(readable_id, result_context, folder=project_dir, refusal=free_message,
                                   refusal_stage="build")
                    continue

                _set_force_rerun(project_dir, bool(getattr(args, "force", False)))
            finally:
                release_processing_lock(proc_lock)

            try:
                run_step1(project_dir, metashape_path)
            except StepFailed as exc:
                result_context["step1_exit"][str(project_dir)] = exc.returncode
                _record_result(readable_id, result_context, folder=project_dir, step1_exit=exc.returncode,
                               failure=str(exc))
                raise
            finally:
                _set_force_rerun(project_dir, False)
            result_context["step1_exit"][str(project_dir)] = 0
            _reconcile_stage_after_step1(readable_id)
            _record_result(readable_id, result_context, folder=project_dir, step1_exit=0)
            print_manual_instructions(project_dir)
            processed_dirs.append(project_dir)

        if own_project and references:
            append_reference_seasons(processed_dirs + _finished_job_folders(job_ids), job_ids, references,
                                     metashape_path, vicarius_run_dir)

    except PipelinePaused as e:
        banner("PHASE 1 PAUSED")
        print()
        print(f"  {e}")
        print(
            f"  Re-run {MODULE_NAME} with the same selection to resume "
            "(extracted / reconstructed timepoints are skipped)."
        )
        print()
        if VICARIUS_LOGGING and start_event:
            try:
                log = get_log()
                log.process_end(
                    module=MODULE_NAME,
                    status="paused",
                    duration_sec=time.time() - start_time,
                    parent_event_id=start_event,
                    notes=str(e),
                )
            except Exception as exc:  # silent-ok: best-effort processing-log write while already exiting; the real reason is reported by the raiser
                _warn_run_not_logged("paused", exc)
        sys.exit(PAUSE_EXIT_CODE)

    except RuntimeError as e:
        elapsed = time.time() - start_time
        print(f"\nERROR: {e}")
        _record_not_reached(rows, result_context, prepared_folders, readable_id or "the first time point", e)

        if VICARIUS_LOGGING and start_event:
            try:
                log = get_log()
                log.process_end(
                    module=MODULE_NAME,
                    status="failed",
                    duration_sec=elapsed,
                    parent_event_id=start_event,
                    notes=str(e),
                )
            except Exception as exc:  # silent-ok: best-effort processing-log write while already exiting; the real reason is reported by the raiser
                _warn_run_not_logged("failed", exc)

        sys.exit(1)

    elapsed = time.time() - start_time
    if VICARIUS_LOGGING and start_event:
        try:
            log = get_log()
            run_notes = f"Processed {len(processed_dirs)} TCRMP timepoint(s)"
            if disk_failed:
                run_notes += (
                    f"; skipped {len(disk_failed)} for low disk space: "
                    + ", ".join(disk_failed)
                )
            log.process_end(
                module=MODULE_NAME,
                status="failed" if disk_failed else "success",
                duration_sec=elapsed,
                outputs=[str(p) for p in processed_dirs],
                parent_event_id=start_event,
                notes=run_notes,
            )
        except Exception as exc:  # silent-ok: best-effort processing-log write while already exiting; the real reason is reported by the raiser
            _warn_run_not_logged("failed" if disk_failed else "success", exc)

    hours = elapsed / 3600
    if hours >= 1:
        print(f"\n  Total runtime: {hours:.1f} hours")
    else:
        minutes = elapsed / 60
        print(f"\n  Total runtime: {minutes:.1f} minutes")

    if disk_failed:
        print(
            f"\n  {len(disk_failed)} timepoint(s) were skipped because the "
            f"processing drive is low on space: {', '.join(disk_failed)}. "
            "Free disk space (or lower processing.min_free_disk_gb) and run "
            "again to process them."
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# Non-TCRMP mode: plain --input/--project, no registry, no copying
# ---------------------------------------------------------------------------


def prompt_inputs(assume_yes: bool = False) -> tuple:
    """Interactive prompts for input_path and project_dir (non-TCRMP only).

    Only reached when --input/--project were not both given. `assume_yes` is
    the run's --yes flag: paired with a non-interactive stdin check, it
    turns what would otherwise be an EOFError into a clear error explaining
    the missing flags, so a misconfigured hands-free launch fails fast
    instead of hanging.
    """
    if assume_yes or not _interactive():
        raise RuntimeError(
            "Non-TCRMP mode needs both --input and --project; neither can be "
            "prompted for under --yes or a non-interactive stdin."
        )

    banner("3D Phase 1 - Setup + Frame Extraction + Initial 3D Processing")
    print()
    print("This tool will guide you through:")
    print("  1. Detecting and validating your input files")
    print("  2. Setting up the project directory structure")
    print("  3. Running frame extraction (if video input)")
    print("  4. Running initial 3D processing in Metashape")
    print()

    input_path = input("Input folder path (videos OR frame folders): ").strip().strip("'\"")
    if not input_path:
        print("Error: Input path required.")
        sys.exit(1)

    project_dir = input("Project directory path (will be created if needed): ").strip().strip("'\"")
    if not project_dir:
        print("Error: Project directory required.")
        sys.exit(1)

    return Path(input_path).expanduser().resolve(), Path(project_dir).expanduser().resolve()


def detect_input_type(input_path: Path) -> str:
    """'video' when input_path holds video files (ffprobe-verified via
    videos.is_video - extension is never consulted), 'frames' when it holds
    subdirectories of images."""
    if videos_mod.list_videos(str(input_path)):
        return "video"

    for subdir in sorted(input_path.iterdir()):
        if subdir.is_dir() and not subdir.name.startswith("."):
            images = [f for f in subdir.iterdir() if f.suffix.lower() in IMAGE_EXTENSIONS]
            if images:
                return "frames"

    raise ValueError(
        f"No video files or frame directories found in {input_path}\n"
        f"Frame directories need images with extensions: {', '.join(sorted(IMAGE_EXTENSIONS))}"
    )


def collect_input_ids(input_path: Path, input_type: str) -> dict:
    """Non-TCRMP ids = the original file name without extension (video, one
    id per file - no multi-part merging) or the subdirectory name as-is
    (frames). Returns {id: [source name(s)]}."""
    if input_type == "video":
        names = videos_mod.list_videos(str(input_path))
        return videos_mod.group_parts(names, tcrmp=False)
    return {
        d.name: [d.name]
        for d in sorted(input_path.iterdir())
        if d.is_dir() and not d.name.startswith(".")
    }


def setup_project(project_dir: Path, input_path: Path, input_type: str, ids: dict,
                  params_file=None) -> None:
    """Create the project workspace. Frame-folder input is symlinked
    (read-only) into frames/; video input is read in place from
    input_path - nothing is copied or linked into the project for video
    input, so step0 (Task 10) reads processing.video_input_dir from
    analysis_params.yaml to find the source videos. `params_file` (the
    validated --params-file) seeds a new project's analysis_params.yaml in
    place of the module template; an existing file is kept as before.
    """
    banner("PROJECT SETUP")

    print("  Creating directory structure...")
    for sub in ("frames", "reports", "console"):
        (project_dir / sub).mkdir(parents=True, exist_ok=True)

    print("  Setting up Python environment...")
    create_venv(project_dir)

    params_dst = project_dir / "analysis_params.yaml"
    if not seed_folder_params(project_dir, params_file, indent="  ") and params_file is None:
        print("  analysis_params.yaml already exists, keeping existing.")
    set_params_path(params_dst, "processing.tcrmp", "false")

    if input_type == "frames":
        frames_dir = project_dir / "frames"
        print("  Linking frame directories into frames/ (read-only input)...")
        for name in ids:
            src = input_path / name
            dst = frames_dir / name
            if dst.exists():
                print(f"    {name} already exists, skipping.")
                continue
            print(f"    Linking {name}/...")
            os.symlink(str(src.resolve()), str(dst))
    else:
        set_params_path(params_dst, "processing.video_input_dir", json.dumps(str(input_path)))
        print(f"  Videos will be read in place from {input_path} (no copy, no link).")

    print("  Project setup complete.")


def run_non_tcrmp_mode(args, metashape_path: str) -> None:
    start_time = time.time()

    if args.input and args.project:
        input_path = args.input.expanduser().resolve()
        project_dir = args.project.expanduser().resolve()
    else:
        input_path, project_dir = prompt_inputs(args.yes)

    if not input_path.exists() or not input_path.is_dir():
        print(f"Error: Input path does not exist or is not a directory: {input_path}")
        sys.exit(1)

    print("\nDetecting input type...")
    input_type = detect_input_type(input_path)
    print(f"  Detected: {input_type}")
    if input_type == "video":
        print("  Will run: Step 0 (frame extraction) -> Step 1 (3D processing)")
    else:
        print("  Will run: Step 1 (3D processing) [skipping Step 0]")
    print("  Videos/frames are read in place; nothing is copied or symlinked into the project"
          if input_type == "video" else
          "  Frame directories are symlinked into the project (read-only input).")

    ids = collect_input_ids(input_path, input_type)
    print(f"\n  Found {len(ids)} model(s):")
    for model_id in ids:
        print(f"    {model_id}")

    banner("PURPOSE (Commandment VI)")
    purpose = resolve_purpose(args)

    vicarius_run_dir = None
    try:
        vicarius_run_dir = create_vicarius_run(purpose, "")
        print(f"\n  VICARIUS run created: {vicarius_run_dir.name}")
    except Exception as e:
        print(f"\n  Warning: Could not create VICARIUS run: {e}")
        print("  Continuing without VICARIUS run tracking.")

    start_event = None
    if VICARIUS_LOGGING:
        try:
            log = get_log()
            start_event = log.process_start(
                module=MODULE_NAME,
                purpose=purpose,
                inputs=[str(input_path)],
                notes=_gpu_traffic_notes(),
            )
        except Exception as e:
            print(f"  Warning: VICARIUS logging failed: {e}")

    banner("SUMMARY")
    print(f"  Input:       {input_path}")
    print(f"  Input type:  {input_type}")
    print(f"  Models:      {len(ids)}")
    print(f"  Project dir: {project_dir}")
    print(f"  Purpose:     {purpose}")
    print()
    _confirm_proceed(args)

    try:
        setup_project(project_dir, input_path, input_type, ids,
                      params_file=getattr(args, "params_file", None))
        apply_param_overrides(project_dir, getattr(args, "param_pairs", None))
    except Exception as e:
        print(f"\nError during project setup: {e}")
        sys.exit(1)

    _link_output(vicarius_run_dir, "project", project_dir)

    for model_id, sources in ids.items():
        original_videos = ", ".join(sources) if input_type == "video" else ""
        status_rows.write_identity_row(project_dir, original_videos, model_id)

    if not args.skip_vim:
        open_params_for_editing(project_dir)

    try:
        if not getattr(args, "force", False):
            # A hard-killed --force run never reaches the finally that clears
            # processing.force_rerun, so a stale true could make this normal
            # run rebuild a manually edited chunk. Pin it false at the start.
            _set_force_rerun(project_dir, False)

        # Same lock window as the TCRMP loop: held through extraction,
        # released before step 1 (which takes its own in its own process).
        proc_lock = acquire_processing_lock(project_dir)
        if proc_lock is None:
            raise RuntimeError(
                "Another process is working in this project folder right now "
                "(its .processing.lock is held). Run again once it finishes."
            )
        try:
            if input_type == "video":
                free_message = check_free_disk(project_dir)
                if free_message:
                    raise RuntimeError(
                        f"{free_message}. Free disk space (or lower "
                        "processing.min_free_disk_gb) and run again."
                    )
                run_step0(project_dir)

            free_message = check_free_disk(project_dir)
            if free_message:
                raise RuntimeError(
                    f"{free_message}. Free disk space (or lower "
                    "processing.min_free_disk_gb) and run again."
                )
        finally:
            release_processing_lock(proc_lock)

        _set_force_rerun(project_dir, bool(getattr(args, "force", False)))
        try:
            run_step1(project_dir, metashape_path)
        finally:
            _set_force_rerun(project_dir, False)

    except PipelinePaused as e:
        banner("PHASE 1 PAUSED")
        print()
        print(f"  {e}")
        print(
            f"  Re-run {MODULE_NAME} on the same project to resume "
            "(extracted / reconstructed models are skipped)."
        )
        print()
        if VICARIUS_LOGGING and start_event:
            try:
                log = get_log()
                log.process_end(
                    module=MODULE_NAME,
                    status="paused",
                    duration_sec=time.time() - start_time,
                    parent_event_id=start_event,
                    notes=str(e),
                )
            except Exception as exc:  # silent-ok: best-effort processing-log write while already exiting; the real reason is reported by the raiser
                _warn_run_not_logged("paused", exc)
        sys.exit(PAUSE_EXIT_CODE)

    except RuntimeError as e:
        elapsed = time.time() - start_time
        print(f"\nERROR: {e}")

        if VICARIUS_LOGGING and start_event:
            try:
                log = get_log()
                log.process_end(
                    module=MODULE_NAME,
                    status="failed",
                    duration_sec=elapsed,
                    parent_event_id=start_event,
                    notes=str(e),
                )
            except Exception as exc:  # silent-ok: best-effort processing-log write while already exiting; the real reason is reported by the raiser
                _warn_run_not_logged("failed", exc)

        sys.exit(1)

    print_manual_instructions(project_dir)

    elapsed = time.time() - start_time
    if VICARIUS_LOGGING and start_event:
        try:
            log = get_log()
            log.process_end(
                module=MODULE_NAME,
                status="success",
                duration_sec=elapsed,
                outputs=[str(project_dir)],
                parent_event_id=start_event,
                notes=f"Processed {len(ids)} model(s), input_type={input_type}",
            )
        except Exception as exc:  # silent-ok: best-effort processing-log write while already exiting; the real reason is reported by the raiser
            _warn_run_not_logged("success", exc)

    hours = elapsed / 3600
    if hours >= 1:
        print(f"\n  Total runtime: {hours:.1f} hours")
    else:
        minutes = elapsed / 60
        print(f"\n  Total runtime: {minutes:.1f} minutes")


def build_parser() -> argparse.ArgumentParser:
    """The command-line parser: every flag the VICARIUS runner's flag_map
    emits, plus the run identity flags the Voyager 1 setup page sends."""
    parser = argparse.ArgumentParser(
        description="3D Phase 1: Setup + Frame Extraction + Initial 3D Processing"
    )
    parser.add_argument(
        "--tcrmp", dest="tcrmp", action="store_true", default=True,
        help="Registry-driven mode (default): select TCRMP timepoints from the shared "
        "3D registry and process each in a folder beside its video's folder. No --input/--project needed.",
    )
    parser.add_argument(
        "--no-tcrmp", dest="tcrmp", action="store_false",
        help="Process a plain --input/--project pair instead (original names, no registry).",
    )
    parser.add_argument(
        "--ids", type=str, default=None,
        help="TCRMP mode: comma-separated readable ids to process, e.g. "
        "MRS_T1_2023ann,MRS_T1_2024_pbl. Unset selects by --site/--transect, or, if those "
        "are also unset, every pending timepoint.",
    )
    parser.add_argument("--site", type=str, default=None, help="TCRMP mode: registry site code to select, e.g. MRS.")
    parser.add_argument(
        "--transect", type=str, default=None, help="TCRMP mode: registry transect code to select, e.g. T1."
    )
    parser.add_argument(
        "--force", action="store_true",
        help="TCRMP mode: reprocess timepoints whose step1_status is already complete.",
    )
    parser.add_argument(
        "--input", "-i", type=Path, default=None,
        help="Non-TCRMP mode: input folder path (videos OR frame folders).",
    )
    parser.add_argument(
        "--project", "-p", type=Path, default=None,
        help="Non-TCRMP mode: project directory path (created if needed). Ignored in TCRMP "
        "mode, where each timepoint's folder is derived from the registry.",
    )
    parser.add_argument(
        "--skip-vim",
        action="store_true",
        help="Skip opening analysis_params.yaml in vim",
    )
    parser.add_argument(
        "--purpose",
        type=str,
        default=None,
        help="Run purpose (Commandment VI). When set, the interactive purpose "
        "prompt is skipped - used by the VICARIUS UI which collects this in "
        "the form.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip the SUMMARY confirmation prompt. Used by the VICARIUS UI "
        "to run non-interactively when all inputs come from the form.",
    )
    parser.add_argument(
        "--param",
        action="append",
        default=[],
        metavar="DOTTED.PATH=VALUE",
        help="Set one key in the project's analysis_params.yaml before the steps "
        "read it, e.g. --param processing.frames_per_transect=300. Repeatable, and "
        "section aware: processing.step1_products.smooth_strength and "
        "processing.metashape.defaults.smooth_strength are different keys. This is "
        "how the VICARIUS UI form reaches a TCRMP run, whose processing folder does "
        "not exist yet at launch.",
    )
    parser.add_argument(
        "--run-id", dest="run_id", type=str, default=None,
        help="TCRMP mode: the run id the Voyager 1 setup page minted (for example "
        "TCRMP_3sep26_LO_MRS3_23ann-25pbl), recorded as a voyager1 fact on every "
        "selected registry row so the atlas can name the run.",
    )
    parser.add_argument(
        "--params-version", dest="params_version", type=str, default=None,
        help="TCRMP mode: the voyagerparams version the parameters came from (for "
        "example v1.2.0 or custom/<run id>), recorded as a voyager1 fact beside the run id.",
    )
    parser.add_argument(
        "--params-file", dest="params_file", type=str, default=None,
        metavar="PATH",
        help="Seed a NEW processing folder's analysis_params.yaml from this YAML file "
        "instead of the module template. The file must exist and hold a processing "
        "mapping. A folder that already has analysis_params.yaml keeps it and the "
        "file is ignored with a printed note; --param overrides apply either way.",
    )
    parser.add_argument(
        "--own-project-per-job", dest="own_project_per_job", action="store_true", default=False,
        help="TCRMP mode, sent only by the driver for a build on the new places: build the selected "
        "timepoints in a processing folder and psx of their own, never in another season set's, and count "
        "only their own chunks against processing.max_chunks_per_psx. Off by default.",
    )
    continuing = parser.add_argument_group(CONTINUATION_GROUP)
    continuing.add_argument(
        "--continue-project", dest="continue_project", type=str, default=None, metavar="PSX",
        help="TCRMP mode, sent only by the driver: add the one time point named by --ids to this built "
        "project (an absolute .psx path) as a new chunk, never rebuilding, renaming or removing a chunk "
        "already in it. Needs --expect-chunks, --before-manifest and --hold-id; refused (exit 2) before "
        "Metashape starts when the project is not exactly as recorded.",
    )
    continuing.add_argument(
        "--expect-chunks", dest="expect_chunks", type=str, default=None, metavar="IDS",
        help="With --continue-project: the comma-separated labels the project's chunks must carry, in key "
        "order, e.g. BTY_T2_2023ann,BTY_T2_2024ann,BTY_T2_2025_pbl.",
    )
    continuing.add_argument(
        "--before-manifest", dest="before_manifest", type=str, default=None, metavar="PATH",
        help="With --continue-project: the driver's before record of the project folder, an absolute path "
        "<transect folder>/record/continuation_<YYYYMMDD-HHMMSS>/before_manifest.json; every file must "
        "still match it apart from what a build may change or add.",
    )
    continuing.add_argument(
        "--hold-id", dest="hold_id", type=str, default=None, metavar="ID",
        help="The hold this turn wrote on the transect's registry rows (<batch id>/turn<NNN>): a hold "
        "carrying it lets this run through, any other hold refuses. Required with --continue-project, "
        "whose every row of the transect must carry it.",
    )
    parser.add_argument(
        "--reference-projects", dest="reference_projects", type=str, default=None, metavar="JSON",
        help="TCRMP mode, sent only by the driver with --own-project-per-job: a JSON list of "
        "{short_id, copy_id, psx, place}, one or two finished seasons of the transect fetched to this "
        "machine. After step 1 each is appended into the job's project as a reference chunk, oldest first.",
    )
    return parser


def finalize_args(parser: argparse.ArgumentParser, args) -> None:
    """Parse the --param pairs and validate the run identity flags in place,
    turning any ValueError into a parser error (exit 2) before any work."""
    try:
        args.param_pairs = parse_param_pairs(args.param)
        args.run_id = validate_run_id(args.run_id)
        args.params_version = validate_params_version(args.params_version)
        args.params_file = validate_params_file(args.params_file)
        args.reference_list = validate_reference_projects(args.reference_projects, args.own_project_per_job)
        args.hold_id = validate_hold_id(getattr(args, "hold_id", None))
        args.continuation = validate_continuation(args)
    except ValueError as exc:
        parser.error(str(exc))


def validate_hold_id(text):
    """The --hold-id text when it is a hold id, None when the flag is absent; ValueError otherwise."""
    return None if text is None else continuation.check_hold_id(text)


def validate_continuation(args):
    """The continuation the flags ask for (continuation.Continuation), or None without --continue-project.

    Raises:
        ValueError: one sentence, for a companion flag without
            --continue-project, a continuation in a run the driver did not
            start (step0_naming.started_by_driver), a missing companion, a
            flag a continuation never runs with, or a path that is not
            absolute.
    """
    psx = getattr(args, "continue_project", None)
    companions = (("--expect-chunks", getattr(args, "expect_chunks", None)),
                  ("--before-manifest", getattr(args, "before_manifest", None)))
    if psx is None:
        for flag, value in companions + (("--hold-id", getattr(args, "hold_id", None)),):
            if value is not None:
                raise ValueError(f"{flag} is used only with --continue-project")
        return None
    if not step0_naming.started_by_driver():
        raise ValueError(f"--continue-project is sent only by the driver's recovery of a missing time point, and "
                         f"this run was not started by the driver ({step0_naming.STARTED_BY_ENV} does not say "
                         f"{step0_naming.DRIVER}), so nothing was touched")
    for flag, value in companions + (("--hold-id", args.hold_id), ("--ids", getattr(args, "ids", None))):
        if not value:
            raise ValueError(f"--continue-project needs {flag}")
    if getattr(args, "force", False) or getattr(args, "own_project_per_job", False) or not args.tcrmp:
        raise ValueError("A continuation adds one missing time point to a built project in registry mode, so "
                         "it never runs with --force, --own-project-per-job or --no-tcrmp")
    return continuation.from_flags(psx, args.expect_chunks, args.before_manifest, args.ids, hold_id=args.hold_id)


def validate_reference_projects(text, own_project_per_job: bool) -> list:
    """The checked --reference-projects list (oldest season first), [] when the flag is absent.

    Only the shape is checked here (reference_seasons.check_references); the
    files are read by the reference step after step 1.

    Raises:
        ValueError: for a list the reference step would refuse, or references
            sent without --own-project-per-job (a reference season is appended
            only into a project of the job's own).
    """
    if text is None:
        return []
    if not own_project_per_job:
        raise ValueError("--reference-projects needs --own-project-per-job: reference seasons are appended "
                         "only into a project of the job's own")
    return reference_seasons.parse_reference_projects(text)


# The two GPU right-of-way answers a run starts on, the answer that means a
# manual edit window holds the memory, and what a card launch says to it
# (spec D 5.5).
GPU_PROCEED_DECISIONS = ("granted", "unregistered")
GPU_WAIT_DECISION = "wait"
GPU_WAIT_SUFFIX = "Start it again when the manual edit window has closed or memory is free."

# GPU traffic (spec docs/superpowers/specs/2026-09-28-gpu-traffic-design.md,
# section 12): whenever VOYAGER 1 is allowed on fewer than every card, the
# check's answer carries a human-readable "notice" string. This is the one
# format the stdout print and the process_start note both use for it, so a
# bare literal is never repeated between the two call sites.
GPU_NOTICE_LINE_FORMAT = "{notice}"

# A notice comes from the GPU traffic registry, which an admin edits through
# the matrix; flatten any control character in it (a newline, a tab, any
# other C0/DEL byte) to a single space so it always prints as one stdout
# line no matter what the stored text contains.
_GPU_NOTICE_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")

# The environment variable a launcher (vicarius_ui_os/runner.py, the driver,
# the queue) sets before spawning this script when it has already pinned a
# card; a bare shell invocation never sets it.
CUDA_VISIBLE_DEVICES_ENV = "CUDA_VISIBLE_DEVICES"
CUDA_DEVICE_ORDER_ENV = "CUDA_DEVICE_ORDER"

# The only two variables a GPU traffic answer's "env" is ever applied for
# (spec docs/superpowers/specs/2026-09-28-gpu-traffic-design.md section 7).
# A malformed or hostile answer naming anything else (LD_PRELOAD, PATH, an
# arbitrary variable) must never reach this process's environment: every
# other key is dropped and warned about, never applied.
GPU_ENV_ALLOWED_KEYS = frozenset({CUDA_VISIBLE_DEVICES_ENV, CUDA_DEVICE_ORDER_ENV})

# Set once by _print_gpu_traffic_notice() when the GPU check's answer carries
# a notice, so the later process_start() calls in run_tcrmp_mode() and
# run_non_tcrmp_mode() can fold it into the run's own notes without
# threading the check's answer dict through every function in between.
_GPU_TRAFFIC_NOTICE: "str | None" = None

# Set to True the first time gpu_claim.check() rejects the pid= keyword (an
# older gpu_claim.py copy not yet redeployed on this box), so the fallback in
# _check_gpu_right_of_way() logs once per process rather than every call.
_gpu_check_pid_kwarg_unsupported_logged = False

# Set by a desktop launcher (vicarius_ui_os/runner.py, the driver) that has
# already run its own right-of-way check, been granted, and set the card
# environment, before spawning this script inside a "Run in terminal"
# window: bash inside that terminal is not the claimed pid or its child, so
# this script's own startup check would otherwise be refused by the very
# claim the launcher made for it (a second self-refusal, found 2026-09-28,
# distinct from the same-process one the pid= fix above already closes).
# Exactly this string means skip the check; any other value or unset keeps
# today's check with pid (spec docs/superpowers/specs/2026-09-28-gpu-
# traffic-design.md section 7).
VICARIUS_GPU_LAUNCHER_CLAIM_ENV = "VICARIUS_GPU_LAUNCHER_CLAIM"
VICARIUS_GPU_LAUNCHER_CLAIM_VALUE = "1"

# The notice a gated launcher already resolved, carried through the
# environment instead of a check() answer since this script never calls
# check() when VICARIUS_GPU_LAUNCHER_CLAIM_ENV is set.
VICARIUS_GPU_NOTICE_ENV = "VICARIUS_GPU_NOTICE"


def _clean_gpu_notice(notice: str) -> str:
    """Flatten a GPU traffic notice to one printable line.

    Parameters:
        notice: the raw "notice" string from a gpu_claim.check() answer.

    Returns: the notice with every control character replaced by a single
    space and outer whitespace trimmed, so a hostile or corrupted value
    still prints as exactly one stdout line.
    """
    return _GPU_NOTICE_CONTROL_CHARS_RE.sub(" ", notice).strip()


def _emit_gpu_traffic_notice(notice) -> None:
    """Print and remember a GPU traffic notice string, if one is given.

    Parameters:
        notice: the raw notice value, from a gpu_claim.check() answer's
            "notice" field or from the VICARIUS_GPU_NOTICE_ENV environment
            variable a launcher set; anything other than a non-blank str is
            ignored.

    Returns:
        None. Prints the notice once, on its own stdout line, formatted by
        GPU_NOTICE_LINE_FORMAT (the progress window's summary tab and every
        launch path, including a bare shell, read stdout: spec docs/
        superpowers/specs/2026-09-28-gpu-traffic-design.md section 12), and
        stores it so the run's process_start log entry can carry it too
        (see _gpu_traffic_notes()). Does nothing when `notice` is absent,
        blank, or only control characters.
    """
    global _GPU_TRAFFIC_NOTICE
    if not isinstance(notice, str) or not notice.strip():
        return
    clean = _clean_gpu_notice(notice)
    if not clean:
        return
    _GPU_TRAFFIC_NOTICE = clean
    print(GPU_NOTICE_LINE_FORMAT.format(notice=clean))


def _print_gpu_traffic_notice(answer: dict) -> None:
    """Print and remember a GPU traffic notice, if the answer carries one.

    Parameters:
        answer: the gpu_claim.check() decision dict.

    Returns:
        None. Delegates to _emit_gpu_traffic_notice() with answer["notice"].
        Does nothing when the answer carries no "notice", which is always
        true of an "unregistered" answer under the shared GPU traffic
        contract.
    """
    _emit_gpu_traffic_notice(answer.get("notice") if isinstance(answer, dict) else None)


def _gpu_traffic_notes() -> "str | None":
    """The GPU traffic notice recorded for this run's process_start entry.

    Returns: the notice text _print_gpu_traffic_notice() last stored, or
    None when the GPU check carried none (spec section 12: "the notice
    appended to the run's start message").
    """
    return _GPU_TRAFFIC_NOTICE


def _apply_gpu_env(answer: dict) -> None:
    """Apply a granted GPU traffic answer's per-card environment.

    Parameters:
        answer: the gpu_claim.check() decision dict on a "granted" decision.

    Returns:
        None. Does nothing when CUDA_VISIBLE_DEVICES is already set in
        os.environ: a launcher that spawned this script has already pinned
        a card, and this only fills the gap a bare shell leaves (spec docs/
        superpowers/specs/2026-09-28-gpu-traffic-design.md section 7).
        Otherwise merges gpu_claim.launch_env(answer) into os.environ so
        run_step1()'s subprocess call and ffmpeg's CUDA decoding inherit it,
        applying only the keys in GPU_ENV_ALLOWED_KEYS: an answer must never
        be able to set an arbitrary variable (LD_PRELOAD, PATH, anything
        else) on this process, so any other key is dropped with one warning
        naming what was dropped. Warns on stderr and changes nothing when
        the answer's "env" is not a mapping, when launch_env() raises, or
        when it returns anything other than a dict: an optional per-card
        pin must never be the reason a multi-day reconstruction fails to
        start.
    """
    if CUDA_VISIBLE_DEVICES_ENV in os.environ:
        return
    raw_env = answer.get("env") if isinstance(answer, dict) else None
    if raw_env is not None and not isinstance(raw_env, dict):
        print(
            f"gpu_claim: the GPU traffic answer's env field was a "
            f"{type(raw_env).__name__}, not a mapping; ignoring it.",
            file=sys.stderr,
        )
    try:
        env = gpu_claim.launch_env(answer)
    except Exception as exc:  # noqa: BLE001 - an optional pin must not stop the run
        print(
            f"gpu_claim: launch_env failed ({exc}); proceeding without a "
            "per-card pin",
            file=sys.stderr,
        )
        return
    if not isinstance(env, dict):
        print(
            "gpu_claim: launch_env did not return a mapping; proceeding "
            "without a per-card pin",
            file=sys.stderr,
        )
        return
    dropped = []
    for key, value in env.items():
        if not (isinstance(key, str) and isinstance(value, str)):
            continue
        if key not in GPU_ENV_ALLOWED_KEYS:
            dropped.append(key)
            continue
        os.environ[key] = value
    if dropped:
        print(
            "gpu_claim: the GPU traffic answer's env named "
            f"{', '.join(sorted(dropped))}, which this launcher never "
            f"applies (only {', '.join(sorted(GPU_ENV_ALLOWED_KEYS))} are); dropped.",
            file=sys.stderr,
        )


def _check_gpu_right_of_way() -> None:
    """Ask VICARIUS whether VOYAGER may touch a card right now, and stop if not.

    Parameters: none.
    Returns:
        None. Returns silently on a "granted" or "unregistered" decision:
        port 5090 being unreachable is fail-open by design (gpu_claim.py
        has already warned once on stderr for that case), and the run
        proceeds unregistered, showing up as an unclaimed holder in the
        GPU monitor once the desktop UI comes back. On "granted", also
        applies the answer's per-card environment (_apply_gpu_env()) and,
        whenever the answer carries a "notice" (VOYAGER 1 is allowed on
        fewer than every card), prints and records it
        (_print_gpu_traffic_notice()); nothing changes on "unregistered"
        (spec docs/superpowers/specs/2026-09-28-gpu-traffic-design.md,
        sections 7 and 12).

    Called once, right after the command line is parsed and validated and
    before Metashape is ever touched (spec docs/superpowers/specs/2026-09-
    17-gpu-right-of-way-design.md, "Gates"), so a launch from a terminal
    that bypasses the desktop UI's runner still refuses to collide with
    another model-tier run. This is advisory only and claims nothing:
    vicarius_ui_os/runner.py's start_job() already made the binding claim,
    with this process's own pid, before spawning it; a second claim here
    would be a second writer of state this process does not own (design
    semantics item 6, "one writer"). Sends this process's own pid so the
    server can leave out the claim start_job() made for this very run: a
    launcher that spawns run_phase1.py and claims with the child's pid must
    never have that same claim refuse the child's own check() (a
    self-refusal, "model over model", found 2026-09-28). Falls back to
    calling check() without pid=, logged once, when the copy of
    gpu_claim.py on this box predates that keyword.

    Skips the check entirely when VICARIUS_GPU_LAUNCHER_CLAIM_ENV is set to
    VICARIUS_GPU_LAUNCHER_CLAIM_VALUE: a "Run in terminal" launch runs bash
    inside the spawned terminal, which is not the claimed pid or its child,
    so this script's own check() would otherwise be refused by the very
    claim the launcher already made and was granted for it (a second,
    distinct self-refusal found 2026-09-28). The launcher has already
    checked, been granted, and set the card environment itself in that
    case, so this only prints VICARIUS_GPU_NOTICE_ENV, if set, and returns.
    Any other value or an unset variable keeps today's check with pid.

    Raises:
        SystemExit: status 1, after printing the gate's own message to
            stderr, on any decision but "granted" or "unregistered"
            ("refused", "needs_pin", "wait", or a word this code does not
            know; spec D 5.5). A "wait" means a manual edit window holds
            the memory; the message then ends with GPU_WAIT_SUFFIX, because
            a card launch does not loop (the driver's wait loop does).
    """
    if os.environ.get(VICARIUS_GPU_LAUNCHER_CLAIM_ENV) == VICARIUS_GPU_LAUNCHER_CLAIM_VALUE:
        _emit_gpu_traffic_notice(os.environ.get(VICARIUS_GPU_NOTICE_ENV))
        return
    # The helper is contracted never to raise, and a bug that broke that
    # contract must still never be the reason a multi-day reconstruction
    # dies. The whole point of this system is protecting long runs, so it
    # fails open on its own failure: warn on stderr, and let the science
    # proceed. Found 2026-09-17 by the VOYAGER 2 gate test, which had no
    # VOYAGER 1 equivalent until the same day.
    global _gpu_check_pid_kwarg_unsupported_logged
    try:
        try:
            result = gpu_claim.check(module="3D_phase_1", by="LO", pid=os.getpid())
        except TypeError:
            if not _gpu_check_pid_kwarg_unsupported_logged:
                print(
                    "gpu_claim: this gpu_claim.py copy does not accept pid=; "
                    "calling check() without it, so a self-refusal against "
                    "this run's own claim cannot be ruled out until the "
                    "copy is refreshed.",
                    file=sys.stderr,
                )
                _gpu_check_pid_kwarg_unsupported_logged = True
            result = gpu_claim.check(module="3D_phase_1", by="LO")
    except Exception as exc:  # noqa: BLE001 - see the comment above
        print(
            "gpu_claim: the GPU right-of-way check itself failed "
            "(" + str(exc) + "); proceeding unregistered",
            file=sys.stderr,
        )
        return
    decision = result.get("decision") if isinstance(result, dict) else None
    _print_gpu_traffic_notice(result)
    if decision in GPU_PROCEED_DECISIONS:
        if decision == "granted":
            _apply_gpu_env(result)
        return
    message = (result.get("message") if isinstance(result, dict) else None) \
        or "GPU right of way: VOYAGER may not start right now."
    if decision == GPU_WAIT_DECISION:
        message = f"{message} {GPU_WAIT_SUFFIX}"
    print(message, file=sys.stderr)
    sys.exit(1)


def _see_every_card() -> None:
    """Let Voyager 1 see every graphics card, whatever a launcher pinned.

    Lauren's rule of 29 Dec 2026: Voyager 1 always runs on both RTX 5090s.
    The GPU ladder grants only the cards that read as free when a run
    starts, and a launcher then pins CUDA_VISIBLE_DEVICES to those cards,
    so one busy card at launch left a multi-day reconstruction on the other
    card alone. Dropping the pin here, after the right-of-way check, leaves
    Metashape's own gpu_mask (both cards) in charge for every step.

    Then both_cards.run_on_both_cards makes this run's GPU claim name every
    card (Lauren, 2026-12-31: "it must run on both cards"), so the right of
    way protects the run on each card it uses. It waits, and never fails,
    only while another VOYAGER run or a manual edit window holds a card the
    claim lacks, and says every outcome in one line. That wait is never
    skipped: the claim the runner writes just after the start is looked
    for again, and a desktop that does not answer leaves the judgement to
    the cards and the ladder file.
    """
    pinned = os.environ.pop(CUDA_VISIBLE_DEVICES_ENV, None)
    if pinned is not None:
        print(f"GPU: dropped the one-card pin ({pinned}); Voyager 1 sees every card.")
    # The runner sends this output into the job's log file, where Python holds printed lines back, so each wait
    # line is flushed as it is said: a wait of a day shows in the log as it happens.
    both_cards.run_on_both_cards(os.getpid(), say=lambda line: print(line, flush=True))


def main():
    """Parse and validate the command line, find Metashape, then run the
    TCRMP (registry) mode or the plain --input/--project mode."""
    parser = build_parser()
    args = parser.parse_args()
    finalize_args(parser, args)

    _check_gpu_right_of_way()
    _see_every_card()

    print("\nDetecting Metashape installation...")
    metashape_path = detect_metashape(args.yes)
    print(f"  Found: {metashape_path}")

    if args.tcrmp:
        run_tcrmp_mode(args, metashape_path)
    else:
        run_non_tcrmp_mode(args, metashape_path)


if __name__ == "__main__":
    main()

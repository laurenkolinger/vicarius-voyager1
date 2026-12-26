#!/usr/bin/env python3
"""
init_run.py - Initialize a new processing run with auto-populated metadata

Creates a new run folder in the module's inprocess/ directory with:
- analysis_params.yaml populated with git version, timestamps, and user info
- Proper folder structure ready for processing outputs

Usage:
    python init_run.py <run_name> [--purpose "description"] [--study S1_historical]

Example:
    python init_run.py jan2026_flat_fieldtrip --purpose "Process 12 transects from FLAT"
"""

import argparse
import getpass
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

# The platform tree when VICARIUS_ROOT is not set: the same default every
# other file of this module reads (run_phase1.py, step1.py, run_rebuild.py).
DEFAULT_VICARIUS_ROOT = "/mnt/rip/vicarius_drive/vicarius"
# The longest the optional note to the VICARIUS log may take before it is given up.
NOTE_TIMEOUT_S = 10
# The one line printed when the note was not written, and what happens next.
NOTE_NOT_WRITTEN = "Note to the VICARIUS log not written"
GOES_ON = "The run goes on."
# The longest one git question about the code may take.
GIT_TIMEOUT_S = 10
MODULE_YAML = "module.yaml"
# Every VICARIUS timestamp is Atlantic Standard Time, written with its offset.
AST = timezone(timedelta(hours=-4))
# The desktop's own commit, passed to every run it starts in this variable.
DESKTOP_COMMIT_ENV = "VICARIUS_DESKTOP_COMMIT"
# A full commit id: 40 hexadecimal characters (SHA-1) or 64 (SHA-256).
COMMIT_ID = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
# user:password@ in front of a remote's host, which never belongs in a run record.
URL_CREDENTIALS = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*://)[^/@]*@")


def get_git_info(repo_path: Path) -> dict:
    """Extract git version information from the repository."""
    git_info = {
        "git_commit_hash": "",
        "git_commit_short": "",
        "git_branch": "",
        "git_remote_url": "",
        "git_tag": "",
        "is_clean": False,
    }

    try:
        # Get current commit hash
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_path,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        )
        git_info["git_commit_hash"] = result.stdout.strip()
        git_info["git_commit_short"] = git_info["git_commit_hash"][:7]

        # Get branch name
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=repo_path,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        )
        git_info["git_branch"] = result.stdout.strip()

        # Get remote URL (if exists)
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=repo_path,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            git_info["git_remote_url"] = result.stdout.strip()

        # Get tag if HEAD is tagged
        result = subprocess.run(
            ["git", "describe", "--tags", "--exact-match", "HEAD"],
            cwd=repo_path,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            git_info["git_tag"] = result.stdout.strip()

        # Check if working directory is clean
        result = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=repo_path,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        )
        git_info["is_clean"] = len(result.stdout.strip()) == 0

    except subprocess.CalledProcessError as e:
        print(f"Warning: Could not get git info: {e}", file=sys.stderr)
    except FileNotFoundError:
        print("Warning: git not found in PATH", file=sys.stderr)

    return git_info


def tracked_changes(repo_path: Path):
    """Say whether tracked files in the code folder carry changes that are not committed.

    Untracked files do not count: a stray log beside the code is not a change
    to the code. (`version.is_clean` in the run record counts them, as it
    always has.)

    Args:
        repo_path: the folder holding the module's code (a git checkout).

    Returns:
        True or False, or None when git cannot say (no git, not a checkout,
        no answer within GIT_TIMEOUT_S).
    """
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "status", "--porcelain", "--untracked-files=no"],
            cwd=repo_path, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
            timeout=GIT_TIMEOUT_S,
        )
    except (subprocess.SubprocessError, OSError) as e:
        print(f"Warning: could not ask git for uncommitted changes in {repo_path}: {e}", file=sys.stderr)
        return None
    return bool(result.stdout.strip())


def read_module_version(repo_path: Path):
    """The module's version, from the top-level `version:` of its module.yaml.

    Args:
        repo_path: the folder holding the module's code.

    Returns:
        The version as a string ("1.2.0"), or None when module.yaml is
        missing, unreadable, not a mapping, or carries no version.
    """
    contract = Path(repo_path) / MODULE_YAML
    try:
        with open(contract, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
        print(f"Warning: could not read the module version from {contract}: {e}", file=sys.stderr)
        return None
    version = data.get("version") if isinstance(data, dict) else None
    if version is None or isinstance(version, (dict, list, bool)):
        return None
    return str(version)


def desktop_commit(environ=None) -> str:
    """The desktop's commit from VICARIUS_DESKTOP_COMMIT, or "" when it is absent or not a full id."""
    environ = os.environ if environ is None else environ
    value = str(environ.get(DESKTOP_COMMIT_ENV) or "").strip().lower()
    return value if COMMIT_ID.match(value) else ""


def code_record(repo_path: Path, git_info: dict) -> dict:
    """The code a run was made with, under the names every VICARIUS run record uses.

    Args:
        repo_path: the folder holding the module's code.
        git_info: get_git_info(repo_path).

    Returns:
        {"repository", "branch", "commit", "dirty", "module_version",
        "desktop_commit"}: the origin remote without any credentials, the branch, the full
        commit, whether tracked files carried uncommitted changes
        (tracked_changes), the version in module.yaml, and the full commit the desktop passed in
        VICARIUS_DESKTOP_COMMIT ("" when it passed none or not a full id).
        A fact git or the file could not give is None. Never raises.

    Example:
        {"repository": "https://github.com/laurenkolinger/vicarius-voyager1.git",
         "branch": "main", "commit": "3b523d399c4ac5d4d3785f2c73202ba0e993f17f",
         "dirty": False, "module_version": "1.2.0", "desktop_commit": ""}
    """
    remote = URL_CREDENTIALS.sub(r"\1", str(git_info.get("git_remote_url") or "").strip())
    return {
        "repository": remote or None,
        "branch": git_info.get("git_branch") or None,
        "commit": git_info.get("git_commit_hash") or None,
        "dirty": tracked_changes(repo_path),
        "module_version": read_module_version(repo_path),
        "desktop_commit": desktop_commit(),
    }


def log_to_vicarius(message: str, category: str = "modules", event_type: str = "user_note"):
    """Hand a note to the VICARIUS logging command when it is installed.

    The command gets no keyboard (it asks for a study when none is given,
    and a run started from the desktop runs under a terminal nobody types
    on) and NOTE_TIMEOUT_S to finish. A failure or a timeout is said in one
    line on standard error and is never a reason for a run not to start or to wait.

    Args:
        message: the note text.
        category, event_type: kept for callers; the command takes neither.

    Returns:
        True when the command ran and reported success; False when it is not
        installed (nothing is printed) or did not succeed (one line is printed).
    """
    vicarius_root = os.environ.get("VICARIUS_ROOT", DEFAULT_VICARIUS_ROOT)
    log_script = Path(vicarius_root) / "_logging" / "src" / "vicarius_cli.py"

    if not log_script.exists():
        return False
    try:
        subprocess.run(
            ["python3", str(log_script), "note", message],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=NOTE_TIMEOUT_S,
        )
        return True
    except subprocess.TimeoutExpired:
        reason = f"the logging command gave no answer within {NOTE_TIMEOUT_S} s"
    except subprocess.CalledProcessError as e:
        reason = f"the logging command ended with exit code {e.returncode}"
    except (subprocess.SubprocessError, OSError) as e:
        reason = f"the logging command could not be run ({' '.join(str(e).split())})"
    print(f"{NOTE_NOT_WRITTEN}: {reason}. {GOES_ON}", file=sys.stderr)
    return False


def init_run(
    run_name: str,
    module_path: Path,
    purpose: str = "",
    study: str = "",
    data_description: str = "",
) -> Path:
    """
    Initialize a new processing run.

    Args:
        run_name: Name for the run folder (e.g., "jan2026_flat_fieldtrip")
        module_path: Path to the module root (parent of github_repo, inprocess, misc)
        purpose: Brief description of the run's purpose
        study: Associated study (e.g., "S1_historical")
        data_description: Description of the data being processed

    Returns:
        Path to the created run folder
    """
    inprocess_dir = module_path / "inprocess"
    github_repo_dir = module_path / "github_repo"
    template_file = inprocess_dir / "_analysis_params_template.yaml"

    # Validate paths
    if not inprocess_dir.exists():
        raise FileNotFoundError(f"inprocess directory not found: {inprocess_dir}")
    if not github_repo_dir.exists():
        raise FileNotFoundError(f"github_repo directory not found: {github_repo_dir}")
    if not template_file.exists():
        raise FileNotFoundError(f"Template file not found: {template_file}")

    # Create run folder
    run_dir = inprocess_dir / run_name
    if run_dir.exists():
        raise FileExistsError(f"Run folder already exists: {run_dir}")

    run_dir.mkdir(parents=True)

    # Load template
    with open(template_file) as f:
        params = yaml.safe_load(f)

    # Get git info from the github_repo
    git_info = get_git_info(github_repo_dir)

    # Get current timestamp
    now = datetime.now(AST)
    iso_timestamp = now.isoformat()
    iso_date = now.strftime("%Y-%m-%d")

    # Get module name from path
    module_name = module_path.name

    # Populate auto-generated fields
    params["run"]["name"] = run_name
    params["run"]["module_name"] = module_name
    params["run"]["created_at"] = iso_timestamp
    params["run"]["created_by"] = getpass.getuser()
    params["run"]["status"] = "active"

    params["version"] = git_info
    # The same facts under the names every VICARIUS run record uses; the
    # version block above keeps its own keys for older readers.
    params["code"] = code_record(github_repo_dir, git_info)

    params["temporal"]["start_date"] = iso_date

    # Populate user-provided context
    if purpose:
        params["context"]["purpose"] = purpose
    if study:
        params["context"]["study"] = study
    if data_description:
        params["context"]["data_description"] = data_description

    # Write the populated params file
    params_file = run_dir / "analysis_params.yaml"
    with open(params_file, "w") as f:
        yaml.dump(params, f, default_flow_style=False, sort_keys=False, allow_unicode=True)

    # Create standard subdirectories for the run
    (run_dir / "outputs").mkdir()
    (run_dir / "logs").mkdir()

    # Log to VICARIUS
    log_message = f"Initialized run '{run_name}' in module '{module_name}'"
    if purpose:
        log_message += f" - {purpose}"
    log_to_vicarius(log_message)

    return run_dir


def main():
    parser = argparse.ArgumentParser(
        description="Initialize a new processing run with auto-populated metadata"
    )
    parser.add_argument("run_name", help="Name for the run folder")
    parser.add_argument(
        "--purpose", "-p", default="", help="Brief description of the run's purpose"
    )
    parser.add_argument(
        "--study",
        "-s",
        default="",
        help="Associated study (e.g., S1_historical, S2_3D_structure)",
    )
    parser.add_argument(
        "--data", "-d", default="", help="Description of the data being processed"
    )
    parser.add_argument(
        "--module-path",
        "-m",
        type=Path,
        default=None,
        help="Path to module root (auto-detected if run from within module)",
    )

    args = parser.parse_args()

    # Auto-detect module path if not specified
    if args.module_path is None:
        # Try to find module root by looking for inprocess/ directory
        current = Path.cwd()
        while current != current.parent:
            if (current / "inprocess").exists() and (current / "github_repo").exists():
                args.module_path = current
                break
            # Also check if we're inside github_repo
            if current.name == "github_repo" and (current.parent / "inprocess").exists():
                args.module_path = current.parent
                break
            current = current.parent

        if args.module_path is None:
            print("Error: Could not auto-detect module path.", file=sys.stderr)
            print("Run from within a module directory or specify --module-path", file=sys.stderr)
            sys.exit(1)

    try:
        run_dir = init_run(
            run_name=args.run_name,
            module_path=args.module_path,
            purpose=args.purpose,
            study=args.study,
            data_description=args.data,
        )
        print(f"Created run: {run_dir}")
        print(f"  - analysis_params.yaml (edit processing parameters)")
        print(f"  - outputs/ (for processing results)")
        print(f"  - logs/ (for run-specific logs)")
        print()
        print("Next steps:")
        print("  1. Edit analysis_params.yaml to set your processing parameters")
        print("  2. Run your processing scripts")
        print("  3. When done, use shelve_run.py to archive the run")

    except FileExistsError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except FileNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

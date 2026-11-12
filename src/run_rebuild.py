"""
Module:  run_rebuild.py
Purpose: Start Metashape on the rebuild script. The desktop's runner starts only
         `python3 <main script>` of a module, as run_phase1.py starts step1.py
         under Metashape; this launcher does the same for src/rebuild_timepoint.py,
         passes its arguments on as a list (never through a shell), and returns
         the script's exit code (0 rebuilt or stopped where asked, 2 refused,
         1 failed).
Inputs:  python3 src/run_rebuild.py <bench folder> --psx <psx> --chunk <readable id> --start-stage <stage>
             --answer <json> --by <XX> [--job <id>] [--no-gap-fill] [--stop-after <stage>] [--cpu-only]
         (the arguments of rebuild_timepoint.py, unchanged). METASHAPE_PATH names the
         Metashape executable when it is not at the usual place.
Outputs: the exit code. When Metashape cannot be found the answer file (when --answer
         was given) says refused, exit 2.
"""
import datetime
import os
import subprocess
import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent
GITHUB_REPO_DIR = SRC_DIR.parent
REBUILD_SCRIPT = SRC_DIR / "rebuild_timepoint.py"
EXIT_REFUSED = 2
AST = datetime.timezone(datetime.timedelta(hours=-4))


def build_command(metashape_path, script_path, argv):
    """The command list that runs `script_path` under Metashape with the script's own arguments.

    Parameters:
        metashape_path: the Metashape executable.
        script_path: the script `metashape -r` runs.
        argv: the arguments after the script name, passed on unchanged.

    Returns:
        A list of strings; it is never joined into a shell line.
    """
    return [str(metashape_path), "-r", str(script_path)] + [str(a) for a in argv]


def find_metashape():
    """The Metashape executable (run_phase1.detect_metashape, without ever prompting)."""
    sys.path.insert(0, str(SRC_DIR))
    from run_phase1 import detect_metashape
    return detect_metashape(assume_yes=True)


def refuse(argv, sentence):
    """Print `sentence`, write the refusal answer when --answer is known, and return the refusal exit code."""
    import rebuild_timepoint
    started = datetime.datetime.now(AST).isoformat(timespec="seconds")
    return rebuild_timepoint.refuse_unparsed(list(argv), rebuild_timepoint.Refusal(sentence), started)


def main(argv=None, finder=None, runner=None):
    """Run the rebuild script under Metashape; return its exit code.

    Parameters:
        argv: the arguments of rebuild_timepoint.py (default: sys.argv[1:]).
        finder: a function returning the Metashape path (default find_metashape); tests pass a stand-in.
        runner: a function like subprocess.run (default subprocess.run); tests pass a stand-in.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    sys.path.insert(0, str(SRC_DIR))
    if not argv:
        return refuse(argv, "The rebuild was started with no arguments; it needs the bench folder first.")
    try:
        metashape = (finder or find_metashape)()
    except (RuntimeError, OSError) as exc:
        return refuse(argv, "Metashape was not found on this machine (%s)." % exc)
    command = build_command(metashape, REBUILD_SCRIPT, argv)
    try:
        done = (runner or subprocess.run)(command, env=os.environ.copy(), cwd=str(GITHUB_REPO_DIR), shell=False)
    except OSError as exc:
        return refuse(argv, "Metashape could not be started (%s)." % exc)
    return done.returncode if done.returncode >= 0 else 1


if __name__ == "__main__":
    sys.exit(main())

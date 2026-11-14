"""
Module:  run_rebuild.py
Purpose: Start Metashape on the rebuild script, and give way to a Voyager 1 build running beside it. The
         desktop's runner starts only `python3 <main script>` of a module, as run_phase1.py starts step1.py
         under Metashape; this launcher does the same for src/rebuild_timepoint.py, passes its arguments on
         as a list (never through a shell), and returns the script's exit code (0 rebuilt or stopped where
         asked, 2 refused, 1 failed). The child runs in its own process group so the launcher can end all of
         it: below a memory floor, or when the launcher itself is asked to stop.
Inputs:  python3 src/run_rebuild.py <bench folder> --psx <psx> --chunk <readable id> --start-stage <stage>
             --answer <json> --by <XX> [--job <id>] [--no-gap-fill] [--stop-after <stage>] [--cpu-only]
             [--memory-floor-gb <N>] [--give-way]
         The arguments of rebuild_timepoint.py pass on unchanged, except the two launcher flags:
           --memory-floor-gb N  read MemAvailable every 3 s; below N GiB (or /proc/meminfo unreadable three
                                reads running) end the child's process group and answer stopped, reason_code
                                memory_floor, exit 0.
           --give-way           the child runs at oom_score_adj 1000 (the kernel ends it first); its processor
                                share and disk priority stay normal.
         --cpu-only also starts the child with CUDA_VISIBLE_DEVICES empty, so it cannot see a graphics card.
         Without --cpu-only the environment reaches Metashape unchanged, CUDA_VISIBLE_DEVICES included.
         A caller may stop (SIGSTOP) the Metashape tree but never the launcher; before it ends a group the
         launcher sends SIGCONT, so a stopped tree can take the SIGTERM.
         TMPDIR (when set) is made if missing and refused when it lies under the synced drive.
         METASHAPE_PATH names the Metashape executable when it is not at the usual place.
Outputs: the exit code. A refusal (no Metashape, a bad flag, a TMPDIR on the synced drive) or a stop
         (memory floor, SIGTERM or SIGINT to the launcher) writes the answer file when --answer was given,
         unless the child had already written a finished one. A stop exits 0 and answers outcome "stopped".
"""
import datetime
import math
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent
GITHUB_REPO_DIR = SRC_DIR.parent
REBUILD_SCRIPT = SRC_DIR / "rebuild_timepoint.py"
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = 2
AST = datetime.timezone(datetime.timedelta(hours=-4))
DEFAULT_VICARIUS_ROOT = "/mnt/rip/vicarius_drive/vicarius"
MEMINFO_PATH = "/proc/meminfo"
POLL_INTERVAL_S = 3.0
TICK_S = 0.1
TERM_GRACE_S = 20.0
# Real Metashape can keep running, busy, after the script has written its finished answer and returned
# (seen 2026-11-14: about ten cores for over six minutes). After this many seconds it is ended.
EXIT_GRACE_S = 60.0
ANSWERED_NO_EXIT = "answered_no_exit"
KILL_WAIT_S = 5.0
UNREADABLE_LIMIT = 3
KIB_PER_GIB = 1024 * 1024
GIVE_WAY_OOM_SCORE = 1000
FLOOR_FLAG = "--memory-floor-gb"
GIVE_WAY_FLAG = "--give-way"
CPU_ONLY_FLAG = "--cpu-only"
FINISHED_OUTCOMES = {"rebuilt": EXIT_OK, "partial": EXIT_OK, "stopped": EXIT_OK,
                     "failed": EXIT_FAILED, "refused": EXIT_REFUSED}


class LauncherRefusal(Exception):
    """The launcher cannot start the child; the message is the one sentence the answer gives."""


class StopRequest(object):
    """Set by the signal handlers: the number of the signal that asked the launcher to stop (0 for none)."""

    def __init__(self):
        """Start with no request."""
        self.signum = 0

    def __call__(self, signum, frame):
        """Signal handler: remember the signal."""
        self.signum = signum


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


# --- the launcher's own flags -----------------------------------------------


def parse_floor(text):
    """The memory floor in GiB from the flag's value.

    Raises:
        LauncherRefusal: the value is not a finite number above zero.
    """
    try:
        value = float(text)
    except (TypeError, ValueError):
        value = float("nan")
    if not math.isfinite(value) or value <= 0:
        raise LauncherRefusal("%s needs a number of gigabytes above zero, not %r." % (FLOOR_FLAG, str(text)[:40]))
    return value


def split_launcher_flags(argv):
    """Take the launcher's own flags out of `argv`.

    Returns:
        (rest, floor_gb or None, give_way): `rest` goes on to rebuild_timepoint.py unchanged.

    Raises:
        LauncherRefusal: --memory-floor-gb has no usable value.
    """
    rest, floor, give_way, index = [], None, False, 0
    while index < len(argv):
        arg = argv[index]
        if arg == GIVE_WAY_FLAG:
            give_way = True
        elif arg == FLOOR_FLAG:
            floor = parse_floor(argv[index + 1] if index + 1 < len(argv) else None)
            index += 1
        elif arg.startswith(FLOOR_FLAG + "="):
            floor = parse_floor(arg.split("=", 1)[1])
        else:
            rest.append(arg)
        index += 1
    return rest, floor, give_way


def value_after(argv, flag):
    """The argument after `flag` in `argv`, or an empty string."""
    try:
        return str(argv[argv.index(flag) + 1])
    except (ValueError, IndexError):
        return ""


def synced_root():
    """The synced drive's root: the parent of VICARIUS_ROOT (default /mnt/rip/vicarius_drive/vicarius)."""
    return Path(os.environ.get("VICARIUS_ROOT", DEFAULT_VICARIUS_ROOT)).parent.resolve()


def prepare_tmpdir(environ):
    """Make the folder TMPDIR names, and return its real path ("" when TMPDIR is not set).

    Raises:
        LauncherRefusal: the folder lies under the synced drive, or cannot be made.
    """
    value = environ.get("TMPDIR", "")
    if not value:
        return ""
    folder = Path(value).resolve()
    root = synced_root()
    if folder == root or root in folder.parents:
        raise LauncherRefusal("TMPDIR (%s) is on the synced drive (%s), where Metashape's temporary files would "
                              "be synced, so nothing was started." % (folder, root))
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise LauncherRefusal("TMPDIR (%s) could not be made (%s)." % (folder, exc.strerror or exc))
    return str(folder)


# --- giving way -------------------------------------------------------------


def write_oom_score(pid, value=GIVE_WAY_OOM_SCORE):
    """Write `value` to /proc/<pid>/oom_score_adj ("self" or a pid). Raises OSError when it is refused."""
    with open("/proc/%s/oom_score_adj" % pid, "w") as fh:
        fh.write(str(value))


def read_oom_score(pid):
    """The oom_score_adj of `pid`, or None when it cannot be read."""
    try:
        with open("/proc/%s/oom_score_adj" % pid) as fh:
            return int(fh.read())
    except (OSError, ValueError):
        return None


def give_way_in_child():
    """Runs in the child between fork and exec: the highest oom_score_adj, best effort."""
    try:
        write_oom_score("self")
    except OSError:
        pass


def confirm_oom_score(pid):
    """Set oom_score_adj on the running child when the child could not; say on stderr when it still is not set."""
    if pid <= 1 or read_oom_score(pid) == GIVE_WAY_OOM_SCORE:
        return
    try:
        write_oom_score(pid)
    except OSError as exc:
        print("give-way: oom_score_adj of the rebuild (pid %s) could not be set (%s); it runs without it."
              % (pid, exc), file=sys.stderr)


# --- watching memory --------------------------------------------------------


def read_available_gib(path=MEMINFO_PATH):
    """MemAvailable from a meminfo file in GiB, or None when the file or the line cannot be read."""
    try:
        with open(path, encoding="ascii", errors="replace") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / KIB_PER_GIB
    except (OSError, ValueError, IndexError):
        return None
    return None


class MemoryWatch(object):
    """Reads available memory against a floor; unreadable reads count against the run."""

    def __init__(self, floor_gb, path):
        """Watch `path` (a meminfo file) against `floor_gb` GiB."""
        self.floor, self.path, self.unreadable, self.available = floor_gb, path, 0, None

    def below_floor(self):
        """True when the last read was under the floor, or the last UNREADABLE_LIMIT reads all failed."""
        self.available = read_available_gib(self.path)
        if self.available is None:
            self.unreadable += 1
            return self.unreadable >= UNREADABLE_LIMIT
        self.unreadable = 0
        return self.available < self.floor

    def reason(self, timepoint):
        """The plain sentence the answer file gives for a stop below the floor."""
        if self.available is None:
            return ("The machine's available memory could not be read %d times running (floor %g GB), so the rebuild "
                    "of %s was ended to leave the memory to the other build." % (UNREADABLE_LIMIT, self.floor, timepoint))
        return ("The machine ran short of memory (%.1f GB available, floor %g GB), so the rebuild of %s was ended "
                "to leave the memory to the other build." % (self.available, self.floor, timepoint))


# --- ending the child's group ----------------------------------------------


def group_exists(pgid):
    """True while any process is in group `pgid`."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def send_to_group(pgid, signum):
    """Send `signum` to group `pgid`; a group already gone is fine."""
    try:
        os.killpg(pgid, signum)
    except (ProcessLookupError, PermissionError):
        pass


def wait_group_gone(proc, pgid, seconds):
    """Wait up to `seconds` for the leader to be reaped and the group to empty; True when it did."""
    end = time.monotonic() + seconds
    while True:
        proc.poll()
        if proc.returncode is not None and not group_exists(pgid):
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.05)


def end_group(proc, grace=TERM_GRACE_S):
    """End the child's whole process group: SIGCONT, SIGTERM, wait up to `grace` seconds, then SIGKILL.

    SIGCONT goes first because a caller may have stopped the Metashape tree (Freeze); a stopped process
    does not act on SIGTERM until it is continued.

    The child started in its own session, so its group id is its pid. The group id is checked against the
    launcher's own group first, so the launcher can never signal itself or its caller.
    """
    pgid = proc.pid
    if pgid <= 1 or pgid == os.getpgrp():
        return
    send_to_group(pgid, signal.SIGCONT)
    send_to_group(pgid, signal.SIGTERM)
    if not wait_group_gone(proc, pgid, grace):
        send_to_group(pgid, signal.SIGKILL)
        wait_group_gone(proc, pgid, KILL_WAIT_S)


# --- the answer file --------------------------------------------------------


def answer_stamp(path):
    """(inode, mtime) of the answer file, or None when it is not there; a changed stamp means a new write."""
    if not path:
        return None
    try:
        info = os.stat(path)
    except OSError:
        return None
    return (info.st_ino, info.st_mtime_ns)


def finished_outcome(path, before):
    """The outcome word of a finished answer the child wrote since `before` (an answer_stamp), else None."""
    import json
    stamp = answer_stamp(path)
    if stamp is None or stamp == before:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    outcome = data.get("outcome") if isinstance(data, dict) else None
    return outcome if outcome in FINISHED_OUTCOMES and data.get("finished_at") else None


def write_stop_answer(argv, started, code, reason):
    """Write the `stopped` answer for the run `argv` describes (when --answer is a usable path)."""
    import argparse
    import rebuild_timepoint
    path = rebuild_timepoint.answer_path_in(argv)
    if not path or not os.path.isdir(os.path.dirname(path)) or os.path.isdir(path):
        return
    stub = argparse.Namespace(chunk=value_after(argv, "--chunk"), psx=value_after(argv, "--psx"),
                              start_stage=value_after(argv, "--start-stage"), by=value_after(argv, "--by"),
                              job=value_after(argv, "--job"))
    answer = rebuild_timepoint.blank_answer(stub, started)
    answer.update(outcome="stopped", reason=rebuild_timepoint.sentence(reason), reason_code=code,
                  finished_at=rebuild_timepoint.now_ast())
    try:
        rebuild_timepoint.write_answer(path, answer)
    except OSError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)


# --- running the child ------------------------------------------------------


def watch_child(proc, stop, memory, poll_interval, sleep=time.sleep, answered=None, exit_grace=EXIT_GRACE_S):
    """Wait for the child; return None when it ended by itself, else the reason code of the stop.

    Parameters:
        proc: the child process.
        stop: the StopRequest the signal handlers set.
        memory: a MemoryWatch, or None when no floor was given.
        poll_interval: seconds between memory reads and answer reads (the first comes after one interval).
        answered: a function returning True once the child has written a finished answer, or None.
        exit_grace: seconds the child may keep running after its finished answer.

    Returns:
        None when the child ended; "stopped_by_signal" when the launcher was asked to stop;
        "memory_floor" when memory fell below the floor; ANSWERED_NO_EXIT when the child answered and
        was still running exit_grace seconds later.
    """
    next_read = time.monotonic() + poll_interval
    answered_by = None
    while proc.poll() is None:
        if stop.signum:
            return "stopped_by_signal"
        if time.monotonic() >= next_read:
            next_read = time.monotonic() + poll_interval
            if memory is not None and memory.below_floor():
                return "memory_floor"
            if answered_by is None and answered is not None and answered():
                answered_by = time.monotonic() + exit_grace
        if answered_by is not None and time.monotonic() >= answered_by:
            return ANSWERED_NO_EXIT
        sleep(min(poll_interval, TICK_S))
    return None


def child_environment(cpu_only, tmpdir):
    """The environment of the child: this one, with the cards hidden for --cpu-only and TMPDIR made real."""
    env = os.environ.copy()
    if cpu_only:
        env["CUDA_VISIBLE_DEVICES"] = ""
    if tmpdir:
        env["TMPDIR"] = tmpdir
    return env


def exit_code_of(proc):
    """The child's exit code, with a death by signal counted as a failure."""
    return proc.returncode if proc.returncode is not None and proc.returncode >= 0 else EXIT_FAILED


def run_child(argv, command, env, give_way, floor, meminfo_path, poll_interval, term_grace, popen,
              exit_grace=EXIT_GRACE_S):
    """Start the child in its own group, watch it, end it when it must stop; return the launcher's exit code."""
    started = datetime.datetime.now(AST).isoformat(timespec="seconds")
    path = value_after(argv, "--answer")
    before = answer_stamp(path)
    stop = StopRequest()
    old = install_handlers(stop)
    try:
        proc = popen(command, env=env, cwd=str(GITHUB_REPO_DIR), shell=False, start_new_session=True,
                     preexec_fn=give_way_in_child if give_way else None)
        if give_way:
            confirm_oom_score(proc.pid)
        memory = MemoryWatch(floor, meminfo_path) if floor else None
        code = watch_child(proc, stop, memory, poll_interval, answered=lambda: bool(finished_outcome(path, before)),
                           exit_grace=exit_grace)
        if code is None:
            # The answer file is the commit point: real Metashape can exit 1 after the script answered and
            # returned 0, so a finished answer written during this run decides the code.
            outcome = finished_outcome(path, before)
            return FINISHED_OUTCOMES[outcome] if outcome else exit_code_of(proc)
        end_group(proc, term_grace)
    finally:
        restore_handlers(old)
    outcome = finished_outcome(path, before)
    if outcome:
        return FINISHED_OUTCOMES[outcome]
    timepoint = value_after(argv, "--chunk")
    if code == "memory_floor":
        reason = memory.reason(timepoint)
    else:
        reason = "The rebuild of %s was ended because the launcher was asked to stop." % timepoint
    write_stop_answer(argv, started, code, reason)
    print("stopped: %s" % reason)
    return EXIT_OK


def install_handlers(stop):
    """Route SIGTERM and SIGINT to `stop` (only from the main thread); return the old handlers."""
    if threading.current_thread() is not threading.main_thread():
        return {}
    return {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}


def restore_handlers(old):
    """Put back the handlers `install_handlers` replaced."""
    for sig, handler in old.items():
        signal.signal(sig, handler)


def main(argv=None, finder=None, popen=None, meminfo_path=MEMINFO_PATH, poll_interval=POLL_INTERVAL_S,
         term_grace=TERM_GRACE_S, exit_grace=EXIT_GRACE_S):
    """Run the rebuild script under Metashape; return its exit code.

    Parameters:
        argv: the arguments of rebuild_timepoint.py plus the launcher's flags (default: sys.argv[1:]).
        finder: a function returning the Metashape path (default find_metashape); tests pass a stand-in.
        popen: a function like subprocess.Popen (default subprocess.Popen); tests pass a stand-in.
        meminfo_path: the meminfo file the memory floor reads.
        poll_interval: seconds between memory reads.
        term_grace: seconds between SIGTERM and SIGKILL when a stop ends the child.
        exit_grace: seconds the child may keep running after it wrote its finished answer.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    sys.path.insert(0, str(SRC_DIR))
    if not argv:
        return refuse(argv, "The rebuild was started with no arguments; it needs the bench folder first.")
    try:
        rest, floor, give_way = split_launcher_flags(argv)
        tmpdir = prepare_tmpdir(os.environ)
    except LauncherRefusal as refusal:
        return refuse(argv, str(refusal))
    try:
        metashape = (finder or find_metashape)()
    except (RuntimeError, OSError) as exc:
        return refuse(argv, "Metashape was not found on this machine (%s)." % exc)
    command = build_command(metashape, REBUILD_SCRIPT, rest)
    env = child_environment(CPU_ONLY_FLAG in rest, tmpdir)
    try:
        return run_child(rest, command, env, give_way, floor, meminfo_path, poll_interval, term_grace,
                         popen or subprocess.Popen, exit_grace)
    except OSError as exc:
        return refuse(argv, "Metashape could not be started (%s)." % exc)


if __name__ == "__main__":
    sys.exit(main())

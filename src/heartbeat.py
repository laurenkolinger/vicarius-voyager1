"""
Module:  src/heartbeat.py
Purpose: A small state file per time point that tells a build that is working
         from one that is slow and from one that has stalled, without parsing
         Metashape's text. Step 1 updates it from its own events: the stage
         word it gives the registry, the label of each Metashape call, the
         percent Metashape reports for that call and the gap fill's rounds.
         Each write also records the processor time the build process and its
         children have used, read from /proc, so a call that reports no
         progress for hours can be told apart: processor time still moving is
         slow work, processor time standing still with no progress is a stall.
         Nothing here stops, pauses or ends a build: the heartbeat only measures.
Inputs:  calls from src/step1.py and src/gap_fill.py while a build runs;
         VOYAGER1_ATTEMPT, the caller's count of tries for the time point.
Outputs: <processing folder>/console/<short id>.heartbeat.json, replaced in
         one rename and never more than once a minute: a change inside the
         minute waits and is written by the first event after it.

The file (schema voyager1_heartbeat, version 2):

    short_id          the time point
    pid               the step 1 process, the Metashape process the step started
                      (process liveness: /proc/<pid>)
    attempt           the try this is: VOYAGER1_ATTEMPT when the caller set it,
                      otherwise 1 for the first build of this time point in this
                      folder and one more for each later process
    attempt_source    "caller" or "folder", where attempt came from
    started_at        when this process began building the time point
    written_at        when this file was last written
    phase             the registry stage word: matching, aligning, filtering,
                      depth_maps, mesh, scaling, dem, texturing, report, ...
    phase_started_at  when that phase began
    sub_step          the label of the Metashape call under way, or ""
    round             the gap fill round under way, or null
    repeats           how many times this process has begun the current
                      sub-step again (repeated work inside one try)
    percent           the whole percent Metashape last reported, or null
    cameras           {"aligned", "total"} when known, else null
    last_change_at    when phase, sub-step, round, whole percent or camera
                      count last moved (last meaningful progress)
    last_checkpoint_at when this time point was saved and read back, or null;
                      for a time point that is its finished build
    cpu_s             processor seconds the build process and its children
                      have used, or null when /proc could not be read
    cpu_advanced      true when cpu_s grew by at least MIN_CPU_ADVANCE_S
                      since the last write, false when not, null on the first
    cpu_advanced_at   the write at which cpu_s last grew (the first reading
                      counts), so processor time has stood still since then

A reader judges it with assess(): finished when the time point was saved and
verified, ended when the process is gone, working while progress moved
within the stall limit, and past that limit slow when processor time still
advanced, stalled when neither progress nor processor time moved, and
no_progress when processor time cannot be read.

Runs under Metashape's Python 3.9 and the system Python; standard library only.
"""
from __future__ import annotations

import datetime
import json
import logging
import os
import tempfile
import time
from typing import Callable, Iterable, Mapping, Optional

import damaged_files

SCHEMA = "voyager1_heartbeat"
SCHEMA_VERSION = 2
SUFFIX = ".heartbeat.json"
# At most one write a minute, stage changes included: the rule for any folder a sync client watches.
MIN_WRITE_INTERVAL_S = 60.0
# The default a watcher may pass to assess(); a person chooses the limit, the reader only applies it.
DEFAULT_STALLED_AFTER_S = 60 * 60
# Processor time moved when it grew by at least this much between two readings a minute or more apart.
MIN_CPU_ADVANCE_S = 1.0
ATTEMPT_ENV = "VOYAGER1_ATTEMPT"
MAX_ATTEMPT = 1000
MAX_HEARTBEAT_BYTES = 64 * 1024
PROC = "/proc"
# The stat fields after the closing parenthesis of the command name: state is 0, ppid 1, utime 11 to cstime 14.
STAT_PPID, STAT_UTIME, STAT_CSTIME = 1, 11, 14
AST = datetime.timezone(datetime.timedelta(hours=-4))


def _now_ast() -> datetime.datetime:
    """The time now in Atlantic Standard Time, to the second."""
    return datetime.datetime.now(AST).replace(microsecond=0)


def _ast_text(stamp) -> str:
    """An ISO 8601 stamp as a person reads it, "YYYY-MM-DD HH:MM AST"; "an unknown time" when it does not read."""
    when = _aware(stamp)
    return when.astimezone(AST).strftime("%Y-%m-%d %H:%M AST") if when else "an unknown time"


def _aware(stamp) -> Optional[datetime.datetime]:
    """The datetime of an ISO 8601 text with its offset, else None."""
    if not isinstance(stamp, str) or len(stamp) > 64:
        return None
    try:
        when = datetime.datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return when if when.utcoffset() is not None else None


def _whole_percent(pct) -> Optional[int]:
    """pct as a whole percent from 0 to 100, or None for a value that is not a finite number."""
    try:
        value = float(pct)
    except (TypeError, ValueError, OverflowError):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return max(0, min(100, int(value)))


# --- processor time, from /proc ------------------------------------------------


def parse_stat(line: str) -> Optional[dict]:
    """{"pid", "ppid", "ticks"} from one /proc/<pid>/stat line, ticks being utime + stime + cutime + cstime.

    The command name sits in parentheses and may hold spaces and parentheses
    of its own, so the fields are counted from the last closing parenthesis.
    None for a line that does not read.
    """
    try:
        head, _, tail = str(line).rpartition(")")
        fields = tail.split()
        ticks = sum(int(value) for value in fields[STAT_UTIME:STAT_CSTIME + 1])
        if not head or len(fields) <= STAT_CSTIME:
            return None
        return {"pid": int(head.split("(", 1)[0]), "ppid": int(fields[STAT_PPID]), "ticks": ticks}
    except (ValueError, IndexError):
        return None


def _read_stat(pid_text: str, proc: str) -> Optional[dict]:
    """parse_stat of /proc/<pid>/stat, or None when the process is gone or the file does not read."""
    try:
        with open(os.path.join(proc, pid_text, "stat"), encoding="ascii", errors="replace") as handle:
            return parse_stat(handle.read())
    except OSError:
        return None


def process_cpu_seconds(pid, proc: str = PROC) -> Optional[float]:
    """Processor seconds used by a process and every live descendant, read from /proc; None when unknown.

    The process's own stat line already counts children it has waited for
    (cutime, cstime); live children are found by their parent id.
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    root = _read_stat(str(pid), proc)
    if root is None:
        return None
    try:
        entries = [name for name in os.listdir(proc) if name.isdigit()]
    except OSError:
        entries = []
    children = {}
    for name in entries:
        stat = _read_stat(name, proc)
        if stat is not None:
            children.setdefault(stat["ppid"], []).append(stat)
    total, waiting, seen = root["ticks"], [pid], {pid}
    while waiting:
        for child in children.get(waiting.pop(), []):
            if child["pid"] not in seen:
                seen.add(child["pid"])
                total += child["ticks"]
                waiting.append(child["pid"])
    try:
        per_second = os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError):
        per_second = 100
    return round(total / float(per_second), 2)


def pid_alive(pid) -> bool:
    """True when a process with this id exists on this machine, read from /proc (no signal is sent)."""
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 and os.path.isdir(f"{PROC}/{pid}")


def heartbeat_path(console_dir: str, short_id: str) -> str:
    """<console folder>/<short id>.heartbeat.json; ValueError for a short id that is not a plain name."""
    if not isinstance(short_id, str) or not short_id or os.sep in short_id or short_id.startswith("."):
        raise ValueError(f"{short_id!r} is not a time point's short id, so it has no heartbeat file")
    return os.path.join(console_dir, short_id + SUFFIX)


# --- the attempt -----------------------------------------------------------------


def _caller_attempt(environ: Mapping) -> Optional[int]:
    """The attempt the caller passed in VOYAGER1_ATTEMPT, None when it passed none; one warning for a bad value."""
    text = str(environ.get(ATTEMPT_ENV) or "").strip()
    if not text:
        return None
    if text.isdigit() and 1 <= int(text) <= MAX_ATTEMPT:
        return int(text)
    logging.warning(f"{ATTEMPT_ENV} is {text[:20]!r}, not a whole number from 1 to {MAX_ATTEMPT}; "
                    "the attempt is counted from this folder instead.")
    return None


def _earlier_attempt(path: str, pid: int) -> int:
    """1, or one more than the attempt in an earlier process's heartbeat file at path.

    A file that does not read (damaged, not UTF-8, deeply nested, an
    attempt that is not a whole number) is set aside under a name that keeps
    it, with one warning, and the count starts again at 1.
    """
    if not os.path.isfile(path):
        return 1
    try:
        if os.path.getsize(path) > MAX_HEARTBEAT_BYTES:
            raise ValueError(f"it is over {MAX_HEARTBEAT_BYTES} bytes")
        with open(path, encoding="utf-8") as handle:
            earlier = json.load(handle)
        attempt = earlier.get("attempt", 1) if isinstance(earlier, dict) else None
        if not isinstance(attempt, int) or isinstance(attempt, bool) or not 1 <= attempt <= MAX_ATTEMPT:
            raise ValueError(f"its attempt is {str(attempt)[:20]!r}, not a whole number from 1 to {MAX_ATTEMPT}")
    except Exception as exc:  # any damage must leave the build going: set the file aside and start afresh
        try:
            where = f"was set aside as {damaged_files.set_aside(path)}"
        except OSError as move_exc:
            where = f"could not be set aside either ({move_exc})"
        logging.warning(f"The heartbeat file {path} could not be read ({type(exc).__name__}) and {where}; "
                        "a fresh one starts and the build goes on.")
        return 1
    return attempt if earlier.get("pid") == pid else attempt + 1


# --- the writer ------------------------------------------------------------------


class Heartbeat:
    """The live state of one time point's build, written to its heartbeat file at most once a minute.

    Every method is safe to call from a Metashape progress callback: it never
    raises, and a file that cannot be written is warned about once.
    """

    def __init__(self, path: str, short_id: str, clock: Callable[[], float] = time.monotonic,
                 now: Callable[[], datetime.datetime] = _now_ast,
                 min_interval_s: float = MIN_WRITE_INTERVAL_S,
                 cpu: Callable[[int], Optional[float]] = process_cpu_seconds,
                 environ: Optional[Mapping] = None):
        """Start the state of one build; nothing is written until its first event.

        Parameters:
            path: the heartbeat file (heartbeat_path()).
            short_id: the time point.
            clock: monotonic seconds, for the write interval.
            now: the AST wall time, for the stamps.
            min_interval_s: the least time between two writes.
            cpu: reads the processor seconds of a process id (process_cpu_seconds).
            environ: where VOYAGER1_ATTEMPT is read; os.environ when None.
        """
        self.path = path
        self._clock, self._now, self._min_interval, self._cpu = clock, now, float(min_interval_s), cpu
        self._last_write = None
        self._pending = False
        self._warned = False
        self._starts = {}
        self._resumable = set()
        pid = os.getpid()
        caller = _caller_attempt(os.environ if environ is None else environ)
        attempt, source = (caller, "caller") if caller is not None else (_earlier_attempt(path, pid), "folder")
        stamp = self._now().isoformat()
        self.state = {"schema": SCHEMA, "schema_version": SCHEMA_VERSION, "short_id": short_id,
                      "pid": pid, "attempt": attempt, "attempt_source": source, "started_at": stamp,
                      "written_at": stamp, "phase": "", "phase_started_at": stamp, "sub_step": "",
                      "round": None, "repeats": 0, "percent": None, "cameras": None,
                      "last_change_at": stamp, "last_checkpoint_at": None,
                      "cpu_s": None, "cpu_advanced": None, "cpu_advanced_at": None}

    def _begin(self, label: str) -> None:
        """Record that the sub-step labelled label began, counting a label begun before as a repeat."""
        self._starts[label] = self._starts.get(label, 0) + 1
        self._resumable.add(label)
        self.state.update(sub_step=str(label), percent=None, repeats=self._starts[label] - 1)

    def _resume(self, label: str) -> None:
        """Return to a sub-step begun since the last round or phase (a call inside it reported in between)."""
        self.state.update(sub_step=str(label), percent=None, repeats=self._starts.get(label, 1) - 1)

    def _changed(self) -> None:
        """Mark the last meaningful progress as now."""
        self.state["last_change_at"] = self._now().isoformat()

    def phase(self, name: str) -> None:
        """A new stage began: record it."""
        try:
            if name != self.state["phase"]:
                self.state.update(phase=str(name), phase_started_at=self._now().isoformat(), sub_step="",
                                  round=None, percent=None)
                self._resumable = set()
                self._changed()
            self._offer()
        except Exception as exc:  # a heartbeat must never stop the build it reports on
            self._warn(exc)

    def sub_step(self, label: str, round_number: Optional[int] = None) -> None:
        """A Metashape call began under the current phase (round_number for a gap fill round)."""
        try:
            if label != self.state["sub_step"] or round_number != self.state["round"]:
                self._resumable = set()
                self._begin(label)
                self.state["round"] = round_number
                self._changed()
            self._offer()
        except Exception as exc:  # a heartbeat must never stop the build it reports on
            self._warn(exc)

    def progress(self, label: str, pct) -> None:
        """Metashape reported pct for the call labelled label; a new label or a whole-percent move is a change."""
        try:
            if label != self.state["sub_step"]:
                if label in self._resumable:
                    self._resume(label)
                else:
                    self._begin(label)
                self._changed()
            whole = _whole_percent(pct)
            if whole is not None and whole != self.state["percent"]:
                self.state["percent"] = whole
                self._changed()
            self._offer()
        except Exception as exc:  # a heartbeat must never stop the build it reports on
            self._warn(exc)

    def cameras(self, aligned: int, total: int) -> None:
        """The count of aligned cameras out of the chunk's total; a new count is a change."""
        try:
            if not all(isinstance(n, int) and not isinstance(n, bool) for n in (aligned, total)):
                return
            counts = {"aligned": aligned, "total": total}
            if counts != self.state["cameras"]:
                self.state["cameras"] = counts
                self._changed()
            self._offer()
        except Exception as exc:  # a heartbeat must never stop the build it reports on
            self._warn(exc)

    def checkpoint(self) -> None:
        """The project was saved with this time point in it and read back: its build is finished."""
        try:
            self.state["last_checkpoint_at"] = self._now().isoformat()
            self._changed()
            self._offer()
        except Exception as exc:  # a heartbeat must never stop the build it reports on
            self._warn(exc)

    def flush(self) -> None:
        """Write a change that waited, once the minute since the last write has passed."""
        try:
            if self._pending and self._may_write():
                self._write()
        except Exception as exc:  # a heartbeat must never stop the build it reports on
            self._warn(exc)

    def _may_write(self) -> bool:
        """True when no write happened yet or the last one is at least the interval old."""
        return self._last_write is None or self._clock() - self._last_write >= self._min_interval

    def _offer(self) -> None:
        """Write now when the interval allows, otherwise keep the change for the next event."""
        if self._may_write():
            self._write()
        else:
            self._pending = True

    def _read_cpu(self) -> None:
        """Put the build process's processor time and whether it moved since the last write into the state."""
        try:
            seconds = self._cpu(self.state["pid"])
        except Exception:  # silent-ok: an unknown processor time is written as null and read as unknown
            seconds = None
        before = self.state["cpu_s"]
        stamp = self.state["written_at"]
        if seconds is None:
            self.state.update(cpu_s=None, cpu_advanced=None)
            return
        if before is None:
            self.state.update(cpu_s=float(seconds), cpu_advanced=None,
                              cpu_advanced_at=self.state["cpu_advanced_at"] or stamp)
            return
        moved = float(seconds) - float(before) >= MIN_CPU_ADVANCE_S
        self.state.update(cpu_s=float(seconds), cpu_advanced=moved)
        if moved:
            self.state["cpu_advanced_at"] = stamp

    def _write(self) -> None:
        """Replace the file in one rename with the current state, its stamp and its processor time."""
        self._last_write = self._clock()
        self._pending = False
        self.state["written_at"] = self._now().isoformat()
        self._read_cpu()
        folder = os.path.dirname(self.path) or "."
        os.makedirs(folder, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=".heartbeat.", suffix=".tmp", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.state, handle, indent=1)
                handle.write("\n")
            os.replace(temp, self.path)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)

    def _warn(self, exc: Exception) -> None:
        """Warn once per build that the heartbeat could not be kept, naming the file and the cause."""
        if self._warned:
            return
        self._warned = True
        logging.warning(f"The heartbeat file {self.path} could not be kept ({type(exc).__name__}: {exc}); "
                        "the build goes on without it.")


def flush_pending(beats: Iterable[Optional[Heartbeat]]) -> None:
    """Let every heartbeat write a change that waited for its minute (None entries are passed over)."""
    for beat in beats:
        if beat is not None:
            beat.flush()


# --- the reader ------------------------------------------------------------------


def _read_state(path: str) -> dict:
    """The heartbeat file's contents, checked; ValueError naming what is wrong."""
    if os.path.getsize(path) > MAX_HEARTBEAT_BYTES:
        raise ValueError(f"it is over {MAX_HEARTBEAT_BYTES} bytes")
    with open(path, encoding="utf-8") as handle:
        state = json.load(handle)
    if not isinstance(state, dict) or state.get("schema") != SCHEMA:
        raise ValueError("not a heartbeat file")
    for field in ("written_at", "last_change_at"):
        if _aware(state.get(field)) is None:
            raise ValueError(f"its {field} is not an ISO 8601 time with its offset")
    return state


def _minutes(seconds: float) -> str:
    """Whole minutes for a sentence."""
    return f"{seconds / 60:.0f} min"


def _processor(state: Mapping, now: datetime.datetime, live: Optional[float], stalled_after_s: float) -> tuple:
    """(advanced, since_cpu_s, since_text) about processor time: advanced is True, False or None (unknown)."""
    beat_cpu = state.get("cpu_s")
    if live is None or not isinstance(beat_cpu, (int, float)) or isinstance(beat_cpu, bool):
        return None, None, ""
    if live - float(beat_cpu) >= MIN_CPU_ADVANCE_S:
        return True, None, f"since the last beat at {_ast_text(state['written_at'])}"
    steady = _aware(state.get("cpu_advanced_at")) or _aware(state["written_at"])
    since_cpu = (now - steady).total_seconds()
    if since_cpu <= stalled_after_s:
        return True, since_cpu, f"until {_ast_text(steady.isoformat())}"
    return False, since_cpu, f"since {_ast_text(steady.isoformat())}"


def assess(path: str, now: Optional[datetime.datetime] = None, stalled_after_s: float = DEFAULT_STALLED_AFTER_S,
           limit_s: Optional[float] = None, alive: Callable[[object], bool] = pid_alive,
           cpu: Callable[[int], Optional[float]] = process_cpu_seconds) -> dict:
    """What a watcher concludes from a heartbeat file; never raises on its contents.

    Parameters:
        path: the heartbeat file.
        now: the time to judge at (an aware datetime); the clock when None.
        stalled_after_s: progress older than this is slow or stalled.
        limit_s: the reader's time limit for one build, or None.
        alive: tells whether the file's process still runs (pid_alive, from /proc).
        cpu: reads the live processor seconds of the process (process_cpu_seconds).

    Returns:
        {"verdict": finished, ended, working, slow, stalled, no_progress or
         unreadable, "sentence", "state", "elapsed_s", "since_change_s",
         "since_write_s", "since_cpu_s", "cpu_advanced", "since_checkpoint_s",
         "over_limit"}. A build over the limit whose verdict is working or
        slow was still advancing: a timeout, not a hang.
    """
    now = now or _now_ast()
    blank = {"state": None, "elapsed_s": None, "since_change_s": None, "since_write_s": None,
             "since_cpu_s": None, "cpu_advanced": None, "since_checkpoint_s": None, "over_limit": None}
    try:
        state = _read_state(path)
    except Exception as exc:  # silent-ok: the damage is returned as the unreadable verdict, with its cause
        return dict(blank, verdict="unreadable",
                    sentence=f"The heartbeat file {path} could not be read ({type(exc).__name__}: {str(exc)[:120]}).")
    since_write = (now - _aware(state["written_at"])).total_seconds()
    since_change = (now - _aware(state["last_change_at"])).total_seconds()
    started = _aware(state.get("started_at")) or _aware(state["written_at"])
    checkpoint = _aware(state.get("last_checkpoint_at"))
    measured = dict(blank, state=state, since_write_s=since_write, since_change_s=since_change,
                    elapsed_s=(now - started).total_seconds(),
                    since_checkpoint_s=(now - checkpoint).total_seconds() if checkpoint else None)
    measured["over_limit"] = None if limit_s is None else measured["elapsed_s"] > limit_s
    where = state.get("phase") or "no phase"
    if state.get("sub_step"):
        where += f", {state['sub_step']}"
    if state.get("percent") is not None:
        where += f" at {state['percent']}%"
    who = state.get("short_id")
    progress_text = f"no progress for {_minutes(since_change)} (since {_ast_text(state['last_change_at'])})"
    if checkpoint:
        return dict(measured, verdict="finished",
                    sentence=f"{who} was saved and verified at {_ast_text(state['last_checkpoint_at'])}.")
    if not alive(state.get("pid")):
        return dict(measured, verdict="ended", sentence=(f"The process building {who} has ended (last seen in "
                                                         f"{where}); its last beat was at "
                                                         f"{_ast_text(state['written_at'])}."))
    try:
        live = cpu(state.get("pid"))
    except Exception:  # silent-ok: an unreadable processor time is the no_progress verdict below
        live = None
    advanced, since_cpu, cpu_text = _processor(state, now, live, stalled_after_s)
    measured.update(cpu_advanced=advanced, since_cpu_s=since_cpu)
    if since_change <= stalled_after_s:
        verdict = "working"
        sentence = f"{who} is working ({where}); last progress at {_ast_text(state['last_change_at'])}."
    elif advanced:
        verdict = "slow"
        sentence = f"{who} is slow: {progress_text}, but its processor time advanced {cpu_text} ({where})."
    elif advanced is False:
        verdict = "stalled"
        sentence = (f"{who} has stalled: {progress_text} and no processor time for {_minutes(since_cpu)} "
                    f"({cpu_text}) ({where}).")
    else:
        verdict = "no_progress"
        sentence = (f"{who} has made {progress_text}, and its processor time could not be read, so slow work "
                    f"cannot be told from a stall ({where}).")
    return dict(measured, verdict=verdict, sentence=sentence)

"""
Module:  src/heartbeat.py
Purpose: A small state file per time point that a watcher (the driver, the
         atlas) reads to tell a build that is working from one that has gone
         silent or has stopped advancing, without parsing Metashape's text.
         Step 1 updates it from its own events: the stage word it gives the
         registry, the label of each Metashape call it makes, the percent
         Metashape reports for that call, and the gap fill's rounds.
Inputs:  calls from src/step1.py and src/gap_fill.py while a build runs.
Outputs: <processing folder>/console/<short id>.heartbeat.json, replaced in
         one rename at every stage change and every new Metashape call, and
         otherwise at most once a minute, so it is safe even on a synced drive.

The file (schema voyager1_heartbeat, version 1):

    short_id          the time point
    pid               the step 1 process (process liveness: /proc/<pid>)
    attempt           1 for the first build of this time point in this
                      folder, one more for each later process (repeated work)
    started_at        when this process began building the time point
    written_at        when this file was last written (the heartbeat itself)
    phase             the registry stage word: matching, aligning, filtering,
                      depth_maps, mesh, scaling, dem, texturing, report, ...
    phase_started_at  when that phase began
    sub_step          the label of the Metashape call under way, such as
                      "Gap fill round 1 for BTY_T1_2023ann", or ""
    round             the gap fill round under way, or null
    repeats           how many times this process has begun the current
                      sub-step (repeated work inside one try)
    percent           the whole percent Metashape last reported for the
                      sub-step, or null before its first report
    cameras           {"aligned", "total"} when known, else null
    last_change_at    when phase, sub-step, round or whole percent last moved
                      (last meaningful progress)
    last_checkpoint_at when this process last saved a time point and read it
                      back, or null; a time point is saved only when it is
                      finished, so work since then is lost if the build stops

A reader judges it with assess(): ended when the process is gone, silent
when written_at is older than the silence limit, stalled when last_change_at
is older than the stall limit while the file is still fresh, else working;
it also gives the elapsed time, the time since the last checkpoint, and
whether a time limit the reader names is passed, so a timeout of a build
still advancing reads apart from one that had stopped moving. Nothing here
stops a build.

Runs under Metashape's Python 3.9 and the system Python; standard library only.
"""
from __future__ import annotations

import datetime
import json
import logging
import os
import tempfile
import time
from typing import Callable, Optional

SCHEMA = "voyager1_heartbeat"
SCHEMA_VERSION = 1
SUFFIX = ".heartbeat.json"
# At most one write a minute between stage changes: the rule for any folder a sync client watches.
MIN_WRITE_INTERVAL_S = 60.0
# Defaults a watcher may pass to assess(); a person chooses the limits, the reader only applies them.
DEFAULT_SILENT_AFTER_S = 10 * 60
DEFAULT_STALLED_AFTER_S = 60 * 60
AST = datetime.timezone(datetime.timedelta(hours=-4))


def _now_ast() -> datetime.datetime:
    """The time now in Atlantic Standard Time."""
    return datetime.datetime.now(AST).replace(microsecond=0)


def _whole_percent(pct) -> Optional[int]:
    """pct as a whole percent from 0 to 100, or None for a value that is not a finite number."""
    try:
        value = float(pct)
    except (TypeError, ValueError):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return max(0, min(100, int(value)))


def _next_attempt(path: str, pid: int) -> int:
    """1, or one more than the attempt in an earlier process's heartbeat file at path."""
    try:
        with open(path, encoding="utf-8") as handle:
            earlier = json.load(handle)
        attempt = int(earlier.get("attempt") or 1)
    except (OSError, ValueError, TypeError, AttributeError):
        return 1
    return attempt if earlier.get("pid") == pid else attempt + 1


def pid_alive(pid) -> bool:
    """True when a process with this id exists on this machine, read from /proc (no signal is sent)."""
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 and os.path.isdir(f"/proc/{pid}")


def heartbeat_path(console_dir: str, short_id: str) -> str:
    """<console folder>/<short id>.heartbeat.json; ValueError for a short id that is not a plain name."""
    if not isinstance(short_id, str) or not short_id or os.sep in short_id or short_id.startswith("."):
        raise ValueError(f"{short_id!r} is not a time point's short id, so it has no heartbeat file")
    return os.path.join(console_dir, short_id + SUFFIX)


class Heartbeat:
    """The live state of one time point's build, written to its heartbeat file.

    Every method is safe to call from a Metashape progress callback: it never
    raises, and a file that cannot be written is warned about once.
    """

    def __init__(self, path: str, short_id: str, clock: Callable[[], float] = time.monotonic,
                 now: Callable[[], datetime.datetime] = _now_ast,
                 min_interval_s: float = MIN_WRITE_INTERVAL_S):
        self.path = path
        self._clock, self._now, self._min_interval = clock, now, float(min_interval_s)
        self._last_write = None
        self._warned = False
        self._starts = {}
        stamp = self._now().isoformat()
        self.state = {"schema": SCHEMA, "schema_version": SCHEMA_VERSION, "short_id": short_id,
                      "pid": os.getpid(), "attempt": _next_attempt(path, os.getpid()), "started_at": stamp,
                      "written_at": stamp, "phase": "", "phase_started_at": stamp, "sub_step": "",
                      "round": None, "repeats": 0, "percent": None, "cameras": None,
                      "last_change_at": stamp, "last_checkpoint_at": None}

    def _begin(self, label: str) -> None:
        """Record that the sub-step labelled label began, counting a label begun before as a repeat."""
        self._starts[label] = self._starts.get(label, 0) + 1
        self.state.update(sub_step=str(label), percent=None, repeats=self._starts[label] - 1)

    def _changed(self) -> None:
        self.state["last_change_at"] = self._now().isoformat()

    def phase(self, name: str) -> None:
        """A new stage began: record it and write now."""
        try:
            if name != self.state["phase"]:
                self.state.update(phase=str(name), phase_started_at=self._now().isoformat(), sub_step="",
                                  round=None, percent=None)
                self._changed()
            self._write(force=True)
        except Exception as exc:  # a heartbeat must never stop the build it reports on
            self._warn(exc)

    def sub_step(self, label: str, round_number: Optional[int] = None) -> None:
        """A Metashape call began under the current phase (round_number for a gap fill round); written at once."""
        try:
            moved = label != self.state["sub_step"] or round_number != self.state["round"]
            if moved:
                self._begin(label)
                self.state["round"] = round_number
                self._changed()
            self._write(force=moved)
        except Exception as exc:  # a heartbeat must never stop the build it reports on
            self._warn(exc)

    def progress(self, label: str, pct) -> None:
        """Metashape reported pct for the call labelled label; a whole-percent move is a change."""
        try:
            new_step = label != self.state["sub_step"]
            if new_step:
                self._begin(label)
                self._changed()
            whole = _whole_percent(pct)
            if whole is not None and whole != self.state["percent"]:
                self.state["percent"] = whole
                self._changed()
            self._write(force=new_step)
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
            self._write()
        except Exception as exc:  # a heartbeat must never stop the build it reports on
            self._warn(exc)

    def checkpoint(self) -> None:
        """The project was saved with a time point in it and read back: a recoverable point; written at once."""
        try:
            self.state["last_checkpoint_at"] = self._now().isoformat()
            self._changed()
            self._write(force=True)
        except Exception as exc:  # a heartbeat must never stop the build it reports on
            self._warn(exc)

    def _write(self, force: bool = False) -> None:
        """Replace the file in one rename, at most once per interval unless forced."""
        tick = self._clock()
        if not force and self._last_write is not None and tick - self._last_write < self._min_interval:
            return
        self._last_write = tick
        self.state["written_at"] = self._now().isoformat()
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
                        "the build goes on and a watcher will read it as silent.")


def _seconds_since(stamp, now: datetime.datetime) -> Optional[float]:
    """Seconds from an ISO 8601 stamp to now, or None for a blank stamp."""
    if not stamp:
        return None
    return (now - datetime.datetime.fromisoformat(stamp)).total_seconds()


def assess(path: str, now: Optional[datetime.datetime] = None, silent_after_s: float = DEFAULT_SILENT_AFTER_S,
           stalled_after_s: float = DEFAULT_STALLED_AFTER_S, limit_s: Optional[float] = None,
           alive: Callable[[object], bool] = pid_alive) -> dict:
    """What a watcher concludes from a heartbeat file.

    Parameters:
        path: the heartbeat file.
        now: the time to judge at (an aware datetime); the clock when None.
        silent_after_s: a file older than this is silent.
        stalled_after_s: a fresh file whose last change is older than this is stalled.
        limit_s: the reader's time limit for one build, or None.
        alive: tells whether the file's process still runs (pid_alive, from /proc).

    Returns:
        {"verdict": ended, silent, stalled, working or unreadable,
         "sentence", "state", "elapsed_s", "since_change_s",
         "since_checkpoint_s", "over_limit"}. state is the file's contents,
        or None when unreadable. A build over the limit whose verdict is
        working was still advancing: a timeout, not a hang.
    """
    now = now or _now_ast()
    try:
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
        if not isinstance(state, dict) or state.get("schema") != SCHEMA:
            raise ValueError("not a heartbeat file")
        quiet = _seconds_since(state["written_at"], now)
        still = _seconds_since(state["last_change_at"], now)
        elapsed = _seconds_since(state.get("started_at") or state["written_at"], now)
        since_checkpoint = _seconds_since(state.get("last_checkpoint_at"), now)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"verdict": "unreadable", "state": None, "elapsed_s": None, "since_change_s": None,
                "since_checkpoint_s": None, "over_limit": None,
                "sentence": f"The heartbeat file {path} could not be read ({type(exc).__name__}: {exc})."}
    where = state.get("phase") or "no phase"
    if state.get("sub_step"):
        where += f", {state['sub_step']}"
    if state.get("percent") is not None:
        where += f" at {state['percent']}%"
    who = state.get("short_id")
    if not alive(state.get("pid")):
        verdict, sentence = "ended", f"The process building {who} has ended (last seen in {where})."
    elif quiet > silent_after_s:
        verdict, sentence = "silent", f"{who} has written nothing for {quiet / 60:.0f} min ({where})."
    elif still > stalled_after_s:
        verdict, sentence = "stalled", f"{who} is alive but has not moved for {still / 60:.0f} min ({where})."
    else:
        verdict, sentence = "working", f"{who} is working ({where})."
    over = None if limit_s is None else elapsed > limit_s
    return {"verdict": verdict, "sentence": sentence, "state": state, "elapsed_s": elapsed,
            "since_change_s": still, "since_checkpoint_s": since_checkpoint, "over_limit": over}

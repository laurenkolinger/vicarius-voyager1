"""Module: both_cards.

Purpose: Voyager 1 always runs on both graphics cards (Lauren, 2026-12-29: "Voyager 1 always runs on both RTX
5090s"; 2026-12-31: "it must run on both cards"). Right after the launcher drops the one-card pin, this makes the
run's GPU claim name every card, so the GPU right of way protects the run on each card Metashape uses, and says so in
one line. It waits only where the GPU right of way asks a VOYAGER run to wait: while another VOYAGER run or a manual
edit window holds a card this run is not yet granted. Beside a manual edit window the wait lasts until the window
closes, or until each card the window holds has the free memory vicarius/_METADATA/gpu_ladder.yaml names
(beside_editor_min_free_mb) and the machine has the ladder's available memory under its pressure limit.

That wait is never skipped. The runner writes this run's claim just after it starts the run, and a window's claim can
follow its Metashape by a moment, so the claims and the processes on the cards are read again, every
CONSISTENT_POLL_S for at most CONSISTENT_LIMIT_S, until they agree. A Metashape on a card that still belongs to no
claim is then taken for a manual edit window. While VICARIUS on port 5090 does not answer, or the card list cannot be
read, the launcher judges from the cards, the claim file and the ladder file itself, and keeps waiting. It never
fails, refuses or stops a run: every outcome, an error included, is said in one line and the run goes on.

Inputs: this run's pid; the environment (VICARIUS_GPU_BYPASS, and VICARIUS_GPU_LAUNCHER_CLAIM, which the runner sets
when it claims for the run); from nvidia-smi the cards (index, uuid), each card's free memory and the processes on the
cards; the GPU claim file, read with the platform's confinement tool through card_check; the ladder file;
/proc/meminfo, /proc/pressure/memory and each card process's /proc command line; and the answers of gpu_claim.check,
asked with the pid of this run's own claim so that claim is left out of its own decision.
Outputs: lines through `say` (a wait says one line when it starts, one when what it waits for changes, one every
WAIT_REPORT_S and one when it ends); through gpu_claim, at most one release of this run's claim and one or two claims
for it (the widened claim, or the old one put back). It writes no file. Returns {"cards", "claim_named",
"claim_corrected"}.

Runs in the launcher's Python and compiles under Metashape's Python 3.9, so it uses no newer syntax.
"""

from __future__ import annotations

import math
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Callable, NamedTuple, Optional

import card_check
import gpu_claim

MODULE = "3D_phase_1"
PREFIX = "GPU: "
# How often the right of way is asked again while the run waits: the driver's own retry interval.
WAIT_POLL_S = 60
# While the run waits, one line every this many seconds says it still waits.
WAIT_REPORT_S = 1800
SECONDS_PER_MINUTE = 60
# The runner writes this run's claim just after it starts the run (vicarius_ui_os/runner.py,
# _gpu_claim_after_spawn), and a manual edit window's claim can follow its Metashape by a moment. Until the claims and
# the processes on the cards agree, they are read again this often, for at most this long.
CONSISTENT_POLL_S = 0.5
CONSISTENT_LIMIT_S = 10
# The runner sets this to "1" when it claims the cards for the run (run_phase1 reads the same variable), so a claim
# is promised and is looked for until CONSISTENT_LIMIT_S.
LAUNCHER_CLAIM_ENV = "VICARIUS_GPU_LAUNCHER_CLAIM"
LAUNCHER_CLAIM_VALUE = "1"
VOYAGER_TIER = "voyager"
EDITOR_TIER = "editor"
# Whose claim on a card this run lacks is waited for, and how a line names it: another VOYAGER run (the ladder never
# starts a model run on top of another) and a manual edit window (a person at work, never swept).
WAITED_FOR = {VOYAGER_TIER: "another VOYAGER run", EDITOR_TIER: "a manual edit window"}
# A Metashape on a card whose process and ancestors hold no claim: the safe side takes it for a manual edit window.
UNCLAIMED_WINDOW = "a Metashape with no GPU claim, taken for a manual edit window"
METASHAPE_NAME = "metashape"
CARD_QUERY = ("nvidia-smi", "--query-gpu=index,uuid", "--format=csv,noheader,nounits")
FREE_QUERY = ("nvidia-smi", "--query-gpu=index,memory.free", "--format=csv,noheader,nounits")
APPS_QUERY = ("nvidia-smi", "--query-compute-apps=pid,gpu_uuid,used_memory", "--format=csv,noheader,nounits")
CARD_QUERY_TIMEOUT_S = 10
# The ladder's figures for a VOYAGER run beside a manual edit window, the ones VICARIUS judges by.
MIN_FREE_KEY = "beside_editor_min_free_mb"
MIN_AVAILABLE_KEY = "beside_editor_min_available_gb"
MAX_PRESSURE_KEY = "beside_editor_max_pressure_avg10"
MEMINFO_PATH = "/proc/meminfo"
PRESSURE_PATH = "/proc/pressure/memory"
AVAILABLE_FIELD = "MemAvailable:"
PRESSURE_KIND = "some"
PRESSURE_FIELD = "avg10="
BYTES_PER_KB = 1024
BYTES_PER_GB = 10 ** 9
DEFAULT_BY = "LO"
INITIALS = re.compile(r"^[A-Z]{2,4}\Z")
GRANTED = "granted"
WAIT = "wait"
UNREGISTERED = "unregistered"
# The two answers VICARIUS judges by for this run; any other answer ("unregistered" when port 5090 does not answer,
# "refused", "needs_pin") grants nothing, so the cards decide.
ANSWERED = (GRANTED, WAIT)
# The state of a wait, for telling a change from the same state again.
MODE_ANSWERED, MODE_NO_ANSWER, MODE_NO_CARD_LIST = "answered", "no answer", "no card list"
# No more of a right-of-way message than this goes into a line.
MESSAGE_LIMIT = 200


class CardsUnreadable(RuntimeError):
    """The card list, the cards' free memory, the processes on the cards, or the cards a claim names cannot be read."""


class FiguresUnreadable(RuntimeError):
    """The ladder's figures or the machine's memory cannot be read, so a manual edit window is waited for."""


class Reading(NamedTuple):
    """One look at the claim file and the cards."""

    claims: dict  # pid to claim, as the claim file reads now
    note: str  # why the claim file could not be read, "" when it could
    cards: Optional[dict]  # card uuid to card number; None when the card list cannot be read
    procs: Optional[dict]  # pid to {"held": card numbers, "used": MB}; None when not read
    free: Optional[dict]  # card number to free MB; None when not read
    problem: str  # what nvidia-smi could not tell, "" when nothing


class Holder(NamedTuple):
    """Something a VOYAGER run waits for on a card."""

    tier: str  # "voyager" or "editor"
    label: str  # "run me_BTY_T2", or "pid 7001" for a Metashape with no claim
    words: str  # how a line names it
    cards: Optional[tuple]  # the card numbers it holds; None when every card
    claimed: bool  # False for a Metashape with no claim, which VICARIUS does not know of


def _query(run: Optional[Callable], command: tuple, what: str) -> str:
    """nvidia-smi's output for one query.

    Raises:
        CardsUnreadable: nvidia-smi cannot be run or fails.
    """
    run = run if run is not None else subprocess.run
    try:
        done = run(list(command), capture_output=True, text=True, timeout=CARD_QUERY_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CardsUnreadable(f"nvidia-smi could not be asked for {what} ({type(exc).__name__}: {exc})") from exc
    if done.returncode != 0:
        raise CardsUnreadable(f"nvidia-smi exited {done.returncode} when asked for {what}")
    return done.stdout or ""


def read_cards(tool, run: Optional[Callable] = None) -> dict:
    """Card uuid to card number, from nvidia-smi through the confinement tool's own parser.

    Raises:
        CardsUnreadable: nvidia-smi cannot be run, fails, or prints a list the tool cannot read.
    """
    text = _query(run, CARD_QUERY, "the cards")
    try:
        return tool.parse_cards(text)
    except tool.CannotTell as exc:
        raise CardsUnreadable(str(exc)) from exc


def read_free(run: Optional[Callable], cards: dict) -> dict:
    """Free MB of every card, by card number.

    Raises:
        CardsUnreadable: nvidia-smi fails, or does not give one 'card, MB' line for every card.
    """
    known = set(cards.values())
    free = {}
    for line in _query(run, FREE_QUERY, "the cards' free memory").splitlines():
        if not line.strip():
            continue
        fields = [part.strip() for part in line.split(",")]
        if len(fields) != 2 or not fields[0].isdigit() or not fields[1].isdigit() or int(fields[0]) not in known:
            raise CardsUnreadable(f"nvidia-smi gave a free memory line that is not 'card, MB': {line[:80]!r}")
        free[int(fields[0])] = int(fields[1])
    if set(free) != known:
        raise CardsUnreadable("nvidia-smi did not give the free memory of every card")
    return free


def read_procs(tool, run: Optional[Callable], cards: dict) -> dict:
    """The processes on the cards, pid to {"held": card numbers, "used": MB}, through the tool's own parser.

    Raises:
        CardsUnreadable: nvidia-smi fails or prints a list the tool cannot read.
    """
    text = _query(run, APPS_QUERY, "the processes on the cards")
    try:
        return tool.parse_apps(text, cards)
    except tool.CannotTell as exc:
        raise CardsUnreadable(str(exc)) from exc


def _read_text(path: str) -> str:
    """A small text file's contents, such as /proc/meminfo."""
    return Path(path).read_text(encoding="utf-8")


def read_host(read_text: Callable[[str], str]) -> tuple:
    """(available GB of 10^9 bytes, the 'some avg10' memory pressure) of this machine, as VICARIUS reads them.

    Raises:
        FiguresUnreadable: either file cannot be read or carries no such figure.
    """
    try:
        meminfo, pressure = read_text(MEMINFO_PATH), read_text(PRESSURE_PATH)
    except OSError as exc:
        raise FiguresUnreadable(f"the machine's memory cannot be read ({type(exc).__name__}: {exc})") from exc
    available = [line.split()[1:2] for line in meminfo.splitlines() if line.startswith(AVAILABLE_FIELD)]
    some = [field[len(PRESSURE_FIELD):] for line in pressure.splitlines() if line.split()[:1] == [PRESSURE_KIND]
            for field in line.split() if field.startswith(PRESSURE_FIELD)]
    try:
        figures = (int(available[0][0]) * BYTES_PER_KB / BYTES_PER_GB, float(some[0]))
    except (IndexError, ValueError) as exc:
        raise FiguresUnreadable(f"{MEMINFO_PATH} or {PRESSURE_PATH} gives no memory figure") from exc
    if not all(math.isfinite(value) and value >= 0 for value in figures):
        raise FiguresUnreadable(f"{MEMINFO_PATH} or {PRESSURE_PATH} gives a memory figure that is no number")
    return figures


def _number(value) -> bool:
    """True for a finite, non-negative int or float that is not a bool."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def named_cards(claim: dict, cards: dict) -> Optional[list]:
    """The card numbers a claim's cards_assigned names, or None when it names none (it covers every card).

    Raises:
        CardsUnreadable: cards_assigned is not a list, or holds anything that is no card of this machine.
    """
    assigned = claim.get(card_check.ASSIGNED_FIELD)
    if assigned is None or assigned == []:
        return None
    if not isinstance(assigned, list):
        raise CardsUnreadable(f"the claim of run {card_check.run_id_of(claim)} holds a {card_check.ASSIGNED_FIELD} "
                              f"that is a {type(assigned).__name__}, not a list")
    found = [card_check.card_of(entry, cards) for entry in assigned]
    if any(card is None for card in found):
        raise CardsUnreadable(f"the claim of run {card_check.run_id_of(claim)} names a card that is not on this "
                              "machine")
    return sorted(set(found))


def _alive(tool, read_proc, claim: dict) -> bool:
    """True when the claim's process is running and is the process the claim was made for (same start ticks)."""
    pid = claim.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool):
        return False
    fields = tool.stat_fields(read_proc, pid)
    return fields is not None and str(fields[1]) == str(claim.get("start_ticks"))


class _View:
    """The claim file, the cards, the ladder and the machine's memory, read through the seams the caller gave."""

    def __init__(self, tool, claims_path, ladder_path, run, read_proc, read_text, tiers):
        self.tool = tool
        self.claims_path = Path(claims_path or card_check.CLAIMS_PATH or tool.CLAIMS_PATH)
        self.ladder_path = Path(ladder_path or tool.LADDER_PATH)
        self.run = run
        self.read_proc = read_proc or card_check._read_proc  # card_check's own /proc reader, the one its tests replace
        self.read_text = read_text or _read_text
        self.tiers = tiers if tiers is not None else self._load_tiers()
        self.cards = None  # the card list once read: cards do not change while the launcher runs
        self.last = None

    def _load_tiers(self) -> Optional[list]:
        """The ladder's tiers, or None when the ladder file cannot be read now."""
        try:
            return self.tool.load_tiers(self.ladder_path)
        except self.tool.CannotTell:  # silent-ok: the claims' own tier names stand in, so every claim still counts
            return None

    def tiers_for(self, claims: dict) -> list:
        """The ladder's tiers; while the ladder cannot be read, the tiers the claims name."""
        if self.tiers is not None:
            return self.tiers
        return [{"name": claim.get("tier")} for claim in claims.values()]

    def read(self) -> Reading:
        """The claim file and the cards as they are now; what cannot be read is None, with the reason kept."""
        claims, note = self.tool.load_claims(self.claims_path)
        procs = free = None
        problem = ""
        try:
            if self.cards is None:
                self.cards = read_cards(self.tool, self.run)
            procs = read_procs(self.tool, self.run, self.cards)
            free = read_free(self.run, self.cards)
        except CardsUnreadable as exc:
            problem = str(exc)
        self.last = Reading(claims, note, self.cards, procs, free, problem)
        return self.last

    def own_claim(self, reading: Reading, pid: int) -> tuple:
        """(this run's claim or None, why a claim found does not count)."""
        return self.tool.find_claim(self.read_proc, pid, reading.claims, self.tiers_for(reading.claims))

    def _is_metashape(self, pid: int) -> bool:
        """True when the process's program is Metashape."""
        try:
            argv0 = self.read_proc(pid, "cmdline").split(b"\0", 1)[0].decode("utf-8", "replace")
        except OSError:  # silent-ok: a process whose command line cannot be read has ended
            return False
        return METASHAPE_NAME in Path(argv0).name.lower()

    def unclaimed_metashapes(self, reading: Reading) -> list:
        """(pid, card numbers held) of each Metashape on a card whose process and ancestors hold no claim."""
        tiers = self.tiers_for(reading.claims)
        found = []
        for pid, proc in sorted((reading.procs or {}).items()):
            claim, _stale = self.tool.find_claim(self.read_proc, pid, reading.claims, tiers)
            if claim is None and self._is_metashape(pid):
                found.append((pid, tuple(sorted(proc["held"]))))
        return found

    def holders(self, reading: Reading, own_pids: set) -> list:
        """Every Holder this run waits for: live claims of WAITED_FOR tiers and each Metashape with no claim.

        own_pids are the pids of this run's own claims, never waited for.
        """
        tiers = self.tiers_for(reading.claims)
        found = []
        for pid, claim in sorted(reading.claims.items()):
            if pid in own_pids or claim.get("tier") not in WAITED_FOR or not self.tool.claim_usable(claim, tiers):
                continue
            if not _alive(self.tool, self.read_proc, claim):
                continue
            held = None
            if reading.cards is not None:
                try:
                    named = named_cards(claim, reading.cards)
                except CardsUnreadable:  # silent-ok: a claim whose cards cannot be read holds every card
                    named = None
                held = None if named is None else tuple(named)
            found.append(Holder(claim["tier"], f"run {card_check.run_id_of(claim)}", WAITED_FOR[claim["tier"]], held,
                                True))
        for pid, held in self.unclaimed_metashapes(reading):
            found.append(Holder(EDITOR_TIER, f"pid {pid}", UNCLAIMED_WINDOW, held, False))
        return found

    def _figures(self) -> tuple:
        """(min free MB, min available GB, max pressure) for VOYAGER beside a manual edit window.

        Raises:
            FiguresUnreadable: the ladder file cannot be read, or its voyager tier lacks one of the three figures.
        """
        try:
            tiers = self.tool.load_tiers(self.ladder_path)
        except self.tool.CannotTell as exc:
            raise FiguresUnreadable(str(exc)) from exc
        entry = next((tier for tier in tiers if tier.get("name") == VOYAGER_TIER), {})
        figures = tuple(entry.get(key) for key in (MIN_FREE_KEY, MIN_AVAILABLE_KEY, MAX_PRESSURE_KEY))
        if not all(_number(value) for value in figures):
            raise FiguresUnreadable(f"the ladder file {self.ladder_path} names no free memory for VOYAGER beside a "
                                    "manual edit window")
        return figures

    def beside(self, holder: Holder, reading: Reading) -> Optional[str]:
        """None when this run may start beside the holder now; otherwise what is missing ("" when nothing to add).

        Another VOYAGER run is always waited for. Beside a manual edit window the run starts once each card the window
        holds has the ladder's free memory and the machine has the ladder's available memory under its pressure limit,
        the judgement VICARIUS makes; any figure that cannot be read keeps the wait.
        """
        if holder.tier != EDITOR_TIER:
            return ""
        try:
            min_free, min_available, max_pressure = self._figures()
        except FiguresUnreadable as exc:
            return f"{exc}, so the run waits until the window closes or the ladder can be read"
        try:
            available, pressure = read_host(self.read_text)
        except FiguresUnreadable as exc:
            return str(exc)
        if reading.free is None:
            return "the cards' free memory cannot be read"
        short = [f"card {card} has {reading.free.get(card, 0)} MB free, {min_free} MB needed beside it"
                 for card in sorted(holder.cards if holder.cards is not None else reading.free)
                 if reading.free.get(card, 0) < min_free]
        if available < min_available:
            short.append(f"the machine has {available:.0f} GB available, {min_available:g} GB needed beside it")
        if pressure > max_pressure:
            short.append(f"memory pressure is {pressure:g}, at most {max_pressure:g} allowed beside it")
        return " and ".join(short) or None


def _granted_cards(answer: dict, cards: dict) -> set:
    """The card numbers a granted answer names; an answer naming none (the no-split answer) grants every card."""
    listed = answer.get("cards")
    if not listed:
        return set(cards.values())
    if not isinstance(listed, list):
        return set()
    return {cards[card["uuid"]] for card in listed if isinstance(card, dict) and card.get("uuid") in cards}


def _message(answer: dict) -> str:
    """The right-of-way answer's own message, on one line, without its closing full stop."""
    text = " ".join(str(answer.get("message") or answer.get("reason") or "").split())
    return text[:MESSAGE_LIMIT].rstrip(".")


def _not_answered(answer: dict) -> str:
    """What VICARIUS said when it granted nothing: 'VICARIUS does not answer (...)', 'VICARIUS answered refused'."""
    decision = answer.get("decision")
    message = _message(answer)
    if decision in (None, UNREGISTERED):
        return f"VICARIUS does not answer ({message or 'no answer'})"
    return f"VICARIUS answered {decision} ({message})" if message else f"VICARIUS answered {decision}"


def _held(holder: Holder, shown: Optional[set], why: str) -> str:
    """'card 1 is held by a manual edit window (run me_BTY_T2)', with what is missing beside it."""
    if shown is None:
        text = f"every card is held by {holder.words} ({holder.label})"
    else:
        verb = "is" if len(shown) == 1 else "are"
        text = f"{card_check.phrase(sorted(shown))} {verb} held by {holder.words} ({holder.label})"
    return f"{text} while {why}" if why else text


def _verdict(view: _View, answer: dict, pid: int, own_pid: int) -> Optional[tuple]:
    """((mode, what it waits for), the reason in words) while this run must wait, or None when it may start.

    This run's own claim is never waited for: the one fixed at the start (own_pid) and, at every look, the claim
    held by this process or one of its ancestors, which a "Run in terminal" start places on the terminal and the
    desktop can write after the launcher stopped looking for it.

    With VICARIUS answering granted or wait, its answer decides for the claims it knows: a "wait", or a grant that
    leaves a card missing which another VOYAGER run or a manual edit window holds. A Metashape with no claim, which
    VICARIUS does not know of, is judged here by the ladder's figures whatever VICARIUS answered. With any other
    answer (port 5090 not answering, a refusal), or the card list unreadable, every holder is judged here.
    """
    reading = view.read()
    decision = answer.get("decision")
    found, _stale = view.own_claim(reading, pid)
    holders = view.holders(reading, {own_pid} if found is None else {own_pid, found["pid"]})
    if reading.cards is None or decision not in ANSWERED:
        mode = MODE_NO_CARD_LIST if reading.cards is None else MODE_NO_ANSWER
        lead = (f"the card list cannot be read ({reading.problem})" if reading.cards is None
                else _not_answered(answer))
        blocking = [(holder, holder.cards, view.beside(holder, reading)) for holder in holders]
        blocking = [(holder, shown, why) for holder, shown, why in blocking if why is not None]
        if not blocking:
            return None
        held = " and ".join(_held(holder, None if shown is None else set(shown), why)
                            for holder, shown, why in blocking)
        return (mode, frozenset(holder[:2] for holder, _s, _w in blocking)), \
            f"{lead}, so Voyager 1 reads the cards itself: {held}"
    every = set(reading.cards.values())
    missing = every - (_granted_cards(answer, reading.cards) if decision == GRANTED else set())
    blocking = [(holder, (every if holder.cards is None else set(holder.cards)) & missing, "")
                for holder in holders if holder.claimed]
    blocking = [(holder, shown, why) for holder, shown, why in blocking if shown]
    for holder in holders:
        why = None if holder.claimed else view.beside(holder, reading)
        if why is not None:
            blocking.append((holder, None if holder.cards is None else set(holder.cards), why))
    if decision != WAIT and not blocking:
        return None
    held = " and ".join(_held(holder, shown, why) for holder, shown, why in blocking)
    message = _message(answer)
    reason = (f"{held} ({message})" if held and message else held or message or f"VICARIUS answered {decision}")
    return (MODE_ANSWERED, frozenset(holder[:2] for holder, _s, _w in blocking)), reason


def _minutes(seconds: float) -> int:
    """Whole minutes, at least 0."""
    return max(0, int(seconds // SECONDS_PER_MINUTE))


def _asked(ask: Callable[[], dict]) -> dict:
    """One right-of-way answer; an ask that raises, or an answer that is no dict, is a desktop that does not answer."""
    try:
        answer = ask()
    except Exception as exc:  # silent-ok: judged as a desktop that does not answer, and named in the wait's line
        return {"decision": None, "reason": f"{type(exc).__name__}: {exc}"}
    return answer if isinstance(answer, dict) else {}


def wait_for_every_card(ask: Callable[[], dict], verdict: Callable[[dict], Optional[tuple]],
                        sleep: Callable[[float], None], clock: Callable[[], float],
                        say: Callable[[str], None]) -> dict:
    """Ask the right of way every WAIT_POLL_S until nothing this run waits for stands in the way of every card.

    Parameters:
        ask: returns one gpu_claim.check answer.
        verdict: _verdict for an answer: (state, reason) while the run must wait, None when it may start.
        sleep, clock, say: seams for tests.

    Returns:
        The last answer. The loop never gives up on its own, because waiting never ends a run, and a desktop that
        does not answer never ends it either. It says one line when the wait starts, one when what it waits for
        changes (never for a changed memory figure alone), one every WAIT_REPORT_S and one when it ends.
    """
    started = reported = state = None
    while True:
        answer = _asked(ask)
        found = verdict(answer)
        if found is None:
            if started is not None:
                say(f"{PREFIX}both cards are free for Voyager 1 after {_minutes(clock() - started)} min.")
            return answer
        key, reason = found
        now = clock()
        if started is None:
            started = reported = now
            say(f"{PREFIX}Voyager 1 runs on both cards and waits before it uses them, because {reason}. It looks "
                f"again every {WAIT_POLL_S} s and never ends the run for this.")
        elif key != state:
            reported = now
            say(f"{PREFIX}Voyager 1 still waits for both cards after {_minutes(now - started)} min, now because "
                f"{reason}.")
        elif now - reported >= WAIT_REPORT_S:
            reported = now
            say(f"{PREFIX}Voyager 1 still waits for both cards after {_minutes(now - started)} min, because {reason}.")
        state = key
        sleep(WAIT_POLL_S)


def _look(view: _View, pid: int, promised: bool, sleep: Callable[[float], None], clock: Callable[[], float]) -> tuple:
    """(this run's claim or None, why a claim found does not count), once the claims and the cards agree.

    They agree when the claim the runner promised is there, the processes on the cards can be read, and every
    Metashape on a card belongs to a claim. Until then they are read again every CONSISTENT_POLL_S, for at most
    CONSISTENT_LIMIT_S; after that the caller takes the safe side.
    """
    started = clock()
    while True:
        reading = view.read()
        claim, stale = view.own_claim(reading, pid)
        agreed = ((claim is not None or not promised) and reading.procs is not None
                  and not view.unclaimed_metashapes(reading))
        if agreed or clock() - started >= CONSISTENT_LIMIT_S:
            return claim, stale
        sleep(CONSISTENT_POLL_S)


def _widen(claim: dict, named: list, cards: dict, release: Callable, claim_fn: Callable,
           say: Callable[[str], None]) -> bool:
    """Release this run's claim and claim again on every card; put the old cards back when that is not granted.

    Returns:
        True when VICARIUS now records the claim on every card.
    """
    by = claim.get("by") if isinstance(claim.get("by"), str) and INITIALS.match(claim.get("by")) else DEFAULT_BY
    run_id = card_check.run_id_of(claim)
    every_uuid = [uuid for uuid, _ in sorted(cards.items(), key=lambda item: item[1])]
    old_uuid = [uuid for uuid, index in sorted(cards.items(), key=lambda item: item[1]) if index in named]
    every = sorted(cards.values())
    released = release(pid=claim["pid"])
    if not (isinstance(released, dict) and released.get("released") is True):
        say(f"{PREFIX}Voyager 1 runs on {card_check.phrase(every)}, and the claim of run {run_id} stays on "
            f"{card_check.phrase(named)} because VICARIUS did not release it ({_message(released or {})}).")
        return False
    asked = dict(module=MODULE, tier=claim.get("tier"), run_id=run_id, pid=claim["pid"], by=by)
    widened = claim_fn(cards=every_uuid, **asked)
    if isinstance(widened, dict) and widened.get("decision") == GRANTED:
        say(f"{PREFIX}Voyager 1 runs on both cards, so the claim of run {run_id} named {card_check.phrase(named)} "
            f"and now names {card_check.phrase(every)}.")
        return True
    back = claim_fn(cards=old_uuid, **asked)
    kept = (f"its claim on {card_check.phrase(named)} was put back" if isinstance(back, dict)
            and back.get("decision") == GRANTED else f"VICARIUS did not take its claim back either "
            f"({_message(back if isinstance(back, dict) else {})})")
    say(f"{PREFIX}the claim of run {run_id} could not be made to name both cards "
        f"({_message(widened if isinstance(widened, dict) else {})}), and {kept}. Voyager 1 runs on "
        f"{card_check.phrase(every)} all the same.")
    return False


def _covers_every_card(claim: Optional[dict], cards: Optional[dict]) -> bool:
    """True when a claim is there, the card list is known, and the claim names no card or every card."""
    if claim is None or cards is None:
        return False
    try:
        named = named_cards(claim, cards)
    except CardsUnreadable:  # silent-ok: a claim whose cards cannot be read is asked about, and _finish says why
        return False
    return named is None or set(named) >= set(cards.values())


def _every_card_granted() -> dict:
    """The answer VICARIUS already gave a run whose claim names no card or every card: every card."""
    return {"decision": GRANTED, "cards": []}


def _finish(claim: Optional[dict], stale: str, reading: Reading, answer: dict, promised: bool, facts: dict,
            release: Callable, claim_fn: Callable, say: Callable[[str], None]) -> None:
    """After the wait: widen the claim when VICARIUS granted every card, otherwise say in one line why not."""
    if reading.cards is None:
        say(f"{PREFIX}Voyager 1 runs on every card Metashape finds, and its GPU claim is left as it is, because the "
            f"card list cannot be read ({reading.problem}).")
        return
    every = sorted(reading.cards.values())
    facts["cards"] = every
    if claim is None:
        after = f" after {CONSISTENT_LIMIT_S} s" if promised else ""
        why = "".join(f" ({text})" for text in (reading.note, stale) if text)
        say(f"{PREFIX}Voyager 1 runs on both cards, and no GPU claim names this run{after}{why}, so there is no "
            "claim to widen.")
        return
    named = named_cards(claim, reading.cards)
    facts["claim_named"] = every if named is None else named
    run_id = card_check.run_id_of(claim)
    if named is None or set(named) >= set(every):
        cover = "covers every card" if named is None else f"names {card_check.phrase(named)}"
        say(f"{PREFIX}Voyager 1 runs on both cards ({card_check.phrase(every)}), and the claim of run {run_id} "
            f"{cover}.")
        return
    decision = answer.get("decision")
    if decision not in ANSWERED:
        say(f"{PREFIX}{_not_answered(answer)}, so the claim of run {run_id} stays on {card_check.phrase(named)}. "
            f"Voyager 1 runs on {card_check.phrase(every)}.")
        return
    granted = _granted_cards(answer, reading.cards) if decision == GRANTED else set()
    if not set(every) <= granted:
        why = _message(answer) or f"VICARIUS grants VOYAGER 1 {card_check.phrase(sorted(granted))} right now"
        say(f"{PREFIX}the claim of run {run_id} names {card_check.phrase(named)} and stays so ({why}), and nothing "
            f"that makes a VOYAGER run wait holds the other card. Voyager 1 runs on {card_check.phrase(every)} all "
            "the same.")
        return
    facts["claim_corrected"] = _widen(claim, named, reading.cards, release, claim_fn, say)


def _settle(pid: int, facts: dict, environ, ask: Optional[Callable], release: Callable, claim_fn: Callable,
            view: _View, sleep, clock, say) -> None:
    """run_on_both_cards's work, with every seam filled; fills `facts` as it goes and may raise."""
    promised = environ.get(LAUNCHER_CLAIM_ENV) == LAUNCHER_CLAIM_VALUE
    claim, stale = _look(view, pid, promised, sleep, clock)
    own_pid = claim["pid"] if claim is not None else pid
    if _covers_every_card(claim, view.last.cards):
        # VICARIUS granted this run every card, so only a Metashape with no claim, unknown to it, is waited for.
        asker = _every_card_granted
    else:
        asker = ask or (lambda: gpu_claim.check(module=MODULE, by=DEFAULT_BY, waiting=True, pid=own_pid))
    answer = wait_for_every_card(asker, lambda given: _verdict(view, given, pid, own_pid), sleep, clock, say)
    if claim is None:
        claim, stale = view.own_claim(view.last, pid)
    _finish(claim, stale, view.last, answer, promised, facts, release, claim_fn, say)


def run_on_both_cards(pid: int, environ: Optional[dict] = None, ask: Optional[Callable] = None,
                      release: Optional[Callable] = None, claim_fn: Optional[Callable] = None, run=None,
                      sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
                      say: Callable[[str], None] = print, tool=None, claims_path=None, read_proc=None,
                      tiers=None, ladder_path=None, read_text=None) -> dict:
    """Make this run's GPU claim name every card, waiting only where the GPU right of way says to; never raises.

    Parameters:
        pid: this process; its claim or its nearest ancestor's is the run's claim.
        environ: the environment; None means os.environ. VICARIUS_GPU_BYPASS=1 skips everything, and
            VICARIUS_GPU_LAUNCHER_CLAIM=1 says the runner claims for this run, so its claim is looked for.
        ask, release, claim_fn: the right-of-way calls; None means gpu_claim.check (with waiting and the claim's
            pid), gpu_claim.release and gpu_claim.claim.
        run, sleep, clock, say, tool, claims_path, read_proc, tiers, ladder_path, read_text: seams for tests; None
            means the real ones (nvidia-smi, the live claim file, /proc, the ladder file in VICARIUS Drive).

    Returns:
        {"cards": every card number, or None when not read; "claim_named": the cards the claim named (every card
        for a claim naming none), or None when there is no claim; "claim_corrected": True when VICARIUS now records
        the claim on every card after this call changed it}.
    """
    environ = os.environ if environ is None else environ
    facts = {"cards": None, "claim_named": None, "claim_corrected": False}
    if environ.get(gpu_claim.BYPASS_ENV) == "1":
        say(f"{PREFIX}Voyager 1 runs on both cards, and {gpu_claim.BYPASS_ENV}=1 is set, so no GPU claim is read or "
            "widened.")
        return facts
    try:
        view = _View(tool or card_check.load_tool(), claims_path, ladder_path, run, read_proc, read_text, tiers)
        _settle(pid, facts, environ, ask, release or gpu_claim.release, claim_fn or gpu_claim.claim, view, sleep,
                clock, say)
    except Exception as exc:  # silent-ok: said in one line; the claim is never the reason a run stops
        say(f"{PREFIX}Voyager 1 runs on both cards, and its GPU claim could not be read or widened "
            f"({type(exc).__name__}: {exc}).")
    return facts

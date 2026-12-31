"""Module: both_cards.

Purpose: Voyager 1 always runs on both graphics cards (Lauren, 2026-12-29: "Voyager 1 always runs on both RTX
5090s"; 2026-12-31: "it must run on both cards"). Right after the launcher drops the one-card pin, this makes the
run's GPU claim name every card, so the GPU right of way protects the run on each card Metashape uses, and says so in
one line. It waits only where the GPU right of way asks a VOYAGER run to wait: while another VOYAGER run or a manual
edit window holds a card this run is not yet granted. For a manual edit window that lasts until its card has the free
memory vicarius/_METADATA/gpu_ladder.yaml names (beside_editor_min_free_mb, judged by VICARIUS) or the window
closes. It never fails, refuses or stops a run: every outcome, an error included, is said in one line and the run
goes on.

Inputs: this run's pid; the environment (VICARIUS_GPU_BYPASS); the card list nvidia-smi gives (index, uuid); the GPU
claim file, read with the platform's confinement tool through card_check; and the answers of gpu_claim.check, asked
with the pid of this run's own claim so that claim is left out of its own decision.
Outputs: lines through `say`; through gpu_claim, at most one release of this run's claim and one or two claims for it
(the widened claim, or the old one put back). Returns {"cards", "claim_named", "claim_corrected"}.

Runs in the launcher's Python and compiles under Metashape's Python 3.9, so it uses no newer syntax.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional

import card_check
import gpu_claim

MODULE = "3D_phase_1"
PREFIX = "GPU: "
# How often the right of way is asked again while the run waits: the driver's own retry interval.
WAIT_POLL_S = 60
# While the run waits, one line every this many seconds says it still waits.
WAIT_REPORT_S = 1800
SECONDS_PER_MINUTE = 60
# Whose claim on a card this run lacks is waited for, and how a line names it: another VOYAGER run (the ladder never
# starts a model run on top of another) and a manual edit window (a person at work, never swept).
WAITED_FOR = {"voyager": "another VOYAGER run", "editor": "a manual edit window"}
CARD_QUERY = ("nvidia-smi", "--query-gpu=index,uuid", "--format=csv,noheader,nounits")
CARD_QUERY_TIMEOUT_S = 10
DEFAULT_BY = "LO"
INITIALS = re.compile(r"^[A-Z]{2,4}\Z")
GRANTED = "granted"
WAIT = "wait"
UNREGISTERED = "unregistered"
# No more of a right-of-way message than this goes into a line.
MESSAGE_LIMIT = 200


class CardsUnreadable(RuntimeError):
    """The card list, or the cards a claim names, cannot be read."""


def read_cards(tool, run: Optional[Callable] = None) -> dict:
    """Card uuid to card number, from nvidia-smi through the confinement tool's own parser.

    Parameters:
        tool: the loaded confinement tool (card_check.load_tool).
        run: the command runner; None means subprocess.run.

    Returns:
        {uuid: index} for every card nvidia-smi lists.

    Raises:
        CardsUnreadable: nvidia-smi cannot be run, fails, or prints a list the tool cannot read.
    """
    run = run if run is not None else subprocess.run
    try:
        done = run(list(CARD_QUERY), capture_output=True, text=True, timeout=CARD_QUERY_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CardsUnreadable(f"nvidia-smi could not be asked for the cards ({type(exc).__name__}: {exc})") from exc
    if done.returncode != 0:
        raise CardsUnreadable(f"nvidia-smi exited {done.returncode} when asked for the cards")
    try:
        return tool.parse_cards(done.stdout or "")
    except tool.CannotTell as exc:
        raise CardsUnreadable(str(exc)) from exc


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


def waited_for(tool, claims: dict, own_pid: int, missing: set, cards: dict, read_proc, tiers) -> list:
    """Each (words for the holder, its run id, card number) this run waits for on a card it lacks.

    A holder is a live claim, not this run's own, of a tier in WAITED_FOR, on one of the `missing` cards; a claim
    that names no card, or whose cards cannot be read, holds every card.
    """
    found = []
    for pid, claim in sorted(claims.items()):
        if pid == own_pid or claim.get("tier") not in WAITED_FOR or not tool.claim_usable(claim, tiers):
            continue
        if not _alive(tool, read_proc, claim):
            continue
        try:
            held = named_cards(claim, cards)
        except CardsUnreadable:
            held = None
        for card in sorted(set(missing) if held is None else set(held) & set(missing)):
            found.append((WAITED_FOR[claim["tier"]], card_check.run_id_of(claim), card))
    return found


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


def _wait_reason(answer: dict, holders: list) -> str:
    """Why the run waits, from the holders it waits for and the answer's own message."""
    held = " and ".join(f"card {card} is held by {who} (run {run_id})" for who, run_id, card in holders)
    message = _message(answer)
    if held and message:
        return f"{held} ({message})"
    return held or message or f"VICARIUS answered {answer.get('decision')}"


def _minutes(seconds: float) -> int:
    """Whole minutes, at least 0."""
    return max(0, int(seconds // SECONDS_PER_MINUTE))


def wait_for_every_card(ask: Callable[[], dict], holders_of: Callable[[set], list], every: list, cards: dict,
                        sleep: Callable[[float], None], clock: Callable[[], float],
                        say: Callable[[str], None]) -> dict:
    """Ask the right of way until it grants every card, or until nothing this run waits for stands in the way.

    Parameters:
        ask: returns one gpu_claim.check answer.
        holders_of: returns waited_for(...) for a set of missing card numbers.
        every: every card number of this machine.
        cards: {uuid: card number}.
        sleep, clock, say: seams for tests.

    Returns:
        The last answer. The loop waits on a "wait" answer, and on any other answer that leaves a card missing which
        a holder in WAITED_FOR holds; it never gives up on its own, because waiting never ends a run.
    """
    started, reported = None, None
    while True:
        answer = ask()
        answer = answer if isinstance(answer, dict) else {}
        decision = answer.get("decision")
        if decision in (None, UNREGISTERED):
            return answer
        missing = set(every) - (_granted_cards(answer, cards) if decision == GRANTED else set())
        if not missing:
            if started is not None:
                say(f"{PREFIX}both cards are free for Voyager 1 after {_minutes(clock() - started)} min.")
            return answer
        holders = holders_of(missing)
        if decision != WAIT and not holders:
            return answer
        now = clock()
        reason = _wait_reason(answer, holders)
        if started is None:
            started = reported = now
            say(f"{PREFIX}Voyager 1 runs on both cards and waits before it uses them, because {reason}. It asks "
                f"again every {WAIT_POLL_S} s and never ends the run for this.")
        elif now - reported >= WAIT_REPORT_S:
            reported = now
            say(f"{PREFIX}Voyager 1 still waits for both cards after {_minutes(now - started)} min, because {reason}.")
        sleep(WAIT_POLL_S)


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


def _settle(pid: int, facts: dict, ask: Optional[Callable], release: Callable, claim_fn: Callable, run, sleep,
            clock, say, tool, claims_path, read_proc, tiers) -> None:
    """run_on_both_cards's work, with every seam filled; fills `facts` as it goes and may raise."""
    tool = tool or card_check.load_tool()
    tiers = tiers if tiers is not None else tool.load_tiers()
    read_proc = read_proc or card_check._read_proc  # card_check's own /proc reader, the one its tests replace
    path = Path(claims_path or card_check.CLAIMS_PATH or tool.CLAIMS_PATH)
    claims, note = tool.load_claims(path)
    claim, stale = tool.find_claim(read_proc, pid, claims, tiers)
    if claim is None:
        why = "".join(f" ({text})" for text in (note, stale) if text)
        say(f"{PREFIX}Voyager 1 runs on both cards, and no GPU claim names this run{why}, so there is no claim to "
            "widen.")
        return
    cards = read_cards(tool, run)
    every = sorted(cards.values())
    facts["cards"] = every
    named = named_cards(claim, cards)
    facts["claim_named"] = every if named is None else named
    run_id = card_check.run_id_of(claim)
    if named is None or set(named) >= set(every):
        cover = "covers every card" if named is None else f"names {card_check.phrase(named)}"
        say(f"{PREFIX}Voyager 1 runs on both cards ({card_check.phrase(every)}), and the claim of run {run_id} "
            f"{cover}.")
        return
    own_pid = claim["pid"]
    answer = wait_for_every_card(
        ask or (lambda: gpu_claim.check(module=MODULE, by=DEFAULT_BY, waiting=True, pid=own_pid)),
        lambda missing: waited_for(tool, claims_now(tool, path), own_pid, missing, cards, read_proc, tiers),
        every, cards, sleep, clock, say)
    granted = _granted_cards(answer, cards) if answer.get("decision") == GRANTED else set()
    if not set(every) <= granted:
        why = _message(answer) or f"VICARIUS grants VOYAGER 1 {card_check.phrase(sorted(granted))} right now"
        say(f"{PREFIX}the claim of run {run_id} names {card_check.phrase(named)} and stays so ({why}), and nothing "
            f"the GPU right of way waits for holds the other card. Voyager 1 runs on {card_check.phrase(every)} all "
            "the same.")
        return
    facts["claim_corrected"] = _widen(claim, named, cards, release, claim_fn, say)


def claims_now(tool, path: Path) -> dict:
    """The claim file as it reads now (by pid); {} when it cannot be read, which holds nothing to wait for."""
    claims, _note = tool.load_claims(path)
    return claims


def run_on_both_cards(pid: int, environ: Optional[dict] = None, ask: Optional[Callable] = None,
                      release: Optional[Callable] = None, claim_fn: Optional[Callable] = None, run=None,
                      sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
                      say: Callable[[str], None] = print, tool=None, claims_path=None, read_proc=None,
                      tiers=None) -> dict:
    """Make this run's GPU claim name every card, waiting only where the GPU right of way says to; never raises.

    Parameters:
        pid: this process; its claim or its nearest ancestor's is the run's claim.
        environ: the environment; None means os.environ. VICARIUS_GPU_BYPASS=1 skips everything.
        ask, release, claim_fn: the right-of-way calls; None means gpu_claim.check (with waiting and the claim's
            pid), gpu_claim.release and gpu_claim.claim.
        run, sleep, clock, say, tool, claims_path, read_proc, tiers: seams for tests; None means the real ones.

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
        _settle(pid, facts, ask, release or gpu_claim.release, claim_fn or gpu_claim.claim, run, sleep, clock, say,
                tool, claims_path, read_proc, tiers)
    except Exception as exc:  # silent-ok: said in one line; the claim is never the reason a run stops
        say(f"{PREFIX}Voyager 1 runs on both cards, and its GPU claim could not be read or widened "
            f"({type(exc).__name__}: {exc}).")
    return facts

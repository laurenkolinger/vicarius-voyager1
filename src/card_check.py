"""Module: card_check.

Purpose: before step 1 builds, prove that the cards Metashape is set to use
are inside the cards this run was granted. The grant is read with the
platform's read-only confinement tool
(tools/maintenance/gpu_confinement/gpu_confinement.py in VICARIUS Drive):
CUDA_VISIBLE_DEVICES through its environment_grant(), the GPU claim of this
process or its nearest ancestor through its find_claim(), and the verdict from
its judge() and independent_limits(), with the cards Metashape is set to use
standing where the tool puts the cards a process holds.

One field differs from the tool as it is on main (bd8b269). A claim's grant is
its "cards_assigned" (card uuids, written when the claim is made,
vicarius_ui_os/gpu_claims.py); a claim that names none covers every card, as
the claim code counts it. A refusal needs a known grant: a cards_assigned that
is not a list, or holds anything but a card uuid of this machine or a real
integer card index, is doubt, said with the claim file and the value's type,
and the build goes on. When the tool reads cards_assigned itself (its
claim_grant, from branch work/20261231-gpu-confinement-grant, 2fe7f81), its
reading of a valid list must equal this one, or the check cannot tell. The claim's "cards" field is what
the GPU watcher saw the claimed process hold (vicarius_ui_os/gpu_watcher.py)
and is never read as its grant: before a run's first build the watcher has
seen nothing, so that field would refuse every build.

Inputs: the Metashape gpu_mask step 1 is about to set, Metashape's device list,
the card table (index, uuid, PCI bus) nvidia-smi gives, the environment, this
process's pid, the claim file the GPU right-of-way code writes, and
/proc/<pid>/stat of this process and its ancestors.
Outputs: a verdict dict (verdict, granted, selected, sentence). Nothing is
written, no process is signalled and no card is touched.

Runs inside Metashape's own Python (3.9), so it uses no newer syntax.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from collections.abc import Mapping
from typing import Callable, Optional

VICARIUS_ROOT_ENV = "VICARIUS_ROOT"
DEFAULT_VICARIUS_ROOT = "/mnt/rip/vicarius_drive/vicarius"
TOOL_PARTS = ("tools", "maintenance", "gpu_confinement", "gpu_confinement.py")
TOOL_MODULE_NAME = "voyager1_gpu_confinement"
PIN_ENV = "CUDA_VISIBLE_DEVICES"
ORDER_ENV = "CUDA_DEVICE_ORDER"
# None means the tool's own claim file (~/.local/state/vicarius/gpu_claims.json).
CLAIMS_PATH: Optional[str] = None
PROC_READ_LIMIT = 65536
AGREE = "agree"
DISAGREE = "disagree"
CANNOT_TELL = "cannot_tell"
# A claim's run id goes into a sentence that may become a registry note,
# whose notes are separated by "; ".
RUN_ID_UNSAFE = (";", "\n", "\r", "\t")
ASSIGNED_FIELD = "cards_assigned"
# No more of a malformed value than this is quoted in a warning.
QUOTE_LIMIT = 80
# What can be done from the desktop after a refusal (the GPU window, vicarius_ui_os/templates/popout_gpu.html,
# and its GPU traffic matrix, whose VOYAGER 1 row says which cards Voyager 1 may use).
DESKTOP_STEP = ("Start the run again from the desktop when VOYAGER 1 may use each of those cards and they are free: "
                "the GPU window's GPU traffic matrix shows which cards the VOYAGER 1 row may use and which job holds "
                "each card.")


class CardCheckUnavailable(RuntimeError):
    """The confinement tool cannot be found or loaded, so the grant cannot be read."""


class CardListUnreadable(RuntimeError):
    """The card table (index, uuid, PCI bus) cannot be read from nvidia-smi."""


def tool_path() -> str:
    """Where the confinement tool sits: VICARIUS Drive, beside the platform tree $VICARIUS_ROOT."""
    root = os.environ.get(VICARIUS_ROOT_ENV) or DEFAULT_VICARIUS_ROOT
    return os.path.join(os.path.dirname(root.rstrip(os.sep)), *TOOL_PARTS)


def load_tool(path: Optional[str] = None):
    """Load the confinement tool once, from its file in VICARIUS Drive.

    Parameters:
        path: the tool's file; None means tool_path().

    Returns:
        The loaded module.

    Raises:
        CardCheckUnavailable: the file is missing or does not load.
    """
    path = os.path.abspath(path or tool_path())
    loaded = sys.modules.get(TOOL_MODULE_NAME)
    if loaded is not None and os.path.abspath(getattr(loaded, "__file__", "")) == path:
        return loaded
    if not os.path.isfile(path):
        raise CardCheckUnavailable(f"the card confinement tool {path} is not there")
    spec = importlib.util.spec_from_file_location(TOOL_MODULE_NAME, path)
    if spec is None or spec.loader is None:
        raise CardCheckUnavailable(f"the card confinement tool {path} cannot be loaded as Python")
    module = importlib.util.module_from_spec(spec)
    sys.modules[TOOL_MODULE_NAME] = module  # its dataclasses look their module up while it loads
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # any failure to load means the grant cannot be read; said, never hidden
        sys.modules.pop(TOOL_MODULE_NAME, None)
        raise CardCheckUnavailable(f"the card confinement tool {path} could not be loaded ({exc})") from exc
    return module


def _read_proc(pid: int, name: str) -> bytes:
    """Read /proc/<pid>/<name>; the tool asks only for stat."""
    with open(f"/proc/{pid}/{name}", "rb") as handle:
        return handle.read(PROC_READ_LIMIT)


def _tiers(tool) -> list:
    """The ladder's tiers, read by the tool from vicarius/_METADATA/gpu_ladder.yaml."""
    return tool.load_tiers()


def _phrase(cards) -> str:
    """Card numbers in words: 'no card', 'card 0', 'cards 0 and 1'."""
    numbers = sorted(int(card) for card in cards)
    if not numbers:
        return "no card"
    if len(numbers) == 1:
        return f"card {numbers[0]}"
    return "cards " + ", ".join(str(n) for n in numbers[:-1]) + f" and {numbers[-1]}"


def _run_id(claim: dict) -> str:
    """The claim's run id, safe to put in one sentence."""
    text = str(claim.get("run_id") or "").strip()
    for unsafe in RUN_ID_UNSAFE:
        text = text.replace(unsafe, " ")
    return text[:120]


def selected_cards(mask: int, devices: list, bus_to_index: dict) -> tuple[list[int], list[str]]:
    """The card index of each device the mask enables, matched by PCI bus.

    Parameters:
        mask: the Metashape gpu_mask, bit i for device i of `devices`.
        devices: Metashape.app.enumGPUDevices(), dicts with an integer "pci_bus_id".
        bus_to_index: PCI bus number to nvidia-smi card index.

    Returns:
        (sorted card indexes, one line per enabled device no card matches).
    """
    selected, unmatched = set(), []
    for position, device in enumerate(devices):
        if not (mask >> position) & 1:
            continue
        bus = device.get("pci_bus_id") if isinstance(device, dict) else None
        if isinstance(bus, int) and not isinstance(bus, bool) and bus in bus_to_index:
            selected.add(bus_to_index[bus])
        else:
            unmatched.append(f"Metashape device {position} (PCI bus {bus}) is no card nvidia-smi lists")
    return sorted(selected), unmatched


def _verdict(verdict: str, sentence: str, granted=(), selected=()) -> dict:
    """One verdict dict."""
    return {"verdict": verdict, "granted": [int(c) for c in granted], "selected": [int(c) for c in selected],
            "sentence": sentence}


def _quote(value) -> str:
    """A value as text, cut to QUOTE_LIMIT characters."""
    text = repr(value)
    return text if len(text) <= QUOTE_LIMIT else text[:QUOTE_LIMIT - 3] + "..."


def _card_of(entry, cards: dict) -> Optional[int]:
    """The card index one cards_assigned entry names: a card uuid of this machine or a real integer index; else None."""
    if isinstance(entry, bool):
        return None
    if isinstance(entry, int):
        return entry if entry in cards.values() else None
    if isinstance(entry, str):
        return cards.get(entry.strip())
    return None


def claim_grant(tool, claim: dict, cards: dict, claims_path) -> tuple[list[int], bool, str]:
    """The cards a claim was granted, whether it names any of its own, and why it cannot be read.

    Parameters:
        tool: the loaded confinement tool.
        claim: one claim entry of the claim file.
        cards: card uuid to card index.
        claims_path: the claim file, named in the doubt sentence.

    Returns:
        (card indexes, named, doubt). An empty or missing cards_assigned
        covers every card (named False). A value that is not a list, or a
        list with any entry _card_of cannot read, gives doubt (a sentence)
        and no card; so does a tool whose own claim_grant reads the list
        otherwise. Doubt is "" when the grant is known.
    """
    assigned = claim.get(ASSIGNED_FIELD)
    if assigned is None or assigned == []:
        return sorted(set(cards.values())), False, ""
    where = f"the claim of run {_run_id(claim)} in {claims_path}"
    if not isinstance(assigned, list):
        return [], True, (f"{where} holds a {ASSIGNED_FIELD} that is a {type(assigned).__name__}, not a list of "
                          f"card uuids or card numbers of this machine ({_quote(assigned)})")
    granted = []
    for entry in assigned:
        card = _card_of(entry, cards)
        if card is None:
            return [], True, (f"{where} holds a {ASSIGNED_FIELD} list whose entry {_quote(entry)}, a "
                              f"{type(entry).__name__}, is no card uuid or card number of this machine")
        granted.append(card)
    granted = sorted(set(granted))
    tool_reading = getattr(tool, "claim_grant", None)
    if tool_reading is not None and sorted(tool_reading(claim, cards)) != granted:
        return [], True, (f"{where} holds a {ASSIGNED_FIELD} the confinement tool reads as "
                          f"{_phrase(tool_reading(claim, cards))} and this check as {_phrase(granted)}")
    return granted, True, ""


def _read_grant(tool, environ: dict, pid: int, claims_path: Path, read_proc,
                tiers) -> tuple[str, Optional[dict], list[str]]:
    """The pin, the usable claim, and notes on what could not be read."""
    notes: list[str] = []
    if tiers is None:
        try:
            tiers = _tiers(tool)
        except tool.CannotTell as exc:
            tiers = []
            notes.append(str(exc))
    claims, note = tool.load_claims(claims_path)
    if note:
        notes.append(note)
    claim, stale = tool.find_claim(read_proc or _read_proc, pid, claims, tiers)
    if stale:
        notes.append(stale)
    return (environ.get(PIN_ENV) or "").strip(), claim, notes


def before_build(mask: int, devices: list, card_lines: Callable[[], list], environ: dict, pid: int,
                 claims_path=None, read_proc=None, tool=None, tiers=None) -> dict:
    """Compare the cards Metashape is set to use with the cards this run was granted; never raises.

    Parameters:
        mask: the gpu_mask step 1 is about to give Metashape.
        devices: Metashape's device list, in Metashape's order.
        card_lines: returns [(index, uuid, PCI bus)] from nvidia-smi; raises
            CardListUnreadable. Called only when there is a grant to compare.
        environ: the environment (CUDA_VISIBLE_DEVICES, CUDA_DEVICE_ORDER).
            A blank CUDA_VISIBLE_DEVICES is no pin, as step 1 reads it, and
            the platform's claim code never writes one.
        pid: this process; its claim or its nearest ancestor's counts.
        claims_path, read_proc, tool, tiers: seams for tests; None means the real ones.

    Returns:
        {"verdict": "agree" | "disagree" | "cannot_tell", "granted", "selected",
         "sentence"}. "disagree" only when the grant is known and Metashape
        would use a card outside it; any doubt, an exception out of the tool
        included, is "cannot_tell" with the reason.
    """
    try:
        tool = tool or load_tool()
    except CardCheckUnavailable as exc:
        return _verdict(CANNOT_TELL, f"Step 1 cannot read this run's card grant because {exc}.")
    try:
        return _compare(tool, mask, devices, card_lines, environ, pid, claims_path, read_proc, tiers)
    except Exception as exc:  # the check is doubt on any failure of its own or of the tool; the sentence says which
        return _verdict(CANNOT_TELL, f"Step 1 could not compare the cards with this run's grant "
                                     f"({type(exc).__name__}: {_quote(str(exc))[1:-1]}).")


def _claim_view(tool, claim: dict, cards: dict, claims_path) -> tuple[Optional[dict], str, str]:
    """The claim as the tool is to judge it, the words for what it grants, and doubt ("" when the grant is known).

    The cards it grants are its cards_assigned (claim_grant), narrowed to its
    own card mask when it carries one (gpu_mask, or compute.gpu_mask, read by
    the tool's mask_cards), so a build inside that mask is inside the grant.
    The view carries them as both "cards" (read by the tool on main) and
    "cards_assigned" (read by the tool's fix branch).
    """
    assigned, named, doubt = claim_grant(tool, claim, cards, claims_path)
    if doubt:
        return None, "", doubt
    compute = claim.get("compute") if isinstance(claim.get("compute"), Mapping) else {}
    raw_mask = claim.get("gpu_mask", compute.get("gpu_mask"))
    mask_named = tool.mask_cards(raw_mask, cards) if raw_mask is not None else None
    granted = sorted(set(assigned) & mask_named) if mask_named is not None else assigned
    words = (f"the claim of run {_run_id(claim)} was granted {_phrase(assigned)}" if named else
             f"the claim of run {_run_id(claim)} names no card of its own, so it covers every card")
    if mask_named is not None:
        words += f", and its card mask allows {_phrase(mask_named)}"
        if not granted:
            return None, "", f"{words}, so the two share no card"
    uuid_of = {index: uuid for uuid, index in cards.items()}
    return dict(claim, cards=granted, cards_assigned=[uuid_of[c] for c in granted]), words, ""


def _compare(tool, mask: int, devices: list, card_lines: Callable[[], list], environ: dict, pid: int,
             claims_path, read_proc, tiers) -> dict:
    """before_build's comparison, with the tool loaded; may raise whatever the tool raises."""
    claims_path = Path(claims_path or CLAIMS_PATH or tool.CLAIMS_PATH)
    pin, claim, notes = _read_grant(tool, environ, pid, claims_path, read_proc, tiers)
    if not pin and claim is None:
        said = "".join(f" {note[0].upper()}{note[1:]}." for note in notes)
        return _verdict(CANNOT_TELL, f"Step 1 has no card grant to compare with the cards Metashape is set to use: "
                                     f"{PIN_ENV} is not set and no claim names this run.{said}")
    try:
        table = [(int(index), str(uuid), int(bus)) for index, uuid, bus in card_lines()]
    except (CardListUnreadable, TypeError, ValueError) as exc:
        return _verdict(CANNOT_TELL, f"Step 1 could not read the card list to compare with this run's grant ({exc}).")
    cards = {uuid: index for index, uuid, _ in table}
    selected, unmatched = selected_cards(mask, devices, {bus: index for index, _, bus in table})
    if unmatched:
        return _verdict(CANNOT_TELL, f"Step 1 cannot compare the cards with this run's grant because "
                                     f"{' and '.join(unmatched)}.", selected=selected)
    pin_environ = {key: environ[key] for key in (PIN_ENV, ORDER_ENV) if key in environ and pin}
    env = tool.environment_grant(b"\0".join(f"{k}={v}".encode() for k, v in pin_environ.items()), cards)
    claim_view, claim_words = None, ""
    if claim is not None:
        claim_view, claim_words, doubt = _claim_view(tool, claim, cards, claims_path)
        if doubt:
            return _verdict(CANNOT_TELL, f"Step 1 cannot read this run's card grant: {doubt}.", selected=selected)
    row = tool.ProcessRow(pid=pid, held=selected)
    tool.judge(row, env, claim_view, cards, tool.independent_limits(claim_view, {}, cards, env))
    sources = " and ".join(part for part in ((f"{PIN_ENV} names {_phrase(env.cards)}" if env.cards is not None
                                              else ""), claim_words) if part)
    if row.verdict == tool.UNKNOWN:
        return _verdict(CANNOT_TELL, f"Step 1 cannot compare the cards with this run's grant because {row.reason}.",
                        selected=selected)
    if row.verdict in (tool.CONFINED, tool.INSIDE_CLAIM):
        return _verdict(AGREE, f"Metashape is set to use {_phrase(selected)}, inside the cards this run was granted "
                               f"({sources}).", row.granted, selected)
    return _verdict(DISAGREE, f"Step 1 did not start the build because Metashape is set to use {_phrase(selected)}, "
                              f"but this run was granted {_phrase(row.granted)} ({sources}). {DESKTOP_STEP}",
                    row.granted, selected)

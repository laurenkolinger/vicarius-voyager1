"""
Module:  tests/headless/real_gpu.py (test harness helper; Python 3.9 so Metashape can import it too)
Purpose: Let the real rebuild check use the graphics cards the way manual edit does: ask the platform's
         claim gate for the editor tier before every Metashape it starts, hold the claim while that
         Metashape runs, release it after, and turn the cards the gate pins into a Metashape gpu_mask.
Inputs:  the live manual edit clone's manualedit/gpu_gate.py, imported read only (no bytecode is written
         there); the desktop's claim client behind it asks port 5090 over HTTP, the platform's own path.
Outputs: CardClaim (a context manager naming the environment the gate's answer pins), pinned_gpu_mask,
         claim_covers, ClaimRefused.

Which pid a claim names: the desktop's watcher attributes a process holding a card to a claim when the
claim's pid is the process itself or one of its ancestors within PARENT_CHAIN_MAX levels
(vicarius_ui_os/gpu_watcher.py, attribute(), the descendant walk). The claim names the pid of the check's
own Python process, which is alive for the whole check and is an ancestor of every Metashape it starts, so
the maker, the readers and the rebuild's Metashape (check, launcher, Metashape: two levels) all count as
claimed. The claim's dead-claim sweep (gpu_claims.pid_alive) keeps it while the check lives and releases it
when the check ends or is killed.
"""
import os
import subprocess
import sys

GATE_PARENT = "/mnt/rip/vicarius_drive/vicarius/modules/manual_edit/github_repo"
PARENT_CHAIN_MAX = 8
GRANTED = "granted"
CARD_BUS_QUERY = ("nvidia-smi", "--query-gpu=index,uuid,pci.bus_id", "--format=csv,noheader")
CARD_BUS_TIMEOUT_S = 10
BUS_FIELDS = 3
HEX = 16


class ClaimRefused(RuntimeError):
    """The gate or the claims table did not grant the editor tier; the message is the one sentence it gave."""


def load_gate(parent=GATE_PARENT):
    """The live clone's manualedit.gpu_gate module, imported read only.

    Parameters:
        parent: the folder that holds the `manualedit` package.

    Returns:
        The imported module. No bytecode is written into the live tree.
    """
    sys.dont_write_bytecode = True
    if parent not in sys.path:
        sys.path.append(parent)
    from manualedit import gpu_gate
    return gpu_gate


def claim_covers(pid, claim_pid, parent_of, limit=PARENT_CHAIN_MAX):
    """How many levels above `pid` the claim's pid sits (0 for the pid itself), or None when it does not count.

    Parameters:
        pid: a process nvidia-smi lists.
        claim_pid: the pid the claim names.
        parent_of: function pid -> parent pid or None.
        limit: how many levels the watcher climbs.

    Returns:
        The depth, or None when the claim does not cover `pid`.
    """
    seen, current = set(), pid
    for depth in range(limit + 1):
        if current == claim_pid:
            return depth
        seen.add(current)
        parent = parent_of(current)
        if parent is None or parent <= 1 or parent in seen:
            return None
        current = parent
    return None


def parent_pid(pid):
    """The parent pid of `pid` read from /proc, or None when it is gone."""
    try:
        with open("/proc/%d/stat" % pid) as fh:
            return int(fh.read().rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return None


def nvidia_bus_lines():
    """nvidia-smi's "index, uuid, pci.bus_id" lines.

    Raises:
        RuntimeError: nvidia-smi cannot be run or exits with an error.
    """
    try:
        done = subprocess.run(list(CARD_BUS_QUERY), capture_output=True, text=True, timeout=CARD_BUS_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("nvidia-smi could not be asked for the cards' PCI bus (%s)" % exc)
    if done.returncode != 0:
        raise RuntimeError("nvidia-smi exited %d when asked for the cards' PCI bus" % done.returncode)
    return done.stdout.splitlines()


def bus_of_cards(lines):
    """{index text: bus number, uuid: bus number} from nvidia-smi's lines ("1, GPU-..., 00000000:A1:00.0").

    Raises:
        ValueError: a line that does not hold three fields and a PCI bus id.
    """
    table = {}
    for line in lines:
        if not line.strip():
            continue
        fields = [f.strip() for f in line.split(",")]
        if len(fields) != BUS_FIELDS:
            raise ValueError("nvidia-smi printed a card line that does not parse: %r" % line[:80])
        try:
            bus = int(fields[2].split(":")[-2], HEX)
        except (ValueError, IndexError):
            raise ValueError("nvidia-smi printed a PCI bus id that does not parse: %r" % line[:80])
        table[fields[0]] = table[fields[1]] = bus
    return table


def pinned_gpu_mask(visible, devices, bus_lines):
    """The Metashape gpu_mask that enables exactly the devices on the cards `visible` names.

    Parameters:
        visible: the CUDA_VISIBLE_DEVICES value (card UUIDs or indexes, comma separated); blank means
            every device.
        devices: Metashape.app.enumGPUDevices(), dicts with an integer "pci_bus_id".
        bus_lines: nvidia-smi's "index, uuid, pci.bus_id" lines.

    Returns:
        An integer with bit i set for device i.

    Raises:
        ValueError: a named card nvidia-smi does not list, or one Metashape lists no device for.
    """
    entries = [e.strip() for e in (visible or "").split(",") if e.strip()]
    if not entries:
        return (1 << len(devices)) - 1
    table = bus_of_cards(bus_lines)
    missing = [e for e in entries if e not in table]
    if missing:
        raise ValueError("CUDA_VISIBLE_DEVICES names %s, which nvidia-smi does not list" % ", ".join(missing))
    wanted = {table[e] for e in entries}
    mask, found = 0, set()
    for position, device in enumerate(devices):
        bus = device.get("pci_bus_id") if isinstance(device, dict) else None
        if isinstance(bus, int) and not isinstance(bus, bool) and bus in wanted:
            mask |= 1 << position
            found.add(bus)
    if found != wanted:
        raise ValueError("Metashape lists no graphics card on PCI bus %s, which CUDA_VISIBLE_DEVICES pins"
                         % ", ".join(str(b) for b in sorted(wanted - found)))
    return mask


class CardClaim(object):
    """Context manager: the gate's check and the editor claim before one Metashape, the release after it.

    Entering asks the gate (kind gui, as a manual edit window does), claims the editor tier for `pid` with
    the cards the gate assigned, and exposes `env` (the variables the answer pins, such as
    CUDA_VISIBLE_DEVICES). Leaving releases the claim by pid and never raises.
    """

    def __init__(self, gate, job_id, psx_basename, purpose, initials, bench, pid=None, log=None):
        """Prepare a claim; nothing is asked until the block is entered.

        Parameters:
            gate: the gpu_gate module (load_gate()), or a stand-in with the same functions.
            job_id, psx_basename: the claim's run id parts (<job>/<psx basename>).
            purpose: what starts, for the gate's log line.
            initials: two to four capital letters.
            bench: the edit bench the gate treats as ours (the scratch work folder here).
            pid: the pid the claim names (default: this process).
            log: a function taking one line of text, or None.
        """
        self.gate, self.job_id, self.psx_basename = gate, job_id, psx_basename
        self.purpose, self.initials, self.bench = purpose, initials, bench
        self.pid = os.getpid() if pid is None else pid
        self.log = log or (lambda line: None)
        self.env, self.reading, self.claim, self.release = {}, None, None, None

    def __enter__(self):
        """Ask the gate, claim the editor tier, return self. Raises ClaimRefused with the gate's sentence."""
        try:
            self.reading = self.gate.check_before_metashape(self.gate.KIND_GUI, self.purpose, self.initials,
                                                            self.bench)
        except (self.gate.GpuRefused, ValueError) as exc:
            raise ClaimRefused(str(exc))
        answer = self.reading.get("claims")
        self.env = self.gate.gui_launch_env(answer, {})
        cards = self.gate.gui_cards(answer)
        self.claim = self.gate.claim_editor(self.job_id, self.psx_basename, self.pid, self.initials, cards=cards)
        self.log("claim for %s: gate %s; claim %s; pid %d; cards %s; env %s"
                 % (self.purpose, self.reading.get("decision"), self.claim.get("decision"), self.pid, cards, self.env))
        if self.claim.get("decision") != GRANTED:
            raise ClaimRefused("The claims table did not grant the editor tier (%s): %s"
                               % (self.claim.get("decision"), self.claim.get("reason") or "no reason given"))
        return self

    def __exit__(self, *exc_info):
        """Release the claim by pid; the result is logged, never raised."""
        if self.claim and self.claim.get("decision") == GRANTED:
            self.release = self.gate.release_editor(self.pid)
            self.log("release for %s: %s" % (self.purpose, self.release))
        return False

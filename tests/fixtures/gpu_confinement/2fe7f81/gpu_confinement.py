"""Module: gpu_confinement.

Purpose: answer one question from facts on this machine: for every process that
holds memory on a graphics card, does it hold only the cards it was granted?
The check is read only. It never signals, stops or changes a process.

Inputs: nvidia-smi queries (compute apps and card list), each process's
CUDA_VISIBLE_DEVICES from /proc/<pid>/environ when readable, the claim file the
GPU right-of-way code writes (~/.local/state/vicarius/gpu_claims.json), and the
tier hints in vicarius/_METADATA/gpu_ladder.yaml.
Outputs: one line per process on standard output (or JSON with --json), and,
with --report-dir, one report file in that folder. Exit 0 when every process is
confined, 1 when any is outside its grant, 2 when it cannot tell.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

AST = timezone(timedelta(hours=-4))
VICARIUS_ROOT = Path(__file__).resolve().parents[3]
LADDER_PATH = VICARIUS_ROOT / "vicarius" / "_METADATA" / "gpu_ladder.yaml"
TRAFFIC_PATH = VICARIUS_ROOT / "vicarius" / "_METADATA" / "gpu_traffic.json"
CLAIMS_PATH = Path.home() / ".local" / "state" / "vicarius" / "gpu_claims.json"
MAX_CLAIM_BYTES = 1_048_576
MAX_ENVIRON_BYTES = 4_194_304
MAX_NAME_CHARS = 120
NVIDIA_SMI_TIMEOUT_S = 20
GPU_QUERIES = {
    "gpus": ["--query-gpu=index,uuid", "--format=csv,noheader,nounits"],
    "apps": ["--query-compute-apps=pid,gpu_uuid,used_memory", "--format=csv,noheader,nounits"],
}
UUID_RE = re.compile(r"^GPU-[0-9a-fA-F-]{8,}$")
CONTROL_RE = re.compile(r"[^\x20-\x7e]")

CONFINED = "confined"
OUTSIDE = "outside its grant"
OUTSIDE_LIMIT = "outside its limit"
INSIDE_CLAIM = "inside its claim, no independent limit"
UNKNOWN = "grant unknown"
EXITED = "exited before it could be read"
IGNORED = "not judged (the ladder ignores it)"
UNLISTED_TIER = "not on the ladder"
MAX_PARENT_STEPS = 8
COMM_LIMIT = 15  # /proc/<pid>/comm is cut to 15 characters


class CannotTell(Exception):
    """The facts needed to answer are missing or unreadable (exit code 2)."""


@dataclass
class Sources:
    """The three seams: card queries, /proc reads, and the claim file location."""

    run_query: Callable[[str], str]
    read_proc: Callable[[int, str], bytes]
    claims_path: Path
    traffic_path: Path = Path("/nonexistent/gpu_traffic.json")


@dataclass
class ProcessRow:
    """What one process holds, was granted, and the verdict."""

    pid: int
    name: str = ""
    tier: str = UNLISTED_TIER
    held: list[int] = field(default_factory=list)
    granted: list[int] = field(default_factory=list)
    used_mb: int = 0
    verdict: str = UNKNOWN
    reason: str = ""
    notes: list[str] = field(default_factory=list)
    limit: str = ""
    claim_pid: Optional[int] = None


def real_sources() -> Sources:
    """Return the seams wired to this machine: nvidia-smi queries and /proc."""

    def run_query(kind: str) -> str:
        try:
            done = subprocess.run(["nvidia-smi", *GPU_QUERIES[kind]], capture_output=True, text=True,
                                  timeout=NVIDIA_SMI_TIMEOUT_S, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"nvidia-smi could not be run for the {kind} query: {exc}") from exc
        if done.returncode != 0:
            raise RuntimeError(f"nvidia-smi exited {done.returncode} for the {kind} query: {done.stderr.strip()[:200]}")
        return done.stdout

    def read_proc(pid: int, name: str) -> bytes:
        with open(f"/proc/{pid}/{name}", "rb") as handle:
            return handle.read(MAX_ENVIRON_BYTES)

    return Sources(run_query=run_query, read_proc=read_proc, claims_path=CLAIMS_PATH, traffic_path=TRAFFIC_PATH)


def load_ignored(path: Path = LADDER_PATH) -> tuple[str, ...]:
    """Process-name fragments the ladder says to ignore (ignore_processes); empty when unreadable."""
    try:
        import yaml
        return tuple(str(x) for x in yaml.safe_load(path.read_text()).get("ignore_processes", []) or [])
    except Exception:  # the tier loader reports an unreadable ladder; here an empty list only means nothing is skipped
        return ()


def load_tiers(path: Path = LADDER_PATH) -> list[dict]:
    """Read the tier list (name, label, process_hints) from the ladder file."""
    try:
        import yaml
        data = yaml.safe_load(path.read_text())
        tiers = data["tiers"]
        if not isinstance(tiers, list):
            raise ValueError("'tiers' is not a list")
    except Exception as exc:  # any failure means the tier names cannot be read
        raise CannotTell(f"the ladder file {path} could not be read as a tier list: {exc}") from exc
    return [t for t in tiers if isinstance(t, dict)]


def parse_cards(text: str) -> dict[str, int]:
    """Map card uuid to card index from the card query text."""
    cards: dict[str, int] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        fields = [f.strip() for f in line.split(",")]
        if len(fields) != 2 or not fields[0].isdigit() or not UUID_RE.match(fields[1]):
            raise CannotTell(f"nvidia-smi card list has a line that is not 'index, uuid': {line[:80]!r}")
        cards[fields[1]] = int(fields[0])
    if not cards:
        raise CannotTell("nvidia-smi reported no cards, so no grant can be compared with any holding")
    return cards


def parse_apps(text: str, cards: dict[str, int]) -> dict[int, dict]:
    """Group compute-app lines by pid: cards held and memory used."""
    procs: dict[int, dict] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        fields = [f.strip() for f in line.split(",")]
        if len(fields) != 3 or not fields[0].isdigit() or not UUID_RE.match(fields[1]):
            raise CannotTell(f"nvidia-smi process list has a line that is not 'pid, uuid, memory': {line[:80]!r}")
        used = fields[2].replace("MiB", "").strip()
        if not used.isdigit():
            raise CannotTell(f"nvidia-smi gave a memory figure that is not a number: {line[:80]!r}")
        if fields[1] not in cards:
            raise CannotTell(f"nvidia-smi process list names a card uuid absent from its card list: {fields[1][:20]}")
        entry = procs.setdefault(int(fields[0]), {"held": set(), "used": 0})
        entry["held"].add(cards[fields[1]])
        entry["used"] += int(used)
    return procs


def parse_visible_devices(value: str, cards: dict[str, int]) -> list[int]:
    """Cards named by a CUDA_VISIBLE_DEVICES value; the list ends at the first invalid token, as CUDA does."""
    granted: list[int] = []
    if value.strip() == "":
        return granted
    for token in (t.strip() for t in value.split(",")):
        if token.isdigit() and int(token) in cards.values():
            granted.append(int(token))
            continue
        matches = [i for u, i in cards.items() if token and not token.isdigit() and u.lower().startswith(token.lower())]
        if len(matches) != 1:
            break
        granted.append(matches[0])
    return sorted(set(granted))


@dataclass
class EnvGrant:
    """What CUDA_VISIBLE_DEVICES and CUDA_DEVICE_ORDER in a process environment say."""

    cards: Optional[list[int]] = None   # None when the variable is absent
    by_index: bool = False              # true when any token was an index
    order: Optional[str] = None         # CUDA_DEVICE_ORDER, None when unset


def environment_grant(raw: bytes, cards: dict[str, int]) -> EnvGrant:
    """Parse the environment blob for the card grant and the device order."""
    grant = EnvGrant()
    for item in raw.split(b"\0"):
        if item.startswith(b"CUDA_DEVICE_ORDER="):
            grant.order = item.split(b"=", 1)[1].decode("utf-8", "replace").strip()
        elif item.startswith(b"CUDA_VISIBLE_DEVICES="):
            value = item.split(b"=", 1)[1].decode("utf-8", "replace")
            grant.cards = parse_visible_devices(value, cards)
            grant.by_index = any(t.strip().isdigit() for t in value.split(","))
    return grant


def load_claims(path: Path) -> tuple[dict[int, dict], str]:
    """Claims by pid from the claim file, and a note ('' when none)."""
    try:
        if not path.exists():
            return {}, ""
        if path.stat().st_size > MAX_CLAIM_BYTES:
            return {}, f"the claim file {path} is larger than {MAX_CLAIM_BYTES} bytes and was not read"
        data = json.loads(path.read_text())
        entries = data["claims"].values()
        return {int(c["pid"]): c for c in entries if isinstance(c, dict) and str(c.get("pid")).isdigit()}, ""
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return {}, f"the claim file {path} could not be read as claims: {exc}"


def claim_grant(claim: dict, cards: dict[str, int]) -> set[int]:
    """The cards a claim was granted: its cards_assigned, never its observed cards.

    cards_assigned holds card uuids written when the claim is made. The claim's "cards" field is what
    the GPU watcher saw the process using and is overwritten every tick, so it is not read here.
    A missing or empty cards_assigned covers every card, as the claim code counts it. A list entry
    counts only when it is a card uuid or a real integer card index; booleans (True is the integer 1
    to Python), other strings, negative or out-of-range numbers are ignored, and a value with no valid
    entry, or one that is not a list, grants no card rather than every card.
    """
    everything = set(cards.values())
    assigned = claim.get("cards_assigned")
    if assigned is None or assigned == []:
        return everything
    if not isinstance(assigned, list):
        return set()
    granted: set[int] = set()
    for entry in assigned:
        if isinstance(entry, bool):
            continue
        if isinstance(entry, int) and entry in everything:
            granted.add(entry)
        elif isinstance(entry, str) and entry.strip() in cards:
            granted.add(cards[entry.strip()])
    return granted


def load_matrix(path: Path, cards: dict[str, int]) -> tuple[dict[str, set[int]], str, str]:
    """Blocked card indices per traffic row, the preset name, and a note ('' when none).

    A missing file reads as no limits, as the traffic code itself reads it.
    """
    try:
        if not path.exists():
            return {}, "", ""
        if path.stat().st_size > MAX_CLAIM_BYTES:
            return {}, "", f"the traffic matrix {path} is larger than {MAX_CLAIM_BYTES} bytes and was not read"
        data = json.loads(path.read_text())
        blocked = {row: {cards[u] for u, light in lights.items() if light == "block" and u in cards}
                   for row, lights in data.get("lights", {}).items()}
        return blocked, str(data.get("preset", "")), ""
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        return {}, "", f"the traffic matrix {path} could not be read: {exc}"


def mask_cards(mask: object, cards: dict[str, int]) -> Optional[set[int]]:
    """Card indices a gpu_mask bit mask names, or None when it is not an integer mask."""
    if isinstance(mask, bool) or not isinstance(mask, int) or mask < 0:
        return None
    return {i for i in cards.values() if mask >> i & 1}


def _cards(values: list[int]) -> str:
    """Card numbers as '0,1', or 'none' for an empty list."""
    return ",".join(str(v) for v in values) if values else "none"


def independent_limits(claim: Optional[dict], blocked: dict[str, set[int]],
                       cards: dict[str, int], env: EnvGrant) -> list[tuple[str, set[int], bool]]:
    """Limits not written by the run: (description, allowed cards, whether the claim is also checked against it).

    Sources: the traffic matrix row of the claim, a gpu_mask in the claim (or its compute block), and an
    environment that names fewer than every card (a mask the process actually runs under).
    """
    everything = set(cards.values())
    limits: list[tuple[str, set[int], bool]] = []
    row = claim.get("row") if claim else None
    if row and blocked.get(row):
        allowed = everything - blocked[row]
        limits.append((f"matrix {row} allows card {_cards(sorted(allowed))}", allowed, True))
    if claim:
        compute = claim.get("compute") if isinstance(claim.get("compute"), dict) else {}
        raw = claim.get("gpu_mask", compute.get("gpu_mask"))
        named = mask_cards(raw, cards)
        if named is not None:
            limits.append((f"gpu_mask {raw} allows card {_cards(sorted(named))}", named, True))
    if env.cards is not None and set(env.cards) != everything:
        limits.append((f"environment allows card {_cards(env.cards)}", set(env.cards), False))
    return limits


def stat_fields(read_proc: Callable[[int, str], bytes], pid: int) -> Optional[tuple[int, int]]:
    """(parent pid, start ticks = field 22) from /proc/<pid>/stat, or None when unreadable or malformed."""
    try:
        text = read_proc(pid, "stat").decode("utf-8", "replace")
        rest = text.rsplit(")", 1)[1].split()
        return int(rest[1]), int(rest[19])
    except (OSError, IndexError, ValueError):
        return None


def claim_usable(claim: dict, tiers: list[dict]) -> bool:
    """A claim counts only when it names a tier the ladder knows and a run (not any shell)."""
    known = {t.get("name") for t in tiers}
    return claim.get("tier") in known and bool(str(claim.get("run_id") or "").strip())


def find_claim(read_proc: Callable[[int, str], bytes], pid: int, claims: dict[int, dict],
               tiers: list[dict]) -> tuple[Optional[dict], str]:
    """The usable claim of this pid or its nearest ancestor, and a stale reason ('' when none).

    The claimed pid must be alive and its start ticks must equal the claim's, so a reused pid
    cannot inherit a grant.
    """
    current: Optional[int] = pid
    for _ in range(MAX_PARENT_STEPS):
        if current is None:
            return None, ""
        found = claims.get(current)
        if found is not None and claim_usable(found, tiers):
            fields = stat_fields(read_proc, current)
            if fields is None:
                return None, ""
            if str(found.get("start_ticks")) != str(fields[1]):
                return None, (f"the claim for pid {current} records start {found.get('start_ticks')} but the live "
                              f"process started at {fields[1]}, so the claim is stale")
            return found, ""
        if current <= 1:
            return None, ""
        fields = stat_fields(read_proc, current)
        current = fields[0] if fields else None
    return None, ""


def is_ignored(read_proc: Callable[[int, str], bytes], pid: int, argv0: str, ignored: tuple[str, ...]) -> bool:
    """True when the executable name (basename of argv[0], or comm) equals a ladder ignore entry."""
    names = {Path(argv0).name.lower()} if argv0 else set()
    try:
        comm = read_proc(pid, "comm").decode("utf-8", "replace").strip().lower()
        if comm:
            names.add(comm)
    except OSError:
        pass
    for entry in (e.lower() for e in ignored):
        if entry in names or any(len(n) >= COMM_LIMIT and entry.startswith(n) for n in names):
            return True
    return False


def clean_name(raw: bytes) -> str:
    """A printable one-line process name: control characters replaced, length capped."""
    text = raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()
    text = CONTROL_RE.sub("?", text)
    return text[:MAX_NAME_CHARS] if text else "?"


def tier_for(claim: Optional[dict], name: str, tiers: list[dict]) -> str:
    """The ladder tier label: from the claim when it names one, else from the process hints."""
    by_name = {t.get("name"): t.get("label", t.get("name")) for t in tiers}
    if claim and claim.get("tier") in by_name:
        return str(by_name[claim["tier"]])
    lowered = name.lower()
    for tier in tiers:
        if any(str(h).lower() in lowered for h in tier.get("process_hints", []) or []):
            return str(tier.get("label", tier.get("name")))
    return UNLISTED_TIER


def judge(row: ProcessRow, env: EnvGrant, claim: Optional[dict], cards: dict[str, int],
          limits: list[tuple[str, set[int], bool]], env_readable: bool = True) -> None:
    """Set the verdict: inside the claim and the environment (grant), then inside every independent limit."""
    if env.cards is not None and env.by_index and env.order not in (None, "PCI_BUS_ID"):
        row.verdict = UNKNOWN
        row.reason = f"unknown order: CUDA_DEVICE_ORDER is {env.order}, so index numbers may not match nvidia-smi"
        return
    sets = []
    if env.cards is not None:
        sets.append(set(env.cards))
    if claim is not None:
        sets.append(claim_grant(claim, cards))
    if not sets:
        cause = "no CUDA_VISIBLE_DEVICES is set" if env_readable else "its environment is not readable"
        row.verdict = UNKNOWN
        row.reason = f"{cause} and no claim names this process, so nothing shows it limited to fewer than every card"
        return
    granted = set.intersection(*sets)
    row.granted = sorted(granted)
    row.limit = "; ".join(d for d, _, _ in limits)
    held = set(row.held)
    if not held <= granted:
        row.verdict = OUTSIDE
    elif not limits:
        row.verdict = INSIDE_CLAIM
    else:
        claimed = claim_grant(claim, cards) if claim else set()
        exceeded = any(not held <= allowed or (check_claim and not claimed <= allowed)
                       for _, allowed, check_claim in limits)
        row.verdict = OUTSIDE_LIMIT if exceeded else CONFINED


def evaluate(sources: Sources, tiers: list[dict], ignored: tuple[str, ...] = ()) -> list[ProcessRow]:
    """Build one row per process holding card memory. Raises CannotTell when the card facts are missing."""
    try:
        cards = parse_cards(sources.run_query("gpus"))
        procs = parse_apps(sources.run_query("apps"), cards)
    except RuntimeError as exc:
        raise CannotTell(str(exc)) from exc
    claims, claim_note = load_claims(sources.claims_path)
    blocked, preset, matrix_note = load_matrix(sources.traffic_path, cards)
    rows = []
    for pid in sorted(procs):
        row = ProcessRow(pid=pid, held=sorted(procs[pid]["held"]), used_mb=procs[pid]["used"])
        row.notes.extend(n for n in (claim_note, matrix_note) if n)
        try:
            raw_cmd = sources.read_proc(pid, "cmdline")
            row.name = clean_name(raw_cmd)
            argv0 = raw_cmd.split(b"\0")[0].decode("utf-8", "replace")
        except OSError:
            row.name, argv0 = "?", ""
        if is_ignored(sources.read_proc, pid, argv0, ignored):
            row.verdict, row.tier = IGNORED, "ignored by the ladder"
            rows.append(row)
            continue
        env, env_readable = EnvGrant(), True
        try:
            env = environment_grant(sources.read_proc(pid, "environ"), cards)
        except (FileNotFoundError, ProcessLookupError):
            row.verdict, row.reason = EXITED, f"process {pid} was gone when its environment was read"
            rows.append(row)
            continue
        except OSError:
            env_readable = False
        claim, stale = find_claim(sources.read_proc, pid, claims, tiers)
        row.tier = tier_for(claim, row.name, tiers)
        if stale:
            row.verdict, row.reason = UNKNOWN, stale
            rows.append(row)
            continue
        if claim is not None and int(claim["pid"]) != pid:
            row.claim_pid = int(claim["pid"])
        limits = independent_limits(claim, blocked, cards, env)
        if not any(d.startswith(("matrix", "gpu_mask")) for d, _, _ in limits):
            row.notes.append(f"no per-card limit from the traffic matrix (preset {preset or 'none'}) or a gpu_mask")
        judge(row, env, claim, cards, limits, env_readable)
        rows.append(row)
    return rows


def exit_code(rows: list[ProcessRow]) -> int:
    """1 when any process is outside its grant or limit, else 2 when any is unknown or has no independent limit, else 0."""
    if any(r.verdict in (OUTSIDE, OUTSIDE_LIMIT) for r in rows):
        return 1
    if any(r.verdict in (UNKNOWN, INSIDE_CLAIM) for r in rows):
        return 2
    return 0


def format_line(row: ProcessRow) -> str:
    """One printable line: holding, grant, independent limit, who judged it, verdict."""
    tail = f" ({row.reason})" if row.verdict in (UNKNOWN, EXITED) and row.reason else ""
    limit = row.limit or next((n for n in row.notes if n.startswith("no per-card limit")), "no independent limit")
    by = f" | judged by ancestor pid {row.claim_pid}" if row.claim_pid else ""
    return (f"pid {row.pid} | {row.name[:MAX_NAME_CHARS]} | tier {row.tier} | holds card {_cards(row.held)} | "
            f"granted card {_cards(row.granted)} | limit: {limit}{by} | {row.verdict}{tail}")


def write_report(folder: Path, body: str, stamp: str) -> Path:
    """Write the one report file into an existing folder."""
    if not folder.is_dir():
        raise CannotTell(f"the report folder {folder} is not an existing folder, so no report was written")
    path = folder / f"gpu_confinement_{stamp}.txt"
    try:
        path.write_text(body)
    except OSError as exc:
        raise CannotTell(f"the report {path} could not be written: {exc}") from exc
    return path


def main(argv: Optional[list[str]] = None, sources: Optional[Sources] = None, tiers: Optional[list[dict]] = None) -> int:
    """Run the check, print the lines, optionally write one report, return the exit code."""
    parser = argparse.ArgumentParser(description="Read-only check that no process holds a card it was not granted.")
    parser.add_argument("--json", action="store_true", help="print JSON instead of one line per process")
    parser.add_argument("--report-dir", type=Path, help="existing folder that receives one report file")
    parser.add_argument("--traffic-file", type=Path, help="traffic matrix file to read instead of the default gpu_traffic.json")
    args = parser.parse_args(argv)
    now = datetime.now(AST)
    ignored = load_ignored()
    try:
        sources = sources or real_sources()
        if args.traffic_file is not None:
            sources.traffic_path = args.traffic_file
        rows = evaluate(sources, tiers if tiers is not None else load_tiers(),
                        ignored if tiers is None else ())
        code = exit_code(rows)
        lines = [format_line(r) for r in rows] or ["no process holds memory on any card"]
        payload = {"checked": now.strftime("%Y-%m-%d %H:%M:%S AST"), "exit_code": code, "processes": [asdict(r) for r in rows]}
    except CannotTell as exc:
        code, lines = 2, [f"cannot tell: {exc}"]
        payload = {"checked": now.strftime("%Y-%m-%d %H:%M:%S AST"), "exit_code": 2, "error": str(exc), "processes": []}
    text = json.dumps(payload, indent=2) if args.json else "\n".join(lines)
    print(text)
    if args.report_dir is not None:
        try:
            write_report(args.report_dir, text + "\n", now.strftime("%Y%m%d-%H%M%S"))
        except CannotTell as exc:
            print(f"cannot tell: {exc}", file=sys.stderr)
            return 2
    return code


if __name__ == "__main__":
    sys.exit(main())

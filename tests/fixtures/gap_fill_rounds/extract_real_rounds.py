"""
Module:  tests/fixtures/gap_fill_rounds/extract_real_rounds.py
Purpose: Rebuild real_rounds.json, beside this file, from the Voyager 1 job
         logs: every gap fill round the logs hold, each as the progress calls
         step 1 logged for it, in seconds from the round's start, and the
         moment it ended (None for a round the log never saw end).
         tests/test_gap_fill_time_limit.py replays every round through the
         round time limit.
Inputs:  --logs, the folder of job logs (the desktop's
         vicarius_ui_os/config/job_logs); only files whose name holds
         "3D_phase_1" and ends in ".log" are read, and only read.
Outputs: real_rounds.json beside this file (or --out), written in one rename.

A round starts at its rematch line ("Gap fill for X: matching again with",
the first round) or, without one, at the line before the first round
("Gap fill for X: N of M aligned going in"); a later round starts where the
round before it ended ("Gap fill for X: round N aligned K more" or "round N
stopped at its time limit"). The progress lines are "Gap fill round N for
X: P%". Times are the log's own, read to the millisecond.

Run from github_repo:
    /usr/bin/python3 tests/fixtures/gap_fill_rounds/extract_real_rounds.py \
        --logs /mnt/rip/vicarius_drive/vicarius_ui_os/config/job_logs
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_OUT = HERE / "real_rounds.json"
FIXTURE_MODE = 0o644
LOG_NAME = re.compile(r"3D_phase_1.*\.log\Z")
STAMP = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(\d{3}) - [A-Z]+ - (.*)$")
ID = r"([A-Z][A-Z0-9]*_T\d+_[0-9A-Za-z_]+)"
REMATCH = re.compile(rf"^Gap fill for {ID}: matching again with ")
GOING_IN = re.compile(rf"^Gap fill for {ID}: \d+ of \d+ aligned going in")
CALL = re.compile(rf"^Gap fill round (\d+) for {ID}: ([0-9.]+)%")
ENDED = re.compile(rf"^Gap fill for {ID}: round (\d+) (?:aligned -?\d+ more|stopped at its time limit)")
AST = datetime.timezone(datetime.timedelta(hours=-4))
SOURCE = ("the 3D_phase_1 job logs in vicarius_ui_os/config/job_logs, every gap fill round they hold: the lines "
          "'Gap fill round N for X: P%' (step 1 logs at most one every 30 s), in seconds from the round's start "
          "(its 'matching again' line, else its 'aligned going in' line, for round 1, and the line that ended the "
          "round before for a later round); ended_s is when the log says the round ended, null when it never does")


def _seconds(stamp: str, millis: str) -> float:
    """A log timestamp as seconds since the epoch (the log's own clock; only differences are used)."""
    moment = datetime.datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
    return moment.timestamp() + int(millis) / 1000.0


def rounds_of_log(path: Path) -> list:
    """Every gap fill round of one job log, in the order the log starts them.

    Returns:
        [{"job_log", "time_point", "round", "calls": [[seconds, percent]], "ended_s"}].
    """
    starts, found, order = {}, {}, []
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            stamp = STAMP.search(line)
            if not stamp:
                continue
            moment, text = _seconds(stamp.group(1), stamp.group(2)), stamp.group(3)
            match = GOING_IN.match(text) or REMATCH.match(text)
            if match:
                # The going-in line comes first and the rematch line, when there is one, replaces it.
                starts[match.group(1)] = (1, moment)
                continue
            match = CALL.match(text)
            if match:
                number, short_id, percent = int(match.group(1)), match.group(2), float(match.group(3))
                key = (short_id, number)
                if key not in found:
                    begun = starts.get(short_id)
                    start = begun[1] if begun and begun[0] == number else moment
                    found[key] = {"job_log": path.name, "time_point": short_id, "round": number, "calls": [],
                                  "ended_s": None, "_start": start}
                    order.append(key)
                entry = found[key]
                entry["calls"].append([round(moment - entry["_start"]), percent])
                continue
            match = ENDED.match(text)
            if match:
                short_id, number = match.group(1), int(match.group(2))
                if (short_id, number) in found:
                    entry = found[(short_id, number)]
                    entry["ended_s"] = round(moment - entry["_start"], 1)
                starts[short_id] = (number + 1, moment)
    rounds = []
    for key in order:
        entry = dict(found[key])
        entry.pop("_start")
        rounds.append(entry)
    return rounds


def extract(logs: Path) -> dict:
    """The fixture document for every 3D_phase_1 job log in `logs`."""
    names = sorted(name for name in os.listdir(logs) if LOG_NAME.search(name))
    rounds = []
    for name in names:
        rounds.extend(rounds_of_log(logs / name))
    made = datetime.datetime.now(AST).strftime("%Y-%m-%d %H:%M AST")
    return {"source": SOURCE, "extracted_at": made, "job_logs_read": len(names), "rounds": rounds}


def write(doc: dict, out: Path) -> None:
    """Write the document to `out` in one rename."""
    fd, temp = tempfile.mkstemp(prefix=f".{out.name}.", suffix=".tmp", dir=str(out.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(doc, handle, indent=1)
            handle.write("\n")
        os.chmod(temp, FIXTURE_MODE)
        os.replace(temp, out)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def main(argv=None) -> int:
    """Parse, read every log, write the fixture, and say what it holds."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[2].strip())
    parser.add_argument("--logs", required=True, type=Path, help="the folder of job logs, read only")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="where real_rounds.json is written")
    args = parser.parse_args(argv)
    if not args.logs.is_dir():
        print(f"The folder of job logs {args.logs} is not a folder.", file=sys.stderr)
        return 2
    doc = extract(args.logs)
    write(doc, args.out)
    logs_with_rounds = len({entry["job_log"] for entry in doc["rounds"]})
    still_open = sum(entry["ended_s"] is None for entry in doc["rounds"])
    print(f"{len(doc['rounds'])} rounds in {logs_with_rounds} of {doc['job_logs_read']} job logs "
          f"({still_open} never ended) written to {args.out}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

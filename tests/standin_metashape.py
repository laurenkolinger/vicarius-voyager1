#!/usr/bin/python3
"""
Module:  tests/standin_metashape.py
Purpose: A stand-in for the Metashape executable, used by the launcher's tests. The launcher runs it as
         `standin_metashape.py -r <script> <arguments>`; STANDIN_MODE picks what it does. Never real Metashape.
Inputs:  STANDIN_MODE (ok, hang, wait, ignore_term, answer, answer_exit1, answer_hang, grandchild), STANDIN_DIR (a folder it writes into).
Outputs: STANDIN_DIR/env.json (its environment), STANDIN_DIR/pid (its pid), STANDIN_DIR/grandchild_pid.
"""
import json
import os
import signal
import subprocess
import sys
import time

WAIT_LIMIT_S = 30


def write_text(name, text):
    """Write `text` to STANDIN_DIR/`name`."""
    with open(os.path.join(os.environ["STANDIN_DIR"], name), "w") as fh:
        fh.write(text)


def wait_for_go():
    """Sleep until STANDIN_DIR/go exists, or WAIT_LIMIT_S seconds."""
    go = os.path.join(os.environ["STANDIN_DIR"], "go")
    end = time.time() + WAIT_LIMIT_S
    while time.time() < end and not os.path.exists(go):
        time.sleep(0.05)


def main():
    """Do what STANDIN_MODE says; return the exit code."""
    mode = os.environ.get("STANDIN_MODE", "ok")
    write_text("env.json", json.dumps(dict(os.environ)))
    write_text("pid", str(os.getpid()))
    if mode == "ignore_term":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if mode == "answer":
        path = sys.argv[sys.argv.index("--answer") + 1]
        with open(path, "w") as fh:
            json.dump({"protocol": 1, "outcome": "rebuilt", "reason": "", "finished_at": "2026-11-13T00:00:00-04:00"}, fh)
        return 0
    if mode == "answer_exit1":
        # Real Metashape can end with code 1 after the script answered and returned 0.
        path = sys.argv[sys.argv.index("--answer") + 1]
        with open(path, "w") as fh:
            json.dump({"protocol": 1, "outcome": "rebuilt", "reason": "", "finished_at": "2026-11-13T00:00:00-04:00"}, fh)
        return 1
    if mode == "answer_hang":
        path = sys.argv[sys.argv.index("--answer") + 1]
        with open(path, "w") as fh:
            json.dump({"protocol": 1, "outcome": "rebuilt", "reason": "", "finished_at": "2026-11-13T00:00:00-04:00"}, fh)
        time.sleep(WAIT_LIMIT_S)
        return 0
    if mode == "grandchild":
        child = subprocess.Popen(["/bin/sleep", str(WAIT_LIMIT_S)])
        write_text("grandchild_pid", str(child.pid))
    if mode in ("hang", "ignore_term", "grandchild", "wait"):
        wait_for_go() if mode == "wait" else time.sleep(WAIT_LIMIT_S)
    return 0


if __name__ == "__main__":
    sys.exit(main())

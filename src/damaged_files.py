"""
Module:  src/damaged_files.py
Purpose: Set a damaged state file or run record aside under a name that keeps
         it, so the build or the run that found it goes on with a fresh one.
         Nothing here deletes a file.
Inputs:  the path of a file that could not be read.
Outputs: the same file renamed in place to <name>.unreadable-YYYYMMDD-HHMMSS
         (with -2, -3 ... when that name is taken).

Runs under Metashape's Python 3.9 and the system Python; standard library only.
"""
from __future__ import annotations

import datetime
import os
from typing import Optional

AST = datetime.timezone(datetime.timedelta(hours=-4))
SET_ASIDE_MARK = ".unreadable-"
# More set-aside copies of one file in one second than this means something is looping.
MAX_SAME_SECOND = 100


def set_aside(path: str, now: Optional[datetime.datetime] = None) -> str:
    """Rename a damaged file to <name>.unreadable-<YYYYMMDD-HHMMSS> beside it and return the new path.

    Parameters:
        path: the file that could not be read.
        now: the time for the name (Atlantic Standard Time); the clock when None.

    Returns:
        the path the file now has.

    Raises:
        OSError: naming the file, when it cannot be renamed (the caller says so and goes on).

    Example:
        set_aside("/x/console/BTY_T1_2023ann.heartbeat.json") gives
        "/x/console/BTY_T1_2023ann.heartbeat.json.unreadable-20261231-051500".
    """
    stamp = (now or datetime.datetime.now(AST)).strftime("%Y%m%d-%H%M%S")
    base = f"{path}{SET_ASIDE_MARK}{stamp}"
    for number in range(1, MAX_SAME_SECOND + 1):
        target = base if number == 1 else f"{base}-{number}"
        if not os.path.lexists(target):
            # os.link then unlink would also refuse to overwrite, but needs a
            # file system that allows links; the check above is enough for one writer.
            os.rename(path, target)
            return target
    raise OSError(f"{path} could not be set aside: {MAX_SAME_SECOND} set-aside copies already carry the stamp {stamp}")

"""
Module:  tests/headless/continue_r20.py (test harness; run by Metashape, never by VICARIUS)
Purpose: Run Voyager 1's own continuation path on the tiny R20 project: step1._build with a Continuation, which
         is process_model, continue_model, _open_continued, process_transect and _save_built_chunk, so a real
         Metashape opens the project, adds and builds a fourth chunk and saves it in place, then reopens it to
         prove the chunk. Two gates are stood in for, because they read the registry and the driver's saved
         copies, which this tiny project has none of: step1._check_hold (the registry hold) and
         continuation.way_back_refusal (the driver's saved copies of the files a save rewrites). Their own
         tests are tests/test_continuation_check.py; the save itself is not touched by either.
Inputs:  argv: <processing folder> <psx> <new time point id> <labels of the built chunks, comma separated>
         (sys.argv[1] is also what config.py reads as the project folder). R20_SRC names the clone's src folder.
Outputs: <processing folder>/../r20_continuation_answer.json (beside it, so the project folder holds only what the continuation writes): {"built": [ids], "psx": path}; exit 0 when the new
         time point was built and proven, 1 when not, 2 when the continuation refused.
Launch:  metashape -r continue_r20.py <args> -platform offscreen (see test_continuation_save_real.py).

Python 3.9 (Metashape's).
"""
import json
import os
import sys

import Metashape

REFUSED_EXIT = 2
NOT_BUILT_EXIT = 1


def main(argv):
    """Continue the project and write the answer file; return the exit code.

    Raises:
        ValueError: for bad arguments or a missing R20_SRC.
    """
    if len(argv) != 5:
        raise ValueError("expected <folder> <psx> <new id> <built labels>, got %r" % (argv[1:],))
    folder, psx, new_id, built = argv[1], argv[2], argv[3], tuple(argv[4].split(","))
    src = os.environ.get("R20_SRC", "")
    if not os.path.isdir(src):
        raise ValueError("R20_SRC must name the clone's src folder, got %r" % src)
    sys.path.insert(0, src)
    Metashape.app.gpu_mask = 0
    import step1                   # noqa: E402  (reads sys.argv[1] as the project folder)
    import continuation            # noqa: E402
    step1._check_hold = lambda cont, transect_id: None
    continuation.way_back_refusal = lambda cont, outcome: ""
    cont = continuation.Continuation(psx=psx, expect=built, new_ids=(new_id,), manifest="", hold_id="r20")
    try:
        _, results = step1._build([new_id], psx, continuation=cont)
    except continuation.ContinuationRefused as exc:
        print("R20 refused: %s" % exc)
        return REFUSED_EXIT
    with open(os.path.join(os.path.dirname(folder), "r20_continuation_answer.json"), "w", encoding="utf-8") as fh:
        json.dump({"built": sorted(results), "psx": psx}, fh)
    return 0 if new_id in results else NOT_BUILT_EXIT


if __name__ == "__main__":
    code = main(sys.argv)
    sys.stdout.flush()
    os._exit(code)

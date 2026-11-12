# Real runs of the rebuild script

These tests start a real Metashape. `bash tests/run_all_tests.sh` does not pick them up (it runs `tests/test_*.py` only), and the lead runs them by hand after the GPU right-of-way reading, with every card hidden.

## What is here

- [make_rebuild_scratch.py](make_rebuild_scratch.py) builds the scratch project: a three chunk project at low quality, each chunk with a model, a texture and an elevation model; the two outer chunks also carry a hand marker pair, a scale bar, a cropped region and a transform.
- [read_chunks.py](read_chunks.py) reads what every chunk of a project holds (read only) and writes it as JSON, so a run can be compared before and after.
- [test_rebuild_real.py](test_rebuild_real.py) runs [rebuild_timepoint.py](../../src/rebuild_timepoint.py) on the middle chunk from the filtering stage through every stage and checks the claims in its docstring.

## How to run it

1. Take the reading: `nvidia-smi --query-compute-apps=pid,gpu_uuid,used_memory --format=csv,noheader` and `pgrep -af "metashape|run_phase1"`. The test refuses to start while a Voyager 1 run or any Metashape it did not start is live.
2. Copy 40 to 80 consecutive photos out of one frames folder that no job is building into a scratch folder and reduce them to quarter size there. Nothing is written beside the originals.
3. From the clone root:

```
VOYAGER1_REBUILD_REAL=1 REBUILD_REAL_FRAMES=<the scratch frames folder> /usr/bin/python3 tests/headless/test_rebuild_real.py
```

`REBUILD_REAL_WORK` names a scratch folder to keep (default: a new folder under `/mnt/rip/chain_build/rebuild-20261112/scratch`, removed at the end). `REBUILD_REAL_VICARIUS_ROOT` names a VICARIUS root whose registry library has `record_timepoint_rebuild` (default: the build root's harness worktree). The work folder must not be under the edit bench, a Workbench root, `/mnt/tear`, `/volume` or a network mount; the test refuses otherwise.

## Result

Not run yet. After the run, this section records whether the files of the untouched chunks changed on disk (the test prints the sizes and times it compares), which answers the manual edit comparison's open question.

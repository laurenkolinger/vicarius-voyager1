# Real runs of the rebuild script

These tests start a real Metashape. `bash tests/run_all_tests.sh` does not pick them up (it runs `tests/test_*.py` only), and the lead runs them by hand after the GPU right-of-way reading, with every card hidden.

## What is here

- [make_rebuild_scratch.py](make_rebuild_scratch.py) builds the scratch project: a three chunk project at low quality, each chunk with a model, a texture and an elevation model; the two outer chunks also carry a hand marker pair, a scale bar, a cropped region and a transform.
- [read_chunks.py](read_chunks.py) reads what every chunk of a project holds (read only) and writes it as JSON, so a run can be compared before and after.
- [make_scratch_frames.py](make_scratch_frames.py) makes the reduced frames folder (its test is [test_make_scratch_frames.py](../test_make_scratch_frames.py)).
- [test_rebuild_real.py](test_rebuild_real.py) runs [rebuild_timepoint.py](../../src/rebuild_timepoint.py) on the middle chunk from the filtering stage through every stage and checks the claims in its docstring.

## How to run it beside a live Voyager 1 build

1. Make the frames: `/usr/bin/python3 tests/headless/make_scratch_frames.py --source <folder of jpg frames, read only> --dest /mnt/rip/chain_build/rebuild-20261112/scratch/frames60 --count 60`. It writes 60 consecutive quarter-size copies from the middle of the sorted list and nothing into the source; it refuses a destination under the edit bench, a Workbench root, `/mnt/tear`, `/volume` or the synced drive, and a destination that is not empty.
2. From the clone root, once the graphics-card and memory reading is in hand:

```
VOYAGER1_REBUILD_REAL=1 REBUILD_REAL_BESIDE_A_BUILD=1 REBUILD_REAL_FRAMES=/mnt/rip/chain_build/rebuild-20261112/scratch/frames60 REBUILD_REAL_WORK=/mnt/rip/chain_build/rebuild-20261112/scratch/real_run REBUILD_REAL_MEMORY_FLOOR_GB=60 /usr/bin/python3 tests/headless/test_rebuild_real.py
```

`REBUILD_REAL_BESIDE_A_BUILD=1` lets the check start while a Voyager run or another Metashape is live; the reading is still taken and logged at every start, and the check still ends only processes it started. Without it the check stands aside as before. `VOYAGER1_REBUILD_REAL=1` is the switch that runs it at all. Leave `REBUILD_REAL_WORK` out to use a new folder that is removed at the end. `REBUILD_REAL_VICARIUS_ROOT` (default `/mnt/rip/vicarius_drive/vicarius`) names the root whose registry library is imported; the registry itself is always a scratch root inside the work folder. The work folder must not be under the edit bench, a Workbench root, `/mnt/tear`, `/volume`, the synced drive or a network mount.

Every Metashape the check starts runs with no graphics card visible, at nice 19 and `oom_score_adj` 1000. The rebuild starts through `src/run_rebuild.py` with `--cpu-only --give-way --memory-floor-gb 60` and `TMPDIR` inside the work folder.

## Output files (in the work folder)

- `starts.log`: one line per start: the graphics-card compute list, any live Metashape or Voyager lines, whether it ran beside a build, and the memory available.
- `runs/<step>.console.log`: each Metashape's console (`make`, `read_before`, `rebuild`, `read_after`).
- `chunks_before.json`, `chunks_after.json`: what every chunk held before and after.
- `rebuild_answer.json`: the rebuild's answer file.
- `gpu_samples.log`: every 10 seconds while the rebuild runs, the pids `nvidia-smi` lists and the rebuild's own pids; a non-empty `clash` fails the test.
- `priority.json`: the rebuild's Metashape pid with the nice value and `oom_score_adj` read from `/proc` while it ran (19 and 1000 expected).
- `tmp/`: the rebuild's temporary files; `xdg/`: its own Metashape settings; `registry/`: the scratch registry.

## Result

Not run yet. After the run, this section records whether the files of the untouched chunks changed on disk (the test prints the sizes and times it compares), which answers the manual edit comparison's open question.

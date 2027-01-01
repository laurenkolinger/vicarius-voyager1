# Real runs of the rebuild script

These tests start a real Metashape. `bash tests/run_all_tests.sh` does not pick them up (it runs `tests/test_*.py` only), and the lead runs them by hand after the GPU right-of-way reading, with every card hidden, or with the cards under the editor claim (`REBUILD_REAL_USE_CARDS=1`).

## What is here

- [make_rebuild_scratch.py](make_rebuild_scratch.py) builds the scratch project: a three chunk project at low quality, each chunk with a model, a texture and an elevation model; the two outer chunks also carry a hand marker pair, a scale bar, a cropped region and a transform.
- [real_gpu.py](real_gpu.py) is the claim helper: it asks the platform's claim gate for the editor tier before every Metashape the check starts, holds the claim while it runs, and turns the pinned cards into a Metashape gpu_mask (its test is [test_run_rebuild_claim.py](../test_run_rebuild_claim.py)).
- [read_chunks.py](read_chunks.py) reads what every chunk of a project holds (read only) and writes it as JSON, so a run can be compared before and after.
- [make_scratch_frames.py](make_scratch_frames.py) makes the reduced frames folder (its test is [test_make_scratch_frames.py](../test_make_scratch_frames.py)).
- [test_rebuild_real.py](test_rebuild_real.py) runs [rebuild_timepoint.py](../../src/rebuild_timepoint.py) on the middle chunk from the filtering stage through every stage and checks the claims in its docstring.

## How to run it beside a live Voyager 1 build

1. Make a scratch item for the run (`/usr/bin/python3 -B /mnt/rip/vicarius_drive/tools/drive_layout/drive_layout.py new-scratch --who <initials> --why "<why>" --ends <YYYY-MM-DD> --ending deleted 3D_phase_1 rebuild-real`, which prints the item's folder, called `<item>` here), then make the frames: `/usr/bin/python3 tests/headless/make_scratch_frames.py --source <folder of jpg frames, read only> --dest <item>/frames40 --count 40`. It writes 40 consecutive quarter-size copies from the middle of the sorted list and nothing into the source; it refuses a destination under the edit bench, a Workbench root, `/mnt/tear`, `/volume` or the synced drive, and a destination that is not empty.
2. From the clone root, once the memory reading is in hand. The check asks the claim gate itself, so it starts only when the gate grants the editor tier (every card it is given has 12,000 MB free); a refusal fails the check with the gate's sentence and starts nothing.

```
VOYAGER1_REBUILD_REAL=1 REBUILD_REAL_BESIDE_A_BUILD=1 REBUILD_REAL_USE_CARDS=1 REBUILD_REAL_BY=LO REBUILD_REAL_FRAMES=<item>/frames40 REBUILD_REAL_WORK=<item>/real_run REBUILD_REAL_MEMORY_FLOOR_GB=70 /usr/bin/python3 tests/headless/test_rebuild_real.py
```

`VOYAGER1_REBUILD_REAL=1` is the switch that runs it at all. `REBUILD_REAL_BESIDE_A_BUILD=1` lets the check start while a Voyager run or another Metashape is live; the reading is still taken and logged at every start, and the check still ends only processes it started. `REBUILD_REAL_USE_CARDS=1` puts every Metashape the check starts (the scratch maker, the two readers, the rebuild) under the editor claim and on the cards the gate pins; leave it out for the processor-only run (every card hidden, `--cpu-only`). `REBUILD_REAL_BY` is the initials the claim carries (default `LO`). `METASHAPE_PATH` names the Metashape binary; leave it out to use the usual install place. Leave `REBUILD_REAL_WORK` out to use a new dated folder in `/mnt/rip/vicarius_scratch/3D_phase_1` that is removed at the end. `REBUILD_REAL_VICARIUS_ROOT` (default `/mnt/rip/vicarius_drive/vicarius`) names the root whose registry library is imported; the registry itself is always a scratch root inside the work folder. The work folder must not be under the edit bench, a Workbench root, `/mnt/tear`, `/volume`, the synced drive or a network mount.

With cards, the gate's code is imported read only from the live manual edit clone, and its claim client asks the desktop on port 5090 over HTTP, the platform's own claim path. The claim names the check's own process, an ancestor of every Metashape it starts, which is how the desktop's watcher attributes a card holder to a claim (`gpu_watcher.attribute`, the descendant walk up to 8 levels). Every Metashape runs at `oom_score_adj` 1000 and a normal processor share. The rebuild starts through `src/run_rebuild.py` with `--give-way --memory-floor-gb 70` (and `--cpu-only` only without cards) and `TMPDIR` inside the work folder.

## R20: the continuation's save leaves the built chunks as they were

[test_continuation_save_real.py](test_continuation_save_real.py) makes a tiny project of its own from made-up photos ([synthetic_frames.py](synthetic_frames.py)), three built chunks, runs Voyager 1's continuation on it in a real Metashape ([continue_r20.py](continue_r20.py), which calls `step1._build` with a Continuation) and compares every file of the project folder (size and SHA-256) before and after. It passes only when every file under each built chunk's folder is byte for byte the same, the three chunks read the same counts after a reopen, and anything else that changed is on a named list in the test. [make_r20_project.py](make_r20_project.py) makes the project.

Run it from the clone root, outside the read-only sandbox, with every card hidden and after the process reading shows no Metashape or Voyager 1 run (the test reads it again before every start and stands aside otherwise):

```
VOYAGER1_REBUILD_REAL=1 R20_WORK=<new folder under /mnt/rip/vicarius_scratch> CUDA_VISIBLE_DEVICES= nice -n 19 /usr/bin/python3 -B tests/headless/test_continuation_save_real.py -v
```

It takes about 6 minutes on the processor. It does not cover: the registry hold check and the driver's saved copies check (both stood in for, see continue_r20.py), a run on the cards, photos from a real survey, chunks with hand markers or scale bars, a project of real size, or a save cut short.

## Output files (in the work folder)

- `starts.log`: one line per start: the graphics-card compute list, any live Metashape or Voyager lines, whether it ran beside a build, and the memory available.
- `runs/<step>.console.log`: each Metashape's console (`make`, `read_before`, `rebuild`, `read_after`).
- `chunks_before.json`, `chunks_after.json`: what every chunk held before and after.
- `rebuild_answer.json`: the rebuild's answer file.
- `gpu_samples.log`: every 10 seconds while the rebuild runs, the pids `nvidia-smi` lists, the rebuild's own pids, the ones that hold a card and the claim depth of each; a non-empty `clash` (a card holder of the rebuild the claim does not cover, or any holder on the processor-only run) fails the test.
- `claims.log`: with cards, one line for every claim and every release (the gate's decision, the pid, the cards, the pinned environment).
- `priority.json`: the rebuild's Metashape pid with its nice value and `oom_score_adj` read from `/proc` while it ran (`oom_score_adj` 1000 expected).
- `tmp/`: the rebuild's temporary files; `xdg/`: its own Metashape settings; `registry/`: the scratch registry.

## Result

Not run yet. After the run, this section records whether the files of the untouched chunks changed on disk (the test prints the sizes and times it compares), which answers the manual edit comparison's open question.

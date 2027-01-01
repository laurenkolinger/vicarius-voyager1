# VOYAGER 1 (`3D_phase_1`)

First-step 3D photogrammetry for TCRMP transect video: frames out of the video, a scaled and textured model per timepoint, a DEM inside the project, and one Metashape project per site and transect that later timepoints append to. Every timepoint's identity, progress, and numbers are read from and written back to the platform TCRMP 3D registry, so the atlas shows the work as it happens.

- Tags: 3D | Version: 1.3.0 | Status: active | Owner: Lauren K Olinger | Created: 2026-02-13
- Repo: `/mnt/rip/vicarius_drive/vicarius/modules/3D_phase_1/github_repo`
- Registry it reads and writes: `/mnt/rip/vicarius_drive/vicarius/_METADATA/3d/` (contract: [`../../../_METADATA/3d/README.md`](../../../_METADATA/3d/README.md))
- Related study: `S2_3D_structure`

## What it does and why it exists

A transect is filmed once per survey season, and the same ten metres of reef is filmed again the next season, and the season after that. Each of those films has to become a metrically scaled, textured 3D model, and the models of one transect have to stay comparable across years. This module builds those models. The work needs a module because the cross-year comparison takes a tool that knows every timepoint of the transect, and a script knows only the folder in front of it.

For each timepoint, the module:

1. Reads the timepoint's identity from the registry first and writes it into `status.csv`, the registry, and the console log, so the timepoint is traceable before the first frame is extracted.
2. Extracts frames from the source video where the video already sits; the module never copies or symlinks the video into the processing folder.
3. Aligns those frames in Metashape at full resolution with capped, re-optimized tie point cleaning, builds Ultra High depth maps and a full mesh, scales the model from two coded-target bars, builds a DEM into the project, decimates and smooths a delivery mesh, and textures it.
4. Appends the finished chunk to the site and transect's psx, renames that bundle to the year range it now covers, and writes the run's numbers, sizes, and a snapshot back to the registry.
5. Marks the timepoint as awaiting a manual edit and prints the gate checklist.

Comparability rests on pieces a per-folder script cannot provide: one psx per site and transect so every year of a transect opens in the same project, a naming scheme in which alphabetical order is chronological order, a registry that says which timepoints exist and which are already done, and a parameter set that is identical across every run because nothing prompts and nothing is chosen by hand.

Non-TCRMP work (a test cruise, someone else's footage, a rig calibration) uses the same processing without the registry: it keeps the original file names, writes into one project directory you choose, and writes no registry rows.

## Where it sits in the pipeline

- **Upstream, the registry.** Videos enter the TCRMP 3D registry through the atlas module's prep and ingest scripts (`atlasprep.md`, `prep_tools.py`, `atlasingest.py`). This module reads each timepoint from a registry row and never guesses one from a file name on a NAS. A row it will process has `process = true`, a `video_location` that is a local directory that currently exists, and a `step1_status` that is not `complete`.
- **Beside it, the atlas.** The atlas (`/atlas` in vicarius_ui_os) reads the same registry on every request. While this module runs, the atlas's active panel shows the readable id, the stage, and an elapsed clock, and tails the console log of the folder being written. When the module finishes a timepoint the atlas shows it under "Ready for manual editing" with the folder path to sync down.
- **After it, the manual gate.** Step 1 stops for a person. The chunk needs straightening and cropping in the Metashape GUI, and a timepoint whose scale came back `MANUAL_NEEDED` needs its bars placed by hand. The registry cell that carries this is `manual_edit_status = awaiting`.
- **After that, step 2.** The driver (`vicarius/modules/driver`) pulls the edited psx from the Shelf onto the Voyager 2 stage and launches VOYAGER 2 (`3D_phase2`) there. VOYAGER 2 opens that local copy, creates the `{SITE}_{T#}_3doutput` folder beside the processing folder, and exports the orthomosaic, the DEM, the textured model, the markers CSV, and a report per timepoint. The driver then deposits the finished output folder back to the Shelf. See [`../../3D_phase2/github_repo/README.md`](../../3D_phase2/github_repo/README.md). The handoff this module wrote for it, `../STEP2_HANDOFF.md`, is now historical: VOYAGER 2 has its own contract in its own README and `module.yaml`.
- **Predecessors.** `3D_phase1` and `3D_init` are frozen and archived under `vicarius/modules/_archive/`; this module is now the default first step. The module is built from the validated `3D_init` work plus the stricter alignment and scaling settings; the parameter chapter below says what changed and why.

## Starting a new run and resuming one

Starting a new Voyager 1 run and resuming one are different things, and the Voyager 1 window keeps them apart.

- **Start** makes a new batch of the transects picked in the window: a new batch record, new folders and the parameter version chosen now. It needs admin mode.
- **Resume** carries on a batch that already exists, with the transects, folders and parameters it was started with. Nothing is chosen again. Frame extraction skips a time point whose frames are already out, the build skips a time point already built, and a build that was cut off (a power cut, a crash) is started again from its last saved step; the registry badges such a row interrupted until then. Each relaunch opens its own run record, which names the code it ran.

When a batch that still holds transects is paused, stopped or in error, Start does not make a second batch beside it. The window names the batch and why it stopped, and offers "Resume that batch", "Add these transects to that batch" (a batch on the new places checks the added transects as Start does) or "Scrap it and start this batch", which gives the old batch up before the new one starts. Resume, Add and Scrap need admin mode too.

A paused batch can also be set aside, which keeps all of its work and frees the Voyager 1 line for another batch. In admin mode the window shows "Set aside" under the paused batch; it asks for the batch's id typed in full, the initials and a reason. A set-aside batch runs nothing and loses nothing: every folder and record stays where it is, and the transects it has not finished stay held, so no other batch can take them. "Bring back" returns the batch to paused. It does not resume it: Resume stays a separate press. Neither control deletes anything or starts a build.

Resume never builds a finished time point a second time, and the Voyager 1 window never sends force: a finished time point is built again only after it is rewound in the Atlas control panel.

## Inputs

### TCRMP mode (default)

The input is a set of registry rows, which `select_rows` (`src/run_phase1.py`) chooses:

- `--ids MRS_T1_2023ann,MRS_T1_2024_pbl` selects named timepoints, in the order given.
- `--site MRS --transect T1` selects one site and transect.
- Giving neither selects every pending timepoint.

Whatever the filter, five rules apply. `registry_client.rows_for` only ever returns rows whose `process` cell is `"true"`, so the atlas's process checkbox is the switch that keeps a lit or unlit duplicate, or a bad take, out of every run. Rows are sorted by `naming3d.sort_key` (site, transect number, year, `_pbl` before `ann`), so a psx range only grows forward. A row whose `video_location` is not a local directory that currently exists is skipped with a printed note, because this module refuses to invent a path. Inside a Voyager 1 batch started from the atlas, the driver (`vicarius/modules/driver`, whose desktop tile stays hidden until its supervised acceptance) pulls the timepoint's video off the NAS and repoints `video_location` to the local copy. Outside a batch, copy the video to local disk by hand and correct `video_location` in the atlas; only then does this module pick the row up. A row whose `step1_status` is already `complete` is skipped unless `--force` is passed. A row is also skipped, with the reason printed, while another timepoint of its transect holds the transect: that timepoint is in manual edit, is reserved by a Voyager 2 turn, or has its processing folder on an edit bench. The benches are the old bench (`/mnt/rip/driver_staging/editbench` unless the manual edit settings name another) and every job folder directly inside `manual_edit` under the local processing folder, as the places settings (`vicarius/_METADATA/3d/places3d.json`) name them through the path library `vicarius/_METADATA/3d/layout3d.py`; the printed reason names the bench folder. A processing folder reached through a link, or written with a `.` or `..` part, is held too. When the path library or its places settings cannot be read, the selection stops with one sentence before any folder is prepared.

The video itself is read from `video_location/original_videos`. A row whose `original_videos` still carries a `;`-joined multi-part list has not been through prep; `identity_for` raises, and the module counts the row as refused and closes it out as failed, so nothing is extracted from a nonsense path. A row naming a single part-numbered file is the whole recording (registry decision record [`0006-a-lone-part-is-the-whole-recording.md`](../../../_METADATA/3d/docs/adr/0006-a-lone-part-is-the-whole-recording.md)): step 0 accepts it and prints a `NOTE:` line with the part number into its log.

### Non-TCRMP mode

`--no-tcrmp --input <folder> --project <folder>`. The input folder holds either videos or subfolders of pre-extracted frames, and `detect_input_type` decides which by asking ffprobe, never by extension. Videos are read in place: `setup_project` writes the input folder into `processing.video_input_dir` in the project's `analysis_params.yaml` and nothing is copied. Frame subfolders are symlinked read-only into `frames/`. Ids are the original file names with the extension stripped; the module merges no parts and requires no naming pattern. The module creates, reads, and writes no registry row; `registry_client` short-circuits to `None` on every call because `processing.tcrmp` is `false`.

## Naming rules

Everything else depends on these rules. They live in one place, `vicarius/_METADATA/3d/naming3d.py`, and both this module and the atlas import them from there.

- **Source video name** (TCRMP convention, unchanged): `TCRMP{YYYYMMDD}_3D_{SITE}_{T#}[_{part}][_Proxy].{ext}`, parsed by `parse_video_name`.
- **Readable id** (per timepoint): `{SITE}_{T#}_{year}{token}` where the token is `ann` for fall annual surveys and `_pbl` for spring post-bleaching surveys, written so alphabetical order is chronological order. `MRS_T1_2023ann`, `MRS_T1_2024_pbl`, `MRS_T1_2024ann`, and `MRS_T1_2025_pbl` sort in that order because the underscore of `_pbl` (0x5F) sorts before the `a` of `ann` (0x61).
- **Season token rule**: month 1 to 6 is `_pbl`, month 7 to 12 is `ann`, derived once at registry ingest and editable in the atlas. The module never recomputes it; it consumes the registry value.
- **Processing folder** (per site and transect, stable for its life): `{SITE}_{T#}_3D`, for example `MRS_T1_3D`. The name carries no year and no season token: every timepoint of the transect is processed into this one folder, so processing order cannot change its name. Step 2 later creates the sibling `{SITE}_{T#}_3doutput` beside it.
- **psx name** (per file, by the year range of the timepoints it holds): `{SITE}_{T#}_{earliest year}_{latest year}.psx`, for example `MRS_T1_2023_2023.psx` after the first timepoint, renamed on the filesystem (the `.psx` and its `.files` directory together) to `MRS_T1_2023_2025.psx` as later timepoints append. Metashape resolves the bundle by the psx stem, so the rename is a plain move of both halves after a save.
- **Chunk label** is the readable id. **Frames folder** is `frames/{readable id}/`. **Frame files** inherit the source video's base name: `frames/MRS_T1_2023ann/TCRMP20231015_3D_MRS_T1_00001.tiff`. Frames are never renamed.
- **Non-TCRMP**: ids are the original file names with the extension stripped, and folders and psx files are named from them as before (`psx_{N}_{YYYYMMDD}.psx`, or `{id}_{YYYYMMDD}.psx` when `max_chunks_per_psx` is 1).

## Processing folder contract

One processing folder per site and transect, created as a sibling of the folder holding the first-processed timepoint's video (never inside the video folder itself) and reused by every later timepoint of that site and transect. When a transect's season folders share one parent directory, every timepoint resolves to the same processing folder location beside them. `prepare_tcrmp_folder` looks up any sibling row's `processing_location` before creating anything, so the folder is created once even when the four timepoints of a transect sit in four different season folders. The name itself, `{SITE}_{T#}_3D` from `naming3d.processing_folder_name`, carries no year and no season token, so it does not depend on which timepoint is processed first. Until 2026-09-08 the folder was named for the transect's earliest readable id (`MRS_T1_2023ann_3dprocessing`). That name put one timepoint's season on a folder that holds every timepoint, and the right name changed whenever an earlier timepoint was ingested later.

The folder holds seven things and nothing else:

| Item | What it is |
|---|---|
| `analysis_params.yaml` | Copied from the module template the first time the folder is created, never overwritten afterwards. `processing.tcrmp` is set to `true` in it on every launch. This is the file `config.py` reads. |
| `status.csv` | The per-folder truth, one row per timepoint, identity first. Columns are listed below. |
| `console/` | One log file per step run, `step0_{YYYYMMDD_HHMMSS}.log` and `step1_{YYYYMMDD_HHMMSS}.log`. The atlas tails the newest of these. Beside them, one `{readable_id}.heartbeat.json` per timepoint step 1 has built (see The heartbeat of a build, below). |
| `frames/` | One subfolder per timepoint, named by readable id, holding frames named after the source video, and beside each subfolder its frame record, `<readable id>.frame_record.json` (see The frame record, below). |
| `reports/` | One `{readable_id}_step1.pdf` per timepoint, written by `chunk.exportReport`. |
| `results/` | One `{readable_id}.json` per timepoint this folder's runs built or tried, its result: built, refused or failed, at which stage and why (see The result of each time point, below). |
| the psx bundle | `{SITE}_{T#}_{first}_{last}.psx` plus its `{SITE}_{T#}_{first}_{last}.files` directory, at the top level of the folder. |

Three hidden runtime files also appear; none of them is a product: `.venv/` (the Python 3.9 environment step 0 runs under, built once per folder), `.processing.lock` (the exclusive flock that stops two steps running against one folder), and `.pause_requested` while a pause is pending.

Step 1 writes no `_3doutput` folder, no DEM raster on disk, and no orthomosaic; the DEM lives inside the psx.

### The frame record

When frame extraction finishes a time point, after its last video part and before the time point is marked extracted, Voyager 1 writes `frames/<readable id>.frame_record.json` beside the time point's frame folder: every frame's name, size and SHA-256, and for each video part whether the graphics card or the processor decoded it. The record sits beside the frame folder, never inside it, and no frame is ever opened for writing. The shared frame codec can prove a compressed season against this record, frame by frame, so a finished season can be checked against the frames exactly as they were drawn, and the 3D move tool carries the record beside the frames. The closing of a Voyager 2 build checks every pixel of each compressed frame against the frame it was made from; it does not hand this record to the codec yet.

When the frames of a time point are drawn again (after a rewind, or a run with force), the old record is set aside beside the new one as `<readable id>.frame_record.superseded-<YYYYMMDD-HHMMSS>.json` and is never read again; the step 0 log names it. A record that cannot be written never fails the extraction: the step 0 log carries a warning that names the tool that writes the record later, and the frames are kept as they are. A time point extracted before records existed is given one by the same tool, which changes no frame.

### The result of each time point

Every time point a run is asked for gets one file, `results/<readable id>.json`, written in one rename, that says built, refused or failed, at which stage, why, and which run wrote it. `src/time_point_result.py` holds the contract, the decision and the reader.

Where the file goes. A run writes results only into folders it owns: the processing folder it prepared and locked for the time point, or, for a time point skipped or refused before any folder was prepared (no local video folder, a manual edit Voyager 1 may not rebuild, a sibling held, step 1 already finished it, a lock another process holds), the run's own record folder, `inprocess/run_<YYYYMMDD_HHMMSS>/results/`. Nothing is written into an edit bench, an old staging folder or a folder another job has locked. A run started with no `--ids`, `--site` or `--transect` asks for no time point by name, so its skips are said on the console and get no file.

The record and the copy. For a time point skipped because step 1 already finished it, the run's record folder holds the record, and its processing folder's `results/` (the folder the registry names, where a reader that follows the registry looks) holds a copy of the same file. The copy is written only when that folder is on this machine, on no edit bench, and its `.processing.lock` is free; the lock is tried without waiting and without writing to it. The console says each copy, or why none was made. Every other skip is only in the run's record folder.

When built is written. Step 1 writes the built result the moment its own check reopens the saved project and finds the time point's chunk with its model and texture, before it starts the next time point. The registry still reads step 1 running then, so the result says `running` with `registry_pending` true. At the end of the step 1 call each time point's registry row is written first and its result second (`complete`, `registry_pending` false, the final psx name), so a process ended at any moment leaves a result that agrees with the registry or names the registry write as pending, never one that reads complete ahead of the registry. When the end of the call fails (the psx rename or the registry write), the registry reads failed and so does the result's `step1_status`, with the reason and the code `finalization_failed`; the outcome stays built, because the chunk was proven. The launcher writes the other outcomes when they are final. A built result is never replaced by a later result of the same run: when step 1 builds three time points in one call and then stops on the fourth, the files read three built and one failed. A time point the run did not reach is judged on the evidence first, and reads "not reached" only when its build never began.

The fields (schema `voyager1_time_point_result`, version 2):

| Field | What it holds |
|---|---|
| `schema`, `schema_version` | `voyager1_time_point_result`, `2` |
| `short_id` | the time point, the same as the file name |
| `outcome` | `built`, `refused` or `failed` |
| `stage` | where it was decided: `preparation`, `extraction` or `build` |
| `reason` | empty for built (unless the end of the step 1 call failed), otherwise one sentence |
| `reason_code` | a stable code beside the sentence, such as `recording_in_parts`, `recording_missing`, `recording_not_readable`, `recording_folder_missing`, `recording_folder_not_readable`, `recording_folder_link_loop` or `recording_folder_unreachable`, or empty |
| `written_at` | ISO 8601 with the -04:00 offset |
| `run` | `id`: `VOYAGER1_RUN_ID` when the caller set it, otherwise the run folder's own id (the `id` in its `project.json`, else the folder's name); `started_at`: when the run started, ISO 8601 with its offset |
| `setup_run_id`, `run_folder` | the `--run-id` of the Voyager 1 setup page, and the run record folder under `inprocess/` |
| `code_commit`, `code_dirty` | the commit the run used, and whether the module folder had unsaved changes (null when unknown) |
| `processing_folder` | the absolute path of the time point's processing folder |
| `extraction` | `status` (`ok`, `refused`, `failed`, `not_run`), `frames` (count in `frames/<readable id>/`), `frame_record` (its path or null) |
| `build` | `status` (`ok`, `failed`, `not_run`), `exit_code`, `psx`, `chunk_in_project` (true, false or null), `step1_status` (the registry's step 1 word as Voyager 1 last wrote or read it: `running` from step 1's proof to the end of the call, then `complete`, or `failed` when that end failed), `registry_pending` (true while a proven build waits for its registry write), `proven_by` (`step1`, `launcher` or null), `gap_fill` (what the gap fill of this run did, or null when it did not run in this run: `rounds_run`, `limit_minutes`, `ended_by` (`done`, `time_limit` or `no_progress`, the last round's), `rounds` (each with `round`, `seconds`, `aligned_before`, `aligned_after`, `ended_by` and `restored`), `total`, `aligned_before`, `aligned_after`, `unaligned` (the count of photos left unaligned), `unaligned_photos` (their names, at most 100) and `unaligned_listed_all`). Step 1 writes it to `results/<readable id>.gap_fill.json` (schema `voyager1_gap_fill`, version 1) the moment the gap fill ends, and every later result of the same run carries it, built or failed. An added optional field, so the schema stays at version 2 |
| `continuation` | Only in a result of a continuation: `project` (the `.psx` the time point was added to), `before_record` (the driver's `before_manifest.json`) and `saved_copies` (each file a build rewrites, by its path in the project, with the path of the driver's saved copy of it, the way back after a cut save). An added optional field, so the schema stays at version 2 |

The evidence decides, never an exit code alone. A time point is built when step 1's own check found its saved chunk, or when its registry row reads step 1 complete and a chunk with its label is in the saved project, read from the project's own zip files without Metashape. A row step 0 refused or failed carries step 0's own sentence as its reason, and its code when step 0 gave one. Step 0's sentence for a recording still in parts depends on who started the run: with `VOYAGER1_STARTED_BY=driver` (or, when that is not set, a `VOYAGER1_RUN_ID` of the driver's form, `<batch id>-turn<NNN>` or `turn<NNN>`) it says the driver's merge step did not join the parts in this turn and that the driver's window shows why; any other run is told to join them by hand. A time point the launcher declined is refused at preparation, or at build when the disk ran low after extraction.

The reader, `time_point_result.summarize`, takes the time points asked for, the folders to look in, and the run id the caller passed (`run_id`) or the time it started the run (`not_before`), or both; with neither it refuses, because a result of an earlier run would count as this run's. A file of another run, or one written before the start (to the whole second), is stale; a file that does not read (a time with no offset, deep nesting, bytes that are not UTF-8) is unreadable. Both are named apart, with their reasons, and never counted. A missing file means the time point's outcome was never final (the ten-hour limit, a pause, a crash). A result that cannot be written is said on the console and the run goes on.

### The heartbeat of a build

While step 1 builds a time point it keeps `console/<readable id>.heartbeat.json` up to date (schema `voyager1_heartbeat`, version 2), so a watcher can say whether a build is running, slow or stalled without reading Metashape's text. `src/heartbeat.py` replaces it in one rename and never more than once a minute. It is written on step 1's own events (a stage, a Metashape call, a progress report) and, while no event comes, by a timer once a minute, so a process that has gone quiet still has a fresh file whose last progress grows old. The final state of a time point (its checkpoint, and every waiting change when the step 1 call ends) is written at once. It is runtime state, not a product. It holds the process id and the attempt (`VOYAGER1_ATTEMPT` when the caller passes it, otherwise one more for each later process that builds the time point in the same folder), when the build began, the stage word the registry also gets, the Metashape call under way and how many times it has begun again in this process, the gap fill round, the whole percent and the exact progress value (to a hundredth of a percent) Metashape last reported, the aligned and total cameras, when a stage, call, round, whole percent or camera count last moved (`last_change_at`), when any progress last moved, the progress value included (`last_progress_at`), when the time point was saved and read back, the processor time the build process and its children have used, read from `/proc`, with whether and when it last moved, and a `note`, one sentence or null, written at once: "gap fill round 1 stopped at its time limit, 410 photos left unaligned" when a round stops.

`heartbeat.assess` is the reader. It judges by progress only, against a stall limit of 60 minutes unless the reader names another:

- `running`: a stage, Metashape call, gap fill round, whole percent or camera count moved within the stall limit.
- `slow`: none of those moved within the limit, but Metashape's own progress value still rose by at least a hundredth of a percent.
- `stalled`: no progress of any kind within the limit while the process lives, whether or not a processor core is busy.
- `ended`: the process is gone and the time point was never saved and verified.
- `finished`: the time point was saved with its chunk and read back.

The progress value is counted in whole hundredths of a percent against the highest value the call has reached: only a rise above it is progress, a repeat or a fall is not, and a fall never lowers it. Only a new Metashape call, gap fill round or stage starts that mark again, and going back to a call begun in the same round is not a change, so a call that loops or two calls taking turns read stalled once the limit passes. Processor time never makes a build running or slow, because a core can spin with no work done: a stalled sentence says it beside the word, as busy without progress, or as not moved for so many minutes, or as unreadable. Each verdict carries the minutes since the last change, since the last progress and since processor time last moved, the elapsed time, the time since the checkpoint, and whether a time limit the reader names is passed. The limits are the reader's; the heartbeat only measures and never stops, pauses or ends a build. A heartbeat file that does not read is set aside as `<name>.unreadable-<YYYYMMDD-HHMMSS>` and a fresh one starts. The gap fill also says its going-in count (aligned, unaligned, rounds allowed) before its first round.

### psx range naming and rename on append

The psx a timepoint goes into is resolved fresh for every timepoint by `current_psx`, in this order:

1. The psx the registry already records for this site and transect (`preferred_psx` prefers this timepoint's own row, then the most recent sibling row, and offers only a path still on disk). It wins outright when it exists and holds fewer than `max_chunks_per_psx` chunks, because the registry knows about bundles a name scan cannot reconstruct. It also wins at the cap when it already holds a chunk with this timepoint's label, which is the forced-rerun case: the stale-chunk swap replaces that chunk instead of adding one, so the count does not grow.
2. Otherwise the newest range-named psx for this site and transect in the folder, when it still holds fewer than the cap.
3. Otherwise a new single-year bundle `{SITE}_{T#}_{year}_{year}.psx`, with a numbered sibling if that name is already taken.

A bundle that cannot be opened counts as zero chunks, so it is reused and then quarantined by `process_model` (both halves moved aside as `.corrupt_{TIMESTAMP}`), and the run goes on.

After the final save, `years_in_psx` reads the years out of the chunk labels of chunks that actually hold a model, and `rename_psx_range` moves the bundle to `{SITE}_{T#}_{min}_{max}.psx`. Two guarantees hold. The range only widens: `psx_range_target` unions the computed years with the name's own first and last year, so a document read that comes back short can never rename a bundle out from under the timepoints it still holds. Both halves also move together, `.files` first so a failure on the second move can be rolled back. The module refuses the move outright when either target half already exists: it writes the conflict to the registry `notes` of every timepoint in the run, and the bundle keeps its current name, which the registry then records. After a successful rename the module updates every chunk label's `status.csv` "PSX file" cell and registry `psx_file` cell to the new path.

A transect processed in order produces: `MRS_T1_2023_2023.psx` after `MRS_T1_2023ann`, `MRS_T1_2023_2024.psx` after `MRS_T1_2024_pbl` (and unchanged after `MRS_T1_2024ann`, which is the same year), `MRS_T1_2023_2025.psx` after `MRS_T1_2025_pbl`. The fifth timepoint of that transect finds four chunks in the bundle, hits the cap, and starts `MRS_T1_2025_2025.psx` beside it.

## Reference seasons

A new season of a transect is aligned in Start manual edit to one or two finished seasons of the same transect. Voyager 1 puts those seasons into the new project as reference chunks. Both settings below are off by default and set only by the driver, for a build on the new places; with both off, Voyager 1 runs exactly as described above, and a launch from the module card sends neither. The driver sets them only while its own setting for earlier seasons, `voyager1_reference_seasons` in the driver's `config/nas.yaml`, is 1 or 2; it ships at 0, so today no build is given reference seasons and every job builds as described above.

With them on, each job builds in one Metashape project of its own: the job's new seasons are its own chunks, and the one or two newest finished seasons of the transect are joined to it as reference chunks, so Start manual edit aligns the new season to them in one project.

| Setting | Flag | What it does |
|---|---|---|
| `own_project_per_job` | `--own-project-per-job` | Builds the job's seasons in a processing folder and psx of their own. Only a row of this job lends its folder (and only a folder on this machine); `preferred_psx` offers only a psx inside this folder; the four-chunk cap counts only the job's own chunks. Written as `processing.own_project_per_job: true` into the folder's `analysis_params.yaml`. |
| `reference_projects` | `--reference-projects` | A JSON list of one or two `{short_id, copy_id, psx, place}`: each a finished season project the driver fetched to this machine, and the finished place it came from. Refused without `--own-project-per-job`. |

After step 1 has finished every season of the job, [src/reference_seasons.py](src/reference_seasons.py) runs under Metashape (graphics cards off) once per project, holding the folder's lock:

1. It refuses a reference whose project holds more than one chunk, whose chunk label is not its short id, whose chunk is itself a reference, whose transect is not the project's, or whose short id is one of the project's own seasons or is already a reference from another copy. A reference already there from the same copy is left as it is, so a run started again does no work twice.
2. It appends the references oldest first (`Document.append`), so the newest finished season is the last chunk.
3. It removes every dense part of the appended chunk (depth maps, point clouds, models, tiled models, elevations, orthomosaics). Cameras, tie points, markers, scale bars and the chunk transform stay; one reference adds its tie points (about 0.24 to 0.40 GB on a real transect) and little else.
4. It points the reference's photos at `frames/<short id>/` beside the project. No frame is copied; the frames stay where they are on their finished place.
5. It labels the chunk `<short id> reference` and writes the metadata Start manual edit reads: `vicarius_role = reference` and `vicarius_reference_of = <copy id>`.
6. It saves, reopens the project read only, and checks that the job's own seasons are unchanged and every reference is as expected. Nothing is saved after a refusal.

The step writes `reports/<SITE>_<T#>_reference_seasons_in.json` (the list it was given) and `reports/<SITE>_<T#>_reference_seasons.json` (its report). A refusal stops the run with the reason. The run record (`inprocess/run_*/analysis_params.yaml`) gains `reference_seasons`: for each season its short id, copy id, place, its season folder and project on that place (built by the 3D path library), and the project it was appended into. `inspect_psx.py` reports reference chunks under `reference_chunks`, apart from the job's own.

## Where a build is deposited

Every Voyager 1 batch records its layout version when it is made, and the record never changes after that. The switch for new batches is `layout_version_for_new_batches` in the store settings, `/mnt/rip/vicarius_drive/vicarius/_METADATA/3d/places3d.json`.

- **A batch on the old places** (no `layout_version` in its record, or 1): the driver deposits each processing folder into its Shelf folder (`driver_deposits` on the old deposit share) and writes `processing_location` there, as before. The move tool brings those transects to the working store later.
- **A batch on the new places** (`layout_version` 2): the driver deposits each transect whole into the working store. The place is read from the store settings through the store plan the batch recorded at Start; the shared folder that holds it is the one the store settings name for the working store.

A transect on the working store looks like this:

```
<working place>/<SITE>_<T#>/
    README.txt          what the folder is, its seasons, its batch, where its seasons go when finished
    <SITE>_<T#>_3D/     the whole processing folder of the contract above, frames as filmed
    record/             batch.json, turn.json, deposit_check.json (the strict check), code.json (the code that ran)
```

When the shared folder is itself named for the working tree (the working store's top folder, `TOP_BY_STORE` in the path library), the transect folder sits directly in it; on any other shared folder the path library adds the working tree's folder first. No module names a shared folder in its code: every path comes from the store settings.

The deposit runs in this order:

1. **The place is chosen once**, at the driver's sizing of the deposit: the place of the transect's open working copy if it has one, else the first place of the batch's store plan with room for the processing folder (times the headroom factor 1.25) above the place's reserve. The choice is written on the turn; a Resume, or a restart of the driver, uses the same folder and never chooses again.
2. **The place is read again before the copy.** When it cannot be read, or its daily write test failed, the turn pauses with one sentence naming the place and its shared folder, and nothing is written.
3. **The copy and the strict check.** rsync copies the whole processing folder; the strict check then compares every file by size and by an rsync checksum dry run. A copy cut off part way is finished by Resume into the same folder and checked whole again.
4. **Only after the check passes**: `record/` and `README.txt` are written; the copies index gains one `working` line (form `as_filmed`, the season set, bytes and files, check state matched); every timepoint of the transect gets `processing_location` and `psx_file` in server form (`<server>:<path>`) and the facts `storage.stage = working` and `storage.working_copy = <copy id>`. A failed check writes none of these, and the local processing folder stays where it is.
5. **The working copy stays** until a person clears it with a click in VICARIUS; images are deleted only on request.

## The room a batch needs before Start

Start of a Voyager 1 batch on the new places reads the working place before anything starts.

- **The need**: each season of the batch takes `build_reserve_gb_per_timepoint` (250 GB, in the driver's `config/nas.yaml`), plus 12 GB for each reference season fetched for alignment, times 1.25. Three transects of four seasons need 3,750 GB.
- **Refused**: when the working place has less than that room above its reserve (10,000 GB on the working place in today's store settings), Start refuses the batch with one sentence naming the place, its free room, the need and the reserve, and nothing starts. Start also refuses a transect that already has an open working copy ("finish or close it first"), and a transect whose build still sits on an old place, which runs on the old places or is brought over by the move tool first.
- **Warned**: when the finished list or the products place lacks room for what the batch needs at its close, Start shows one amber line and the batch runs.
- **Watched**: the Space cards of ATLAS and of the Voyager progress window show each place with its free room and the number of transects that still fit, amber under 10 and red under 3.

A new drive is installed by the drive procedure, `/mnt/rip/vicarius_drive/vicarius/_DOCS/SOPs/SERVER_DRIVE_INSTALL_SOP.md`, and joins a store through the Stores pane of the control panel in admin mode. That is a settings change and needs no code change: the next batch's store plan names the new place.

## Parameters

This chapter gives every key, its default, the one-line comment it carries in `analysis_params.yaml`, its allowed range, what it changes in Metashape, the reason for the value, and how the module automates what is otherwise a manual GUI procedure. Each entry was checked against the Metashape Professional 2.2 User Manual and the Metashape Python API Reference 2.2.2; page numbers are the printed page numbers of those documents. Measured figures come from the full-8K three-way comparison run of 2026-08-20 to 2026-08-22 (two transects, BID_T1 and JKB_T2, 1000 frames each) unless stated otherwise, and are labelled where they could not be traced back to a logged source.

### Frame extraction and input

These keys govern which timepoints Step 0 works on, what it pulls out of each transect video, and what Step 1 hands to Metashape. The first four are curated form fields written through to the processing folder's `analysis_params.yaml` at launch (`ui.params_writethrough` in `module.yaml`); the last three are fixed behaviours of `src/step0.py` and `src/videos.py` that an operator should understand but does not set.

| Key | Default | Comment in `analysis_params.yaml` | Range | What it changes |
|---|---|---|---|---|
| `processing.tcrmp` | true | registry-driven mode: select timepoints from the TCRMP 3D registry | true or false | Whether the run reads its timepoints from the TCRMP 3D registry and writes back to it, or processes a plain input folder by original file name. |
| `processing.frames_per_transect` | 1000 | frames step0 extracts per source video | integer, 1 or more; keep below the source frame count (about 14,400 to 25,200 frames for a 4 to 7 minute transect at 59.94 fps); 100 for a smoke test; 0 marks the transect complete with no frames extracted | Number of still frames FFmpeg writes per timepoint, and therefore the camera count Metashape aligns in that chunk. |
| `processing.max_chunks_per_psx` | 4 | chunks appended to one psx before a new range-named psx starts | integer, 1 or more | How many timepoint chunks one Metashape project (`.psx` pointer plus `.files` bundle) holds before the next timepoint starts a new project. |
| `processing.use_gpu` | true | GPU acceleration for Metashape matching and alignment | true or false | Whether Step 1 sets `Metashape.app.gpu_mask` to every detected device and clears `Metashape.app.cpu_enable` for the GPU-accelerated stages. |
| ffmpeg decode | `-hwaccel cuda` for h264, hevc, av1, and vp9 sources on Linux with an NVIDIA GPU visible; software decode for every other codec, platform, or machine | not a key; decided per file by `videos.hwaccel_args(codec)` | chosen from the ffprobe-reported codec, not operator-set | Which decoder turns the source video into raw frames before the TIFF encoder runs. |
| frame format | 16-bit RGB TIFF, `rgb48le`, uncompressed (`-c:v tiff -pix_fmt rgb48le -compression_level 0`) | not a key; fixed in `src/step0.py` | fixed for now; measured alternatives listed below | Pixel depth and on-disk size of every frame Metashape reads. |
| video probing | `ffprobe -show_entries format=duration,format_name -show_entries stream=codec_name,codec_type,width,height,r_frame_rate,nb_frames` | not a key; `videos.probe()` | any container ffprobe opens that carries a video stream | How Step 0 learns each source's container, codec, duration, frame rate, and dimensions, which set the extraction rate and the registry's ingest facts. |

**`processing.frames_per_transect`.** Step 0 converts this count into an FFmpeg `fps` filter rate of `frames_per_transect / duration`, so a 280 s transect at 59.94 fps extracts at 3.57 fps, roughly every 17th source frame, evenly spaced over the whole swim. Metashape's own Import Video tool offers the same idea as a frame step of about 3, 7, or 14 percent of image width (manual, "Video data", pp. 35 to 36); we extract outside Metashape instead so the frames exist as files before any project opens, and Step 1 adds them with `chunk.addPhotos(filenames)` (API, `Chunk.addPhotos`, p. 33), which records links only until processing needs the pixels (manual, "Adding images", p. 23). We use 1000 because a 10 x 1 m swath at 1000 frames gives about 1 cm of forward travel per frame, so every point on the reef sits in dozens of overlapping frames; on the 23 transects of the 2026-07-15 collection every model aligned 1000 of 1000 cameras, and on the full-8K three-way run both transects aligned 1000 of 1000 under all three settings. The cost is superlinear: with pair preselection off, 1000 frames means 499,500 candidate pairs to match, and the full-8K Step 1 runs took 16,300 to 22,700 s per model. Extraction itself is linear and cheap (mean 207 s per transect, range 186 to 260 s). Raising the value past the source frame count makes the `fps` filter duplicate frames, which adds cameras without adding information. Lowering it to 100 runs a fast smoke test with sparse overlap. A value of 0 writes no frames and marks the transect `Step 0 complete=True` with `Status: No frames requested`. The UI form and `--param frames_per_transect=N` both write the key; Step 0 skips any transect already marked `Step 0 complete=True`, so changing the value after a run affects only unprocessed transects.

**`processing.max_chunks_per_psx`.** A Metashape project is a list of chunks, each one an independent data set with its own cameras, tie points, mesh, and texture; the manual states that the models in the chunks are not linked with each other (manual, "Using chunks", p. 169). The `.psx` file holds only links and the data sits in the sibling `.files` archive (manual, "Metashape project file (PSX)", p. 74). In registry mode Step 1 opens one `Metashape.Document()` per timepoint on the site and transect's current psx (reopening it if it exists, so earlier chunks are preserved), calls `doc.addChunk()` once, saves with `doc.save(path)` after the model, and clears every reference to the document before the bundle is renamed (API, `Document.addChunk`, p. 82; `Document.save`, p. 85). This key is the cap on how many chunks that bundle accumulates: `current_psx` counts the chunks in the candidate bundle and, at the cap, starts a new single-year psx instead. The value bounds how large one project grows: on the full-8K run a two-chunk project of 1000 cameras each weighed 19 to 20 GB with depth maps deleted after the DEM (32 GB when the older step kept them), so four chunks put a project near 40 GB, which still opens responsively in the GUI for the manual straighten-and-crop gate and keeps a single corrupt bundle from taking more than four timepoints with it. A value of 1 gives every timepoint its own psx, at the cost of more files to open by hand; larger values mean fewer files but slower saves and a bigger blast radius. Metashape never reads this key; it controls only our batching. The launcher writes it to `analysis_params.yaml`; both `src/step1.py` and `src/config.py` fall back to 4 if the key is missing entirely, so leave it in the file.

**`processing.use_gpu`.** Metashape accelerates image matching, depth map reconstruction, depth-map-based mesh, DEM and tiled model generation, texture blending, and photoconsistent mesh refinement on CUDA and OpenCL devices (manual, "GPU recommendations", p. 1). Two application attributes control this from Python: `gpu_mask`, "GPU device bit mask: 1 - use device, 0 - do not use" (API, `Application.gpu_mask`, p. 16), and `cpu_enable`, "Use CPU when GPU is active" (API, `Application.cpu_enable`, p. 14). With the key true, Step 1 calls `Metashape.app.enumGPUDevices()` (API, p. 14), sets one mask bit per device (mask 3 on this box, which reports two RTX 5090 cards), and sets `cpu_enable = False`, following the manual's advice to disable the CPU flag when at least one discrete GPU is enabled (manual, "GPU tab", p. 22, and the note on p. 2). Every measured run in this README used this setting, including the full-8K three-way run; we have not timed a CPU-only run on 8K data and do not recommend one, since alignment and depth maps on 1000 8K frames already take 4.5 to 6.3 h per model with two GPUs. With the key false, Step 1 leaves the mask and CPU flag untouched and Metashape uses whatever the application preferences hold. The only reason to flip the key is to isolate a suspected GPU driver fault. Independently of this key, Step 1 sets `gpu_mask = 0` and `cpu_enable = True` around `buildTexture` because `enable_texture_gpu` defaults to false in `analysis_params.yaml`, then restores the saved values; the manual notes that GPU texture blending on Linux and Windows runs through Vulkan (p. 2), and the CPU path has been the stable choice on this box.

**Both cards, always.** Voyager 1 always runs on both graphics cards. Right after the right-of-way check, `run_phase1.py` removes the one-card pin a launcher set (`CUDA_VISIBLE_DEVICES`), so Metashape's own card mask enables every card for every step, and then makes the run's GPU claim name every card ([src/both_cards.py](src/both_cards.py)), so the right of way protects the run on each card it uses. A claim that names one card is released and claimed again on both cards through VICARIUS (port 5090), and one line in the run log says so. Before that, the script waits, and never fails, only where the GPU right of way asks a VOYAGER run to wait: while another VOYAGER run or a manual edit window holds a card the claim lacks. Beside a manual edit window that lasts until the window closes, or until each card it holds has the free memory `vicarius/_METADATA/gpu_ladder.yaml` names (`beside_editor_min_free_mb`) and the machine has the ladder's available memory under its pressure limit. That wait is never skipped. The runner writes the run's claim just after it starts the run, so the script reads the claim file and the processes on the cards again every half second, for at most 10 seconds, until the claim is there and every Metashape on a card belongs to a claim; a Metashape that still has no claim is taken for a manual edit window. While VICARIUS on port 5090 does not answer, or the card list cannot be read, the script judges from the cards, the claim file, the ladder file, `/proc/meminfo` and `/proc/pressure/memory` itself and keeps waiting; any figure it cannot read keeps the wait. It looks again every 60 seconds and writes one line when the wait starts, one when what it waits for changes, one every 30 minutes and one when it ends. Anything lower on the ladder, VEGA included, is never waited for, and anything else that keeps a card from VOYAGER 1 (a light on the GPU traffic matrix, a process VICARIUS did not start) is one line, and the run goes on both cards with its claim as it was. With `VICARIUS_GPU_BYPASS=1` nothing is read or asked.

**The card check before a build.** Before Metashape is given its card mask, step 1 compares the cards that mask enables with the cards this run was granted ([src/card_check.py](src/card_check.py)). The grant is read with the platform's read-only confinement tool, `tools/maintenance/gpu_confinement/gpu_confinement.py` in VICARIUS Drive: `CUDA_VISIBLE_DEVICES`, and the `cards_assigned` of the GPU claim held by step 1's process or its nearest ancestor. A claim that names no card covers every card, and a claim that carries its own card mask (`gpu_mask`, or `compute.gpu_mask`) grants only the cards inside that mask. A `cards_assigned` that is not a list of card uuids or card numbers of this machine is doubt, never a refusal: the warning names the claim file and the value's type. A claim's `cards` field is what the GPU watcher saw it hold, so it is never read as the grant. Cards are matched by PCI bus, so Metashape numbering the cards in another order changes nothing. When the mask would use a card outside the grant, step 1 logs one line naming both and builds: Voyager 1 runs on both cards, so the card check never stops a build, and the rebuild (`src/rebuild_timepoint.py`) logs the same line and goes on. Each built result records the mask the build used (`code_gpu_mask`, bit i for Metashape's device i) and the card numbers it enables (`code_gpu_cards`), beside `code_commit` and `code_dirty`. With no pin and no claim, when the grant or the card list cannot be read, or when the check or the tool raises any error at all, step 1 logs a warning that says why and builds as before. The check only reads: it starts nothing and touches no card.

**ffmpeg decode.** Decode is codec-aware: `videos.hwaccel_args(codec)` returns `["-hwaccel", "cuda"]` only when the ffprobe-reported codec is one of `h264`, `hevc`, `av1`, or `vp9`, the platform is Linux, and `nvidia-smi -L` succeeds (the result is cached per process, so a batch of timepoints shells out once). Every other codec, platform, or machine gets an empty argument list and a plain software decode. NVDEC returns decoded frames to system memory, which the CPU-side `fps` filter and TIFF encoder consume; the earlier `-hwaccel_output_format cuda` flag kept frames on the GPU and broke that chain, so the module no longer passes it. ProRes has no hardware decoder on any NVIDIA card, so `videos.hwaccel_args` sends ProRes sources straight to the software path, without waiting on FFmpeg's own fallback. Hardware decode has had no measured effect on production footage so far, because every production source is 8192 x 4320 ProRes: the 23-transect collection decoded in software at a mean 207 s per 1000-frame transect, roughly 1.3x real time, with no fallback errors. Hardware decode matters only when a season delivers H.264 or HEVC. If the FFmpeg run exits non-zero for any reason, `extract_frames_for_part` logs the FFmpeg stderr as a warning, prints "Hardware-accelerated extraction failed, retrying with software decoding", and reruns the identical command with no hardware-acceleration arguments before giving up on the timepoint.

**frame format.** Each frame is written as an uncompressed 16-bit RGB TIFF (`rgb48le`), about 212 MB at 8192 x 4320 (8192 x 4320 x 3 channels x 2 bytes), so a 1000-frame transect occupies about 212 GB and the 23-transect collection about 4.9 TB of frames. The choice keeps the source's 10-bit range intact; an 8-bit format would truncate it. Metashape reads the full depth: it "uses full color range for image matching operation and does not downsample the color information to 8 bit", and point cloud, orthomosaic, and texture carry the bit depth of the original images (manual, "Adding images", p. 23); TIFF and PNG are both in its input image format list (manual, Appendix B "Supported formats", p. 218), and the manual prefers RAW data losslessly converted to TIFF over JPG because JPG compression may add noise (manual, "Capturing scenarios", p. 9). The tradeoff is disk and I/O: measured on one 8K frame, 8-bit uncompressed TIFF is about 106 MB (half), 16-bit deflate TIFF 177 MB (17 percent smaller, paid in CPU on every write and every Metashape read), 16-bit PNG 177 MB, and JPEG at quality 2 4.5 MB. We have not run a controlled 16-bit versus 8-bit alignment comparison on our data, so the 16-bit choice is a precaution with no measured gain behind it, and 8-bit uncompressed TIFF is the first knob to turn if frame storage becomes the constraint. Step 0 hard-codes the encoder arguments, and no parameter sets them yet. Step 1 accepts `.jpg`, `.jpeg`, `.tif`, or `.tiff` (case-insensitive) when frames are supplied pre-extracted, and it ignores PNG frames even though Metashape itself would read them.

**video probing with ffprobe.** The module never consults the file extension. `videos.is_video(path)` runs `ffprobe -v error -show_entries format=duration,format_name -show_entries stream=codec_name,codec_type,width,height,r_frame_rate,nb_frames -of json` and accepts the file when the JSON carries at least one stream whose `codec_type` is `video`, so a MOV, an MKV, an MP4, an AVI, an M4V, an MTS, or an MXF all take the same path, a mislabelled non-media file is rejected, and `videos.list_videos(folder)` returns exactly the readable videos in a folder. `videos.probe(path)` returns the container (`format_name`), codec, width, height, frame rate (parsed from `r_frame_rate`), container duration, and `nb_frames` for the first video stream. Duration comes from the container, not from a frame count divided by a frame rate, and it sets the extraction rate above; the summed duration and frame count go to the status columns `Video Length (s)` and `Total Video Frames`, and container, codec, duration, and byte size are written to the registry as `video_format` (`container/codec`, for example `mov,mp4,m4a,3gp,3g2,mj2/prores` shortened to its first container alias), `video_duration_s`, and `video_size_gb` when those cells are still empty. A total duration of zero or less raises and fails the timepoint with a logged error, so FFmpeg never launches with an undefined rate. Multi-part recordings are merged into one file per timepoint before ingest, so the common case is a single part; when several parts do reach Step 0 they are probed separately and each receives a share of `frames_per_transect` proportional to its duration, rounded, numbered continuously into one frame directory by `-start_number`, and a part whose share rounds to 0 is skipped. Metashape never sees the container: it receives only the TIFF list through `addPhotos`, with `strip_extensions=True` by default so camera labels are the frame stems (API, p. 33).

### Alignment

All keys below live in `analysis_params.yaml`. `prepare_tcrmp_folder` copies the repository template into the processing folder the first time that folder is created and never overwrites it afterwards; `step1.py` reads `processing.metashape.defaults` into `METASHAPE_DEFAULTS` and `processing.step1_products` into `products_cfg`, then passes the values straight into the Metashape API. Nothing prompts at the console.

The "Default" column is the value the repository template ships as of v1.0.0 and the value the comparison runs used. A processing folder created by an earlier module carries whatever its own copy holds, so when you read results back, check the folder's own file.

| Key | Default | Comment in `analysis_params.yaml` | Range | What it changes |
|---|---|---|---|---|
| `downscale` | `1` (High) | photo downscale for matching; 1 = full resolution | `0` Highest, `1` High, `2` Medium, `4` Low, `8` Lowest | Image resolution used for feature detection and matching in `matchPhotos`. `1` works on the original 8K frame; `2` halves each side; `0` upscales by 4. |
| `keypoint_limit` | `40000` | maximum keypoints detected per image | integer >= 0 (`0` = no limit) | Upper bound on feature points detected per image before matching. |
| `tiepoint_limit` | `0` | maximum tie points kept per image pair; 0 = unlimited | integer >= 0 (`0` = no filtering) | Upper bound on matched points kept per image after matching. `0` keeps every match. |
| `generic_preselection` | `false` | do not use image content to pre-select pairs | `true` / `false` | Whether Metashape first matches at a lower accuracy setting to guess which image pairs overlap, then matches only those pairs at the requested accuracy. |
| `reference_preselection` | `false` | do not use image metadata to pre-select pairs | `true` / `false` | Whether image pairs are chosen from measured camera locations, from a previous alignment, or from frame sequence, according to `reference_preselection_mode`. |
| `filter_stationary_points` | `true` | drop tie points that do not move between cameras | `true` / `false` | Drops tie points that sit at the same pixel location across many frames (sensor dust, lens marks, fixed overlays). |
| `adaptive_fitting` | `false` | do not adaptively fit camera parameters while optimizing | `true` / `false` | Whether `alignCameras` and `optimizeCameras` pick the set of lens parameters to solve automatically, or solve the fixed set listed under the calibration flags. |
| `gradual_selection_mode` | `capped` | capped iterative selection (internal value; code branches on it) | `legacy` or the capped value (`capped`; the pre-rename config token from older `analysis_params.yaml` files is also still accepted) | Which tie point cleaning sequence runs after alignment. `legacy` is one pass per criterion at the raw threshold with a single optimization; the shipped value is the code token for the capped, widening, re-optimized sequence documented here. |
| `reconstruction_uncertainty` | `15` (cap 50 percent) | RU threshold for capped iterative selection | float >= 1, ratio | Threshold for the ReconstructionUncertainty filter. Points above it are removed, never more than half the cloud in one pass. |
| `projection_accuracy` | `5` (cap 50 percent) | PA threshold for capped iterative selection | float > 0, image scale units | Threshold for the ProjectionAccuracy filter. Points above it are removed, never more than half the cloud in one pass. |
| `reprojection_error` | `0.5` px (cap 10 percent) | RE threshold for capped iterative selection | float > 0, normalized pixels | Threshold for the ReprojectionError filter. Points above it are removed, never more than a tenth of the cloud in one pass. |
| widen factor | `1.25` (code constant) | not a key; `cap_adjusted_threshold` in `src/selection_utils.py` | float > 1 | Multiplier applied to a threshold each time the cap would be exceeded; at most 12 probes per criterion. |
| `gap_fill.max_rounds` | `3` (code default) | the template carries no `processing.gap_fill` block, so `src/gap_fill.py` supplies the default | integer, 1 to 10 | How many rounds the gap fill after `alignCameras` may spend on cameras that still have no transform. |
| `gap_fill.round_time_limit_minutes` | `90` (code default) | the template carries no `processing.gap_fill` block, so `src/gap_fill.py` supplies the default | integer, 0 to 1440; 0 is no limit | How long one gap fill round may run, counted from its start with its rematch, before it is stopped. A value outside that range stops the run before step 0 extracts a frame. In a parameter set it reads `processing: gap_fill: round_time_limit_minutes: 90`. |
| `gap_fill.rematch` | `true` (code default) | the template carries no `processing.gap_fill` block, so `src/gap_fill.py` supplies the default | `true` / `false` | Whether the first gap fill round runs `matchPhotos` again over the enabled cameras, with existing matches kept, before realigning the unaligned ones. |
| calibration flags | `fit_f`, `fit_cx`, `fit_cy`, `fit_k1`, `fit_k2`, `fit_k3`, `fit_p1`, `fit_p2` on; `fit_b1`, `fit_b2`, `fit_k4` off | only `fit_k4` is a key ("do not fit the 4th radial distortion coefficient", read by the `legacy` path); the rest are written explicitly in `src/step1.py` | boolean per flag | Which interior orientation parameters `optimizeCameras` is allowed to change during each bundle adjustment. |

#### downscale

In the Align Photos dialog this is the Accuracy setting. The manual states that High works on photos at original size, Medium downscales by a factor of 4 (2 per side), Low by 16, Lowest a further 4, and Highest upscales by a factor of 4 and is recommended only for very sharp imagery and mostly for research purposes because of its cost (manual, Aligning photos and laser scans, Accuracy, p. 39). The API encodes those levels as `downscale` 0, 1, 2, 4, 8 (API, `Chunk.matchPhotos`, pp. 64 to 65). We keep `1` because tie point positions are estimated from feature spots found on the source images, and an 8K frame of a 10 by 1 m swath already places roughly 1 mm on a pixel along the long axis; downscaling would throw away the sub-millimetre localization the scale bars depend on, and Highest quadruples the pixel count for no measured gain on these frames. This value was held fixed across every comparison run, so the measured improvements below come from the other keys. `step1.py` passes it verbatim to `chunk.matchPhotos(downscale=...)`.

#### keypoint_limit

The upper limit on feature points Metashape detects on each image; zero lets it find as many as possible at the cost of many less reliable points (manual, Align Photos advanced parameters, Key point limit, p. 40; API `keypoint_limit`, p. 65). We use the API signature default of 40,000 (API, p. 64). Reef texture is feature rich, so 40,000 fills comfortably on an 8K frame, and raising it mostly adds weak points that the capped selection removes again later. It was unchanged across our runs. `step1.py` passes it verbatim to `matchPhotos(keypoint_limit=...)`.

#### tiepoint_limit

The upper limit on matching points kept per image; the manual says a zero value applies no tie point filtering (manual, Tie point limit, p. 40, and Editing chapter, Tie point per photo limit, p. 149). The manual also notes that the parameter is a performance control that does not generally affect model quality, recommends 10,000, and warns that a value that is too high or too low can cause parts of the point cloud to be missed because depth maps are generated only for photo pairs with enough matching points (manual, Note after Adaptive camera model fitting, p. 41). We set `0` in place of the API default of 4,000 (API, p. 64) because the transect video has extreme overlap: each frame shares content with dozens of neighbors, and a per-image cap discards exactly the redundant observations that let the bundle adjustment and the later filters separate good points from bad. Together with the other stricter alignment settings, our comparison runs recorded scale error on the worse transect falling from 4.10 mm to 1.34 mm and RMS reprojection from 2.45 px to 1.95 px, for about 5 percent more runtime. The larger initial cloud (about 3 M points on 8K) is then thinned by the capped selection to about 0.95 M. `step1.py` passes it verbatim to `matchPhotos(tiepoint_limit=...)`.

#### generic_preselection

With Generic preselection on, Metashape selects overlapping pairs by first matching photos at a lower accuracy setting; the option exists to speed up alignment of large photo sets (manual, Generic preselection, p. 39; API `generic_preselection`, p. 65). We turn it off. The low resolution pre-pass on underwater frames, where contrast is soft and the swath is narrow, can miss real overlaps and leave a chunk of the transect unconnected, and 1,000 frames is small enough that exhaustive pairing is affordable. `step1.py` passes it verbatim to `matchPhotos(generic_preselection=...)`.

#### reference_preselection

Reference preselection chooses pairs from measured camera locations (Source mode), from the exterior orientation of an earlier alignment (Estimated mode), or from the sequence number of the images (Sequential mode, which also compares the first image with the last) (manual, Reference preselection, p. 39; API `reference_preselection` and `reference_preselection_mode`, p. 65). Our frames carry no measured positions and no prior alignment, so Source and Estimated have nothing to work from, and Sequential only pairs neighbours in capture order (plus the first and last frame), which would miss the loop closures a diver produces when the camera drifts back over earlier ground. We turn it off and let every pair be tested. `step1.py` passes it verbatim to `matchPhotos(reference_preselection=...)`.

#### filter_stationary_points

Exclude stationary tie points removes tie points that remain stationary across multiple images; the manual gives a static background with a fixed camera and turntable as the primary case and adds that it also helps eliminate false tie points related to camera sensor or lens artefacts (manual, Exclude stationary tie points, p. 40; API `filter_stationary_points`, p. 65). That second case is ours: a housing port scratch, a water droplet, or a sensor blemish shows up in the same pixel on hundreds of frames and would otherwise become a spurious "point" that pins the cameras together wrongly. We set it `true` (also the API default). The setting is part of the stricter alignment group that produced the 4.10 mm to 1.34 mm scale error improvement in our comparison runs. `step1.py` passes it verbatim to `matchPhotos(filter_stationary_points=...)`.

#### adaptive_fitting

Adaptive camera model fitting lets Metashape choose which interior orientation parameters to adjust based on their reliability estimates; it helps strong geometry (objects photographed from all sides) and prevents divergence of some parameters on weak geometry such as a typical aerial data set. When it is off Metashape refines only focal length, principal point, K1 to K3 and P1 to P2 (manual, Adaptive camera model fitting, pp. 40 to 41; API `Chunk.alignCameras(adaptive_fitting=False)`, p. 34, and `Chunk.optimizeCameras(adaptive_fitting=False)`, p. 66). A nadir transect over a near-flat reef is weak geometry, and letting the solver switch K4, B1 or B2 on and off between passes changes the model from run to run and from criterion to criterion. We set it `false` so every bundle adjustment solves the same fixed set, and that fixed set makes the iterative selection reproducible. `step1.py` passes the value to `chunk.alignCameras(adaptive_fitting=...)` and the capped selection calls `optimizeCameras(adaptive_fitting=False)` explicitly.

#### gradual_selection_mode

After the first `alignCameras` pass, `step1.py` runs the gap fill (`src/gap_fill.py`): every enabled camera still without a transform has its alignment reset and is aligned again against the aligned set with `alignCameras(cameras=unaligned, reset_alignment=False)` (API `reset_alignment`, p. 34), round after round, until a round adds no camera, every camera is aligned, or `processing.gap_fill.max_rounds` (default 3) is spent. When `processing.gap_fill.rematch` is true (the default) the first round runs `matchPhotos` again over the enabled cameras with existing matches kept, using the match settings the chunk records and `processing.metashape.defaults` for any it does not name. `alignCameras` replaces the chunk's region whichever cameras it touches, so the gap fill reads the region once before the first round and puts it back after the last. Each round has its own time limit, `processing.gap_fill.round_time_limit_minutes` (default 90, 0 for none), counted from the round's start, its rematch included. A round still aligning at the limit is stopped from inside `alignCameras`: its progress callback raises at the first call after the limit, the one way the Python API offers to end a call (on 2026-12-28 one round of BTY_T1_2023ann ran 494 minutes inside Metashape's search for a starting pair, and its turn passed the driver's ten-hour limit; the job logs show Metashape calling the progress callback at least once every 21 minutes even there). What the round aligned is kept when every camera aligned before it still has a transform and no fewer are aligned; otherwise the camera transforms of before the round are put back, every one, and read back. When a camera refuses the put-back or is still without its transform, the region is put back all the same and the time point stops unbuilt, its error naming the photos: the chunk was never saved, step 1 takes it out of the open project so no save carries it, and the other time points go on. A stopped round is the last, the build goes on, and step 1's log and the heartbeat say it once; the stop line also says how `alignCameras` came back (the stop itself, an error of Metashape's own, named with its text, or a normal return). A stopped round leaves its tie points as Metashape left them: only camera transforms are put back, and what a real Metashape leaves after a stopped `alignCameras` has not been seen on this machine yet. Any other gap fill failure is logged as a warning and the run goes on with the alignment as it stands. A `processing.gap_fill` setting that does not read is logged the same way and takes its default alone, every other setting keeping its value; a time limit that does not read, or a block that is not a mapping, stops the run before step 0. `step1.py` then resets the region and runs the tie point cleaning. Metashape's Clean Tie Points tool selects points by one criterion and a threshold (manual, Filtering points based on specified criterion, pp. 146 to 147); the API exposes the same thing as `TiePoints.Filter` with `init(points, criterion)`, `selectPoints(threshold)`, `removePoints(threshold)`, and `resetSelection()` (API, pp. 296 to 297). In `legacy` mode the script calls `removePoints` once per criterion at the raw threshold, in the order ReconstructionUncertainty, optimize, ReprojectionError, ProjectionAccuracy. In the capped mode `src/selection_utils.py` runs ReconstructionUncertainty, then ProjectionAccuracy, then ReprojectionError; for each it probes with `selectPoints`, counts `Point.selected` flags (API, p. 297), widens the threshold while the count exceeds the cap, commits with `chunk.tie_points.removeSelectedPoints()` (API, p. 300), logs threshold, removed and remaining counts, and calls `optimizeCameras` with the fixed calibration set before the next criterion. Removing in bounded fractions and re-adjusting between criteria keeps a strict threshold from gutting the cloud on a frame set this dense; this step turned 3 M tie points into about 0.95 M on 8K while the scale error fell to 1.34 mm in our comparison runs.

#### reconstruction_uncertainty

Reconstruction uncertainty is the ratio of the largest to the smallest semi-axis of the error ellipse of a tie point's triangulated coordinates, computed from the triangulation alone without propagating uncertainties from the interior and exterior orientation parameters (manual, p. 146). In plain words: a point seen only from nearby cameras with a short baseline is well located across the image but poorly located in depth, so its ellipse is long and thin and the ratio is large. The manual says such points can noticeably deviate from the object surface and add noise to the cloud, and that removing them should not affect the accuracy of the optimization. The value has no units and cannot be below 1. We start at 15 with a 50 percent cap. On 8K data the cap widened this to 23.4 before removal, so the effective threshold adapts to the cloud instead of stripping half of it. The key is read from `metashape.defaults` and used as the starting threshold for `TiePoints.Filter.ReconstructionUncertainty`; the earlier `legacy` value of 50 stays valid for that mode.

#### projection_accuracy

Projection accuracy is the average image scale at which a point's projections were measured, summed over its images and divided by the image count (manual, p. 147). A point whose projections were measured at a coarse scale has a large value and a looser pixel position. The manual describes this filter as removing points whose projections were relatively poorly localized because of their bigger size. The value is a positive scale factor. We start at 5 with a 50 percent cap, which on 8K widened to 7.8. These coarse-scale matches go before the ReprojectionError pass because they inflate reprojection error for their neighbors during the intermediate optimization. The capped selection uses the key as the starting threshold for `TiePoints.Filter.ProjectionAccuracy`.

#### reprojection_error

Reprojection error is the distance between the point on the image where a reconstructed 3D point projects and the original projection detected on the photo (manual, Reference pane Cameras section, p. 119). The filter uses the maximum over a point's images of the pixel residual divided by the image scale of each measurement, so the value is in normalized units (manual, p. 146). High values mark poor localization of the projections at matching time or outright false matches, and the manual notes that removing them can improve the accuracy of the subsequent optimization. The threshold is a positive float. We start at 0.5 with a 10 percent cap because by the third criterion the cloud has already been trimmed twice and re-optimized, and a strict pass here tightens the camera solution. On 8K the cap widened this to between 0.78 and 0.98 depending on transect, and the final RMS reprojection after the run was 1.95 px versus 2.45 px under the older sequence in our comparison runs. The capped selection uses the key as the starting threshold for `TiePoints.Filter.ReprojectionError`. The marker projection pruning step (Scale group) applies the same per-image reprojection error to each coded target, where dropping the worst projections brought worst-case target errors from 28 to 47 px down to under 1.2 px in those runs.

#### widen factor

The widen factor is a code constant, not a YAML key: `cap_adjusted_threshold` in `selection_utils.py` fixes it at 1.25 with a limit of 12 probes (the starting threshold plus up to 11 widened values). Each probe multiplies the threshold by 1.25 until the selected count fits under the criterion's cap, then that threshold is used. If 12 probes still exceed the cap the script logs the shortfall and removes at the last threshold anyway, so the log for every run records the final thresholds actually applied (the 23.4 / 7.8 / 0.78 to 0.98 values above come from those log lines). The 1.25 step is coarse enough to converge in a handful of probes and fine enough that the effective threshold stays close to the smallest value the cap permits.

#### calibration flags

Optimize Cameras performs a full bundle adjustment that refines exterior orientation, interior orientation and tie point coordinates against all available measurements: tie point and marker projections, camera coordinates, GCP coordinates and scale bar distances (manual, Optimization of camera alignment, pp. 114 to 116). The API flags (API `Chunk.optimizeCameras`, pp. 66 to 67) map to the parameters defined in the camera model (manual, Camera calibration parameters, pp. 96 to 98; Appendix D, Camera models, pp. 242 to 243):

- `fit_f`: focal length in pixels. Always on; it is the primary scale of the image geometry.
- `fit_cx`, `fit_cy`: principal point offset in pixels, where the optical axis meets the sensor plane. On; underwater ports shift this from the sensor centre.
- `fit_k1`, `fit_k2`, `fit_k3`: radial distortion coefficients on r^2, r^4, r^6. On; a dome or flat port behind water produces strong radial distortion that these three describe.
- `fit_k4`: the r^8 radial term. Off; on near-flat nadir geometry it is poorly constrained and trades against K3. K4 is excluded from the fixed set Metashape refines when adaptive fitting is off, and the API signature default for it is `False`.
- `fit_p1`, `fit_p2`: tangential distortion coefficients for a lens decentred from the sensor. On; small but real on housed cameras.
- `fit_b1`, `fit_b2`: affinity (aspect ratio) and skew (non-orthogonality) coefficients in pixels. Off; modern square-pixel sensors have no measurable skew and freeing them adds two weakly determined unknowns.
- `fit_corrections`: additional coefficients beyond the Brown model, intended for RTK/PPK drone data sets without GCPs (manual, Fit additional corrections, p. 116). Off (API default).
- `tiepoint_covariance`: estimates per-point covariance matrices (manual, Estimate tie point covariance, p. 116). Off (API default); not needed by later steps.

This set is exactly what the manual says Metashape refines when adaptive fitting is unchecked, and it equals the API signature defaults, so every optimization inside the capped selection solves the same eight parameters. The optimize closure in `step1.py` writes all eleven `fit_*` flags plus `adaptive_fitting=False` explicitly, so a future change to the API defaults cannot silently alter the calibration; `fit_corrections` and `tiepoint_covariance` are left at their API defaults of `False`. The `legacy` path still honours the older `fit_k4` and `adaptive_fitting` keys for A/B comparison.

### Reconstruction

These keys drive the depth-map, mesh, DEM, and delivery-mesh stages that run after camera optimization. The first seven are read from `processing.metashape.defaults` in the processing folder's `analysis_params.yaml` (the v1.0.0 template carries six of them; `max_neighbors` falls back to 16 and `subdivide_task` to `true` in code when a folder's copy lacks the key); `removeComponents` is fixed in code; the last five live under `processing.step1_products`. Step 1 reads them once at launch and passes them straight into the Metashape Python API calls named below. Page numbers cite the printed page numbers of the Metashape 2.2 Professional manual and the Metashape Python Reference 2.2.2. Measured figures come from the full-8K three-way run of 2026-08-20 to 2026-08-22 (two transects, BID_T1 and JKB_T2, 1000 frames each) unless stated otherwise.

| Key | Default | Comment in `analysis_params.yaml` | Range | What it changes |
|---|---|---|---|---|
| `depth_downscale` | 1 (Ultra High) | depth map downscale; 1 = Ultra High quality | 1, 2, 4, 8, 16 | `buildDepthMaps(downscale=...)`. Image downscale factor used for stereo depth estimation: 1 = original 8K pixels, 2 = High, 4 = Medium, 8 = Low, 16 = Lowest. |
| `depth_filter_mode` | `MildFiltering` | depth map filtering strength | `NoFiltering`, `MildFiltering`, `ModerateFiltering`, `AggressiveFiltering` | `buildDepthMaps(filter_mode=...)`. Size cap of the connected-component outlier filter applied to each raw depth map. |
| `max_neighbors` | 16 | neighboring-image count used to build each depth map | positive integer | `buildDepthMaps(max_neighbors=...)`. Maximum number of overlapping images consulted when computing one camera's depth map. |
| `subdivide_task` | `true` (code default; the template carries no key) | not in the template; set it in a parameter version | `true` / `false` | `buildDepthMaps(subdivide_task=...)` and `buildModel(subdivide_task=...)`, one value for both. Whether Metashape splits the depth-map and mesh work into fine-level subtasks. |
| `surface_type` | `Arbitrary` | freeform mesh surface, not a flat height field | `Arbitrary`, `HeightField` | `buildModel(surface_type=...)`. Whether the mesher may reconstruct any 3D shape or assumes a single-valued height surface. |
| `face_count` | `HighFaceCount` | target face count preset for the initial build | `LowFaceCount`, `MediumFaceCount`, `HighFaceCount`, `CustomFaceCount` | `buildModel(face_count=...)`. Polygon budget of the full mesh built from the depth maps. |
| `interpolation` | `EnabledInterpolation` | depth interpolation during buildModel | `DisabledInterpolation`, `EnabledInterpolation`, `Extrapolated` | `buildModel(interpolation=...)`. How much surface the mesher fills between and around observed depth samples. |
| `vertex_colors` | `false` | do not calculate per-vertex mesh colors | `true` / `false` | `buildModel(vertex_colors=...)`. Whether the mesher also samples a colour per vertex; the texture carries colour instead. |
| `removeComponents` | 99 (fixed in code) | not a key; `src/step1.py` | non-negative integer, polygon count | `chunk.model.removeComponents(99)`. Deletes every disconnected mesh fragment with fewer polygons than the threshold. |
| `step1_products.decimation_factor` | 10 | delivery mesh = full mesh faces divided by this factor | integer, 1 or greater (1 = keep full mesh) | `decimateModel(face_count=full_faces // factor, replace_asset=True)`. Divisor between the full mesh and the delivery mesh. |
| `step1_products.smooth_strength` | 4 | smoothing strength applied to the decimated delivery mesh | positive number; the form takes an integer | `smoothModel(strength=..., fix_borders=..., preserve_edges=..., replace_asset=True)`. Laplacian smoothing strength applied to the decimated delivery mesh. |
| `fix_borders` / `preserve_edges` | `true` / `false` | keep the mesh's outer border fixed while smoothing; do not preserve sharp edges while smoothing | `true` / `false` each | The two `smoothModel` flags that decide whether the open transect edges creep inward and whether sharp creases survive the pass. |
| `step1_products.delete_depth_maps` | `true` | remove depth maps from the chunk once the DEM is built | `true`, `false` | `chunk.remove(chunk.depth_maps_sets)` after the DEM is built. Whether the saved psx keeps the Ultra High depth maps. |
| `step1_products.build_dem` / `dem_resolution` | `true` / 0 (native) | build a DEM from the Ultra High depth maps and keep it in the psx; DEM resolution in metres per pixel, 0 = native | boolean / float metres per pixel, 0 = native | `buildDem(source_data=DepthMapsData, interpolation=EnabledInterpolation[, resolution=...])`. Builds the elevation model from the depth maps into the psx; 0 lets Metashape pick the resolution implied by the depth-map quality. |

#### depth_downscale

The Python API defines `downscale` as the depth-map quality step: 1 is Ultra High, 2 High, 4 Medium, 8 Low, 16 Lowest, and the API default is 4 (Python API 2.2.2, `Chunk.buildDepthMaps`, p. 36). The manual states that Ultra High processes the original photos and each following step downscales the images by a factor of 4 in area, 2 per side (Manual 2.2, Build Model parameters, Quality, p. 51). We hold this at 1 because the reef surface features we care about (branch tips, rugosity at the centimetre scale, the 20-bit circular coded targets) are only a few pixels across even at 8K, and every quality step below Ultra High halves the linear resolution of the depth samples before the mesh ever sees them. On the full-8K run, Ultra High depth maps for 1000 frames took 80 minutes per transect (BID_T1 79.7 min, JKB_T2 80.0 min) and yielded full meshes of 115.5 M and 130.2 M faces; the native DEM resolution that falls out of these depth maps is 0.12 to 0.13 mm per pixel. Depth-map quality is the single largest runtime lever in the module: each step down the quality ladder processes a quarter of the pixels, so dropping to 2 should cut the depth-map stage substantially, at the cost of the fine geometry the DEM and rugosity products depend on (we have not timed the lower settings at 8K). Step 1 passes the value straight into `buildDepthMaps` with `reuse_depth=False` and `subdivide_task=True`; edit it directly in `analysis_params.yaml` (the runner can open the file in vim before processing unless `--skip-vim` is passed).

#### depth_filter_mode

The manual describes depth filtering as a connected-component filter run on each segmented raw depth map, where the preset sets the maximum size of components discarded as outliers (Manual 2.2, Build Model parameters, Depth filtering modes, p. 52). It recommends Mild when the scene holds important small details that are spatially distinct, states that Mild is also required for depth-map-based mesh reconstruction, reserves Aggressive for scenes without meaningful small detail, and advises against disabling the filter because the resulting point cloud can be extremely noisy (same section). The Python API default is `MildFiltering` (`Chunk.buildDepthMaps`, p. 36). We keep Mild because reef transects are exactly the small-detail case: coral branches, sponge lobes, and the 0.75 m scale-bar targets are thin structures that a Moderate or Aggressive preset would strip along with the outliers. Our full-8K meshes came out of Mild filtering with only 0.5 to 0.8 percent of their faces in small disconnected fragments (534 k of 115.5 M on BID_T1; 1.07 M of 130.2 M on JKB_T2), which the `removeComponents` pass below clears in about two minutes, so the stronger presets would gain nothing here. Step 1 resolves the string to the `Metashape.FilterMode` enumeration (Python API, p. 89) and passes it into `buildDepthMaps`.

#### max_neighbors

The API defines `max_neighbors` as the maximum number of neighbour images used for generating each depth map, with a default of 16 (`Chunk.buildDepthMaps`, p. 36). Along a swim transect every frame overlaps heavily with its predecessors and successors, so 16 neighbours already spans several seconds of footage on either side of a frame, and raising the cap adds stereo pairs with steadily longer baselines without adding new viewpoints. We hold the API default; the 80-minute depth-map stage above was measured at this value. Each extra neighbour is one more stereo pair per camera, so `max_neighbors` is the second runtime lever after `depth_downscale`, although we have not timed other values. The v1.0.0 template carries this key at 16; Step 1 reads `processing.metashape.defaults.max_neighbors` when present and otherwise passes 16 into `buildDepthMaps`, so an older processing folder without the key behaves identically.

#### subdivide_task

The API declares `subdivide_task` on `Chunk.buildDepthMaps` and `Chunk.buildModel` as "Enable fine-level task subdivision", default true (Python API 2.2.2, p. 36). Step 1 reads `processing.metashape.defaults.subdivide_task` and passes the same value to both calls. Without the key step 1 passes true, the value it always passed, so no existing parameter version builds differently. A value other than `true` or `false` stops the run before step 0 extracts a frame, with a message naming the key and the file. The key exists for the depth-map failure of 2026-09-15 on `GKT_T1_2025_pbl`, where the display card ran out of memory across successive depth-map groups while the second card stayed almost empty; no run has yet measured what turning subdivision off does to memory or time.

#### surface_type

The manual states that Arbitrary makes no assumptions about the object and can model any kind of shape at the cost of higher memory, while Height field is optimized for planar surfaces such as terrains, requires less memory, and suits aerial photography (Manual 2.2, Build Model parameters, Surface type, p. 51). The API default is `Arbitrary` (`Chunk.buildModel`, p. 36). We choose Arbitrary because reef structure has overhangs, undercut colonies, and branching corals that are not single-valued in height; a height field would flatten every undercut to its top surface and bias the rugosity and DEM products. The memory cost is affordable on this box for a 1000-frame transect (both full-8K meshes built in 54 to 58 minutes after the depth maps). Step 1 resolves the string to `Metashape.SurfaceType` (Python API, p. 152) and passes it into `buildModel` with `source_data=DepthMapsData`, the source the manual recommends for Arbitrary reconstruction (Manual 2.2, Build Model parameters, Source data, p. 51).

#### face_count

The manual defines Face count as the maximum number of polygons in the final model, with the High, Medium, and Low presets scaled to the amount of source data (for point-cloud sources the ratios are 1/5, 1/15, and 1/45 of the point count), and warns that custom counts above 10 million polygons can cause visualization problems in external software (Manual 2.2, Build Model parameters, Face count, p. 51). The API default is `HighFaceCount` (`Chunk.buildModel`, p. 36). We take High so that the full mesh keeps as much of the Ultra High depth-map detail as the mesher offers; this mesh is the source for the decimated delivery mesh, and starting from fewer faces would lose detail that decimation can never recover. On the full-8K run High produced 115.5 M faces (BID_T1) and 130.2 M faces (JKB_T2), about 3.6 to 4.0 M faces per square metre of mesh surface (Metashape reported 31.9 and 32.9 m2 of surface area for the two meshes). That mesh is far past the manual's 10 M external-viewer guideline, so the module decimates it before texturing. Step 1 resolves the string to `Metashape.FaceCount` (Python API, p. 89) and passes it into `buildModel`.

#### interpolation

The manual explains that Disabled reconstructs only areas that have source points and usually needs manual hole filling; Enabled (the default) interpolates surface within a circle of a certain radius around every source point so some holes close on their own while some may remain; Extrapolated produces a holeless model but can add large areas of extra geometry (Manual 2.2, Build Model parameters, Interpolation, p. 52). The API default is `EnabledInterpolation` (`Chunk.buildModel`, p. 36). We keep Enabled: Disabled leaves pinholes across sand and in shadowed crevices that show up as data gaps in the DEM, while Extrapolated fabricates surface across the transect edges and under overhangs, which would be indistinguishable from real reef in the rugosity metrics. Enabled fills the small gaps with locally supported surface and leaves the large ones honest. The DEM stage uses the same enumeration with the same reasoning (see `build_dem`). Step 1 resolves the string to `Metashape.Interpolation` (Python API, p. 96; not to be confused with `Elevation.Patch.InterpolationType`, which governs DEM fill patches) and passes it into `buildModel`.

#### removeComponents

The API's `Model.removeComponents(size)` removes small connected components, where `size` is a threshold on the polygon count of the components to be removed (Python API 2.2.2, `Model.removeComponents`, p. 112). The GUI equivalent is Tools > Model > Clean Model with the Connected component size criterion, which selects isolated fragments from smallest to largest for deletion (Manual 2.2, Polygon filtering on specified criterion, p. 158); the GUI slider is expressed relative to the model, with the largest component taken as 100 percent, whereas the API takes an absolute polygon count, which keeps the cut reproducible across models of different size. We use 99 faces because the fragments left by Mild depth filtering are floating specks of a few dozen polygons (suspended particles, fish, and stray water-column matches), and a 99-face cap removes them while no coral colony at 3.6 to 4.0 M faces per square metre comes anywhere near that size. On the full-8K run the pass took 2.2 to 2.4 minutes and removed 534,154 faces (0.46 percent) from BID_T1 and 1,070,430 faces (0.82 percent) from JKB_T2. Clearing these fragments before the DEM and scale steps keeps them out of the elevation raster and away from the coded-target search. `step1.py` fixes the threshold as `chunk.model.removeComponents(99)`, outside `analysis_params.yaml`.

#### step1_products.decimation_factor

The API's `Chunk.decimateModel(face_count, ..., replace_asset=False)` decimates the model to the specified face count, with `replace_asset` replacing the source model with the decimated one (Python API 2.2.2, `Chunk.decimateModel`, pp. 43 to 44). The manual notes that decimation discards the texture atlas, so texture must be rebuilt afterwards (Manual 2.2, Decimation tool, pp. 155 to 156); the module therefore textures only after this step. A factor of 10 turns the roughly 115 to 130 M face full mesh into an 11.5 to 12.9 M face delivery mesh, which is close to the roughly 10 M face count of the manually validated reference product and to the manual's 10 M polygon guideline for external viewers. On the full-8K run the decimation itself ran in 61 to 67 seconds per model (114,943,658 to 11,494,365 faces; 129,100,366 to 12,910,036 faces). Because the DEM has already been built from the full-resolution depth maps by this point, the decimation costs nothing in the elevation product; it only trims the mesh that is textured, reported, and shipped. Step 1 reads the full face count from `chunk.model.statistics().faces`, computes `full_faces // decimation_factor`, and calls `decimateModel` with `replace_asset=True`; a value of 1 skips the call and keeps the full mesh. This key is one of the sixteen parameters on the fallback form, so the UI form field or a `--param decimation_factor=N` argument writes it through to `processing.step1_products.decimation_factor`.

#### step1_products.smooth_strength

The API's `Chunk.smoothModel` applies Laplacian smoothing with a float `strength` (API default 3), `fix_borders` (default `True`), `preserve_edges` (default `False`), and `replace_asset` (default `False`) (Python API 2.2.2, `Chunk.smoothModel`, p. 71). The manual describes the Smooth tool as removing surface irregularities, with the Strength set by slider and Fix borders preserving vertex positions along open edges (Manual 2.2, Smooth tool, p. 157). We smooth at 4, one step above the API default, and apply it to the decimated mesh instead of the full one: decimation leaves faceted edges at the new coarser triangle size, and a strength-4 pass on 11 to 13 M faces removes that faceting without softening real relief the way the same strength would on a 130 M face mesh. `fix_borders` stays on so the open transect edges do not creep inward. On the full-8K run the pass took 6 to 7 seconds per model on the decimated mesh, compared with 32 seconds for the earlier module's strength-1 pass over a 106.2 M face full mesh. Step 1 calls `smoothModel` with `replace_asset=True` immediately after decimation, passing `fix_borders` and `preserve_edges` from `metashape.defaults`, and then removes any mesh asset that is not the active one, so each chunk ends with exactly one mesh. The key is a launcher form parameter; the UI field or `--param smooth_strength=N` writes it through. A working range of roughly 1 to 10 is a house convention; neither the API nor the manual states a limit.

#### step1_products.delete_depth_maps

By default `buildModel` stores the depth maps in the chunk (`keep_depth=True`, Python API 2.2.2, `Chunk.buildModel`, p. 36); they are then listed under `Chunk.depth_maps_sets` (p. 44) and can be dropped with `Chunk.remove(items)`, whose accepted item types include `Metashape.DepthMaps` (p. 69). We keep the depth maps through the mesh, the scale step, and the DEM, then delete them, because nothing after the DEM reads them and at Ultra High on 1000 8K frames they are a large share of the PSX bundle. On the full-8K run a two-chunk psx bundle built with these settings came to 19 GB (9.8 GB and 8.8 GB per chunk) against 32 GB (17 GB and 16 GB per chunk) for the same two transects under the older settings, which kept both the depth maps and the undecimated full mesh, so the 13 GB difference reflects both. A later orthomosaic can be built from the DEM plus the mesh, so it needs no depth maps either. Set `false` only when you intend to rebuild a DEM or point cloud at a different setting without recomputing 80 minutes of depth maps. Step 1 calls `chunk.remove` on `chunk.depth_maps_sets` (falling back to `chunk.depth_maps`) right after the DEM is built and logs whether the removal succeeded; edit the key directly in `analysis_params.yaml`.

#### step1_products.build_dem and dem_resolution

The API's `Chunk.buildDem` takes `source_data`, `interpolation` (default `EnabledInterpolation`), and `resolution` in metres with a default of 0 (Python API 2.2.2, `Chunk.buildDem`, p. 35); the resulting `Elevation.resolution` is reported in metres (p. 89). The manual recommends Depth maps as the source when point classification is not required and no point cloud is needed, recommends Enabled interpolation, which computes elevation for every area visible in at least one image, and states that with Depth maps as the source the resolution is recalculated relative to the depth-map quality unless a value is entered manually (Manual 2.2, Build DEM parameters, pp. 66 to 67). It also notes that Build DEM works only for projects saved in PSX format and only for referenced or scaled projects (Manual 2.2, Building digital elevation model, p. 63). We build the DEM from the Ultra High depth maps, before they are deleted, at native resolution so the raster carries the full depth-map detail; on the full-8K run that gave 0.132 mm per pixel (BID_T1) and 0.122 mm per pixel (JKB_T2), with the DEM stage taking 48 to 50 minutes per transect in the run that also exported a GeoTIFF (this module does not). Setting `dem_resolution` above 0 passes an explicit metre value to `buildDem` and is the right lever when a coarser, smaller raster is wanted; leaving it at 0 keeps native. The build runs after the two 0.75 m scale bars are applied, so the elevation is in metres when scaling passed and in local units, flagged `(unscaled units)` in the log line and the `status.csv` Notes cell, when it did not. Step 1 saves the still-empty document to its psx path before any model starts so that project storage exists for `buildDem`, calls `buildDem(source_data=DepthMapsData, interpolation=EnabledInterpolation)` with `resolution` added only when `dem_resolution` is greater than 0, raises if `chunk.elevation` is empty, records `chunk.elevation.resolution * 1000` as the registry's `dem_mm_per_pix`, and keeps the elevation asset in the chunk. **This module exports no raster.** The DEM stays inside the psx so the operator's manual straighten and crop happens before any georeferenced product is written, and VOYAGER 2 (`3D_phase2`) exports the GeoTIFF from the edited project (see [`../../3D_phase2/github_repo/README.md`](../../3D_phase2/github_repo/README.md)). The save-then-verify gate therefore checks the chunk's model and texture in the reopened bundle, not a file on disk. `build_dem` and `dem_resolution` are both edited directly in `analysis_params.yaml`; neither is on the launcher form.

### Scale and texture

Every key below lives in the processing folder's `analysis_params.yaml` unless noted. Metashape references are to the Metashape Professional 2.2 User Manual (chapter and section, printed page number) and the Metashape Python API Reference 2.2.2 (class and method). Scale in this module never blocks a run: the two outcomes are `PASS` and `MANUAL_NEEDED`, and processing continues either way.

| Key | Default | Comment in `analysis_params.yaml` | Range | What it changes |
|---|---|---|---|---|
| `step1_products.scale_in_step1` | `true` | detect coded targets and apply the scale bars after the model builds | `true` / `false` | Whether the scale stage runs at all in step 1. `false` leaves the status `MANUAL_NEEDED` with the sentinel error and no detection cost. |
| `model_processing.has_coded_scales` | `true` | the model carries coded scale-bar targets | `true` / `false` | Whether `apply_scale` runs target detection and scale-bar construction. `false` skips the whole scale stage and the model stays in arbitrary chunk units. |
| `model_processing.scale_bars` | `target 1000` to `target 1010` = 0.75 m; `target 1020` to `target 1030` = 0.75 m | the two 0.75 m bars used to apply real-world scale | list of `{start_marker, end_marker, distance}`; distance > 0 m; marker labels as Metashape writes them (`target NNNN`) | The two scale bars Metashape builds from detected markers (`Chunk.addScalebar(point1, point2)`, then `Scalebar.reference.distance`). |
| `model_processing.remove_unlisted_markers` | `true` | remove any detected target not listed in scale_bars | `true` / `false` | Deletes every detected marker whose label is not an endpoint of a listed bar (`Chunk.remove([marker])`). |
| `model_processing.marker_projection_prune` | `true` | prune each marker's worst-error projection until under threshold | `true` / `false`; fixed sub-parameters 0.8 px ceiling, 5 projection floor | Per marker, drops the worst-error image projection, worst first, until the worst remaining projection is under 0.8 px or only 5 projections remain. |
| `model_processing.scale_error_threshold` | `0.009` m | maximum acceptable scale error in metres (9 mm) | > 0 m; 0.005 conservative, 0.010 relaxed | The ceiling on the mean absolute scale-bar residual that, together with the two-bar requirement, decides PASS versus MANUAL_NEEDED. |
| detectMarkers target type and tolerance | `CircularTarget20bit`, `tolerance=50` | not a key; hard-coded in `src/scale_utils.py` | tolerance 0 to 100 (`Chunk.detectMarkers`) | Which coded-target family the detector decodes, and how far a target may deviate from the ideal pattern and still be accepted. |
| Scale-bar reference accuracy | `0.001` m (code constant `SCALEBAR_ACCURACY`) | not a key; `src/scale_utils.py` | > 0 m | `Scalebar.reference.accuracy`, the assumed accuracy of the 0.75 m bar length, consulted by any later Optimize Camera Alignment run. |
| Scale decision | PASS / MANUAL_NEEDED | not a key; derived by `scale_utils.decide` | n/a (derived) | Two or more bars built AND a mean absolute residual strictly under threshold gives PASS. No bars, one bar, or two bars whose mean residual reaches the threshold gives MANUAL_NEEDED. Processing continues either way; the texture page count falls back. |
| Scale error report | metres, millimetres, parts per million | not a key; derived by `scale_utils.ppm` | n/a (derived) | Mean absolute residual over the bars built. `status.csv` carries `Scale Error (m)` to six decimals and `Scale Error (ppm)`; the registry carries `scale_error_mm` and `scale_error_ppm` (`error_m / bar_length_m x 1e6`, rounded to a whole ppm). |
| `step1_products.texture_pixel_size` | `0.0005` m | target metres per texel for scaled models; sets page count | > 0 m; 0.0002 to 0.002 practical | Target size of one texel on the scaled mesh; drives the texture page count. |
| Texture page size | `8192` px (fixed in code) | not a key; `src/step1.py` | power of two; 4096 to 16384 | `texture_size` for `Chunk.buildUV` and `Chunk.buildTexture`, the width and height of one atlas page. |
| Texture page count | `ceil(area / texel^2 / 8192^2)` | not a key; `scale_utils.compute_texture_pages` | integer >= 1 | `page_count` for `Chunk.buildUV`, how many 8192 px pages the atlas is split into. |
| `step1_products.unscaled_page_count` | `4` | fixed 8192-pixel texture pages when Scale is not PASS | integer >= 1 | Fixed page count used when the scale decision is not PASS (mesh area is then in arbitrary units). |
| `metashape.defaults.mapping_mode` | `GenericMapping` | UV mapping mode used by buildUV | `GenericMapping`, `OrthophotoMapping`, `AdaptiveOrthophotoMapping`, `SphericalMapping`, `CameraMapping`, `KeepUV` | `buildUV(mapping_mode=...)`. Generic is the mode that supports multi-page atlases. |
| `metashape.defaults.texture_type` | `DiffuseMap` | texture channel produced by buildTexture | `DiffuseMap`, `NormalMap`, `OcclusionMap` | `buildTexture(texture_type=Metashape.Model.<value>)`. Which channel the atlas holds. |
| `metashape.defaults.blending_mode` | `MosaicBlending` | how overlapping images blend into the texture | `MosaicBlending`, `AverageBlending`, `MaxBlending`, `MinBlending`, `DisabledBlending` | How colour from overlapping frames is combined into each texel. |
| `metashape.defaults.fill_holes` | `true` | fill small holes left in the texture | `true` / `false` | Fills texels no camera sees. |
| `metashape.defaults.ghosting_filter` | `true` | filter ghosting artifacts caused by moving subjects | `true` / `false` | Suppresses moving or unreconstructed thin objects that would leave ghosts in the texture. |
| `metashape.defaults.enable_texture_gpu` | `false` | build the texture on CPU; GPU is freed during this step | `true` / `false` | Whether the GPU is left enabled during texture blending. `false` blends on CPU only. |

#### `step1_products.scale_in_step1` and `model_processing.has_coded_scales`

Together these are the master switch for the scale stage. `scale_in_step1` decides whether `step1.py` calls the scale stage at all; `has_coded_scales` decides whether `apply_scale` runs detection once called. With both `true`, Step 1 detects coded targets, builds the listed bars, applies the transform, and records the decision. With either `false`, or with `scale_bars` empty, the stage logs "Scaling skipped" and the timepoint keeps `MANUAL_NEEDED` with the sentinel error value 999.0 (written to `status.csv` as `999.000000`), so the DEM is built in unscaled units, the texture uses `unscaled_page_count`, and the registry's `scale_error_mm` and `scale_error_ppm` cells are left blank, so they never carry a nine-digit non-measurement. Both default to `true` because every transect in this workflow carries two printed target bars. Automation: `scale_utils.apply_scale` reads `has_coded_scales` together with `scale_bars` before calling `Chunk.detectMarkers`, so a project with no targets never pays for detection.

#### `model_processing.scale_bars`

Each entry names two marker labels and the known distance between their centres. The labels are the ones Metashape assigns on detection (`target NNNN`, where NNNN is the decoded target ID), and the distance is the manufactured centre-to-centre length of the bar. Metashape treats a scale bar as the representation of any known distance within the scene; it is not enough on its own to set a coordinate system, but it constrains scale and is useful where ground control points cannot be placed across the scene (Manual, Reference and calibration, Scale bar based optimization, p. 117), which is what a headless reef transect needs: metric size without GCPs. Our two bars are 0.75 m each and sit at opposite ends of the 10 m swath, so any residual scale gradient along the transect shows up as disagreement between the two bars. Automation: `add_scale_bars` looks up both markers by label, calls `chunk.addScalebar(start, end)` (API, `Chunk.addScalebar`, endpoints may be markers or cameras), sets `scalebar.reference.distance`, `.accuracy`, and `.enabled = True` (API, `Scalebar.Reference`), then `chunk.updateTransform()` updates the chunk transformation from the reference data (API, `Chunk.updateTransform`). A bar whose markers were not both detected is logged as a warning and skipped; the decision below is then made on whichever bars were built.

#### `model_processing.remove_unlisted_markers`

Target detection returns every target the decoder finds, including stray ones from neighbouring transects and false decodes on high-frequency reef texture. Markers that are not bar endpoints add nothing to scale and would be exported into downstream products and reports. With this key `true`, every marker whose label is not an endpoint of a listed bar is removed with `chunk.remove([marker])` (API, `Chunk.remove`, which accepts `Metashape.Marker` items). Default `true`; set `false` only when you intend to inspect the extra markers in the GUI. Automation: the removal runs immediately after `detectMarkers` and before pruning, and the log lists the removed labels.

#### `model_processing.marker_projection_prune`

A coded target is seen in many of the 1000 frames, and each image projection contributes to the marker's triangulated position. Metashape's marker `Error (pix)` is the root mean square reprojection error over all images where the marker projection is placed (Manual, Reference and calibration, What do the errors in the Reference pane mean, Markers section, p. 119), and reprojection error is the distance between where the reconstructed 3D point projects on the image and the original projection detected on that image (same section, Cameras section). Detected projections are placed automatically and carry a per-projection `pinned` flag (API, `Marker.Projection.pinned`; an unpinned projection shows as a blue flag in the GUI, Manual, Placing markers on the images, p. 110), and Metashape reports no per-projection warning at the bar level, so a motion-blurred or partially occluded frame can place a target centre many pixels off unnoticed. Pruning computes each projection's own pixel error once, as the distance between `camera.project(marker.position)` (API, `Camera.project`, returns 2D image coordinates; `Marker.position`) and `marker.projections[camera].coord` (API, `Marker.Projection.coord`, pixels), then repeatedly clears the worst projection from that set (`marker.projections[camera] = None`) while the worst remaining error is above 0.8 px and more than 5 projections remain. Errors are not recomputed between removals within a pass. The 0.8 px ceiling is set at roughly the marker residual observed on clean frames; the floor of 5 keeps every target over-determined (the manual requires projections on at least 2 images to triangulate a marker, Manual, Placing markers on the images, p. 108; 5 keeps a redundant solution after pruning). The v1.0.0 template sets the key `true`; set it `false` to keep every detected projection, as the earlier module did. The code's own fallback when the key is missing entirely is `false`, so an older processing folder without the key does not silently gain the pass. Automation: `prune_marker_projections` runs after unlisted markers are removed and before bars are built; cameras with no transform are skipped and do not count toward the floor, and any exception on one marker is logged as a warning and that marker is skipped so the rest of the pass continues.

#### `model_processing.scale_error_threshold`

After the transform is applied, each bar's residual is the absolute difference between its measured length and the reference length, which is what the Reference pane reports as scale-bar `Error (m)` (Manual, Reference and calibration, What do the errors in the Reference pane mean, Scale Bars section, p. 119; also Processing report, Scale Bars, p. 91). Our code computes it directly from `chunk.transform.matrix.mulp()` of the two marker positions (API, `Matrix.mulp`), then averages over the bars that were built. The threshold is 9 mm on a 0.75 m bar, which is 1.2 percent, or 12,000 ppm. The threshold is deliberately loose relative to good runs, so a mean residual over 9 mm indicates a bad target projection or a scale gradient instead of normal noise. Tighten to 0.005 m if you want the gate to catch marginal runs; loosen to 0.010 m only for low-resolution proxies. Automation: read by `apply_scale`; the comparison is a strict less-than on the mean absolute residual, and the result is written to `status.csv` as `Scale`, `Scale Error (m)`, `Scale Error (ppm)`, and `Scale Bars`, and to the registry as `scale_status`, `scale_error_mm`, `scale_error_ppm`, and `scale_bars`. `scale_error_threshold` is the one scale key on the launcher form.

#### detectMarkers: `CircularTarget20bit`, `tolerance=50`

`Chunk.detectMarkers(target_type, tolerance, filter_mask, inverted, noparity, maximum_residual, minimum_size, minimum_dist, merge_markers, ...)` creates markers from coded targets (API, `Chunk.detectMarkers`). `target_type` is a `Metashape.TargetType`; the circular coded families are `CircularTarget12bit`, `CircularTarget14bit`, `CircularTarget16bit`, and `CircularTarget20bit`, and the enum also lists non-coded circle and cross targets and the AprilTag families (API, `Metashape.TargetType`). The 20-bit family is the one printed on our bars and gives the largest ID space; the manual notes that the 12-bit pattern is considered to decode more precisely while 14, 16, and 20-bit allow more distinct targets in one project (Manual, Reference and calibration, Coded targets advantages and limitations, p. 111). Tolerance (0 to 100, API default 50) is not a size parameter; it sets how far a target on an oblique image may differ from the ideal pattern and still be accepted (Manual, Non-coded targets implementation, p. 112). We keep the default 50 because underwater frames are near-nadir and target contrast is high; raising it is expected to admit more false decodes on reef texture, lowering it to drop detections on the outermost frames where the bar is at the image edge. `filter_mask=False` because no image masks exist in this pipeline. Automation: called once per chunk by `apply_scale` with these values hard-coded in `scale_utils.py`; they are not exposed in the YAML.

#### Scale-bar reference accuracy: 0.001 m

`Scalebar.reference.accuracy` is the scale bar length accuracy (API, `Scalebar.Reference.accuracy`), and the manual describes it as the assumed accuracy of measured scale bar lengths, set in the Reference Settings dialog before running scale bar based optimization, or per item in the Accuracy column of the Reference pane (Manual, Reference and calibration, Scale bar based optimization, p. 118; Optimization, p. 116). Optimize Camera Alignment consults it when scale bars are checked for optimization. In this stage the bar is applied with `chunk.updateTransform()`, which updates the chunk transformation from reference data without re-running the camera optimization, so this stage stores the value for any later optimization without consuming it. 1 mm matches the print and mounting tolerance of the bars, and it is the same value the earlier scaling workflow used, so results stay comparable. Automation: the constant `SCALEBAR_ACCURACY` in `scale_utils.py` is written to every bar; change it there.

#### Scale decision: PASS versus MANUAL_NEEDED

`scale_utils.decide(bars_added, mean_error_m, threshold_m)` needs both halves of the evidence: at least **two** bars actually built, because one bar cannot corroborate itself, and a mean absolute residual strictly under the threshold. Everything else is MANUAL_NEEDED: no bars (targets missing, the scale stage switched off, `scale_bars` empty, or detection returned nothing), one bar only (a marker of the other pair was not detected, which the log records as a warning), or two bars whose mean residual reaches the threshold. MANUAL_NEEDED never halts the run: the DEM is still built into the psx (its resolution note is flagged "(unscaled units)"), the mesh is still decimated, smoothed, and textured, and the texture uses the fixed `unscaled_page_count` because mesh area in arbitrary units cannot size pages. Step 1 prints the boxed line `MANUAL SCALE NEEDED for <readable id>: <n> bar(s) found, error <e>`, appends the same sentence to the registry's `notes` cell, and lists the timepoint again under MANUAL SCALE at the manual gate. The operator then opens the chunk in the GUI, checks the targets in the Reference pane, fixes or re-places projections, and re-applies the bars (Manual, Scale bar based optimization, To add a scale bar between markers, p. 117). Automation: `step1.py` reads the returned status, writes it to `status.csv` and the registry, and branches the DEM units note and the texture page count on it. If `apply_scale` raises, `step1.py` logs the exception as a warning and the timepoint keeps MANUAL_NEEDED with the sentinel error.

#### Scale error report: metres, millimetres, and ppm

`status.csv` stores the mean absolute residual in metres to six decimals (`Scale Error (m)`) alongside `Scale Error (ppm)` and `Scale Bars`; the sentinel `999.000000` means no bar was measured. The registry stores the same reading as `scale_error_mm` (metres times 1000, two decimals) and `scale_error_ppm`, and `registry_scale_fields` leaves both blank when the value is the sentinel, so a non-measurement never sorts or charts as a 999,000 mm bar. Millimetres are what a diver understands; ppm (`error_m / bar_length_m x 1e6`, where the denominator is the mean declared bar length in `scale_bars`) carries across bar lengths and lets a 0.75 m bar result be compared with a 1 m bar or with the overall transect length (for example 1.34 mm on a 0.75 m bar is 1,787 ppm, which over a 10 m transect is 18 mm end to end). Automation: `mean_scale_bar_error` and `ppm` in `scale_utils.py`; no key to set.

#### `step1_products.texture_pixel_size`

The key sets the texel size, in metres, that the scaled mesh should carry. Metashape exposes the same idea as Pixel size (m) in the Build Texture dialog, calculated automatically but overridable (Manual, General workflow, Building model texture, Texture generation parameters, p. 57) and as `pixel_size` on `Chunk.buildUV` (API, "Texture resolution in meters"). We do not pass `pixel_size` to Metashape; instead we convert it to a page count ourselves (next entry) so that the unscaled fallback can use a fixed count and the atlas size is deterministic. 0.5 mm per texel is on the order of the ground sampling distance of an 8K frame at about 1 m altitude, so the texture neither oversamples the imagery nor throws away much detail. Raising it to 0.001 m halves the linear resolution and quarters the texel count. Automation: one of the sixteen parameters on the fallback form; set it on the form or with `--param texture_pixel_size=0.0005`, which the launcher writes to `processing.step1_products.texture_pixel_size`.

#### Texture page size: 8192 px

Texture size specifies the width and height of the texture atlas in pixels (Manual, Building model texture, Texture size, p. 57), and `texture_size` defaults to 8192 on both `Chunk.buildUV` and `Chunk.buildTexture` (API). We fix it at 8192 in `step1.py`; the v1.0.0 template carries no `texture_size` key. The manual notes that exporting a high-resolution texture to a single file can fail due to RAM limitations and that splitting across pages avoids this (Manual, Page count, p. 57); a 16384 page holds four times the texels of an 8192 page, and at 0.5 mm texels the larger page adds memory without adding detail. Automation: hard-coded in the `buildUV` and `buildTexture` calls.

#### Texture page count: `ceil(area / texel^2 / 8192^2)`

Page count sets the number of texture files the atlas is split across; multi-page atlases are supported in Generic mapping mode (and Keep UV), and Generic is the mode this workflow sets (`metashape.defaults.mapping_mode: GenericMapping`) (Manual, Building model texture, Page count and Mapping mode, p. 56 to 57; API, `Chunk.buildUV(page_count=...)`). We compute the count from `chunk.model.area()` (API, `Model.area`) in square metres at the requested texel size: one 8192 page at 0.5 mm covers 4.096 m by 4.096 m, or 16.8 m2, so a 10 by 1 m transect mesh with modest relief resolves to one page, and a wider or more rugose mesh grows to two or three pages without any operator input. Zero or negative area, or a failed `area()` call, yields one page. Automation: `scale_utils.compute_texture_pages` runs after decimation and smoothing, and the log prints the page count and the area it came from.

#### `step1_products.unscaled_page_count`

When the scale decision is not PASS the mesh area is in chunk units and the formula above is meaningless, so the workflow uses this fixed count. Four 8192 pages give 268 megatexels, which for a typical transect is above the scaled result (one page) and keeps the unscaled texture from being coarser than the scaled one would have been; the operator can rebuild the texture after manual scaling if they want the exact count. Range is any positive integer; 1 to 8 is practical. Automation: read by `compute_texture_pages` only on the fallback branch; edit it in the YAML directly, because it is not on the launcher form.

#### `metashape.defaults.blending_mode`: `MosaicBlending`

Mosaic is a two-step blend: the low-frequency component is a weighted average across overlapping images to avoid seamlines, while the high-frequency component that carries picture detail is taken from a single image, the one with good resolution for the area whose view is almost along the surface normal (Manual, Building model texture, Blending mode, p. 56 to 57). Average uses a weighted average of all pixels, and Max Intensity or Min Intensity select the image with the brightest or darkest corresponding pixel. For reef imagery, where the point is to read individual corallites and colony margins, Mosaic keeps the sharpest frame's detail and hides the exposure drift between frames. Mosaic is the API default (`Chunk.buildTexture(blending_mode=MosaicBlending)`). Automation: the YAML string is resolved with `getattr(Metashape, ...)` and passed straight through.

#### `metashape.defaults.fill_holes`: `true`

Hole filling is on by default in Metashape because it helps avoid a salt-and-pepper effect on complicated surfaces with numerous tiny parts shading other parts of the model (Manual, Building model texture, Enable hole filling, p. 57). Branching corals are exactly that case: texels on the underside of branches are seen by no camera and would otherwise render as gaps. The API default is `fill_holes=True` (`Chunk.buildTexture`). Automation: passed through from the YAML; leave it on unless you are diagnosing coverage gaps and want the unfilled texels visible.

#### `metashape.defaults.ghosting_filter`: `true`

The ghosting filter is meant for scenes with thin structures or moving objects that failed to reconstruct as part of the polygonal model, which otherwise produce a ghosting effect in the texture (Manual, Building model texture, Enable ghosting filter, p. 57). Fish, drifting particulate, and swaying gorgonian tips are all in that class, so we keep it on. The API default is `ghosting_filter=True` (`Chunk.buildTexture`). Because it discounts image content that does not agree with the mesh, it may soften genuine thin features such as branch tips that the mesh only partly captured; if a transect has none of the moving-object problem and you want the last bit of sharpness on thin branches, set it `false` and compare. Automation: passed through from the YAML.

#### `metashape.defaults.enable_texture_gpu`: `false`

Metashape blends textures on the GPU through Vulkan on Linux and Windows for frame and fisheye cameras on supported NVIDIA and AMD hardware and driver versions (Manual, Installation and Activation, GPU recommendations, p. 1 to 2). With this key `false`, the workflow saves `Metashape.app.gpu_mask` and `Metashape.app.cpu_enable`, sets `gpu_mask = 0` and `cpu_enable = True` immediately before `buildTexture`, and restores both afterwards (API, `Application.gpu_mask`, a device bit mask; `Application.cpu_enable`). Every other GPU-capable stage keeps whatever `use_gpu` set up. CPU blending is the conservative default because GPU texture blending has a documented history of driver-version sensitivity; it costs extra minutes per transect on a one-page atlas and does not depend on the installed driver. To re-enable GPU blending, set this key `true`, and only after a canary test on one transect with the current driver: confirm the texture builds, that `chunk.model.textures` is non-empty (the code raises if it is empty), and that the page looks the same as the CPU result before switching a batch over. Automation: read by `step1.py` at texture time; no other stage consults it.

### Disk failsafe

| Key | Default | Comment in `analysis_params.yaml` | Range | What it changes |
|---|---|---|---|---|
| `processing.min_free_disk_gb` | 200 | minimum free GiB on the working volume before extraction and before the build; 0 disables | number, 0 or more | Whether the run pauses for room before a timepoint's frame extraction or Metashape build when the volume holding the processing folder has less free space than this. |

**`processing.min_free_disk_gb`.** Before each timepoint's frame extraction, and again before its Metashape build, Voyager 1 measures free space on the volume the processing folder lives on, and under this floor it pauses for room instead of starting that piece of work (When a disk fills, below). `run_phase1.py` reads the floor before step 0 and before step 1 of each timepoint (`src/run_phase1.py` lines 808 to 898); step 0 reads it again before each timepoint it extracts, and step 1 before each timepoint it builds (`src/step0.py` lines 128 to 156, `src/step1.py` lines 1030 to 1089), because each step works every timepoint of a processing folder in one call. The check never waits, never prompts, and never interrupts a stage already in flight; the worst it does is stop the next expensive thing from starting on a drive that could not hold its output. The floor is counted in GiB (1024 cubed bytes), and the console and the pause sentence say GiB: 200 GiB is 214.7 GB, so it sits 14.7 GB above the driver's own floor of 200 GB (decimal). 200 GiB is sized to the module's own appetite: a 1000-frame timepoint writes about 212 GB of frames, and a two-chunk psx weighs 19 to 20 GB with depth maps deleted. This check is only a failsafe. The driver (`vicarius/modules/driver`) is the primary mechanism for keeping the working volume clear during a driver-orchestrated batch: it deletes each staged video once its frames are out and the archive still holds the source, and deletes a turn's processing folders only once their NAS deposit has passed byte-level verification. A Voyager 1 batch started from the atlas runs under the driver; a Voyager 1 run started outside a driver batch gets no such cleanup at all, so this floor is the backstop either way. Set `0` to disable it entirely. The floor is separate from the temp-volume check (`STEP1_MIN_TEMP_FREE_GB`, 50 GiB on `TMPDIR`): that check guards the volume Metashape spills its pyramids to, and this floor guards the volume where the project grows.

**When a disk fills.** A disk can fill in the middle of a build, between two readings of the floor. Voyager 1 tells a write that failed for want of room apart from every other failure: Python's `No space left on device` (errno 28) or `Disk quota exceeded`, ffmpeg's `No space left on device` (it exits 228), and Metashape's own error, which carries the same words ([src/room.py](src/room.py)). On such a failure, and on any failure of a build while the processing disk is under its floor, the run pauses for room: it prints one sentence, writes it to the log, appends it to the time point's registry notes, and exits 42, the pause the driver reads and Resume carries on. The sentence names the folder and the bytes free, for example `Voyager 1 paused for room in the build of MRS_T1_2024ann: a write failed for want of room ([Errno 28] No space left on device); <processing folder> has 0 bytes free (0.0 GiB); make room on that disk, then press Resume.` The time point is not marked failed. Step 1 saves nothing on the way out, so the project keeps every chunk it held at its last save; the frames already written stay; no later time point starts. Before each save step 1 asks for 20 GiB free on the project's disk (or the floor, when that is lower) and pauses unsaved without it, because a Metashape save rewrites the project. `status.csv` is written whole or not at all: a new copy, then one rename. A temporary volume short of 50 GiB when step 1 starts is a pause for room too. Once room is made, Resume carries on: step 0 extracts the paused time point again from its first frame, writing over the frames the paused run left, and step 1 builds the paused time point again, then the ones after it.

## Outputs and data-dictionary entries

`module.yaml` declares two outputs, each with a data-dictionary dataset and an EML sidecar:

| Output dataset | Path template | Descriptor | What it is |
|---|---|---|---|
| `3D_phase_1_psx` | `${project_dir}/{SITE}_{TRANSECT}_{FIRST_YEAR}_{LAST_YEAR}.psx` | [3D_phase_1_psx](../../../_METADATA/dictionary/datasets/3D_phase_1_psx.yaml) | The site and transect's Metashape project bundle, one chunk per timepoint, each chunk carrying aligned cameras, tie points, an elevation model, one delivery mesh, and its texture. The sibling `.files` directory holds the data. |
| `3D_phase_1_step1_reports` | `${project_dir}/reports/{READABLE_ID}_step1.pdf` | [3D_phase_1_step1_reports](../../../_METADATA/dictionary/datasets/3D_phase_1_step1_reports.yaml) | Metashape's own processing report for that chunk, exported with `chunk.exportReport`. |

The module also writes two records, which `module.yaml` leaves undeclared because they are not products: `frames/{readable id}/` (16-bit TIFF frames, roughly 212 MB each at 8192 x 4320, so about 212 GB per 1000-frame timepoint) and `status.csv`. The registry snapshot at `vicarius/_METADATA/3d/snapshots/{readable_id}/` holds the params file as used, the report PDF, and a `snapshot.yaml` with the run's numbers plus a file inventory of the whole processing folder, so the atlas can show a timepoint after its folder has been synced away.

The module-central artifact log `vicarius/modules/3D_phase_1/manifest.csv` gains one append-only row per artifact event (`frames created`, `dem created`, `report created`, `psx updated`, `psx renamed`), each with timestamp, module version, project, model id, path, and details.

## `status.csv` columns

One row per timepoint, written by `config.initialize_tracking` and `config.update_tracking`. Identity comes first: column 1 is `original_videos` and column 2 is `readable_id`, both written before any frame is extracted. The full header, in order:

    1  original_videos                 12 Step 0 end time                23 Report file
    2  readable_id                     13 Step 0 processing time (s)     24 Step 1 error time
    3  Model ID                        14 Frames directory               25 Step 2 complete
    4  Status                          15 Step 0 error time              26 Step 2 site
    5  Step 0 complete                 16 Step 1 complete                27 Step 2 consolidation time
    6  Video Length (s)                17 Step 1 start time              28 Step 3 complete
    7  Total Video Frames              18 Step 1 end time                29 Step 3 scale method
    8  Frames Extracted                19 Step 1 processing time (s)     30 Step 3 scale applied
    9  Video Source                    20 Aligned cameras                31 Step 3 ortho exported
    10 Extraction Timestamp            21 Total cameras                  32 Step 3 model exported
    11 Step 0 start time               22 PSX file                       33 Step 3 processing time

    34 Step 4 complete                 38 Step 4 processing time         42 Scale Bars
    35 Step 4 web published            39 Scale                          43 Cameras Removed
    36 Sketchfab URL                   40 Scale Error (m)                44 Notes
    37 Step 4 high-res exported        41 Scale Error (ppm)

`Model ID` repeats the readable id and is what the row is looked up by. Columns 25 to 38 are the inherited step 2 to step 4 shape and stay blank in this module. The module appends to `Notes` (`status_note`) and never replaces it, capping the cell at 500 characters, so recording a failure does not erase what an earlier step wrote there.

## How to run it

Launch through VICARIUS. Do not call `step0.py` or `step1.py` directly.

### From the UI

1. From the VICARIUS desktop (`http://127.0.0.1:5090`; see [`vicarius/_DOCS/QUICKSTART.md`](../../../_DOCS/QUICKSTART.md) to open it for the first time), click the "VOYAGER 1" tile in the module launcher. `module.yaml` sets `ui.style: voyager1`, so the tile opens the Voyager 1 setup window at `/voyager1`, with the atlas matrix embedded, in place of a generic parameter form.
2. That window has no field literally labelled "tcrmp": a "Run type" control chooses a TCRMP registry run or a non-TCRMP folder run. For a TCRMP run, drag a selection rectangle over the matrix, or type a count into "Transects to reconstruct", instead of typing into `ids`, `site`, `transect`, or `force`; the window also asks for a run purpose and one "Analysis parameters" choice (a published version, an imported file, or the full editor) in place of eight separate parameter fields.
3. The generic runner form stays reachable for one release at `/modules/3D_phase_1?form=1` (a fallback the tile does not open); it ignores `module.yaml`'s `hidden: true` and so shows every parameter, including the ones not meant for direct use. Steps 4 to 6 below describe that form. It offers only "Run in terminal", because `module.yaml` sets `ui.run_mode: terminal`, so a multi-hour Metashape run is never tied to a browser tab.
4. On the fallback form, for a TCRMP run leave both directory fields blank; they are labelled "(non-TCRMP mode only)" for that reason. Fill in the run purpose, then set the parameters you want. To scope the run, put readable ids in `ids`, or a code in `site` and `transect`. To reprocess a finished timepoint, tick `force`.
5. For a non-TCRMP run on the fallback form, untick `tcrmp`, then fill "Video or frame source directory" and "Project workspace directory".
6. Click "Run in terminal". The runner assembles the command from `cli.flag_map` so the script never prompts. Pause and Resume are available (`ui.supports_pause: true`): Pause finishes the current timepoint, saves, releases the GPU and the project lock, and exits with code 42, which the runner records as paused; Resume relaunches, and the idempotent steps skip what is done.

The argv the runner builds, in `flag_map` order:

    python3 src/run_phase1.py [--input <in>] [--project <out>] --purpose "<purpose>" \
      --yes --skip-vim [--tcrmp | --no-tcrmp] [--ids <a,b>] [--site <S>] \
      [--transect <T#>] [--force] [--run-id <id>] [--params-version <ref>] \
      [--params-file <path>]

`--run-id`, `--params-version` and `--params-file` are the run identity flags the Voyager 1 setup window sends (module.yaml `cli.flag_map` keys `run_id_flag`, `params_version_flag` and `params_file_flag`). `--run-id` is the run id the setup window minted (for example `TCRMP_3sep26_LO_MRS3_23ann-25pbl`; letters, digits and `_ . + -`, at most 128 characters) and `--params-version` is the voyagerparams reference the parameters came from (for example `v1.2.0`, `branches/<slug>/v1.2.0` or `custom/<run id>`). Both are recorded for every selected registry row as `voyager1` facts (`run_id`, `params_version`) in the registry sidecar `vicarius/_METADATA/3d/row_facts.csv` the moment the processing folder is prepared, before step 0 runs, so the atlas drop-down can name the run and link its parameter version. `--params-file` names a YAML file (it must exist, be UTF-8 under 16 MB, and hold a top-level `processing:` mapping) that seeds a NEW processing folder's `analysis_params.yaml` in place of this module's template; a folder that already has the file keeps it and the run prints that the seed was ignored for that folder. `--param` overrides apply after the seed either way. The parser refuses a bad value for any of the three (exit code 2, the reason on stderr) before Metashape is even looked for.

Step 0 and step 1 add their own `voyager1` facts to the same sidecar: while frames are being extracted the row's `console_log` cell points at the step 0 log (`console/step0_<TS>.log`) so the atlas can tail it, and a finished extraction records `step0_started`, `step0_finished` (both ISO with the -04:00 offset), `step0_seconds`, `frames_extracted` and `console_log_step0`; a finished reconstruction records `step1_report` (the PDF under `reports/`) and `console_log_step1`, both as links. Outside TCRMP mode, neither step writes these facts.

`--input` and `--project` are emitted only when the corresponding field is non-empty. When `--project` is empty (the TCRMP case) the runner also appends one `--param <analysis_path>=<value>` per parameter that carries an `analysis_path` and has a value, after the flags above; `param_flag: "--param"` in `cli.flag_map` turns that on. `tcrmp` is a boolean with both a `tcrmp_flag` and a `tcrmp_off_flag`, so it always emits one of `--tcrmp` or `--no-tcrmp`. `force` has no off flag; unticked, it emits nothing. `ids`, `site`, and `transect` emit nothing when blank. `--yes` skips the summary confirmation and `--skip-vim` skips the editor step. Every prompt in `run_phase1.py` (the purpose question, the summary confirmation, the vim edit step, the Metashape path, and the non-TCRMP input/project fallback) also checks `sys.stdin.isatty()` and falls back to a default or a clear error instead of calling `input()` whenever stdin is not a terminal, which it never is for a UI-launched run. As a result, no code path launched from the UI ever waits on a console prompt, even if a flag such as `--purpose` were missing.

Sixteen parameters appear on the form. The nine that carry an `analysis_path` (`tcrmp`, `frames_per_transect`, `max_chunks_per_psx`, `use_gpu`, `min_free_disk_gb`, `scale_error_threshold`, `decimation_factor`, `smooth_strength`, `texture_pixel_size`) reach the project's `analysis_params.yaml` (`ui.params_writethrough: true`), by one of two routes depending on whether the project directory exists at launch:

- **Non-TCRMP run** (both directory fields filled). The runner writes the values straight into `<project>/analysis_params.yaml` before the script starts, seeding the file from this module's template when the project is new.
- **TCRMP run** (both directory fields blank). No project directory exists yet: each timepoint's processing folder is minted mid-run from the template, beside its own video's folder. The runner therefore appends one `--param <analysis_path>=<value>` per parameter to the command line instead (the flag it uses is `cli.flag_map.param_flag`, which is how a module tells the runner its script accepts one), and `run_phase1.py` applies each one into the folder's `analysis_params.yaml` immediately after preparing it, before step 0 reads anything. The write is section aware (`set_yaml_path`), so `processing.step1_products.smooth_strength` and `processing.metashape.defaults.smooth_strength` are different keys, and every comment and every other key in the file survives.

The other seven (`force`, `ids`, `site`, `transect`, `run_id`, `params_version`, `params_file`) are launch-time selection or run-identity values and reach the script as flags, not through `analysis_params.yaml`.

### When a build says it is waiting

A Voyager 1 build runs on both graphics cards (Both cards, always; `src/run_phase1.py` lines 3219 to 3243). The card check no longer refuses a build: a mask outside the run's grant logs one warning line and the build goes on (`src/step1.py` lines 1429 to 1430).

Before it starts, the run waits only where the right of way asks a VOYAGER run to wait: while another VOYAGER run holds a card, or while a manual edit window holds a card and the machine is short of memory. Beside a manual edit window the run waits until the window closes, or until each card the window holds has 24,000 MB free, the machine has 160 GB of memory available and memory pressure is at or under 5.0, the figures of `/mnt/rip/vicarius_drive/vicarius/_METADATA/gpu_ladder.yaml` (lines 14 to 16; the keys are named in `src/both_cards.py` lines 73 to 75). It never waits for VEGA or for anything lower on the ladder (`src/both_cards.py` line 64).

Each wait line is written to the job's log as it happens, so a wait of a day shows there (`src/run_phase1.py` lines 3242 to 3243). The run looks again every 60 seconds and writes one line when the wait starts, one when what it waits for changes, one every 30 minutes and one when it ends (`src/both_cards.py` lines 47 and 49).

A student does nothing when a build says it is waiting: it starts by itself when the cards and the memory allow. Starting it again is not needed.

### From the CLI

For a TCRMP run, call the script directly, because `vicarius run` requires `--input` and `--output` and the registry path needs neither:

    cd /mnt/rip/vicarius_drive/vicarius/modules/3D_phase_1/github_repo
    python3 src/run_phase1.py --ids MRS_T1_2023ann \
      --purpose "MRS T1 2023 annual, first reconstruction" --yes --skip-vim

    python3 src/run_phase1.py --site MRS --transect T1 \
      --purpose "MRS T1 backfill" --yes --skip-vim

    python3 src/run_phase1.py --purpose "every pending timepoint" --yes --skip-vim

Add `--param` (repeatable) to change a parameter for this run without editing the template: `--param processing.frames_per_transect=300 --param processing.step1_products.decimation_factor=20`. The path is the dotted key in `analysis_params.yaml`, matched section by section, and the value is written into each processing folder's copy of the file before step 0 reads it.

For a non-TCRMP run, the launcher route works because both directories are real:

    vicarius run 3D_phase_1 \
      --input  /path/to/videos \
      --output /path/to/workspace \
      --purpose "rig calibration footage" \
      --param  tcrmp=false \
      --param  frames_per_transect=100

`vicarius run` forwards each repeatable `--param key=value` into the project's `analysis_params.yaml`, and forwards the module's `cli.flag_map` flags exactly as the UI does. `--param tcrmp=false` is required for the non-TCRMP path, as above; leaving it out processes the run in TCRMP registry mode instead. Calling the script directly with `--no-tcrmp --input ... --project ...` is the other way to reach the same path.

Every flag is optional in a bare shell: `python3 src/run_phase1.py` with no arguments, run at an actual terminal, runs in TCRMP mode over every pending timepoint, prompts for the purpose, opens `analysis_params.yaml` in vim, and asks for confirmation before starting. Run the same bare command with stdin not a terminal (piped, redirected from `/dev/null`, or any other non-interactive invocation) and it uses the default purpose, skips the vim step, and aborts at the summary confirmation instead of blocking, because none of those three prompts can be answered without a keyboard; nothing calls `input()`. Pass `--yes` at an actual terminal instead and the run uses the default purpose (unless `--purpose` is also given) and proceeds straight past the summary confirmation without prompting; `--yes` does not touch the vim step on its own, so add `--skip-vim` too, exactly as the hands-free examples above do, or the run still opens `analysis_params.yaml` in vim at a real terminal.

## What is saved automatically

- Frames: step 0 writes each time point's frames into `frames/<short id>/` in the processing folder and a frame record beside them (The frame record); a time point whose frames are out is not extracted again (Starting a new run and resuming one).
- The Metashape project (`.psx` and its `.files` bundle) is saved by step 1, then reopened and checked for the time point's chunk before the time point counts as built; a failed check writes `Step 1 save verification failed` into `status.csv` (`src/step1.py` line 2209).
- `status.csv` rows, the registry row (stage, `step1_status`, sizes, `psx_file`) and one `results/<short id>.json` per time point, written in one rename each (The result of each time point).
- The heartbeat `console/<short id>.heartbeat.json`, replaced by one rename and never written more often than once a minute (`src/heartbeat.py` lines 91 and 521).
- A build's console logs under `console/`, one PDF report per time point under `reports/`, and the snapshot the registry keeps (Verify success, under Resume from cold).
- `analysis_params.yaml` is copied into the processing folder the first time the folder is made and never overwritten after that (Alignment, opening paragraph).
- A run record `inprocess/run_<YYYYMMDD_HHMMSS>/project.json` with a `code` block (Release history and compatibility, v1.2.0).

## What happens when the window closes

Closing the Voyager 1 window, the ATLAS window or the browser stops nothing. A run started by the desktop or by the driver is its own process that holds `<processing folder>/.processing.lock` while it works; the lock is the operating system's, so it is released the moment the process dies and never by a window (`src/run_phase1.py` lines 748 to 764; `src/step1.py` lines 1090 to 1097). A build that is cut off (a power cut, a crash) leaves the registry row at its last stage with `step1_status` still `running`; ATLAS badges it interrupted, and starting the same selection again carries each transect on from its last saved step (Gotchas and troubleshooting).

## How to recover

| Situation | What to do |
|---|---|
| A run paused (exit code 42) | Start the same selection again. Step 0 skips a time point whose `Step 0 complete` is True and step 1 skips one whose `Step 1 complete` is True (`src/run_phase1.py` line 155; Verify success). |
| A run paused for room (its last line starts `Voyager 1 paused for room`) | Make room on the disk the sentence names, then press Resume; nothing was marked failed, and every finished time point is kept (When a disk fills, under Disk failsafe). |
| A hard-killed run | Start the same selection again; no `--force` is needed (Gotchas and troubleshooting). |
| A time point reads `failed` but its project is good | Rerun that time point with `--force` (Gotchas and troubleshooting). |
| A finished time point must be built again | Rewind it in the Atlas control panel, or rebuild it from a chosen stage on the edit bench (Rebuilding one timepoint on the edit bench). The Voyager 1 window never sends `force` (Starting a new run and resuming one). |
| A time point is missing from a deposited project | Add it to that project through a continuation (Adding a missing time point to a deposited project). |
| A second run is refused because the folder is locked | Wait for the first to end; remove `.processing.lock` only when no run is active (Gotchas and troubleshooting). |
| The run prints a line starting `GPU: ` and then goes quiet | It is waiting for another VOYAGER run or for a manual edit window short of memory; it starts by itself, so do nothing (When a build says it is waiting, under How to run it). |

## How to recognize usable output

The run succeeded when the terminal printed `STEP 1 COMPLETE - MANUAL EDIT GATE` and `PHASE 1 COMPLETE - MANUAL STEP REQUIRED` and the process exited 0; every time point row of `status.csv` reads `Step 1 complete` True; the folder holds one range-named `.psx`, a `reports/<short id>_step1.pdf` per time point and a `console/step1_*.log`; and the registry shows `step1_status` complete, `stage` done and `manual_edit_status` awaiting with a `psx_file` that exists. These five checks are written out under Verify success in Resume from cold (`src/step1.py` line 2636; `src/run_phase1.py` line 1293). A time point's own file `results/<short id>.json` says `built`, `refused` or `failed` and why (The result of each time point). The heartbeat's reader names a live build `running`, `slow`, `stalled`, `ended` or `finished` (The heartbeat of a build). Phase 1 is complete only after the manual gate (Manual gate).

## How it works inside

Each launch runs these stages in order. The stage name in brackets is what the module writes into the registry's `stage` column and what the atlas shows.

1. **GPU right of way.** Before Metashape is even looked for, the script asks VICARIUS (port 5090) whether VOYAGER 1 may touch a card right now (`gpu_claim.check`, `src/gpu_claim.py`), unless it can skip that step. Both "Run in terminal" and `vicarius run` launch through the same runner, which makes its own claim before spawning the script; when that claim comes back `granted`, the runner passes it down and the script skips asking again. On any other decision, `unregistered` included, the script still checks for itself, and a bare shell invocation of `run_phase1.py`, with no runner claim behind it, always checks. The check carries the script's own pid, so a claim this run already holds is left out of its own decision instead of counting as a competing holder. `granted` or `unregistered` (port 5090 unreachable) let the run continue; `unregistered` proceeds anyway and shows as an unclaimed holder in the GPU monitor once the desktop UI answers again. A `granted` answer names the cards the GPU traffic matrix allows for VOYAGER 1 (`device`) and the environment that pins a process to them (`CUDA_VISIBLE_DEVICES` and `CUDA_DEVICE_ORDER`, the only two keys the script applies). When no launcher has pinned a card already, the script merges that environment into its own, and the next step removes the card pin again (`_see_every_card`, `src/run_phase1.py`), so the Metashape launch and ffmpeg's CUDA decoding see every card. When the matrix allows VOYAGER 1 on fewer than every card, the answer also carries a one-sentence notice from the GPU traffic registry; the script prints it once on its own stdout line and records it in the notes of the run's `process_start` event. Any other decision (`refused`, `needs_pin`, `wait`) prints the reason to stderr and exits 1 before Metashape is touched; `wait` means a manual edit window holds the memory, and the script does not retry on its own.
2. **Detect Metashape.** `METASHAPE_PATH`, then `/home/bizon/applications/metashape-pro_2_2_2_amd64/metashape-pro/metashape`, then `metashape` on `PATH`, then, only at an interactive terminal and without `--yes`, a prompt for the path by hand; under `--yes` or a non-interactive stdin it raises `Metashape Pro not found` instead. The script downloads and installs nothing.
3. **Select rows** from the registry (TCRMP) or read the input folder (non-TCRMP), and print what was selected and what was skipped, with the reason.
4. **Open a VICARIUS run** under `vicarius/modules/3D_phase_1/inprocess/run_{YYYYMMDD_HHMMSS}/`, with each processing folder symlinked into its `outputs/`, and log a `process_start` event. The run's `analysis_params.yaml` names the code that made it twice: the `version` block (`git_commit_hash`, `git_commit_short`, `git_branch`, `git_remote_url`, `git_tag`, `is_clean`) and a `code` block (`repository` without credentials, `branch`, the full `commit`, `dirty`, `module_version`). `dirty` is true when a tracked file carries an uncommitted change; `is_clean` is also false for any untracked file beside the code.
5. Then, per timepoint:
6. **Prepare the processing folder** `[starting]`. Find or create the site and transect's folder beside the video's folder (a sibling of it, never inside it), create `console/`, `frames/`, `reports/`, copy `analysis_params.yaml` if absent, set `processing.tcrmp: true` in it, build the `.venv` if the folder does not have one yet, write `processing_folder`, `processing_location`, and `console_log` to the registry, with `processing_location_verified` stamped when the row names this folder or no folder yet, and write the identity row into `status.csv`. Identity is on record before anything else runs.
7. **Step 0, frame extraction** `[extracting]`. For every registry row whose `processing_location` is this folder and whose `Step 0 complete` is not `True`: write identity and the stage, probe the video with ffprobe, extract `frames_per_transect` frames at `frames_per_transect / duration` fps as uncompressed 16-bit `rgb48le` TIFFs into `frames/{readable id}/` named after the source video, then write the timings, the frame count, and the video's size, duration, and container/codec facts back to `status.csv` and the registry.
8. **Step 1 preflight.** Pause for room when `TMPDIR` (or `/tmp`) has less than 50 GiB free (`STEP1_MIN_TEMP_FREE_GB`, checked by `step1.py`), or when the processing folder's volume is under the `processing.min_free_disk_gb` floor (default 200 GiB, 0 disables; read before each timepoint's frame extraction and again before each timepoint's build; When a disk fills, under Disk failsafe). Then take an exclusive `flock` on `.processing.lock` stamped with pid, step, host, and start time. The lock refuses a second step against the same folder and prints the holder. `run_phase1.py` holds this same lock from the moment the processing folder exists, through frame extraction, releasing it just before the build launches, so the whole run reads as live with no gap during extraction. While the lock is held the run counts as live: the atlas blocks edits and renames on the row, and a hard kill releases the lock so the row reads as interrupted instead.
9. **Resolve the psx** for this timepoint (registry-preferred, then newest range-named, then a new single-year bundle), open or create the document, save the still-empty document so project storage exists for the DEM, and drop any stale chunk already carrying this label.
10. **Add photos and match** `[matching]`. `addPhotos` on the frame list, then `matchPhotos` at `downscale 1`, 40,000 keypoints, no tie point limit, no preselection, stationary points filtered.
11. **Align** `[aligning]`. `alignCameras` with adaptive fitting off, then the gap fill, round after round, over any enabled camera that still has no transform (at most `gap_fill.max_rounds`, default 3, with a rematch in the first round by default, each round stopped at `gap_fill.round_time_limit_minutes`, default 90), then `resetRegion`.
12. **Clean tie points** `[filtering]`. The capped iterative selection: ReconstructionUncertainty at 15 capped at 50 percent of the cloud, then ProjectionAccuracy at 5 capped at 50 percent, then ReprojectionError at 0.5 capped at 10 percent. Each threshold widens by 1.25 until the selection fits under its cap (at most 12 probes), and `optimizeCameras` runs over the fixed calibration set after each criterion.
13. **Rotate the region** to the bounding box, preserving the current scale.
14. **Depth maps** `[depth_maps]`. Ultra High (`downscale 1`), Mild filtering, 16 neighbours, `reuse_depth=False`, `subdivide_task=True`.
15. **Mesh** `[mesh]`. `buildModel` from the depth maps, Arbitrary surface, HighFaceCount, Enabled interpolation. A chunk that comes back with no model raises, and the timepoint fails without advancing. Then `removeComponents(99)` clears floating specks.
16. **Scale** `[scaling]`. Detect `CircularTarget20bit` targets, remove markers not named in `scale_bars`, prune each marker's worst projections, build the two 0.75 m bars, `updateTransform`, and compare the mean absolute bar residual against 0.009 m. See the if/then below.
17. **DEM** `[dem]`. `buildDem` from the still-present depth maps at native resolution, kept inside the psx. The module exports no raster.
18. **Delete depth maps** `[delete_depth_maps]`, once the DEM exists.
19. **Delivery mesh** `[decimating]`. Decimate to full faces divided by 10 with `replace_asset=True`, smooth at strength 4 with borders fixed, then remove any mesh asset that is not the active one so the chunk holds exactly one mesh.
20. **Texture** `[texturing]`. Compute the page count from mesh area at 0.5 mm per texel (or use the fixed fallback), `buildUV` and `buildTexture` at 8192 with the GPU freed for the blend. A chunk that comes back with no texture raises.
21. **Report** `[report]`. `chunk.exportReport` to `reports/{readable_id}_step1.pdf`.
22. **Save** `[saving]` and **verify** `[verifying]`. Save the document, then reopen the bundle in a throwaway read-only document and confirm the chunk exists with a model and at least one texture. Only then does `Step 1 complete` flip to `True`. A verification that fails leaves the row at `False` with the reason in `Notes` and marks the registry row failed.
23. **Finalize.** Final save, read the chunk labels and years, release every reference to the document, rename the bundle to its new year range, update every `PSX file` and `psx_file` cell that moved, then write the run's numbers to the registry `[done]`: `step1_status=complete`, timings, tie points, full and delivery face counts, texture pages, DEM mm per pixel, scale status and error in mm and ppm, bar count, `params_summary`, processing folder size in GB, `manual_edit_status=awaiting`, and a snapshot. A failure anywhere in finalization is recorded against the timepoint `[failed]` and does not take the run down, because the reconstruction is already saved and verified on disk.
24. **Completeness sweep.** Walk `status.csv` once more and re-verify every row claiming `Step 1 complete`; any row that no longer verifies on disk is reset to needs-rerun with a note.
25. **Manual gate.** Print the checklist and exit 0.

The stage values the registry ever holds are, in order: `starting`, `extracting`, then the thirteen step 1 stages `matching`, `aligning`, `filtering`, `depth_maps`, `mesh`, `scaling`, `dem`, `delete_depth_maps`, `decimating`, `texturing`, `report`, `saving`, `verifying`, and finally `done` or `failed`. Each write also stamps `step` and `stage_started`, and the atlas's elapsed clock counts from `stage_started`.

## Scale: if, then, and the fallback

`scale_utils.apply_scale` returns `(status, mean_abs_error_m, bars_added)` and never raises out of step 1; an exception inside it is logged as a warning and the timepoint keeps the failed-scale branch.

| If | Then |
|---|---|
| Two or more bars built and the mean absolute bar residual is strictly under `scale_error_threshold` (0.009 m) | `PASS`. The chunk is in metres. The DEM resolution is reported in real units. The texture page count is computed from mesh area at `texture_pixel_size`. The registry gets `scale_status=PASS`, `scale_error_mm`, `scale_error_ppm`, and `scale_bars`. |
| One bar built, or two bars whose mean residual reaches the threshold | `MANUAL_NEEDED` with the measured numbers recorded in mm and ppm. |
| No bars built: targets absent, detection returned nothing, `scale_bars` empty, `has_coded_scales` false, or `scale_in_step1` false | `MANUAL_NEEDED` with the sentinel error 999.0. `status.csv` keeps `999.000000` so the operator can see what the pass returned; the registry's `scale_error_mm` and `scale_error_ppm` are left blank so a non-measurement never charts as a real reading. |

In every `MANUAL_NEEDED` case the run continues to completion. Three things change:

1. **Texture falls back to a fixed page count.** Mesh area in arbitrary chunk units cannot size an atlas, so `compute_texture_pages` returns `unscaled_page_count` (4 pages of 8192) instead of the computed value. Four pages is above what a typical scaled transect resolves to, so the unscaled texture is never coarser than the scaled one would have been.
2. **The DEM is built anyway**, in local units, and its resolution line is flagged `(unscaled units)` in the log and in the `status.csv` `Notes` cell.
3. **The timepoint is announced twice.** Step 1 prints a boxed `MANUAL SCALE NEEDED` line at the moment of the decision and appends the same sentence to the registry's `notes` column, and the manual gate lists it again under MANUAL SCALE with the bar count and the error in metres. The atlas surfaces it from `scale_status`.

Scale never stops a run and never blocks the next timepoint.

## Manual gate

Step 1 ends by writing `manual_edit_status = awaiting` to every timepoint it completed and printing two blocks. The first, from `print_manual_gate` in `step1.py`, is the per-timepoint summary:

    ======================================================================
     STEP 1 COMPLETE - MANUAL EDIT GATE
    ======================================================================
      Folder: /path/to/MRS_T1_3D
        MRS_T1_2023ann
          psx:   MRS_T1_2023_2023.psx
          scale: PASS (2 bar(s), 1787 ppm)

      MANUAL SCALE:
        MRS_T1_2024ann: 0 bar(s), error 999.000 m
    ======================================================================

The second, printed by `print_manual_instructions` in `run_phase1.py`, is the checklist. The script reads its text from `manual_edit_checklist.yaml` at the clone root, and that one file also feeds the checklist popout in the `manual_edit` module (`vicarius/modules/manual_edit`), so the two surfaces stay in one wording, and a step's `id` is stable because a manual edit job stores its ticks by step id. For each chunk in the psx:

**Straightening and cropping (always required)**

1. Load the textured model.
2. Auto-adjust brightness and contrast on an image to improve the texture.
3. Switch to the rotate model view.
4. Rotate the model so it aligns horizontally at the top of the view.
5. Use Model > Region > Rotate Region to View to set the alignment.
6. Resize the region to crop to the model area, using the top XY and side views.
7. Use the rectangular crop tool to crop within the region bounds.

**Scaling check**

1. Confirm the coded targets are visible and correctly positioned.
2. Confirm two scale bars' worth of targets are clearly visible. If the timepoint came back `MANUAL_NEEDED`, place or repair the bars by hand now and re-apply the scale.

**Finish**

1. Save the project and quit Metashape.

The atlas shows every awaiting timepoint under "Ready for manual editing" with a one-click copy of the folder path. The manual edit module (`vicarius/modules/manual_edit`) clears the notice once the operator's straightened and cropped psx is uploaded and verified: it flips `manual_edit_status` to `done` and records the edit time. VOYAGER 2 (`3D_phase2`) never writes that registry cell.

## Rebuilding one timepoint on the edit bench

When a build leaves one timepoint of a transect badly built, an admin repairs it on the edit bench (module `manual_edit`, step Rebuild a timepoint) without touching the other timepoints. The photo alignment is done by hand in Metashape. Everything after alignment is run by this module's own code, so the rebuilt timepoint is built the way its neighbours were. The driver (`vicarius/modules/driver`, port 5093) starts the job as a bench rebuild; a person never runs these scripts by hand. Design: [`2026-11-12-rebuild-a-timepoint-design.md`](/mnt/rip/vicarius_drive/docs/superpowers/specs/2026-11-12-rebuild-a-timepoint-design.md).

- **`src/step1.py`, `run_post_alignment_stages`.** The stages after the photo alignment (reset the region, filter the tie points, rotate the coordinate system, depth maps, mesh, scale, elevation model, clear the depth maps, decimate and smooth, texture) are one function. `process_transect` calls it with the defaults, so an ordinary build runs the same calls in the same order with the same parameters as before (`tests/test_step1_characterization.py` pins this against a recording stand-in for Metashape). A rebuild calls it with a `start_stage`, a `stop_after` and a rule that lets the scale stage remove only the markers Voyager 1's detector made (names like `target 12`), so markers and scale bars a person placed stay.
- **`src/rebuild_stages.py`.** The table the rebuild reads, with no imports so the driver and the manual edit module can load it by path: the stages after alignment in order, the stages a rebuild may start at (`filtering`, `mesh`, `scaling`, `texturing`), what the chunk must already hold for each start (`offered_start_stages` says which starts a chunk allows and what is missing for the others), and what each start clears before it runs. A later start is offered only when the chunk holds that stage's input; the texture start also needs a model already decimated to the delivery size.
- **`src/rebuild_timepoint.py`.** Runs under Metashape (`metashape -r`, Python 3.9). It takes the bench folder, the project path it is given (never looked up in the registry), the timepoint, the start stage and an answer file path. It refuses, before the first change to the document, unless the project opens for writing and holds exactly one chunk with that label, the timepoint's registry row is in admin review, its processing location is that bench folder, and the chunk holds what the start stage needs. It works on the chunk in place, so the chunk keeps its key and position; it never adds, deletes or renames a chunk or a project. It takes the folder's processing lock, writes the row's stage to the registry as it goes, removes the detected targets and their bars before the scale stage adds them again, saves, reopens and verifies as Voyager 1 does, and rewrites only the rebuilt timepoint's line of `status.csv`. A failed run is not saved and writes no figure. The registry gets the new build figures only for a run that reached its last stage, by the row's id (`registry_client.record_rebuild`); the row's `psx_file`, `step1_status`, `manual_edit_status`, `processing_location` and `process` are never written. Exit codes: 0 rebuilt (or stopped where asked), 2 refused before any change, 1 failed.
- **`src/run_rebuild.py`.** The launcher that starts the rebuild, as `run_phase1.py` starts step 1: `python3 src/run_rebuild.py <bench folder> --psx <absolute psx> --chunk <readable id> --start-stage <stage> --answer <absolute json> --by <XX> [--job <batch id>] [--no-gap-fill] [--stop-after <stage>] [--cpu-only] [--memory-floor-gb <N>] [--give-way]`. It finds Metashape (`METASHAPE_PATH`, the installed path, then `PATH`), passes the arguments to `rebuild_timepoint.py` as a list and returns its exit code. When Metashape cannot be found it writes a refused answer and exits 2. The child runs in its own process group. `--memory-floor-gb N` (not passed on) reads `MemAvailable` from `/proc/meminfo` every 3 seconds; below N GB, or when the file cannot be read three times running, the launcher ends the whole group (SIGTERM, 20 seconds, then SIGKILL), writes the answer `outcome: stopped` with `reason_code: memory_floor` and a plain reason, and exits 0, as for a stop on request. `--give-way` (not passed on) sets `oom_score_adj` 1000 in the child, which Metashape's own children inherit, so the kernel ends the rebuild first; the processor share and disk priority stay normal, and a refused `oom_score_adj` write is logged and the run goes on. A rebuild started with `--cpu-only` cannot see a graphics card: the child gets `CUDA_VISIBLE_DEVICES` empty. Without `--cpu-only` the environment, `CUDA_VISIBLE_DEVICES` included, reaches Metashape unchanged, so manual edit claims the editor tier of the GPU ladder first and passes the card pin its answer names. The launcher never stops itself: a caller may freeze the Metashape tree, and the launcher sends SIGCONT to the group before SIGTERM so a frozen tree can end. When `TMPDIR` is set the launcher makes the folder and refuses (answer `refused`, exit 2) when it lies under the synced drive (the parent of `VICARIUS_ROOT`). SIGTERM or SIGINT to the launcher ends the group the same way and answers `stopped` with `reason_code: stopped_by_signal`. A finished answer the child wrote itself is never overwritten. The launcher and the script run from a clone at any path: the registry library comes from `VICARIUS_ROOT`, the answer and the bench folder are given as arguments, and the one path taken from the clone's place is `src/manifest.py`'s event log, which goes to `manifest.csv` beside the clone's folder. Tests: `tests/test_run_rebuild.py` and `tests/test_run_rebuild_supervision.py` (the second also runs both from a copy of the tree at another path), with `tests/standin_metashape.py` as the child.
- **The answer file.** Written once, atomically, at the end (protocol 1): the outcome (`rebuilt`, `partial` for a stop where `--stop-after` asked, `refused` or `failed`), a sentence of reason, the stages run, the failed stage, the registry figures, the aligned and total camera counts and the times. The answer is the commit point: the project is saved and verified first, the answer is written next with `registry_recorded` false, and only then do the registry's cells, facts and snapshot change. A stop between the answer and the registry leaves an answer that can finish the write.
- **`--record-answer`.** `python3 src/rebuild_timepoint.py --record-answer <answer file>` finishes that registry write from a `rebuilt` answer, needs the registry library and not Metashape, and can be run again (the same values change no cell). Exit 0 written, 2 refused with nothing written (the file is not a protocol 1 answer of a rebuilt timepoint with exactly the registry's figure columns), 1 the registry raised.
- **`--stop-after`.** Ends the run when the named stage has finished: the script saves, reopens, checks the chunk is there with the same key and position, writes no figure and answers `partial`. The manual edit page offers it as Stop after; the sound stopping points come after the depth maps, because a run stopped after tie point filtering and started again would filter the points twice.

Tests that run with the suite (`bash tests/run_all_tests.sh`): `tests/test_step1_characterization.py`, `tests/test_post_alignment_start.py`, `tests/test_rebuild_stages.py`, `tests/test_rebuild_timepoint.py`, `tests/test_run_rebuild.py` and `tests/test_smoke_rebuild_copy.py`, all on the recording stand-in for Metashape (`tests/metashape_standin.py`). They start no Metashape.

Two tools start a real Metashape. Neither has been run yet. Both run on the processor only (every card hidden, `gpu_mask` 0, `--cpu-only`), offscreen, with their own Metashape settings folders; the lead runs them by hand after the GPU right-of-way reading, and they are not part of `run_all_tests.sh`.

- **`tests/headless/`** ([README](tests/headless/README.md)). `make_rebuild_scratch.py` builds a three chunk project at low quality from 40 to 80 photos reduced to quarter size, `read_chunks.py` reads what every chunk holds, and `test_rebuild_real.py` runs the rebuild on the middle chunk from the filtering stage through every stage. It proves the chunks keep their order and keys, the two outer chunks equal before and after in faces, transform, region, markers and scale bars, the middle chunk holds one model with a texture, one elevation model and no depth maps, and the scratch registry holds the new figures with its `psx_file` cell unchanged. It also prints whether the files of the untouched chunks changed on disk, which answers the manual edit comparison's open question. It stands aside: it refuses to start while a Voyager 1 run or any Metashape it did not start is live, and it refuses a work folder under the edit bench, a Workbench root or a network mount.
- **`tools/smoke_rebuild_copy.py`.** Runs the rebuild on a copy of a real edit bench project (about 28 GB for BID_T2), with `--start-stage filtering --stop-after filtering --no-gap-fill --cpu-only`: tie point filtering and camera optimisation use no card and read no photo. It proves the chunk kept its key and place, the other chunks are equal, no depth map, mesh or texture step ran, a scratch registry seeded from the transect's rows gained no figure, and the bench folder is exactly as it was. It writes nothing under the bench folder, links the frames instead of copying them, removes its copy at the end and never starts the long stages. It refuses on too little disk or memory, a work folder outside the module's scratch home `/mnt/rip/vicarius_scratch/3D_phase_1`, or Metashape settings that do not hold `gpu_mask=0`. It does not look for other Metashape processes itself, so it is run only after the GPU reading and the `pgrep` line of the right-of-way rule show nothing live.

The first use on a real project is by an admin from the manual edit step, after the driver has restarted on the bench lane. Merge this module only between batches: a Voyager 1 batch that starts its next turn on changed code would run the lifted function.

## Adding a missing time point to a deposited project

When a batch built every time point of a transect but one, the driver adds the missing one to the deposited project as a new chunk. A continuation never rebuilds, renames or removes a chunk that is already built. The driver starts `src/run_phase1.py` with `--ids <the missing time point>` and four flags:

- `--continue-project <absolute .psx>`: the project to add to. It sits in `<SITE>_<T#>_3D/` and its name carries the year range of its chunks.
- `--expect-chunks <id,id,...>`: the labels the saved project's chunks must carry, in key order.
- `--before-manifest <absolute .json>`: the driver's before record, at `<transect folder>/record/continuation_<YYYYMMDD-HHMMSS>/before_manifest.json`. It lists every file of the project folder with its kind, link target, size, modification time and SHA-256, and the project's chunk table. Beside it, `saved/` holds the driver's copies of the four files a build rewrites (`<stem>.psx`, `<stem>.files/project.zip`, `status.csv`, `analysis_params.yaml`): the way back if Metashape's save is cut, since that save rewrites the project file and its index in place and is not atomic.
- `--hold-id <batch id>/turn<NNN>`: the hold the driver wrote on every row of the transect, in the registry facts section `continuation` (keys `held_by` and `copy`). Any continuation hold on a transect holds it against every other run; `--hold-id` lets only its own turn through.

The four flags are declared in `module.yaml` as hidden parameters (`continue_project`, `expect_chunks`, `before_manifest`, `hold_id`), blank by default and with no `analysis_path`, so the desktop's runner passes them for the driver and a launch from the ordinary form sends none. `run_phase1.py` refuses any of them (exit 2) in a run the driver did not start (`VOYAGER1_STARTED_BY` is not `driver`), and refuses `--expect-chunks`, `--before-manifest` or `--hold-id` without `--continue-project`. A continuation never runs with `--force`, `--own-project-per-job` or `--no-tcrmp`. Before anything is touched, `src/continuation.py` refuses it with one sentence, exit code 2 and a refused result in the run's own folder when:

- the saved chunk list differs from `--expect-chunks` in any way: a chunk missing, extra, renamed or out of order, a label twice, the missing time point already a chunk, or more chunks after the addition than `processing.max_chunks_per_psx`;
- a built chunk has no photos, no frame or no model file, or a built time point has no frame record;
- the project is open elsewhere: Metashape's `<stem>.files/lock` is there, another process holds one of its files or names it on its command line, or another process holds the folder's `.processing.lock`;
- the before record is incomplete or describes another folder, or a file differs from it in kind, link, size, time or SHA-256, apart from the three a run changes before the build (`.processing.lock`, `status.csv`, `analysis_params.yaml`); the project file and its `project.zip`, the two files Metashape opens, must still equal the record; a file the record does not list is refused unless a build adds it;
- a saved copy in `saved/` is missing, is not a plain file reached without a link, or differs from the record's line for the file it copies in size or SHA-256;
- the time points asked are not exactly one time point of this transect inside the project's year range;
- a row of the transect lacks this turn's hold or carries another;
- a path is relative, passes through a link, or is not where the layout puts it.

The SHA-256 of every file is read by four readers at once, with a progress line each minute.

Step 1 checks the project again while it holds the folder's lock. Right before it opens the project it reads the registry again and refuses (exit 2, nothing opened) unless every row of the transect still carries `--hold-id`, which reaches it with the rest of the continuation. It opens the project writable and never past another program's lock, and refuses when Metashape reads its chunks otherwise. It builds the one time point into a new chunk and saves only once that chunk is built and only when the saved copies are still there and equal the record; otherwise the chunk is not saved, the row is marked failed with the sentence, and step 1 exits 2. It proves the save by reopening the project. A failed build is never saved, a project Metashape cannot open is refused and never quarantined, and the project is never renamed. Every result of a continuation carries a `continuation` part naming the project, the before record and each saved copy. After the run the driver compares the folder with its before record again, where the project file and its index may now differ too; a build adds only the new chunk's folder `<stem>.files/<key>/`, `frames/<id>/`, files in `console/`, `frames/<id>.frame_record.json`, `reports/<id>_step1.pdf`, `results/<id>.json` and `results/<id>.gap_fill.json`.

Outside a continuation, a time point whose transect's registry rows name a processing folder that is not an absolute path (the server form a deposit writes, `<server>:<path>`, or a relative path) is refused before any folder is made.

Tests: `tests/test_continuation_check.py`, on stand-ins for Metashape; nothing in it starts Metashape.

## Gotchas and troubleshooting

- **`frames_per_transect` must stay below the source frame count.** Step 0 turns the count into an ffmpeg `fps` filter rate of `frames_per_transect / duration`. Ask for more frames than the source holds and ffmpeg duplicates frames to fill the rate, which adds cameras without adding information and quietly degrades the alignment. A 4 to 7 minute transect at 59.94 fps holds about 14,400 to 25,200 frames, so the default 1000 has enormous headroom; the trap is a short clip, a proxy, or a test video. Set `0` to mark a timepoint complete with no frames at all.
- **Edit the registry CSV in a spreadsheet only while nothing is running.** `registry.py` takes an exclusive lock and replaces the file atomically, which protects the programmatic writers from each other. The lock cannot protect against a spreadsheet application that saves the whole file over the top after the lock is released, silently dropping whatever a running module wrote in between. Use the atlas for edits during a run; it goes through the same library and holds the same lock.
- **`--force` clears two cells, not the whole timepoint.** `select_rows` lets a `step1_status = complete` row through, then `status_rows.reset_step1` sets `Step 1 complete` to `False` and `Status` to `Forced rerun` in `status.csv`, because step 1 skips on its own status cell and would otherwise do nothing. Everything else is left for the rerun to overwrite, so a forced rerun that fails does not erase the record of the run that succeeded. `--force` does not re-extract frames: step 0 still skips on `Step 0 complete = True`, so delete the timepoint's `frames/` subfolder and clear that cell if you want new frames. The forced chunk goes back into the bundle it already lives in (`preferred_psx` puts this timepoint's own row first) and the stale-chunk swap replaces it, so the chunk count does not grow and the psx range does not move.
- **`--force` is also the recovery for a registry row marked `failed` whose reconstruction actually succeeded.** Step 1 verifies the saved psx on disk before flipping `Step 1 complete`, but a failure in the finalization that follows (the range rename, the write-back, the snapshot) marks the registry row `failed` while `status.csv` already says complete. The bytes are good; only the record disagrees. Rerun that timepoint with `--force`, which clears the `status.csv` verdict and lets step 1 rewrite the registry row from the rebuilt chunk.
- **A chunk with manual edits is not rebuilt without `--force`.** When the registry says `manual_edit_status = done` and the psx already holds a chunk labelled with that timepoint, step 1 leaves it alone, prints `skipped: manual edits present; use --force to rebuild`, and writes the same line into the registry notes. Straightening, cropping and hand scaling live only in that chunk, so the swap that would rebuild it runs only when `--force` asks for it.
- **A `status.csv` whose header does not match the current schema is migrated, not truncated.** Point this module at a folder an older 3D module processed and `initialize_tracking` copies the file to `status.csv.pre_<TIMESTAMP>.bak`, carries every row onto the new header by column name (new columns blank, columns only the old header had appended to `Notes` as `migrated: <column>=<value>`), and logs a WARNING naming the backup.
- **A row with a non-local `video_location` is skipped, not fetched.** The driver (`vicarius/modules/driver`) pulls the video from the NAS inside a Voyager 1 batch started from the atlas; its desktop tile stays hidden until its supervised acceptance, and a driver turn starts only when a person starts the batch. Outside a batch, make the video local by hand and correct `video_location` in the atlas.
- **Multi-part recordings must be merged before ingest.** A `;`-joined `original_videos` cell fails the row at step 0 with a pointer to `atlasprep.md`.
- **One step per processing folder at a time.** `.processing.lock` refuses a second step 0 or step 1 against the same folder and prints who holds it. Delete the lock file only when you are certain no run is active.
- **A hard-killed run resumes on its own; `--force` is not the recovery.** A power cut, a `kill -9`, or an out-of-memory kill leaves the registry row with `stage` frozen at whatever was running and `step1_status` still `running`, but the OS releases the `.processing.lock` flock the moment the process dies, so the atlas shows the row as interrupted instead of running. Relaunch the same selection and the module picks each transect up from its latest stopping point: timepoints that finished stay finished, extracted frames are not re-extracted, and the interrupted timepoint runs again from where its record left off. The rerun appends `resumed after interrupted run` to the registry `notes` so the row's history says what happened. `--force` remains only for redoing work that actually finished.
- **A row is un-editable in the atlas while its run is live.** Rows whose runs have not started stay fully editable. The moment a run holds the folder's `.processing.lock`, the atlas refuses cell edits and `readable_id` renames on that row until the run finishes or dies; a hard-killed run releases the lock, gets the interrupted badge, and becomes editable again. The atlas derives running versus interrupted from `stage` plus the lock and never stores it in a column, so the badge stays current even when the row's status cells are stale.
- **Step 1 refuses to start with less than 50 GiB free on the temp volume.** Metashape spills depth map pyramids there. `export TMPDIR=/path/with/space` before launching, or raise the floor with `STEP1_MIN_TEMP_FREE_GB`.
- **A psx rename can be refused.** If either half of the target name already exists, the module refuses the move, the bundle keeps its current name, and the module writes the conflict into the registry `notes` of every timepoint in that run. Resolve the name collision by hand; the reconstruction itself succeeded.
- **Renaming a `readable_id` in the atlas renames nothing on disk.** Folders, psx files, frame directories, and chunk labels keep the old id. Rename before processing, or accept the mismatch.
- **VICARIUS process logging works with no export.** `run_phase1.py` and the platform logging library (`_logging/src/vicarius_log.py`) both default `VICARIUS_ROOT` to `/mnt/rip/vicarius_drive/vicarius`. Earlier builds of the library defaulted to a path that does not exist on this box, so every run hit a permission error creating the database directory and silently dropped its `process_start` and `process_end` events; the registry and `status.csv` were never affected. Export `VICARIUS_ROOT` only when the platform tree lives somewhere else.
- **`open_params_for_editing` lists a `processing.chunk_size` key that no longer exists.** Ignore that line in the vim banner; the key was dropped from the v1.0.0 parameter set.

## Units and coordinate conventions

- Disk guards are in GiB (`processing.min_free_disk_gb` 200 in `analysis_params.yaml` line 16; `STEP1_MIN_TEMP_FREE_GB` 50, `src/step1.py` line 72); the pause sentence counts the free room in bytes; the driver's room figures are in GB (The room a batch needs before Start).
- A frame is a 16-bit RGB TIFF of about 212 MB at 8192 x 4320 pixels (Frame extraction and input).
- `downscale` is a factor of the photo size, and `1` is full resolution; distances of scale bars and thresholds are in metres (`model_processing.scale_bars` 0.75 m, `scale_error_threshold` 0.009 m on line 69, `texture_pixel_size` 0.0005 m on line 55; `analysis_params.yaml`); the scale reads in pixels per metre (`1787 ppm` in the Manual gate example) and the DEM in millimetres per pixel (`dem_mm_per_pix`).
- Times in records are ISO 8601 with the -04:00 offset, Atlantic Standard Time (`results/` field `written_at`).
- A transect is `SITE_T#` and a time point is its short id, such as `MRS_T1_2023ann`; the chunk in the project carries that id (Naming rules).

## Persistent state and transactions

| State | Where | Rule |
|---|---|---|
| The processing folder | beside the folder that holds the video, never inside it (Release history and compatibility, v1.1.0) | One step at a time through `.processing.lock`, an operating system lock released when the process dies. |
| The registry | `vicarius/_METADATA/3d/` | Written only through the registry library with its own lock and an atomic replace; a hand edit in a spreadsheet while a run is live can drop what the run wrote (Gotchas and troubleshooting). |
| `status.csv` | the processing folder | Written whole or not at all, a new copy then one rename, so a full disk cannot cut it short; a header that does not match is migrated with a backup `status.csv.pre_<TIMESTAMP>.bak`, never truncated (Gotchas and troubleshooting). |
| Per time point results and heartbeat | `results/` and `console/` in the processing folder | One rename each; the heartbeat at most once a minute (`src/heartbeat.py` lines 91 and 521). |
| Run records | `inprocess/run_*/project.json` in this module's folder, on the synced drive | One per launch, minted by the launcher; each names the code it ran (Release history and compatibility, v1.2.0). |

A time point's save is checked by reopening the project before the registry says it is complete; a failure in the steps after the save marks the registry row `failed` while `status.csv` already says complete, and `--force` repairs the record (Gotchas and troubleshooting).

## Resource requirements

- Graphics cards: step 1 needs a card; it runs on both cards and enables them matched by PCI bus (Both cards, always; The card check before a build). A Voyager 1 run holds the top place of the GPU right of way (`/mnt/rip/vicarius_drive/CLAUDE.md`, GPU right of way).
- Software: Agisoft Metashape Professional 2.1.1 or newer (`module.yaml` lines 311 and 489), installed and activated by the lab, plus `ffmpeg` and `ffprobe` and `python3.9` for step 0's own environment (Resume from cold, Environment).
- Disk: the driver reserves 250 GB per time point and refuses a batch without the room (The room a batch needs before Start); a run pauses for room when the drive holding the processing folder has less than `processing.min_free_disk_gb` GiB free (`src/run_phase1.py` lines 808 to 898) or the temporary volume less than 50 GiB (`src/step1.py` line 72), and when a write fails for want of room (When a disk fills, under Disk failsafe).
- Time: the driver ends a build in which one video has run longer than `voyager1_video_time_limit_hours` (10) and queues it again (driver `config/nas.yaml` line 21). A build with no progress for 60 minutes reads stalled (`src/heartbeat.py` line 93).

## Failure states and recovery procedure

| What you see | Cause | What to do |
|---|---|---|
| Exit code 42 | The run paused | Start the same selection again (`src/run_phase1.py` line 155). |
| Exit code 1 | The run stopped on an error it printed after `ERROR`, or it was started with no `--yes` and no terminal to answer the confirmation | Read the printed sentence and the console log; for the second case start again with `--yes` (`src/run_phase1.py` lines 260, 2069 and 2413). |
| Exit code 2 | A continuation was refused before anything was opened | Read the sentence; the project is left exactly as its last save had it (`src/run_phase1.py` line 181; `src/step1.py` line 118). |
| `Step 1 save verification failed` in `status.csv` | The saved project did not hold the time point's chunk | Rerun the time point with `--force` after reading the console log (`src/step1.py` line 2209). |
| `skipped: manual edits present; use --force to rebuild` | A chunk holding hand edits is not rebuilt without force | Rebuild only on purpose (Gotchas and troubleshooting). |
| A result with outcome `refused` and a reason code | Step 0 refused the recording (parts, missing, unreadable, folder unreachable) | Fix the recording, then start again (The result of each time point). A refused or failed step 0 sets the row's `stage` to `failed` and appends a note with step 0's sentence; `Step 0 complete` is not set, so a later run tries the time point again (`src/step0.py` lines 418 to 427, 996 and 998). |
| The run waits for the cards | Another VOYAGER run, or a manual edit window short of memory, holds a card the run needs | Nothing: the wait ends by itself (When a build says it is waiting, under How to run it). |
| Exit code 42 and a last line starting `Voyager 1 paused for room` | The processing disk is under `processing.min_free_disk_gb` GiB, the temporary volume is under 50 GiB, or a write failed for want of room | Make room on the disk the sentence names, or ask the driver to clear, then press Resume; nothing was marked failed (When a disk fills, under Disk failsafe; `src/run_phase1.py` lines 867 to 898). |
| The refusal names the processing lock | Another step holds the folder | Wait; see Gotchas and troubleshooting. |

## Test fixtures and known limitations

- `bash tests/run_checks.sh quick` runs every test file but the smoke test as its own process without a card or Metashape; `full` adds `tests/test_smoke_end_to_end.py`, which decodes video and is run only when no Voyager 1 run is live (Resume from cold, Checks). `tests/test_metashape_python.py` runs the files that must work under Metashape's own Python 3.9.
- `tests/test_cli_contract.py` checks every flag the `cli.flag_map` of `module.yaml` names.
- Limits: this module never creates a registry row; the marker scale of a time point can come back `MANUAL_NEEDED` and is then fixed by hand (Manual gate); frames above the source's own count are duplicated, not new (Gotchas and troubleshooting).

## Release history and compatibility

Module 1.3.0, contract 2, is the version in `module.yaml` at the code this manual describes (`module.yaml` lines 10 and 11).

- v1.3.0 (2026-12-31 22:48 AST): Both cards, always, and a full disk pauses. Voyager 1 removes the one-card pin a launcher set, so Metashape and ffmpeg see every card, and its GPU claim names both cards; before it starts it waits only for another VOYAGER run or a manual edit window short of memory, each wait line written to the job's log as it happens, and the card check warns instead of refusing (Both cards, always; When a build says it is waiting). Under the disk floor, a run now pauses for room (exit 42) instead of marking the time point failed and going on to the next; the floor is read before each time point inside step 0 and step 1 as well; a write that fails for want of room inside a step (Python, ffmpeg or Metashape) pauses the same way, with one sentence that names the folder and the bytes free; step 1 keeps 20 GiB free before each save; `status.csv` is written whole or not at all; a resumed extraction counts every frame of the paused time point (When a disk fills, under Disk failsafe). Results, `status.csv` and the registry keep their columns.
- v1.2.0 (2026-12-24 15:35 AST): The rebuild of one timepoint from a chosen stage after hand alignment (`src/run_rebuild.py`, `src/rebuild_timepoint.py`, `src/rebuild_stages.py`) and the October 28 fixes join the code every batch runs. Step 1 reads the graphics cards the launcher granted from `CUDA_VISIBLE_DEVICES` and enables only those in Metashape, matched by PCI bus; with no card named it enables every card, as before, and it refuses to start when a named card is not on the machine. `processing.metashape.defaults.subdivide_task` is an optional parameter (true when absent, the value step 1 always passed). Preparing a processing folder stamps the registry cell `processing_location_verified`. The closing text after phase 1 names Start manual edit and VOYAGER 2. A new run record gains a `code` block (repository, branch, full commit, `dirty`, module version) beside its `version` block. `src/init_run.py` and `src/shelve_run.py` fall back to `/mnt/rip/vicarius_drive/vicarius` when `VICARIUS_ROOT` is not set, and their optional note to the VICARIUS log gets no keyboard and 10 seconds, with one line on standard error when it is not written: a run started from the desktop with `VICARIUS_ROOT` set does not wait on the terminal. `git`, the `venv` step and `pip` are started with an empty standard input for the same reason (`tests/test_start_never_waits.py` runs the start under a terminal nobody types on).
- v1.1.1 (2026-12-24 15:00 AST): Contract 2 in `module.yaml` (environment, needed modules and programs, platform root, checks) and the checks entry point `tests/run_checks.sh` with the command-line contract test. No change under `src/`: a run does exactly what it did.
- v1.1.0 (2026-08-31): Run guards and recovery. Processing folders are now created as a sibling of the folder holding the video, never inside it (corrected per LO). The driver holds the `.processing.lock` from folder preparation through frame extraction and step 1 holds it through the build, so a row's run state (running, interrupted, or idle) is derived from the lock at read time: the atlas blocks edits and renames only while a run is live, badges hard-killed runs as interrupted, and a plain relaunch resumes an interrupted timepoint from its latest stopping point with a `resumed after interrupted run` registry note and no `--force`. A stale `processing.force_rerun` left by a killed forced run is pinned false at the start of every ordinary timepoint. New `processing.min_free_disk_gb` floor (default 200, 0 disables) checked before each timepoint's extraction and again before its build; a too-full drive fails that row with a clear note and the run moves on. Metashape's long calls now log a progress percentage about every 30 seconds and every stage boundary logs a line, so the tailed console never goes quiet for a whole stage. Platform run events record again (the shared logging library pointed at a nonexistent root). Verified live: probed running during extraction and the build, rename refused, kill -9 mid-matching read interrupted within seconds, and the relaunch resumed and completed.
- v1.0.0 (2026-08-27): First release of `3D_phase_1`, built from the validated `3D_init` work. Registry-driven TCRMP mode: timepoints are selected from `vicarius/_METADATA/3d`, processed in a folder beside their video's folder with nothing copied or symlinked, and every stage, number, size, and snapshot is written back. One psx per site and transect, range-named and renamed on the filesystem as timepoints append, with a chunk cap of 4. Identity-first `status.csv` (`original_videos`, `readable_id`) written before any frame is extracted. Container and codec detection with ffprobe and codec-aware CUDA decode, replacing extension matching and blanket hardware acceleration. Stricter alignment (full-resolution matching, 40,000 keypoints, no tie point limit, stationary points filtered, adaptive fitting off, capped iterative tie point selection with re-optimization after each criterion, fixed eight-parameter calibration). Scale never blocks: `PASS` or `MANUAL_NEEDED`, mean absolute bar error recorded in mm and ppm, texture falling back to four fixed pages when the scale is unverified. DEM built into the psx with no raster export and no orthomosaic; depth maps deleted after it. One delivery mesh per chunk, decimated by 10 and smoothed at strength 4. Manual gate writes `manual_edit_status = awaiting` and prints the per-chunk checklist. Non-TCRMP path preserved with original names and no registry writes.
- Predecessor history: `3D_phase1` v0.1.0 (2026-02-13, initial VICARIUS integration) and v0.2.0 (2026-05-15, temp free-space preflight, exclusive project lock, save-then-verify, raise-on-missing-model, completeness sweep) are recorded in the archived module's own README.

## Resume from cold

A person with no prior context can set up, run, and verify this module from this section alone.

### Environment

Before either processing step, reach VICARIUS itself and let `run_phase1.py` start. This module is launched through VICARIUS, not by installing anything by hand first.

- **VICARIUS desktop and the `vicarius` command.** The module launcher lives on the VICARIUS desktop at `http://127.0.0.1:5090`. [`vicarius/_DOCS/QUICKSTART.md`](../../../_DOCS/QUICKSTART.md) covers opening it (a dock icon, or the `vicarius` terminal command) and installing that command one time (`bash /mnt/rip/vicarius_drive/vicarius_ui_os/install.sh`, which links `~/.local/bin/vicarius`); this README does not repeat those platform steps.
- **`run_phase1.py` itself** (the top-level orchestrator invoked by the UI, by `vicarius run`, or directly) needs only a `python3` interpreter with `pyyaml` installed: every other top-level import (`argparse`, `fcntl`, `json`, `logging`, `os`, `re`, `shutil`, `subprocess`, `sys`, `time`, `pathlib`) is standard library, and its own helper modules (`gpu_claim.py`, `registry_client.py`, `status_rows.py`, `videos.py`) import nothing beyond the standard library at that point either. `module.yaml` declares `runtime.python_version: "3.9"` for consistency with the folder venv below, but the script carries no 3.9-only syntax. Separately, and regardless of which interpreter runs the script, `python3.9` must resolve on `PATH` in its own right: `create_venv` calls `shutil.which("python3.9")` directly to build each processing folder's `.venv`, and raises `python3.9 not found on PATH` if that lookup fails.
- **Step 0** runs under the processing folder's own `.venv`, built from system Python 3.9. Install `python3.9`, `python3.9-venv`, and `python3.9-dev` first; the module creates `<folder>/.venv` and installs `requirements.txt` into it. Step 0 also shells out to `ffmpeg` and `ffprobe`, so both must be on `PATH`. Step 0 uses hardware decode for h264, hevc, av1, and vp9 sources when `nvidia-smi -L` succeeds, and software decode otherwise or on any failure.
- **Step 1** runs under the bundled Python of Agisoft Metashape Pro, invoked as `metashape -r src/step1.py <folder>` with the venv's `site-packages` on `PYTHONPATH`. Metashape Pro is commercial software sold by Agisoft (agisoft.com) and this module never downloads, installs, or activates it. `detect_metashape()` only locates a copy that is already installed and license-activated, in this order: `$METASHAPE_PATH`, then `/home/bizon/applications/metashape-pro_2_2_2_amd64/metashape-pro/metashape`, then `metashape` on `PATH`, then, only at an interactive terminal and without `--yes`, an interactive prompt for the path. With no executable, or under `--yes` or a non-interactive stdin, it raises `Metashape Pro not found` and step 1 never starts.
- Set Metashape up once: obtain a Professional license from Agisoft, install version 2.1.1 or newer (older versions use an incompatible Python API), and activate the license so the program launches without a prompt. Then leave the executable at the default path above, point `METASHAPE_PATH` at it, or put it on `PATH`. A GPU is required.
- **The shared registry library** must be reachable. `registry_client`, `videos`, and `step1.py` add `$VICARIUS_ROOT/_METADATA/3d` to `sys.path`, where `VICARIUS_ROOT` defaults to `/mnt/rip/vicarius_drive/vicarius`. When the import fails, a TCRMP launch stops with a message telling you to pass `--no-tcrmp` instead. Tests and the fabricated corpus point `VICARIUS_3D_REGISTRY_ROOT` at a scratch directory so nothing touches the real CSV.
- **`VICARIUS_ROOT` only needs exporting when the platform tree lives somewhere other than `/mnt/rip/vicarius_drive/vicarius`.** Both the module and the platform logging library default to that path, so on this box a bare-shell run writes its `process_start` and `process_end` events to the platform log with no environment setup.

### Inputs and outputs

For a TCRMP run, first confirm the registry already holds a row for the timepoint you want: a row with `process = true`, a `video_location` that is a real local directory, and a `step1_status` that is not `complete`. This module never creates that row itself; a video reaches the registry through the atlas module's own prep and ingest scripts (`prep_tools.py`, then `atlasingest.py`, both in `vicarius/modules/tcrmp_3d_atlas/github_repo/`, walked through in that clone's `atlasprep.md`), or by hand in the atlas UI. `../APPENDING.md` (Before either case: prep and ingest the new season) gives the exact commands. Once the row exists, nothing else needs preparing: the rows carry the video paths, and the processing folder is created beside the video's folder the first time. For a non-TCRMP run the input is a read-only directory of videos or of frame subfolders, and the output is the project directory you pass to `--project`; everything the module writes goes inside it, laid out exactly as the folder contract above describes. Either way the module also writes a provenance run folder under `vicarius/modules/3D_phase_1/inprocess/run_{YYYYMMDD_HHMMSS}/`, with each processing folder symlinked into its `outputs/`.

### Run

    # TCRMP, one timepoint, hands-free
    cd /mnt/rip/vicarius_drive/vicarius/modules/3D_phase_1/github_repo
    python3 src/run_phase1.py --ids MRS_T1_2023ann --purpose "why" --yes --skip-vim

    # Non-TCRMP smoke test, 100 frames
    vicarius run 3D_phase_1 --input /path/to/videos --output /path/to/workspace \
      --purpose "smoke test" --param tcrmp=false --param frames_per_transect=100

### Verify success

The run succeeded when all of these hold:

1. The terminal printed `STEP 1 COMPLETE - MANUAL EDIT GATE`, then `PHASE 1 COMPLETE - MANUAL STEP REQUIRED`, and the process exited 0.
2. In the folder's `status.csv`, every timepoint row shows `Step 1 complete` = `True` and `Status` = `Step 1 complete`. No row shows `Step 1 save verification failed` or `Step 1 sweep failed`.
3. The folder holds one range-named psx whose name spans the years of the chunks in it, plus a `reports/{readable_id}_step1.pdf` per timepoint and a `console/step1_*.log` for the run.
4. In the registry, each timepoint shows `step1_status = complete`, `stage = done`, `manual_edit_status = awaiting`, a `psx_file` that exists on disk, non-empty `tie_points`, `faces_full`, `faces_delivery`, `texture_pages`, `dem_mm_per_pix`, `processing_size_gb`, and a `snapshot_dir` that holds `snapshot.yaml`, the params file, and the report.
5. Opening the psx in the Metashape GUI shows one chunk per timepoint, each labelled with its readable id, each with exactly one mesh, a texture, and an elevation, and no depth maps.

A paused run exits 42 and is recorded as paused. Relaunch with the same selection to resume: step 0 skips a timepoint whose `Step 0 complete` is `True`, step 1 skips one whose `Step 1 complete` is `True`, so both are idempotent per timepoint.

A hard-killed run needs no cleanup either. The registry row keeps `stage` at its last value with `step1_status` still `running`, the OS releases the lock file's flock, and the atlas badges the row interrupted. Relaunch the same selection: the module resumes each transect from its latest stopping point, appends `resumed after interrupted run` to the row's `notes`, and requires no `--force`.

Phase 1 is complete only after the manual gate. Open the psx, straighten and crop every chunk, confirm the targets, fix any `MANUAL_NEEDED` scale by hand, and save.

## Field Methods Guide

This guide comes from Part 2 of the `3D_vicarius` project documentation, updated to current practice. It covers what happens before the module sees a file: the camera system, the equipment, the pre-dive preparation, the in-water sequence, and the maintenance that keeps the footage usable.

### Required Materials

- Camera system:

  - Camera with lights
  - Memory card (CF Express)
  - Camera housing
  - External battery pack
  - Strobe light batteries
  - Camera lens
  - Cinema camera gear
  - Handle with clips and rope
- Field equipment:

  - Scale bars (2)
  - Field box containing:
    - Extra towels
    - O-ring grease
    - Cleaning materials
    - Dry towels
  - Slate
  - Vacuum device for housing seal check

### Camera Setup and Maintenance

#### Regular Maintenance

- Camera cinema gear maintenance
- Camera settings verification
- Programmable button configuration
- Housing maintenance (every few weeks or if leaks detected):
  - O-ring greasing

#### Pre-Dive Preparation

1. Day before:

   - Check housing and o-rings
   - Charge camera
   - Charge external battery pack
   - Charge strobe light batteries
   - Initialize media on memory card
2. Morning of:

   - Camera sealing procedure:

     1. Install battery and memory card
     2. Attach lens and verify autofocus is on
     3. Remove lens cap and check for smudges
     4. Prepare housing for camera insertion
     5. Seat camera in housing using cinema camera gear
     6. Connect external battery
     7. Final housing checks:
        - Turn on alarm
        - Check for smudges on housing lens
        - Verify o-ring condition
        - Close housing
        - Use vacuum device until light turns green
   - Equipment verification:

     - Camera and memory card
     - Housing
     - Field box with supplies
     - Slate
     - Scale bars (2)
     - Handle with clips and rope
   - Camera settings verification:

     - CP file: C2 (Canon log 3 / C.Gamut Color matrix neutral)
     - Sensor mode: full frame
     - Frequency: 59.94hz
     - Recording: RAW LT
     - Destination: CFexpress
     - Frame rate: 59.94 fps

### In-Water Procedures

#### Start of Dive

1. **B**uttons: Press all buttons to prime them
2. **P**ower:
   - Turn on camera and lights (for Kraken lights, hold in/out buttons 1s, press middle button)
   - Put lights to sleep (hold center 2s)
3. **L**eaks: Monitor green light. If it turns red, return to boat

#### Transect and Camera Setup

1. **S**cale bars:

   - Place at each end of transect
   - One scale bar should be at roughly a 45 degree angle to the transect, the other parallel to it. Set both firmly so neither moves or wobbles.
   - Ensure circular targets are **visible** in footage and that scale bars **never move** during filming
   - If scale bars move or get moved before filming ends, the film is useless and needs to be redone (restart filming right away if time and gas allow).
2. **T**ime code: Reset (Mode button)

   - The reset sets the time code to zero, so timing stays consistent.
3. **A**rms: Extend to position lights as far apart as possible
4. **L**ights: Turn on (for Kraken lights, hold Center Button 2 sec)
5. **W**hite balance: Press Button 13, hold camera over white part of scale bar
6. **E**xposure:

   - The waveform monitor (WFM) should show on the screen. If it does not, press "Disp" to cycle through the menu, or press button 6 to open the WFM
   - Use the ISO dial (top of camera, next to the vacuum valve) to slightly overexpose (peaks should barely exceed 100% on the WFM). ISO should ideally be under 10000 to avoid noisy footage
7. **A**ltitude:

   - Position camera so the viewfinder covers the length of the scale bar
   - Note the altitude (height off bottom) of the camera when viewing the entire viewfinder (should be about 70 cm)
   - Maintain this altitude throughout filming
8. **R**ecord:

   - Press Record button
   - Show transect number

#### Filming Sequence (4-Pass Method)

Each pass should be approximately 10 meters long and take about 1 minute, maintaining consistent altitude.

1. **Pass 1**:

   - Start at one end
   - Camera facing straight down
   - Transect line visible in left quarter of viewfinder
2. **Pass 2**:

   - Turn around
   - Camera facing straight down
   - Position slightly away from transect line
   - Viewfinder should see 1 m distance from transect
   - Maintain about 0.5 m overlap with Pass 1
   - Position approximately arm's length from transect
3. **Pass 3 and 4**:

   - Move about 20 cm from the pass 1/2 position
   - Tilt camera 45 degrees
   - Capture angled view of transect from either side

After filming a transect, if using Krakens, press the center button on each light for 2 s to put the lights to sleep. If using Keldans, turn the dial to off.
After the dive, turn off the Krakens (hold inner and outer buttons for 2 s) or, for Keldans, turn the dial to off and lock. Turn off the camera.

### Offloading the memory card each day

Not yet written down.

### Encoding CRAW video

Not yet written down. The module reads whatever the encode produces: it probes containers and codecs with ffprobe, never assumes them from the extension, and chooses hardware decode per codec.

## Provenance and links

- Repo: `vicarius/modules/3D_phase_1/github_repo` (branch `main`, remote `laurenkolinger/vicarius-voyager1`). Upstream lineage: `github.com/laurenkolinger/3D_vicarius`, then the module `3D_phase1`, then `3D_init`, both frozen and archived under `vicarius/modules/_archive/`.
- Design spec: [`docs/superpowers/specs/2026-08-26-3d-phase-1-registry-atlas-design.md`](../../../../docs/superpowers/specs/2026-08-26-3d-phase-1-registry-atlas-design.md)
- Implementation plan: [`docs/superpowers/plans/2026-08-26-3d-phase-1-registry-atlas.md`](../../../../docs/superpowers/plans/2026-08-26-3d-phase-1-registry-atlas.md)
- Registry contract: [`vicarius/_METADATA/3d/README.md`](../../../_METADATA/3d/README.md)
- Atlas module: [`vicarius/modules/tcrmp_3d_atlas/github_repo/README.md`](../../tcrmp_3d_atlas/github_repo/README.md), served at `/atlas` in vicarius_ui_os
- Appending future timepoints: [`../APPENDING.md`](../APPENDING.md)
- Step 2: VOYAGER 2 (`3D_phase2`), [`../../3D_phase2/github_repo/README.md`](../../3D_phase2/github_repo/README.md). The handoff this module wrote before VOYAGER 2 existed, [`../STEP2_HANDOFF.md`](../STEP2_HANDOFF.md), is superseded and kept for history.
- Related studies: `S2_3D_structure`
- Related docs: the 2026-05 FLC T6 incident write-up at `vicarius/_DOCS/archive/incidents/INCIDENT_2026-05_parallel_step1_flc_t6.md` (the reason for the temp-space preflight, the project lock, the save-then-verify gate, and the completeness sweep), and the module system overview at `vicarius/_DOCS/reference/MODULE_REGISTRY_GUIDE.md`.
- Data-dictionary descriptors: [`3D_phase_1_psx`](../../../_METADATA/dictionary/datasets/3D_phase_1_psx.yaml), [`3D_phase_1_step1_reports`](../../../_METADATA/dictionary/datasets/3D_phase_1_step1_reports.yaml).
- Parameter references: Agisoft Metashape Professional 2.2 User Manual and Metashape Python API Reference 2.2.2, cited by printed page throughout the parameter chapter.
- Checks: `bash tests/run_checks.sh quick` runs every suite except the smoke test in about 20 s with no card and no Metashape; `bash tests/run_checks.sh full` adds `tests/test_smoke_end_to_end.py`, which decodes video with ffmpeg, so run it only when no Voyager 1 run is live. `tests/test_cli_contract.py` builds the argument parser, feeds it every flag the `cli.flag_map` in `module.yaml` names with `input` and `getpass` patched to fail, and checks that a bad run id and a missing parameter file are refused; it never starts a run.
- Tests: `bash tests/run_checks.sh quick` from `github_repo/` runs every `tests/test_*.py` file but the smoke test as its own `python3` process and names the failing files. Coverage: naming, psx range naming and rename, ffprobe helpers, scale decisions and ppm, capped selection, registry client, folder setup, manifest, config layout, progress logging, status migration, param writethrough, run guards and setup, and the GPU right-of-way gate with its pid-aware check, launcher claim skip and per-card environment (these tests stub the HTTP call to port 5090 and never touch a real card). The gap fill (`src/gap_fill.py`) is tested against stand-in chunks in `tests/test_gap_fill_time_limit.py`, which also replays every gap fill round the job logs hold (`tests/fixtures/gap_fill_rounds/real_rounds.json`, rebuilt by `tests/fixtures/gap_fill_rounds/extract_real_rounds.py`). Metashape-touching code runs in the suite only against stand-ins (`tests/metashape_standin.py` for the Metashape module, `tests/standin_metashape.py` for the executable); the checks that start a real Metashape (`tests/headless/` and `tools/smoke_rebuild_copy.py`) are run by hand.

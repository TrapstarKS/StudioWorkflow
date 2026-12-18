# Performance report in headless Play

Set `perf` in the [play_test](play-test.md) request to get a cost report of the run: script time per line, API calls, new instances, remotes, the engine's step phases, physics, and how heap, tasks, connections and instances moved.

```json
{"file":"sample.rbxl","steps":[{"wait":10}],"perf":{"top":5}}
```

| Field | Values | Default | Meaning |
| --- | --- | --- | --- |
| `top` | 1 to 50 | 10 | Rows in each list of the report |
| `samples` | 4 to 32 | 8 | Observations kept for the series |
| `scripts` | boolean | true | Script time, API calls, `Instance.new` and remotes |
| `memory` | boolean | true | Heap, tasks and connections of each VM |
| `physics` | boolean | true | Physics time and counts |

- It is off by default. Without the field, or with `false`, the run and its report are what they were and nothing is collected.
- `true` is the same as `{}`.
- `null` is an error, like any other type and any other field. Leave the field out to keep it off.
- `baseline` belongs to the MCP tool, which removes it before the binary runs. See [Comparing two runs](#comparing-two-runs).

## What a run with `perf` does

It plays the game on the simulated clock, like a request with `steps`. With no step and no `until`, it plays `seconds` of game time (10 by default) and reports that.

`mode` must be absent or `"play"`. `"edit"` is an error, because nothing runs in Edit. A sequence of `capture` steps that would open in Edit plays the game instead. Capture limits still apply. Use one device and one simulated player with no profile, seeds or in-game HTTP. Keep [asset access](play-test.md#asset-access-and-player-identity) the same on both sides. The renderer works between engine steps and shares the host. Omit captures and avoid concurrent runs when measuring timing.

Each device gets its own report: `perf` at the root of the result for one device, inside each element of `runs` for several.

### The window

Collection starts when Play has started and before its first frame. It covers the half second of game time the test gives the game to start, then every step, `until` and wait. It ends after the last of them, before `probe` runs and before the layout audit a device run does on its own. The startup of the game is in the numbers; `probe` and that audit are not.

### How script time is charged

The engine times each resume of a script from the moment it starts running to the moment it yields or returns, and charges the whole of it to the line where the resume began. That includes every function it called, every engine API it called and every handler those calls fired on the spot. A site is therefore where the time was entered, not where it was spent, and there is no time per function inside it.

The test's own Luau (steps, `expect`, `until`, `watch`, `layout`) runs in the same VMs. Its cost is reported as `harness_*` and left out of every script number. Game code that a step calls directly runs inside the step's resume and is counted there, with the harness.

### Estimates

`estimated` names the metrics that are estimates. They are the three `remote_*bytes_estimated`: the size of the arguments as the engine holds them, not bytes on a network. Counts of messages are exact. A comparison never calls a change in an estimate a regression.

## What the report holds

| Key | Content |
| --- | --- |
| `schema` | `1` |
| `frames` | Frames the run really stepped, at 60 per second of game time |
| `metrics` | A flat object of finite numbers. A metric that could not be read is absent, never zero |
| `scripts` | Up to `top` rows: `site`, `wall_ms`, `calls` (resumes) and `max_ms` (longest resume) |
| `scripts_unavailable` | Only when script data was asked for and could not be read: `"busy"`, `"foreign"` or `"interrupted"` |
| `estimated` | Names of the metrics that are estimates |
| `not_measured` | What this run or this engine could not measure |
| `apis`, `created`, `remotes` | Up to `top` rows each, when there is any |
| `physics` | `awake_by_model` and `top_awake` at the end of the run |
| `trends` | The series behind the first and last values, and the suspects |

Totals are summed over everything the engine recorded, before a list is cut to `top`. Compare runs by `metrics`: a script missing from a list of the top rows says nothing about its cost.

`scripts`, `apis`, `created`, `remotes` and their metrics are absent with `scripts: false`.

The report names scripts, instances, remotes, classes and API members. It holds no source text, no argument and no value from the game.

### Script data that could not be read

The engine keeps one script profile for the whole process. When a run asks for script data and that profile is not its own to read, the report has `scripts_unavailable` with the reason. `scripts`, `apis`, `created`, `remotes` and their metrics are then absent, and `not_measured` still names what is missing. Absent is not zero: nothing was measured.

| `scripts_unavailable` | What happened |
| --- | --- |
| `busy` | Another profiled run of the same process holds the profile. The engine step times and phases are absent too |
| `foreign` | The profile was already on when the run began, switched on by something else. The run does not read it and does not switch it off |
| `interrupted` | While the run held the profile, something else switched it off or started it again, so its totals no longer cover the run. What is left is not put in the report and is not switched off |

An abridged report of such a run:

```json
{"schema":1,"frames":660,"scripts_unavailable":"busy","metrics":{"step_wall_ms":103.0,"server_heap_bytes_last":2516582},"estimated":[],"not_measured":["…"]}
```

Everything else the run measured is in the report as usual. A report without the marker measured its scripts, so an empty `scripts` list means that no script of the game ran. With `scripts: false` there is never a marker. Tell these cases apart by the marker, not by the text of `not_measured`.

### Names

A name of up to 160 characters is shown whole. A longer one is shown as `…`, its last 159 characters, `~` and 16 hexadecimal digits computed from the whole name. The end keeps the script and the line readable. The digits keep two long names with the same ending apart, and they are the same for the same name in every run and on every machine, so sites and suspects match between observations and between runs.

### Metrics

A name ending in `_ms` is wall-clock time in milliseconds on the machine that ran the test. Every other metric is a count or a size, and with the simulated clock the counts repeat from run to run.

| Metric | Meaning |
| --- | --- |
| `virtual_seconds`, `observations` | Game time of the run, and observations kept |
| `step_wall_ms`, `step_wall_avg_ms`, `step_batches` | Time inside the calls that step the engine, the same per frame, and the number of calls |
| `engine_steps`, `engine_step_ms`, `engine_step_avg_ms`, `engine_step_max_ms` | Steps the engine timed itself: how many, their sum, their mean and the longest one |
| `phase_<name>_ms` | Sum of one phase of the step, such as `phase_physics_ms` or `phase_task_threads_ms`. Up to 16, by name |
| `script_wall_ms`, `script_wall_avg_ms` | Time resuming the game's scripts, and the same per frame |
| `script_server_wall_ms`, `script_client_wall_ms` | The same by VM. Every client counts as `client` |
| `script_resumes`, `script_sites` | Resumes, and distinct `[vm] Script:line` sites |
| `harness_wall_ms`, `harness_resumes`, `harness_api_calls`, `harness_instance_new` | Cost of the test's own Luau, kept out of the game's numbers |
| `api_calls`, `api_members` | Engine API calls made by scripts, and distinct members called |
| `instance_new` | Instances made with `Instance.new` |
| `remotes`, `remote_messages`, `remote_messages_to_server`, `remote_messages_to_client` | Distinct remotes, and deliveries by direction |
| `remote_bytes_estimated`, `remote_to_server_bytes_estimated`, `remote_to_client_bytes_estimated` | Estimated size of the arguments |
| `physics_frames`, `physics_ms`, `physics_avg_ms`, `physics_world_steps` | Physics frames covered, time of the physics step over them, the same per frame, and world steps |
| `physics_section_<name>_ms` | One section of the physics step, such as `physics_section_solver_ms`. Up to 8, by name |
| `physics_<count>_last` | World counts at the end: `awake_parts`, `contact_pairs`, `bodies`, `joints` and others |
| `server_heap_bytes_first`, `_last`, `_min`, `_max` | Luau heap of the server VM over the observations. The same for `client_` |
| `server_tasks_*`, `server_connections_*` | Live task threads and event connections. The same for `client_` |
| `server_per_frame_handlers_last` | Handlers connected to per-frame signals at the end. The same for `client_` |
| `instances_first`, `_last`, `_min`, `_max` | Instances in the Play DataModel |

### Lists

A script site is `[server] ServerScriptService.Main:12`: the VM, the script and the line where a resume began.

In `apis`, `inclusive_ms` covers each call from entry to return. A call made inside another one is in both, and all of it is already inside the script time of its resume. These times are shown per member and are never added together or to script time. `calls` is exact. `site` is the line that made most of the calls and `sites` is how many lines made any.

In `created`, `count` is exact and counts `Instance.new` only. In `remotes`, `messages` is exact, and `bytes_estimated` and `largest_bytes_estimated` are estimates.

## Trends and suspects

The run is observed between steps, never inside one: first after one second of game time, then less often as it gets longer, and once more at the end. `trends.frames` holds the frame of each observation and `trends.series` the values read then, with `null` where the engine did not answer. `trends.step_avg_ms` and `trends.step_max_ms` describe the engine steps between one observation and the next.

Each series has a `trend`.

| Trend | Meaning |
| --- | --- |
| `inconclusive` | It says nothing, which is not the same as no change: fewer than four known values, a late rise on fewer than three rises, or a last rise that no observation places |
| `steady` | No value differs |
| `rising` | It never fell, rose at least three times and rose in the last third of the frames it was observed over |
| `settled` | It rose and then stopped, as loading does: no rise in that last third |
| `falling`, `varying` | It only fell, or it went both ways |

### The last third

The last third is a span of frames, not a number of observations, and it is taken over the frames where the value is known. A `null` is skipped, never read as zero and never filled in, and a series whose last reads gave nothing is judged up to its last known value.

Observations are not evenly spaced. They thin out as the run gets longer, the final one can come a few frames after the one before, and a long wait is not observed inside. So the rule is:

- A rise between two observations inside the last third is late, whatever gap came before them.
- No rise since an observation before that third, or none across observations that cover half of it or more, means the count stopped.
- Otherwise the last rise is somewhere between the last observation before the third and the first one inside it. It is late only when the earlier one is less than half a third before the third begins. From further back there is no resolution to tell when the count rose: the trend is `inconclusive` and nothing is suspected.

With observations at frames 60, 120, 180, 240 and 2000 and counts 1, 2, 3, 4 and 5, the last rise is somewhere in 1,760 frames that were not observed: `inconclusive`. With 4 again at frame 2000 it is `settled`. A long wait at the end of a short run, or a run that spent its read budget, leaves such a gap. Shorter steps or a longer run give the last third observations of its own.

### Suspects

`trends.suspects` lists the counts **per script or per signal** whose trend is `rising`: `tasks_by_script`, `connections_by_script` and `connections_by_signal`, on the server and on the first client. Each has `what`, `vm`, `key`, `first`, `last`, `growth`, `observations`, `values` and the `heap` trend of its VM. `suspects_omitted` counts the ones past `top`, and `trends.note` states the rule.

A suspect is a place to look, not a verdict. No rise proves a leak on its own, however large or late: a game that is still loading, spawning or filling its world rises too. A rising heap alone never makes a suspect, because the heap includes garbage not collected yet.

What a count can be blamed on has limits:

- **Per script.** `tasks_by_script` and `connections_by_script` leave out the test's own Luau, so a test that connects or spawns at every step is not blamed on the game.
- **Per signal and per VM.** `connections_by_signal` and the VM totals (heap, tasks, connections and per-frame handlers) still include what the test itself holds. A signal the test connects to at every step can rise for that reason alone.
- **Unknown origin.** A task or connection whose script the engine cannot tell is counted under `?`, and a coroutine that never started under `<not started>`. Such a row can be a suspect, and it names no script.
- **Incomplete rankings.** A count is only compared where it is known. The collector asks the engine for 256 rows of each list and takes a full list as cut. When a ranking was cut, or a row of it could not be read, a name missing from it has no count for that observation: it is not treated as zero, so a name that merely entered the ranking later does not look like growth. In return a name can be left with fewer than the four known values a trend needs. `values` shows those observations as `null` and `observations` counts the known ones, so an empty `suspects` does not show that nothing grew.

## Comparing two runs

The MCP tool can compare a run with an earlier one of the same scenario. A run with `perf` that finished cleanly returns a `perf_id` beside its report. The examples below are abridged.

```json
{"source":"saved","steps":[{"click":"Reroll","times":10}],"perf":true}
```

```json
{"ok":true,"perf_id":"perf-3f6c0a9d2b7e4c18a5d0e1f2b3c4d5e6","perf":{"schema":1,"frames":660}}
```

Change the game, then send the same request with that id as `baseline`.

```json
{"source":"saved","steps":[{"click":"Reroll","times":10}],"perf":{"baseline":"perf-3f6c0a9d2b7e4c18a5d0e1f2b3c4d5e6"}}
```

The result has a new `perf_id` and a `perf_comparison`.

```json
{"baseline":"perf-3f6c0a9d2b7e4c18a5d0e1f2b3c4d5e6","status":"changed","possible_regression":true,
 "noise":{"timing_ms_floor":0.1,"timing_percent":5},
 "runs":[{"device":"default","frames":660,"status":"changed","possible_regression":true,
   "metrics":{
     "api_calls":{"before":1200,"after":1810,"delta":610,"pct":50.8333,"signal":"increase"},
     "script_wall_ms":{"before":40.0,"after":58.5,"delta":18.5,"pct":46.25,"signal":"possible_regression"},
     "step_wall_ms":{"before":100.0,"after":103.0,"delta":3.0,"pct":3.0,"signal":"within_noise"}},
   "metrics_compared":61,
   "scripts":[{"rank":1,"wall_ms":{"before":22.0,"after":39.5,"delta":17.5,"pct":79.5455,"signal":"possible_regression"}}],
   "sites_compared":10}]}
```

- `status` is `equal`, `changed` or `inconclusive`. The report usually lists only changes.
- A time that moved by no more than 0.1 ms or 5%, whichever is larger, is `within_noise`. A larger rise is a `possible_regression`. Counts and estimates are `increase` or `decrease`.
- `rank` is the position in the current `scripts` list. Reordering the same sites is harmless. A different site at the cutoff can make even a repeat with the same `top` inconclusive. Check `sites_unmatched` and the script totals, which remain visible with `signal: "unchanged"` when identical. Only sites listed in both runs have individual comparisons.
- One pair of runs cannot establish statistical significance or prove a leak. Times are wall-clock, so repeat a comparison before acting on it.

For an inconclusive comparison, read the reason at the top level or on each affected device.

```json
{"baseline":"perf-3f6c0a9d2b7e4c18a5d0e1f2b3c4d5e6","status":"inconclusive",
 "noise":{"timing_ms_floor":0.1,"timing_percent":5},
 "runs":[{"device":"default","frames":720,"status":"inconclusive","reason":"frames changed","before_frames":660}]}
```

With `perf` enabled, the MCP host hashes the selected executable in blocks using SHA-256 and checks the file identity and metadata around the run. The comparison is inconclusive if the binary changes, if the host cannot establish its identity or if the earlier reference predates this check. Identical bytes at a different path still match. A clean run with a new binary can become the next baseline. A stored measurement without an executable identity cannot establish equality or a regression.

For each device, the host compares failed asset and HTTP counts, the engine gap total and the signature of the gaps before the display limit. With gaps, `perf.gap_signature` must contain 16 lowercase hexadecimal digits. With zero gaps the key is absent. Changing `limit` or using a compact capture leaves this evidence intact. Different gaps with the same count, a missing signature for reported gaps, or an unavailable or invalid signature make that device inconclusive and suppress its timing verdict.

Other reasons include different frame counts, measurement limitations, sets of metrics or sites, devices or save profile access, and a lack of common positive measured times.

Failures, cancellation, script errors, lost log evidence, skipped or incomplete actions, an unfinished `probe` or `scripts_unavailable` on any device prevent a new `perf_id`. Available measurements remain in the report. A legacy `time cap` stop with requested steps also fails Play even if the binary marked the steps successful. A run without steps can finish normally at its requested duration.

- `baseline` must be a `perf_id` of the same workspace, source, devices, players, profile and scenario options including `asset_auth`. Anything else is an error before the run starts. The same access mode cannot guarantee identical permissions or cache state. Keep `top` the same to reduce changes in the list of sites.
- The workspace keeps up to 32 references for seven days. They contain measurements and opaque identifiers, without script names or paths.
- `perf` and `baseline` are for a new run. They are refused with `run_id`, `report_offset` and `cancel`.
- `baseline` works in the MCP tool only. Other callers have no workspace to keep a reference in, and it is refused there.

## Cost of collecting

- No thread and no GPU work are added. Reads happen on the calling thread between steps.
- Physics is read twice, when the run starts and when it ends.
- An observation asks the engine for the task and connection counts of the server and of the first client, and reads one cached instance count. A run makes at most 12 observations per sample kept, plus the final one.
- The engine's script profile is on only while the run lasts, and is switched off when the run ends, fails or is dropped. A profile the run did not switch on, or that something else took over, is left as it is.

## Limits of f0b32e2a

- A resume is timed whole. There is no time per function or per line inside it, and no sampling profiler.
- The engine keeps the sum and the longest step, not each frame, so there are no percentiles.
- It counts no garbage collection, no allocation and no destroyed instance.
- Profiled runs share one DataModel. For simulated traffic, [isolated replication](play-test.md#isolated-replication) reports delivery counters separately and cannot be combined with `perf`.
- Heap, tasks and connections come from the server and the first client. With more players, the other clients are not read, and script time of every client is summed under `[client]`.
- The script profile and the step phases are shared by the whole process. One run at a time owns them. A run that cannot read the script profile says so in `scripts_unavailable` and `not_measured` instead of mixing numbers or reporting zeros. A profile that something else started again is recognised by its window being shorter than the time the run held it.
- Physics totals belong to the physics world. If it restarts during the run, physics time is left out and `not_measured` says so.
- Times are this engine's on this machine. They rank the scripts of one game against each other and show a change between two runs of the same scenario; they are not Roblox timings.

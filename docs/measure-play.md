# Measuring headless Play

For the coordinator only, during final validation after review and worker shutdown.
Use an offline host, a trusted checkout, native CPython 3.11+ and two previously
verified local release binaries for the same architecture. Keep the binaries,
temporary storage and reports on local disks. Use matching build settings.
The helper does no build, discovery, download, Studio launch or cache cleanup.
It runs trusted code with an isolated working directory and a minimal environment.
It provides no OS sandbox.

On Windows and macOS every slot sets `RAYON_NUM_THREADS=1` and
`CARGO_BUILD_JOBS=1` in the child's private environment. The helper ignores
parent values for both variables and leaves the parent unchanged. Before
launch it checks both settings. Each sample records only those two environment
entries in `child_limits`. The Cargo setting starts no build.

## One sample

From the repository root, substitute the placeholders for **one** invocation.
Use the absolute path to the regular file named `play_test.exe` on Windows or
`play_test` on macOS. Obtain its lowercase SHA-256 from the verified artifact.
Choose a fresh random 32-character lowercase hex series label per machine and
session. Reuse it for the matching samples. Use a new output file each time.

```text
python -I tests/measure_play.py sample SLOT "ABSOLUTE_BINARY" SHA256 SERIES > sample.json
```

| Slot | Binary | Work |
| --- | --- | --- |
| `base-plain` | Base | One game second in normal Play |
| `candidate-plain` | Candidate | Same normal Play |
| `base-scripted` | Base | Two Reroll clicks and one server watch in scripted Play |
| `candidate-scripted` | Candidate | Same scripted Play |
| `candidate-perf` | Candidate | Same clicks and watch with scripts, memory, physics, top 5 and 4 samples requested |

The helper extracts the literal `SCRIPTED_PLACE` from `tests/test_playtest.py`
without importing the suite. In every slot it disables `Players.CharacterAutoLoads`
in the temporary copy to avoid loading avatar assets offline. The scenario hash
includes this change. Measurements exclude character startup and physics.
It uses a temporary Unicode path, fresh local
stores, the default test player (ID −1), HTTP disabled and no capture.
An incomplete log, ungrouped problems or a script error invalidate a run
even with `ok: true`. A display cut (`output_dropped`) is harmless.
The base binary needs no new log or profiling fields.

All three scripted slots include the cost of observing the same server
attribute. The full report must show `Rolls` progressing from 0 to 1 to 2,
with exactly two changes in the repeated click step and two overall. The
helper checks both endpoints and the ordered values. A delivery count alone
cannot establish the effect. This single-player scenario provides no
evidence of isolation between clients. Plain Play uses no watch.

Only the last slot sends `perf`. It requires a v1 report with step timing,
script activity and a final observation at the reported frame. The sample
setting caps retained observations. At 96 frames, expect two observations,
one after crossing frame 60 and one at the end.
Each must include a heap, task or connection reading for each VM.
`scripts_unavailable` invalidates the sample even alongside script rows.
An empty physics ranking is fine with measured timing or final counts.
When only a final snapshot is available, `collection.physics_frames` is
`null`. Missing physics evidence invalidates the sample. The helper checks
structured evidence, leaving general `not_measured` caveats alone.

The helper discards child logs and limits stdout to 256 KiB and stderr to
16 KiB. The 15 s deadline includes launch, checked once process creation
returns. Ctrl+C interrupts the run. Cleanup targets only this child and allows
2 s for reaping. On any failure discard the output and stop the series.

Supervise CPU, memory, disk and GPU pressure throughout. Stop under pressure.
Keep all other builds, tests and measurements idle. Take one sample per slot.
If repeats are needed, keep them separate from first samples, label their order
and compare corresponding passes. Hashing reads the binary before launch.
First samples carry no guarantee of cold caches.

## Compare two saved samples

```text
python -I tests/measure_play.py compare before.json after.json
```

Compare base to candidate within plain or within scripted Play. For incremental
profiler cost compare `candidate-scripted` to `candidate-perf` on the **same**
binary. Keep original records with the comparison. Both files must use local
sample schema 4. The helper rejects older records and missing or unexpected
child limits, even if both files agree. The profiler protocol stays at v1.
The scenario hash covers fixture bytes, both child limits and the request
including any watch. It excludes the temporary path and profiler options.
Scripted records retain the click and watch counts and
`work.server_effect_verified`. They omit the target, expression and observed
values.
The host record includes a digest of the series label and machine name.
Use only original, unedited records from the same machine, OS, architecture,
Python and session. Repeat independently on each platform.

Runs must agree on rounded game time, warning counts and engine gaps. The helper
hashes all recorded gap rows by class, member, kind and count, ignoring order.
It rejects a missing list, extra rows, a display limit hiding any gap or a
total above 30. Only the profiled slot requires a native gap signature for
nonempty lists. A null signature invalidates the sample. The helper never
compares the native signature across builds.

Both clicks must finish on the expected target. The 60 Hz scripted clock
implies at least 96 frames including warm-up and settling. Only the profiler
reports frames directly.
If reported, server-bound deliveries must number at least two. This aggregate
cannot prove which remote fired. Plain Play has no exact frame count.
Small scheduling differences can make a pair inconclusive. Record a rejected
pair as such. The delta is after minus before. Percentages require a nonzero
baseline. One pair cannot establish statistical significance or a leak.

* `wall_ms` spans launch to observed exit on a monotonic clock, including
  startup, output backpressure and polling delay (10 ms sleep plus scheduling).
  Monitoring adds contention. User and system CPU milliseconds cover the child.
  The settings in `child_limits` describe the launch configuration. The helper
  leaves CPU utilization percentage and total thread count unmeasured. The
  engine can create threads outside Rayon.
* Windows uses the CPython child handle, `GetProcessTimes` (100 ns ticks),
  `K32GetProcessMemoryInfo` and `GetProcessIoCounters`. The largest observed
  peak working set in bytes can miss the final interval. Transfers are logical
  bytes and can include pipes.
* macOS uses `wait4` for this PID. Peak resident memory is in bytes and block
  counters count operations where available. Two zero block counters are
  omitted because availability is uncertain. Both platforms report high-water
  marks, distinct from current memory.
* Missing counters stay unmeasured. GPU use and physical disk bytes are outside
  the helper. For complementary observations use existing Task Manager and
  Resource Monitor views on Windows or Activity Monitor on macOS. Distinguish
  host disk activity from process transfers. Record the source and sampling
  interval separately. Leave unattributable or missed peaks unmeasured.
  Avoid enabling rendering or extra tracing for these runs.

# API diagnostics in headless Play

Set `strict_apis` to the JSON boolean `true` in the [play_test](play-test.md) request. The default is off. This option alone keeps the plain clock. It neither opens a save profile nor requests a capture. Omit the field or use `false` for the existing report. The binary rejects other types before opening, resetting or seeding any profile.

```json
{"file":"blank.rbxlx","seconds":3,"probe":"return game.Genre","strict_apis":true}
```

The example probes a known default read on the pinned engine. With strict diagnostics enabled, the Python host rejects an older binary's reply that omits the root `api_diagnostics` field. Check the [selected binary](mcp.md#binaries) before retrying. An invalid request or startup failure also returns an error.

| Status | Meaning | Effect on `ok` |
| --- | --- | --- |
| `fail` | A recorded `stub`, `default-only` read or `write-ignored` operation was used. | Sets false |
| `inconclusive` | Only uncertain evidence, an incomplete run or probe, an unavailable snapshot, or Edit without Play. The labels `event-unwired` and `callback-unused` alone give no proof of a stimulus. | Sets false |
| `pass` | The run completed without a disqualifying **recorded** gap. Coverage is partial. | Preserves the execution result |

Check assertions, output errors, assets and `not_covered` separately. A failed [visual comparison](visual-comparison.md) makes Play incomplete for strict diagnostics.

## How the host checks a pass

The host checks `ok: true` and `api_diagnostics` with `status: "pass"`, `coverage: "partial"` and no `reason` at each applicable level.

- **Individual run.** One device reports directly at the root. Each run needs `complete: true`, a nonnegative integer `fired_names` count and integer zeros for `failures`, `uncertain` and `invalid_rows`. A requested or reported probe must have `finished: true`, a `value` field (including `null`) and no `error` field.
- **Multiple devices.** Expect one entry in `runs[]` per requested device, each meeting the individual requirements. The root diagnostic uses integer zeros for `failed_runs` and `inconclusive_runs`. It has no `complete` requirement. The binary gives `fail` priority over `inconclusive` when aggregating.

If a reported pass lacks evidence or contradicts a device result, the host marks it `inconclusive` and sets `ok: false`. Explicit failures remain visible on the affected runs. With a valid `perf` report, MCP keeps the measurements, marks the comparison inconclusive and issues no new `perf_id` for either a failed or an inconclusive strict result.

## What time a pass covers

In plain Play a probe starts immediately. Its return ends the run, even if most of `seconds` remains. In the example above, a quick response says nothing about calls that might occur later during startup. Check `played_seconds`. To observe the whole interval, omit the probe. Without one, completion requires the requested game time within the plain clock's 0.05 s allowance. An interrupted run or a missing or failed probe reply cannot pass.

Scripted Play counts its 0.5 s warm-up toward `seconds` and steps at 60 Hz. Budget for the input, its release, any required waits, delays between steps and repetitions, and the final condition. A coordinate click takes three frames. With `seconds: 1`, two such clicks run out of time during the first click's default 0.5 s delay. Set `seconds: 2` to allow both.

Work that finishes on the last frame is complete. The implicit settling delay after the last action can use just the remaining frames. An explicit delay that is due must finish. Zero waits need no frames. Positive waits round to the nearest frame with a minimum of one.

If a required advance is cut short, even in an optional step, check `failed_step` (one-based), `steps[].ok`, `why`, `done` for partial repetitions and `steps_skipped`. A clock stop prevents further input, the final probe and the automatic layout audit. Inspect partial measurements and any saved images separately. A cut run cannot pass strict diagnostics or serve as a visual reference. Older reports claiming success with steps and `stopped` set to `time cap` or `time cap (… s)` are unreliable. An idle run that reached its requested duration is complete.

## Reading evidence

The binary evaluates the full snapshot before the legacy `engine_gaps` filter and display limit. The short and full legacy formats stay available. Strict diagnostics show failures first, up to the smaller of `limit` and eight rows. `failures`, `uncertain`, `invalid_rows`, `excluded_helper_rows` and `omitted` count rows. `complete` concerns execution. `coverage` is partial for Play and unavailable when no snapshot exists.

With [performance collection](performance.md), each run adds `perf.gap_signature` for nonempty `engine_gaps`. Its 16 lowercase hexadecimal digits summarize all retained class, member, kind and count tuples before the display cut, independent of order and script names. The gap snapshot includes final reads even though the timing window ends before them. Use this comparison hint only with the same binary. It can collide and cannot establish parity.

Zero recorded gaps omit the key. A missing or malformed snapshot, uncertain helper filtering or excessive input yields `null`. The signature accepts up to 8,192 gap rows and 8,192 fired names, 1,024 bytes per API field or event name and 4,096 bytes per sampled location. A null signature or a positive gap count without a signature leaves performance coverage inconclusive.

Each item preserves the engine's class, member, kind and total `count`. For events that count measures subscriptions or waits. It cannot establish delivery. The engine samples the first 64 uses per row and retains up to eight locations. Diagnostics show up to two by descending sample count, with ties sorted by location. Locations are opaque engine labels clipped to 160 characters. No side or line is inferred. A mixed row's total includes helper uses. `helper_samples` counts identified samples only. `attribution` describes how much of the count the displayed sites and helper samples explain.

The five labels above match exactly, including case. Any other kind remains inconclusive, even if its name contains a familiar fragment. A scripted row can be excluded only when a known kind is fully accounted for by exact `play_test:<line>` helper samples. Helper-only samples below the total leave attribution inconclusive. A known fallback with no locations still fails, with attribution unavailable.

`engine` is a generic location with partial attribution. It supplies no script line. Other locations require a positive decimal line number. Malformed samples, too many locations or sample totals exceeding either the occurrence count or 64 count as invalid rows and prevent a pass.

### Limits of f0b32e2a

- The engine can suppress event rows by fired name across classes. `fired_names` counts names where available. Suppressed rows cannot be counted or reconstructed.
- `RequestStreamAroundAsync` can return without loading, and the local MemoryStore can ignore expiration and queue semantics without emitting a gap. A clean snapshot cannot certify those operations. Source text, reflection and a successful return cannot establish their use or fidelity.

### Missing evidence and display limits

The pinned engine numbers output from 1, increments once per line and drops the oldest lines when its queue exceeds 20,000. A gap between reads can hide an error or reply. Play sets `log_incomplete` on a sequence gap, lost reply signals, incomplete kick records or problems it could no longer group within the host limits. Inspect `sequence_gap`, `signals_lost`, `kicks_incomplete` and `ungrouped`. Counts such as `errors_seen` cover only observed lines. The run has `ok: false`, cannot pass strict diagnostics or visual comparison and is ineligible for a performance reference.

`output_dropped`, `problems.more`, `errors_more` and `warnings_more` describe bounded display or sample retention. These alone do not invalidate a run. The fixture recorder checks errors and completed steps independently. It rejects any `log_incomplete` field or incomplete probe even alongside a success flag. The same guard applies to recordings carrying these fields at the root. An explicit strict failure remains a failure.

## Differential fixtures

The [comparator](../tests/fixtures/api_parity/compare.py) uses only Python's standard library. It never opens Studio. Recording creates a blank temporary place, runs each selected case in a separate local process in sequence and collects only typed observations and API statuses. There are no real saves, HTTP requests by the fixtures or GPU steps. Substitute the actual local build for `BUILD` and the actual Studio version for `REPLACE_WITH_STUDIO_BUILD`. Empty labels and both placeholders are rejected. The comparator cannot verify the origin of a supplied recording.

```sh
python tests/fixtures/api_parity/compare.py --record BUILD --case can_query > candidate.json
python tests/fixtures/api_parity/compare.py --case can_query studio.json candidate.json
```

Omit `--case` for the six default cases below. Repeat it to select individual cases, including the optional ones. Use the same selection for recording and comparison. Recording exits 0 for clean API statuses and valid observations and 2 otherwise. Only comparison issues a parity verdict.

Comparison evaluates every selected case. Any measured difference or explicit strict failure takes priority (exit 1). Otherwise, an inconclusive case makes the result inconclusive (exit 2). Only a pass on every case returns 0. Matching observations for `streaming` or `visibility` remain inconclusive, so the default set, which includes `streaming`, cannot return 0 in comparison mode.

The recorder checks the full Play report for each case before saving an observation.

- A clean result requires a [single-run strict pass](#how-the-host-checks-a-pass), `stopped: "steps done"` and an integer zero in `problems.errors`. An explicit strict `fail` survives even if the run is incomplete. A completed run with a strict failure or uncertain coverage can still supply useful measurements.
- Every requested action must succeed exactly once in order, with a one-based integer `i`, the expected action label and the correct participant. For `input` this means setup, a numeric `click` at `[120, 120]` and readout. Only readout steps supply values. Play omits `as` for the first player and server steps and emits `as: 2` for the second client.
- Play displays `run` text up to 80 Unicode characters. Longer labels contain the first 79 characters and `…`. Matching that label cannot verify the rest of the code or the execution side. Multiplayer fixtures also check the side and player during execution.
- `output_dropped` and `problems.more` alone limit presentation. A `log_incomplete` marker, interrupted probe, skipped action or failed step invalidates the observation. The saved format omits raw steps, so record older candidates again to apply these checks.

Supply independently observed reference data from a disposable, unpublished Studio Play session. Use one player, a blank world, deferred signals and streaming enabled. Record the Studio build and the return objects of the same fixture bodies. Run the input setup on the client, click once at viewport (120, 120) with a mouse, then collect the client result. Run the other Studio cases on the server. Keep MemoryStore exclusively in local `play_test`. The following empty template contains no reference observations.

```json
{"source":"studio","version":"REPLACE_WITH_STUDIO_BUILD","cases":{}}
```

| Case | Reference and observations |
| --- | --- |
| `scheduler` | [task](https://create.roblox.com/docs/reference/engine/libraries/task) and [RunService](https://create.roblox.com/docs/reference/engine/classes/RunService). The body records `start` first, `return` once and `heartbeat` last. Require both `spawn` and `defer` once in the reference. Use their observed positions in `order`. |
| `deferred` | [Deferred events](https://create.roblox.com/docs/scripting/events/deferred). The reference requires `synchronous` equal to zero. Each fired handler can contribute its label (`disconnect` or `destroy`) at most once. Keep the observed `order`, including an empty string if neither handler ran after disconnection and destruction. |
| `can_query` | [Raycasting](https://create.roblox.com/docs/workspace/raycasting). Check that the reference hits `Near` before disabling queries on the nearer block and `Far` afterward. A candidate `miss` is a measured difference. |
| `input` | [GuiButton.Activated](https://create.roblox.com/docs/reference/engine/classes/GuiButton). Both `front` and `back` must be nonnegative integer counts. Require one activation in total for the single reference click. The Studio observation determines the recipient. |
| `memory_store` | [MemoryStoreHashMap](https://create.roblox.com/docs/reference/engine/classes/MemoryStoreHashMap). The contract requires `present` immediately and `expired` after two simulated seconds for a one-second TTL. This is a local contract check, with no Studio observation. |
| `streaming` | [Instance streaming](https://create.roblox.com/docs/workspace/streaming). Require `enabled` in the reference. Compare `enabled` and `accepted` separately from delivery. |

All fields are discrete strings, integers or booleans. A reference with no button activation or missing scheduler callbacks leaves the case inconclusive. The same candidate results against a valid reference are differences if the body completed. Exact equality also detects reordered callbacks and wrong hits. The TTL probe waits one extra simulated second to avoid sampling the expiry boundary. No frame durations or wall times are compared.

### Optional cases

```sh
python tests/fixtures/api_parity/compare.py --record BUILD --case remote_event --case remote_function > routes.json
python tests/fixtures/api_parity/compare.py --case remote_event --case remote_function studio.json routes.json
```

Select `visibility` and `lifecycle` the same way. Each case uses a fresh temporary place. The three multiplayer cases request `players: 2` in a shared DataModel and use `as` to choose the client. [Isolated replication](play-test.md#isolated-replication) has separate local scenarios. The recorder requires two distinct, nonblank player names in the full report, checks the execution side and actor, and reads each result from the indexed step for its role. It discards player details, paths, scripts and console output.

Each case requests eight simulated seconds and 30 real seconds. Multiplayer steps have a four-second simulation budget each within that cap. Object discovery waits up to two seconds and the end marker and invocation each allow up to 60 resumptions. A timeout leaves the case without an observation. These bounds measure no latency.

| Case | Evidence and interpretation |
| --- | --- |
| `remote_event` | [RemoteEvent](https://create.roblox.com/docs/reference/engine/classes/RemoteEvent) routing only. Client 1 sends `("alpha", 11, false)`, `("beta", 22, true)` and `("end")`. The server targets client 2 for the payloads and broadcasts the final marker. Each receiver records the exact tuples in order as `A`, `B` or `E`. A wrong sender at the server or a malformed tuple produces `?`. The marker proves both listeners worked. The reference must show `ABE` on the server and client 2 and only `E` on client 1. A missing marker leaves insufficient evidence. The check covers this burst through the readout and makes no claim about later delivery. |
| `remote_function` | [RemoteFunction](https://create.roblox.com/docs/reference/engine/classes/RemoteFunction) routing only. Client 2 calls `InvokeServer("double", 6, false)`. The server records `request` for one exact request from client 2. Other results are `wrong_sender`, `wrong_arguments` or `duplicate`. The client records a boolean for the exact returned tuple `(12, true, "ok")`, including arity. Require a valid request and a true response check in the reference. |
| `visibility` | [ReplicatedStorage](https://create.roblox.com/docs/reference/engine/classes/ReplicatedStorage). Observe the same folder's `marker` string and local `child` presence on both clients before the change, then on client 1, server and client 2. Client 1 writes `client1` and creates the child. The reference must show `server` and no child everywhere except client 1 after the write. Differences identify affected roles. Even identical observations are inconclusive because this case shares a DataModel. |
| `lifecycle` | [Instance](https://create.roblox.com/docs/reference/engine/classes/Instance) on the server with one player. Check a distinct cloned child (`copied`), exclusion of a non-archivable child (`skipped`), detachment of the original tree (`detached`), rejection of reparenting a destroyed child (`locked`) and survival of the copy (`survived`). All five reference controls must be true. |

These criteria validate a reference independently obtained in Studio. A missing or malformed observation, or a reference that fails its controls, leaves the case inconclusive unless strict diagnostics already failed. A recorded difference against a valid reference fails even if API coverage is uncertain. A `routing_only` match covers these calls and their recipients. Client isolation, real replication, streaming delivery, network ownership and latency remain unverified.

### Collect an independent Studio reference

1. Create a fresh blank, unpublished local place for each case with deferred signals and streaming enabled. Keep HTTP and access to Studio API services disabled. Use a local Play session for `lifecycle` or [Server & Clients](https://create.roblox.com/docs/studio/testing-modes) with exactly two simulated clients for the other three. Use separate sessions for each case. Discard the place and sessions afterward.
2. For two clients, assign roles once on the server after both have joined. In the server command bar run `local list = game:GetService("Players"):GetPlayers() assert(#list == 2) for i, member in ipairs(list) do member:SetAttribute("ParityRole", i) end`. On each client identify the window by printing only `game:GetService("Players").LocalPlayer:GetAttribute("ParityRole")`. Proceed only after observing roles 1 and 2. Never record names, IDs or a full log.
3. Run each [fixture body](../tests/fixtures/api_parity/) in its indicated command bar in order, waiting for each command to finish. Bind locals again in each command. For multiplayer server commands prepend `local p1, p2 for _, member in ipairs(game:GetService("Players"):GetPlayers()) do if member:GetAttribute("ParityRole") == 1 then p1 = member elseif member:GetAttribute("ParityRole") == 2 then p2 = member end end assert(p1 and p2)`. On either client prepend `local player = game:GetService("Players").LocalPlayer`. Wrap the file body in `local function observe()` and `end` on separate lines, then call `observe()` for setup or use `print(game:GetService("HttpService"):JSONEncode(observe()))` for a result. JSON encoding is local. Setups and sends produce no observation.
4. Save only the returned JSON values under the case name in the empty Studio template above, using the keys below. Enter the actual Studio build. Leave the case absent on an error, timeout, missing role or ambiguous result. Never copy the candidate or the criteria into a reference.

| Case | File stems in execution order and keys to save |
| --- | --- |
| `remote_event` | Run `remote_event` on the server, client 1 and client 2. Then run `event_send` on client 1. Run `event_result` on the server, client 2 and client 1 and save as `server`, `client2` and `client1` respectively. |
| `remote_function` | Run `remote_function` on the server, then `function_invoke` on client 2 (save as `client2`) and `function_result` on the server (save as `server`). |
| `visibility` | Run `visibility` on the server. Run `visibility_read` on client 1 and client 2 (save as `before1` and `before2`). Run `visibility_write` on client 1. Repeat `visibility_read` on client 1, the server and client 2 (save as `client1`, `server` and `client2`). |
| `lifecycle` | Run `lifecycle` once on the server. Save its complete return object directly under `lifecycle`. |

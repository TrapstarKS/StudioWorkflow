# Headless Play tests

Call the `play_test` MCP tool with a small trusted place file first. In a configured workspace this needs no Studio session, observer, Open Cloud key, persistent save or GPU. A relative `file` starts at the workspace root. For a startup check use `{"file":"sample.rbxl","seconds":3}`.

Use a matching Python host and native Play from this revision. See [binary selection](mcp.md#binaries) and [setup and repair](setup.md#native-tools). The [1.8.7 release notes](release-1.8.7.md) cover that release only. Check the loaded host and executable versions if an option is missing, especially before relying on `create_folders`.

By default, players share a DataModel. For separate client worlds and simulated latency, use [isolated replication](#isolated-replication) with its own request format. The other examples in this guide use ordinary Play.

For scripted scenarios, send actions in order and assert the outcome. The example below assumes an authorized live connection. For a local test, add `"file":"sample.rbxl"` to any example that omits both `file` and `source`.

```json
{"steps": [{"click": "Reroll", "times": 10}], "watch": {"trait": "player:GetAttribute('Trait')"}}
```

## Validate before running

Add `"validate_only":true` to a new `play_test` request or use the CLI. The host checks local file metadata, device settings, actions and capture limits offline. It checks the paths and sizes of explicitly selected scripts. A full overlay is inspected during the run. Validation uses no queue slot or task budget and never exports or downloads a place, starts Play or executes Luau.

```sh
studioworkflow play-test --file sample.rbxl --mode check --seconds 3 --validate-only
```

Check `mode`, `devices`, `players` and `limits`. Per device, `steps` counts action objects, `repetitions` expands repeats and video durations, and `captures` counts all requested frames. Validation leaves script syntax, place contents, permissions and runtime behavior unverified. Omit `validate_only` to launch.

Use `validate_only`, `worker`, `queue_wait`, `task`, `script_root`, `create_folders`, `save_report`, `baseline` and `sheet` only on new ordinary requests through the Python host. Leave them out of polls, cancellations and isolated replication.

### Plan several cases

Save this as `plan.json` next to a trusted local fixture. Each case overrides whole fields in `defaults`. Give 1–128 cases unique printable names of 1–96 characters without surrounding whitespace. Omit `wait`, `run_id`, `report_offset`, `cancel` and `validate_only` at the request level.

```json
{
  "defaults": {"file":"sample.rbxl","mode":"check","seconds":3},
  "cases": [
    {"name":"startup"},
    {"name":"phone startup","device":"phone portrait"}
  ]
}
```

```sh
studioworkflow play-plan plan.json
studioworkflow play-plan plan.json --run
```

Run from the workspace root or set `--root` before the command. The plan filename is relative to the current directory (`-` reads stdin). Place paths are relative to the workspace. The first command validates and groups cases with similar requirements. Inspect each case's `status` and `runnable`. Grouping never combines simulations.

Put shared `steps` in `defaults` to let the planner reuse structural checks within this plan. It still checks each case against its player count, file and viewport. Group requirements longer than 512 bytes per JSON value appear as SHA-256 digests. Play receives the original selection.

With `--run`, any invalid case prevents launch. Only cases with an explicit local `file` and `mode: "check"` can run. They run in input order with compact verdicts and stop at the first failure. Other cases are skipped. Success requires every case to pass.

## Check a local file

Use a trusted disposable file. This runs game code in scripted Play without a renderer. For syntax alone use `check_syntax`.

```json
{"file":"sample.rbxl","mode":"check","seconds":3,"report":"verdict"}
```

```sh
studioworkflow play-test --file sample.rbxl --mode check --seconds 3 --report verdict
```

- Use local players only. Omit `user` or use zero or a negative ID. Omit captures, asset options, profiles, seeds, game HTTP, `perf` and isolated replication. Check mode takes the simulation offline. Host acquisition is separate. Always specify `file` for a local test because omitting the origin in MCP selects live Team Create.
- Check mode fails on reported script errors or an incomplete requested probe. Assert the intended behavior separately. A successful probe returning `false` can still be a complete probe. Read per-device evidence when relevant.
- `report: "verdict"` asks for a compact result. Inspect `ok`, `error_count`, up to three error samples and any failed step, partial result or timeout. A large probe value can be omitted. For overlay details, warnings, assets, screenshots or full probe output, choose `short` (default) or `full` at launch. A consumed verdict cannot expand into a full report on a later poll.

### Queue and task budgets

Before running several checks, inspect the [Play queue and task budgets](play-control.md). CLI and MCP hosts for the same local user share the queue. A busy or paused queue refuses a new run by default. Set `queue_wait` to allow up to 600 seconds for a slot. MCP `wait` separately controls how long the call waits for a reply. When present, `queue_ms` records the time spent waiting for admission.

```sh
studioworkflow play-control --action status
studioworkflow play-test --file sample.rbxl --mode check --seconds 3 --task startup --queue-wait 15
```

While queued, poll the same MCP `run_id`. The one-based `queue.position` is a snapshot and can lag behind changes. Earlier eligible requests have priority. A project at capacity can be skipped. A pause leaves the deadline running, and a change of project identity invalidates the ticket.

Choose a `task` label of 1–64 ASCII letters, digits, dots, hyphens or underscores, starting with a letter or digit. Only a configured task budget limits that task's total runs. Waiting and polling cost no attempts. Admission consumes one attempt even if preparation fails or a worker reuses a verdict. An exhausted budget stops the request even while queued.

### Guest workers and fresh runs

MCP and `play-plan plan.json --run` can use native `play_test --serve` workers automatically. A worker can keep a parsed place between jobs. Each simulation starts with the current script selection. Omitting a previous replacement restores the saved script. `place_cache_hit: true` means the worker matched the file path and content. Only `reused: true` means it returned an earlier result.

Leave `worker` at `"auto"` for normal use. To investigate a process failure, repeat a trusted scenario with `"worker":"dedicated"` (CLI `--worker dedicated`). This gives the job its own process and bypasses the worker pool. Check `worker_mode` for `pooled` or `dedicated` when reported. Both use the same queue and task budgets. On Windows, a dedicated run can report `worker_peak_bytes`, the peak committed memory of its Play process tree.

A worker may reuse its last clean check for **less than 30 seconds** when place bytes, request and applicable script contents match. This requires a small report (up to 64 KiB), no `device`, `probe`, `watch` or `until`, no full report and either no steps or only numeric waits. Errors, warnings, script output and incomplete runs prevent reuse. Set `force: true` on a new check (CLI `--force`) for fresh execution, especially when time or randomness matters. It does not flush parsed files or asset caches. Ordinary Play and captures do not reuse a previous verdict.

The pool allows up to two guest workers per workspace and four per host process, separate from [active job limits](mcp.md#independent-plays). Workers retire after 12 jobs, 60 seconds idle or five minutes of age. A place over 256 MiB, an unavailable slot or incompatible options can use a one-shot process. Checks use a separate network policy. A run with `asset_auth` has workers of its own, each for one account, workspace and place. Profiles, seeds, HTTP, performance collection and isolated replication stay outside this pool. Independent CLI invocations do not share a resident worker. A lost reply after dispatch does not trigger automatic resubmission.

A malformed worker response, including duplicate JSON fields or contradictory success and error fields, ends that request. A missing result does not show that Play never started. Check the report and any local profile before another run.

A Play that fails its test keeps its worker. A failed step, a script error, a kick, a time limit or an incomplete picture says nothing about the process, and the next Play starts from a clean copy of the place with its own engine, saves and asset run. A worker ends early when the process itself is in doubt or too large, and the report of that Play names the reason in `worker_retired`:

| `worker_retired` | Meaning |
| --- | --- |
| `engine fault`, `graphics fault` | The simulator stopped by itself, did not confirm its stop or left a picture unfinished on the GPU. |
| `incomplete log` | Output was lost, so the report is incomplete. See `log_incomplete`. |
| `run error`, `account not confirmed`, `temporary files left` | The request failed, the Studio account did not match or the cleanup did not finish. |
| `memory N MB`, `memory unknown` | It held more than 1.5 GB after it gave back what it could, or the system did not say how much. A place this large opens again on the next Play. Only an older binary answers this: a current one sends its report before it frees the place, the host measures it five seconds later or when the next Play comes, and a process too large ends then without a word. |
| `run limit`, `age limit`, `another process waits for this place` | Normal limits. |
| `live export used once` | Another run was playing `<place>-last.rbxl`, so this one played an export of its own. |
| `told by play_test` | An older `play_test` binary, which ends its worker after every failed test and gives no reason. [Update it](setup.md#update). |

## Where Play spends time

For scripted Play use `time.phases_ms` on the run or each device in `runs`. These are elapsed milliseconds inside the scripted runner. The first three phases together measure preparation before the scenario. Export, initial worker loading, authenticated asset preparation before the runner and MCP delivery can add time outside these phases. Edit and offline check mode omit them.

| Phase | What it covers |
|---|---|
| `load` | Waiting for the previous engine to settle and preparing the device's place copy |
| `engine` | Launching the simulation |
| `warmup` | Preparing the interface and running the initial frames |
| `scenario` | Steps, observations and waits through the last sample |
| `finish` | Final probe, diagnostics, layout audit and shutdown work before the report |

On ordinary MCP Play, `worker_fallback` explains why a one-shot process was needed, for example `profile`, `perf` or `workers busy`. A worker can load a different file and report `place_cache_hit: false` while staying in the pool. `worker_retired` describes a worker that stopped after a job. Each new simulation starts with fresh game state.

A synchronous read such as `{"run":"return workspace.Name","every":0}` skips the usual half second of simulated time after the action. When the next step needs an effect of the action, wait for it with `expect`. If a server call to `BindableFunction:Invoke()` stalls, check for a server handler and remember that ordinary Play shares the client tree. Use [isolated replication](#isolated-replication) to check whether the server would see that instance.

## Asset access and player identity

Choose the place, asset permissions and simulated player independently. Use trusted inputs. Running scripts can observe the simulated identity and any content they load.

| Decision | Default for a disposable file | Optional choice |
| --- | --- | --- |
| Place | `file` reads the local copy | `source: "saved"` with an authorized Open Cloud key retrieves a Roblox save. Check `place_source.version`. |
| Assets | Omit `asset_auth` for ordinary guest access | `"asset_auth":"studio"` requests the local Studio account's existing access to supported assets. |
| Player | Omit `user`, `players` and `profile` for the local guest | `"user":"-2"` simulates another local ID. A username or positive UserId string simulates a Roblox identity, including your own if explicitly chosen. |

Using the Studio account for assets does not open a Studio playtest, change the Studio account or grant the simulated player that account's credentials. Choosing `user` does not log anyone in, authorize assets or fetch player saves. Scripts can still branch on the chosen name or ID. A public name or positive ID lookup can use the network even with in-game HTTP off. Use a negative test ID for a local identity. Omit profiles for a fresh start because a profile can retain an earlier identity and data.

With authorization, try a guest on a local copy. To simulate a specific player, add `"user":"-2"` or replace the value with the desired username or UserId string.

```json
{"file":"sample.rbxl","asset_auth":"studio","seconds":3}
```

For a capture, opt in explicitly. A frame can include private content. Keep it local.

```json
{"file":"sample.rbxl","asset_auth":"studio","mode":"play","steps":[{"capture":{"region":[0,0,300,200]}}]}
```

The public alias `asset_account: "studio"` (CLI `--asset-account studio`) has the same scope. Use one spelling. Conflicting values are refused. Leave `allow_http` off and omit seeds, `seed_from_real` and `replication` for this option. Never supply cookies, tokens or passwords. Do not connect, take over, change account or close Studio after an error.

### Asset scope and diagnostics

Use a regular local `.rbxl` or `.rbxlx` file without links, network paths or `..`. By default, the native tool looks for IDs in supported mesh, texture, image, sound and animation properties in the saved document. Selecting [specific paths](#select-assets-for-one-screen) can also identify literal references in saved scripts. A candidate still needs authorization. Local overlays cannot grant access.

With `asset_auth: "studio"` the scope also covers content found by reflection anywhere in the saved place and IDs that scripts set while the Play runs, under the same limits and the same Roblox permission checks. `asset_rest: "skip"` still leaves out everything that was not selected.

A Play with `asset_auth: "studio"` can reuse a process of the same workspace, verified account and place. The game state is new on each call. The process ends when the account changes or signs out, when it uses too much memory or after 60 idle seconds. Persistent profiles, HTTP, `seed_assets`, performance and replication runs always get a process of their own.

With `asset_auth: "studio"`, `asset_limit` accepts a JSON integer from 1 to 16,384 distinct IDs (default 16,384). Start with a small representative fixture. The process deadline, per-item limits, unsupported formats, conflicting types, redirects or a changed Studio session can cut coverage short. Check [partial coverage](recording.md#investigate-missing-content) even if simulation starts. See [`seed_assets`](recording.md#prepare-assets-without-play) to prepare content without executing scripts.

Private cache entries live under `.studio-workflow/private-play-assets-v2/`. The older `private-play-assets-v1/` stays untouched and private. The native tool looks for an existing state directory containing the file, beside it or in an enclosing configured workspace with `studio-workflow.json`. Without one, ordinary Play skips persistent reuse and `seed_assets` refuses preparation. Within a workspace, trusted `source: "saved"` downloads can reuse content across versions of one place under the same Studio account. The host supplies the configured place identity. Ordinary files of a workspace share content with each other under the same account, wherever each one is and whatever its name, so a new variant of a test place downloads only what it adds. They do not share with saved versions, even when a name resembles a downloaded save. A grant stays with the file that asked for it. A cache hit never grants access. Each new run must authorize saved references again. This gives scripts no account credentials or general asset access. Jobs needing the same entry can contend. Treat the cached bytes as private even after sign-out. Exclude them from version control, shared backups and diagnostic bundles. Avoid deleting them during active runs.

Within one authorized run the broker can share a successful grant for matching content. A missing or damaged entry can require another grant. Preparing with `seed_assets` can warm the byte cache for a later Play. It grants no permission to that Play. Keep `asset_auth: "studio"` explicit on each authorized request. Plays running under the same local user share up to 64 concurrent transfers. The jobs of a workspace also share an HTTP 429 pause, even with `asset_cache: "off"`. Without shared state, expect only process-local coordination. Let the cooldown pass before retrying a small selection.

| Evidence | Interpretation |
| --- | --- |
| `asset_auth: "studio"` and `asset_access.scope: "saved_static"` | The requested preparation ran. Inspect `authorized`, `cache_hits`, `downloaded` and `bytes`. A hit still requires authorization for this run. Zero recognized IDs proves no asset coverage. |
| `asset_report.broker` | Compare `grant_requests`, `grant_hits` and `http_429`. A grant hit within this run and a byte cache hit measure different things. |
| `asset_summary` | One line at the top of a report with a capture or an asset problem, such as `Assets · 10 requested · 7 ready · 1 pending · 2 refused · main reason HTTP 403`. A `?` means that this binary does not report the total. |
| `asset_scope` | `limited: true` means that the Play reached `asset_limit` and took `asset_paths` and UI first. `seed_assets` refuses such a scope instead. `runtime`, when present, counts IDs set by scripts, inside the same limit. Compare `asked` with `static`. `batch` prepares the seed selection and `on_demand` covers requests during Play. `outside` counts IDs outside the saved scope. Read `time_limit` and `byte_limit` separately from `network`. `complete` covers only the IDs asked for. |
| `player` | Inspect the simulated identity separately. With a fresh guest expect `Player1` and ID `-1`. |
| HTTP 401, 403, 404 or 429 during preparation | Check [individual failures and session verification](recording.md#investigate-missing-content) separately. A single 401 cannot establish that a session expired. Report the specific failure without exposing private details. |
| `assets_failed` and `asset_failure_count` | Failed tries, and the different assets behind them. A script that asks for one refused image in every frame raises only the first number. [`quality.assets`](#review-frames-side-by-side) tells which failures a picture shows. |
| `asset_note` or incomplete capture counters | Check loading, format support and timing. Missing content alone cannot prove denial. A successful simulation does not establish visual fidelity or live permissions. |

For restricted content, prefer explicit Studio asset access when authorized. The loader accepts supported multi-segment Roblox CDN paths. Keep signed addresses private and out of logs. Treat `http_429` as a signal to pause. For targeted retries see [failed IDs and negative cache entries](recording.md#retry-a-subset).

When present, `hints` can point to failed authorization, unsupported `Script.Source` reads, `PreloadAsync` timeouts or a short recording. These suggestions depend on the available evidence. Check the actual step, `probe_note`, asset counters and any video verdict. Absence of a hint cannot rule out a problem.

### Run from the command line

With the intended venv active, use `play-test`. Substitute the absolute workspace path for `WORKSPACE`. The second command requires permission for assets. The third additionally needs authorized access to the saved place and a configured alias.

```sh
studioworkflow --root "WORKSPACE" play-test --file sample.rbxl --seconds 3
studioworkflow --root "WORKSPACE" play-test --file sample.rbxl --asset-auth studio --user -2 --seconds 3
studioworkflow --root "WORKSPACE" play-test --source saved --place demo --asset-auth studio --seconds 3
```

Choose one of `--file`, `--source saved` and `--source live`. The last requires a connected Team Create observer. For a file with mirror edits, supply `--place demo` and either [`--script PATH`](recording.md#overlay-selected-scripts) for individual files or `--local-scripts` for the entire mirror. A [separate script tree](#use-a-separate-script-tree) takes `--script-root DIR`. Pass `--steps` a JSON array as one argument, `@FILE` or `-` for stdin.

The CLI waits for a JSON result and exits nonzero on failure. Check the result for script errors even after exit zero. For asynchronous jobs, see [independent Plays](mcp.md#independent-plays). The lower-level native `play_test` reads one JSON request with `file` from standard input. It also accepts `--asset-auth studio`. Use the Python host for workspace routing, saved-place retrieval and the host options above.

## Select assets for one screen

Check that the loaded `seed_assets` and `play_test` schemas and native tool implement the [asset contract introduced in 1.6.0](release-1.6.0.md). Use only a trusted copy and explicit permission for Studio asset access. First send this to `seed_assets` to prepare a small screen without running game code.

```json
{"file":"sample.rbxl","asset_auth":"studio","asset_paths":["StarterGui/Menu","ReplicatedStorage/UI"],"asset_rest":"skip","asset_bytes":16777216}
```

Then request one frame with `play_test` on a GPU-capable host. Linux needs no graphics card, only [the Vulkan packages](setup.md#linux). Use the same saved document and account. A file cannot supply authenticated place identity. For a configured, authorized saved version, replace `file` with `"source":"saved","place":"demo"` in both requests and check the version.

```json
{"file":"sample.rbxl","asset_auth":"studio","asset_paths":["StarterGui/Menu","ReplicatedStorage/UI"],"asset_rest":"skip","asset_bytes":16777216,"mode":"play","steps":[{"capture":{"wait_assets":5}}]}
```

| Option | Meaning |
| --- | --- |
| `asset_paths` | 1–128 distinct, unambiguous saved instance paths, 1–512 UTF-8 bytes each. Use one separator per path, `/` or `.`. Empty or padded segments are invalid. Include modules that define the icons. These are instance names, separate from mirror filenames. |
| `asset_rest` | `lazy` by default for deferred demand, `skip` to exclude the rest (paths required), `all` for broader preparation. Start narrow. |
| `asset_bytes` | Download budget of 1–2,147,483,648 bytes, default 268,435,456. Compare `used_bytes` across cold and warm runs. Reused data requires fresh authorization. |
| `asset_timeout` | 1–900 whole seconds. Seed defaults to 270. Other deadlines still apply. |
| `asset_cache` | `use` by default, `refresh` to request fresh data, `off` to opt out during Play. `seed_assets` requires `use` or `refresh`. |
| `asset_scope` | Input defaults to `saved_static`. Use `place` only with trusted place context and supported permission checks. Output `asset_scope` remains a coverage report. |
| `follow_requires` | Integer 0 by default. Use 1 for one level of supported static module references. Dynamic requires may be missed. |
| `preload_ui` | Boolean, default false. Request UI preparation when supported. This cannot guarantee that a screen is open or visible. |

For CLI `seed-assets` and `play-test` use `--asset-auth studio` and pass `--asset-paths` as one JSON array argument, for example `'["StarterGui/Menu","ReplicatedStorage/UI"]'` in a POSIX shell. Use `--asset-rest skip`, `--asset-bytes`, `--asset-timeout`, `--asset-cache`, `--asset-scope`, `--follow-requires 1` and `--preload-ui` as needed.

Selected saved scripts can contribute literal candidates. Discovery never grants access. Neither a literal, group ownership, a request header nor a cache hit establishes that the place and account can use an asset. If the tool cannot verify access, keep the denial. Never supply arbitrary identity data or replay a signed URL.

Compare `asset_report.budget_bytes`, `used_bytes`, `cache_hits`, `by_tier` and the bounded `failed` sample with `asset_access` and `asset_scope`. `failed` holds up to 20 entries with `id`, `where`, `reason`, `kind` and `tier`, and `related_id` when the image inside another asset failed. An entry that was left out has only `id`, `where` and `reason`. `where` can be `saved place`, `MaterialService` or `runtime` when no instance has a name to give. `kind` can also be `union`, `texture_pack`, `font_family` or `font_face`. The full list stays in the private record of the run on this computer. No report or MCP page carries it. An eligible text reference identified as a texture or decal during a request can use the UI reserve even before a capture sees it. Treat `asset_report.by_tier.visible` as a priority category. It cannot establish visibility on screen or expand authorization.

For a matching ID in `asset_access.reasons.byte_limit.samples`, `stage: "budget"` means the run exhausted its download budget. `stage: "scope"` means the remaining bytes were protected for selected paths and UI assets. Distinguish both from `outside`, `not_selected` and HTTP failures. Leave the stage unknown if the sample is missing. Captures, private retry records and older binaries need not include it.

Check [capture evidence](recording.md#investigate-missing-content) before raising limits. Prioritize the screen and its modules with `asset_paths` on a new authorized request. The engine may retain a refusal throughout the current Play. Keep private failures local for [targeted retries](recording.md#retry-a-subset).

## Test local edits

Hold the files before editing when the changes must stay local. Automatic sync runs independently of Play. For a shared mirror see [selected paths](recording.md#overlay-selected-scripts). Only use this whole-mirror example on a matching disposable file and configured `demo` alias where every local change belongs in the simulation.

```json
{"file":"sample.rbxl","place":"demo","local_scripts":true,"steps":[{"wait":2}],"strict_apis":true}
```

Check the overlay, step results, errors, coverage and `api_diagnostics`. Add a targeted action and assertion for the behavior you changed. Start with one device. Add [profiling](#diagnose-lag-and-memory-growth) for a cost question or a [capture](#viewport-captures) for a visual question.

The Python host snapshots local scripts for each job. Keep the tree stable while it copies. The snapshot has a 50,000-entry inspection limit, a 128 MiB copy budget and a 60-second preparation budget. Links, a changing tree or an exceeded limit can stop preparation. Inspect the source and retry with a smaller disposable fixture. Never remove someone else's files to make a run fit.

### Use a separate script tree

Point `script_root` at an existing subdirectory of the workspace with the same layout as `studio/<place>/Files`. For example, put a test module at `fixtures/scripts/ReplicatedStorage/Shop/Prices.luau` and use a file that already contains ReplicatedStorage. A local file with this overlay needs no mirror alias. Avoid links and `..` components. Choose just one of `script_root` and `local_scripts`.

```json
{"file":"sample.rbxl","mode":"check","seconds":3,"script_root":"fixtures/scripts","create_folders":true}
```

```sh
studioworkflow play-test --file sample.rbxl --mode check --seconds 3 --script-root fixtures/scripts --create-folders
```

By default, a new script needs an existing parent. With either overlay, `create_folders: true` can add missing intermediate `Folder` instances such as `Shop` beneath an existing supported service in the simulation copy. The place file, mirror and live session stay unchanged. Inspect `local_scripts.created_folders`, `created`, `changed` and `skipped` in a short or full report. Missing services and ambiguous names can cause skips. A module present in the tree still needs a scenario that exercises it.

## Viewport captures

Use the [recording guide](recording.md) to choose a saved input, check asset access and inspect partial recordings. Verify the host and encoder before requesting MP4.

`capture` is an ordered step so the same process, document, simulated clock, assertions, timeout and cancellation cover the entire scenario. Each call owns a headless process. It creates no editor, window or control socket. It samples the current 3D viewport and paints PlayerGui into the same GPU composition before a single region readback. The simulation is paused through readback. A run without captures never creates a GPU device.

A game with a Shop button and a ShopPanel directly under PlayerGui can check the transition in one `play_test` call.

```json
{"source":"saved","steps":[{"capture":true},{"click":"Shop","on":"client","expect":"gui.ShopPanel.Visible"},{"capture":true}]}
```

For a Part or Model already in the file, this call frames it in Edit.

```json
{"file":"sample.rbxl","steps":[{"capture":{"focus":"Workspace.Map.Sign","padding":1.2}}]}
```

- Use `file`, `source: "saved"` or `source: "live"`. All accept [selected scripts](recording.md#overlay-selected-scripts) in memory. Supply `place` for `local_scripts` on a file. Only `live` needs `connect`. Visual runs use one simulated player and one device, local disposable stores and disabled in-game HTTP. Omit `players` entirely (even `players: 1`), profiles and seeds. Choose `user` for one simulated identity. [Asset access](#asset-access-and-player-identity) is separate from player selection.
- A simple sequence of focus or free-camera captures without gameplay defaults to Edit. Enabling `perf` forces Play. `mode: "edit"` enforces that restriction. `mode: "play"` starts the game for runtime objects. A missing Edit target fails with the path. Use unique names under Workspace and slash separators for names containing dots.
- `{"capture":true}` uses the current player camera. The object form accepts `focus`, `yaw` and `pitch` in degrees, and `padding` (1 to 10, default 1.15). It fits all oriented part corners to the viewport. It leaves the scene intact, so choose another angle if something blocks the view. For a free view supply `from` and `at` as two [x,y,z] points at least 0.001 studs apart. These camera options affect only the image.
- The HUD is included during Play. Use `{"capture":{"hud":false}}`, `{"capture":{"region":[40,20,320,180]}}` or `{"capture":{"element":"ShopPanel.Buy"}}`. The element is a visible path suffix. The region gives left, top, width and height in viewport pixels before scaling. `device` sets the viewport (default 1280x720 for captures). `scale` multiplies output dimensions independently of desktop DPI (0.1 to 2, 16–4096 output pixels per axis). Use 0.5 for smaller review images.
- `{"click":[320,180]}` uses viewport coordinates. `{"click_3d":"Workspace.Map.Switch","expect":"workspace:GetAttribute('Enabled')"}` projects the center through the actual player camera, checks the first ray hit, sends pointer input and checks the hit again at input delivery. A hollow model may need a specific Part. Offscreen, blocked or UI-consumed clicks fail. Use `expect` on the action or a separate condition before taking a screenshot. A hit alone cannot prove the handler ran.
- Ordinary PNG capture is limited to 100 frames. Only [explicit video](recording.md#record-at-60-fps) has a larger, [separately bounded budget](recording.md#cost-and-limits). Video needs Play mode and one device. Use a separate run for `capture.compare`.
- `visual.frames` counts rendered world frames, also reported after each Play step. `failed_step` is one-based. Large [short replies](recording.md#keep-other-sessions-independent) can omit frame details. Read the JSON at `log` for the selected binary and all `visual.captures` with PNG paths, dimensions, phase times in milliseconds and missing or pending assets. Request `report: "full"` at launch to include details in the response. Images and reports stay under `.studio-workflow/captures/run-*`, except the [middle frames of a finished video](recording.md#what-stays-on-disk), which go after a day. Keep the reference run while comparing. Remove only disposable runs you own when done.
- Kiu renders the scene and game ScreenGuis. Roblox CoreGui, audio and exact particle history remain outside this check. A burst that a script emitted shortly before the picture appears at its age, dated to about a tenth of a second.

An incomplete frame can fail a capture even when the PNG exists. Inspect `missing`, `assets_pending`, `ui_pending`, `fonts_pending` and `sky_missing`. On Linux `sky_missing` in a place without a `Sky` object means that the [files of Studio](setup.md#linux) are not installed. The wait covers only what the camera sees: `missing.outside_view` counts what still loads elsewhere and does not fail the picture. Without an account Roblox refuses the textures of its own materials, such as Wood or Grass. Parts then show the plain color, `missing.plain_materials` lists the IDs and the picture does not fail for them. Use `asset_auth: "studio"` to see the textures. For failed loads check `assets_failed_why` and `assets_failed_why_dropped` when available in the full report. `assets_failed_no_id` lists up to 32 failures whose address names no asset ID, such as a missing `rbxasset://` file of Studio or text that is not an address, each with its `kind`, `asked` address, `where` instance and `reason`. Account access does not change those. `assets_failed_no_id_omitted` counts the rest. Keep the counts separate from authorization errors during preparation.

`missing_ui` lists what the interface asks for and the picture is drawn without. It informs without failing the picture, with one exception: a `font` row without `drawn` means text that is not in the picture at all, so the picture is not complete. On Linux [install the fonts](setup.md#linux). The place's own image assets stay in `missing_visible` and `missing`, except those of a `BillboardGui` or `SurfaceGui`, which are listed here.

- A row has `kind` (`image`, `font` or `video`), the content `asked` for, the `screen`, the object in `where` and the `reason`. `drawn` names what takes its place, when something does. `others` counts the other objects asking for the same.
- `asked` keeps only public content addresses: asset ids, the documented `rbxthumb://` fields and `rbxasset://` files. `(other text omitted)` marks an address with more in it. `a web address` and `(redacted)` stand for text a report does not repeat, names in `screen` and `where` included. The object itself has the original.
- Images here are `rbxthumb://` pictures and addresses that name no image. Text in a replaced font can have other widths. Videos are not played.
- Rows cover what shows inside the crop, on the screen and on each BillboardGui and SurfaceGui. An object behind another one still counts. A `HoverImage` or `PressedImage` that fails is not listed, because the button keeps its `Image`.
- A row tells how the picture was painted. Something still loading is listed with that reason, even when it arrives right after. A later capture can have it.
- There are at most 32 rows, those of the screen first and then those of the world, each with the largest objects first. `missing_ui_omitted` counts the rest. In a video only the first frame has the list.

For manual review on Windows or macOS, open each `visual.captures[].path` in a local image viewer on the test host. Check the frame number and game time against the intended step, then inspect the crop, occlusion and HUD at actual size. Read `log` for the full capture report. Keep images and logs private.

### Review frames side by side

Add `sheet: true` (CLI `--sheet`) to a request with a capture step. If `sheet.ok` is false the run fails. Read `sheet.error` for the cause. On success open `sheet.path` locally and check `sheet.omitted` for frames outside the sample. The HTML embeds the PNGs with labels, dimensions and SHA-256 hashes. Keep it private even after deleting the original PNGs.

```json
{"file":"sample.rbxl","mode":"play","sheet":true,"steps":[{"capture":{"scale":0.5},"times":2,"every":1}]}
```

For existing captures use `play-sheet` without another Play. Substitute the paths to your PNGs in display order. Paths resolve from `--root`. Choose a new HTML filename. The default is two columns. Use `--columns` for 1–8 and either omit labels or supply one per PNG.

```sh
studioworkflow play-sheet before.png after.png --label Before --label After --output review.html
```

One sheet accepts 1–100 static PNGs, up to 4096 pixels per side, 20 MiB each and 64 MiB total input. Play can sample frames from a longer sequence to fit. For an automated pixel check, use [frame comparison](#compare-a-frame).

Read `quality.status` alongside the execution verdict. `issues` flags gaps such as substituted fonts or pending assets. `unknown` signals limited evidence and `not_captured` indicates a missing capture. Even `no_issues_reported` needs visual review. Check `quality.frames` and the `visible`, `background` and `unknown` samples under `quality.assets`. Look for `frames_omitted` or `assets.truncated` before drawing conclusions.

A failed asset has one row in `quality.assets`, however many times it was asked for. `visible` rows name the asset, its `reason`, its `tries` and the `steps` whose pictures lack it (at most eight). Failures that no picture shows are counted by reason, with `assets` and `tries`, without IDs. They are in `background` when every picture could list all it lacks, and in `unknown` when one could not or none was taken.

If a capture ends without a complete report, a recovered result has `ok: false` and `partial: true`. Check `failure_kind`, `stop_reason`, `memory_mb`, `last_step`, `journal.steps_recovered` and any `exit_code` or `os_diagnostic`. Recovery keeps only the initial sequence of complete step records and never replays actions. Remaining PNGs alone cannot confirm a successful step.

### 3D previews

With the Play HUD enabled, a visible `ViewportFrame` uses its own `CurrentCamera` and lighting to draw its descendants. Without a valid camera, only the background remains and neither counter includes the frame. The renderer considers up to 32 viewport entries across HUD and world previews, allows up to 50,000 descendants per preview and scales each preview texture to at most 1,024 pixels on its longest side.

In a `BillboardGui` or `SurfaceGui`, the renderer can composite a simple `AlwaysOnTop` layer. Use a visible, unrotated `ViewportFrame` directly under the GUI, a `BasePart` adornee, a valid camera and visible geometry. Other GUI objects or UI components under either container can block composition. Keep the anchor in view and within range. The surface must face the camera. Billboard extent offsets, `SizeOffset` and `PlayerToHideFrom` can prevent drawing. Depth-tested and complex nested previews remain unsupported.

Read `visual.captures[]` in the full report. When the renderer counts any previews, it reports both fields.

- `viewport_frames` counts previews drawn, including reused textures. Inspect the PNG to confirm the model is in view.
- `viewport_frames_not_rendered` counts detected skips, including unsupported world layouts and previews over budget. The scan is bounded. A missing camera, an off-screen anchor or an undetected preview can leave this count at zero.

For a positive count, `engine_gaps.not_rendered` lists the highest number skipped in a single capture. For example, counts of 2 and 1 yield `[{"class":"ViewportFrame","visible":2}]`. A short reply may show only a general warning under `engine_gaps.capture`. Other previews in the same frame may still have rendered.

[Waiting for assets](recording.md#preview-and-first-frame) cannot fix a rendering limit. Capture updates skinned mesh poses each frame. Parity with Studio remains untested.

### Timing and permissions

- A capture requires a named copy: a trusted local file, an authorized saved version or `source: "live"`. With `live` the connected Team Create observer exports the place to a file and the picture is taken from that file, so unsaved edits of the place are in it. While Studio has the place there is no observer to export it and the capture is refused: use `saved`. `source: "last"` and a capture without `file` or `source` are refused too. A saved copy does not include unsaved Studio changes, transient objects or a running player's state. `mode: "play"` simulates a new run. A script overlay cannot reconstruct unsaved objects.
- A capture request can start GPU setup while the place loads. The first frame can still include setup time. If you need a warm-up frame, capture it explicitly in the same job and count it against the frame limit and any comparison schedule. A separate job may use a different worker.
- Use the local capture log to compare `visual.captures[].ms`. `init` includes setup, `scene` includes scene preparation and some asset waits, `draw_read` covers drawing, composition and readback, and `png` covers encoding and writing the frame. Record `total` for the first frame separately from subsequent frames. Compare `game_time`, `time.played`, `time.real` and the elapsed time of the whole call. A frame rate for playback cannot guarantee that capture finishes in real time.
- `ContentProvider:PreloadAsync` can yield beyond the step timeout. A timeout gives no specific permission diagnosis. Use a bounded wait for a visible or observable condition and inspect asset counters. Isolate preload behavior with one small fixture and an outer deadline before changing the timeout.
- A probe that reads `Script.Source` can fail with `PluginOrOpenCloud`. Respect that capability boundary. For a source check, use an authorized local mirror or `rbxl_query` on an authorized copy. Verify runtime behavior separately with assertions. Never elevate the player, enable HTTP or move credentials into a script to read source.

### Compare a frame

Use one stable crop. First record `{"file":"sample.rbxl","mode":"play","steps":[{"capture":{"region":[0,0,300,200]}}]}`. Inspect the PNG and asset counters. Repeat the same request with `"compare":{"run":"run-abc12345","frame":1}` **inside** the capture object, substituting `visual.captures[0].run` and `frame` from that workspace. Use neither an MCP polling token nor a performance reference.

- Play requires matching frame numbers, times and earlier capture schedule. Repetitions advance the reference frame. A comparison cannot be optional. Keep the view, crop, device, build and graphics environment stable.
- Check the final `visual.captures[].comparison` for every requested frame. Both `fail` and `inconclusive` fail the run. Missing assets or a late asset failure can invalidate earlier measurements. Inspect the final report even if the PNG exists. Re-record a clean reference if needed. [Visual comparison](visual-comparison.md) covers exact defaults, tolerances, limits and reasons.

## What a pass means

`ok` is the execution verdict. Check what was exercised and whether the expected effect actually happened.

- For multiple devices, read each `runs[]` entry. The summary and Edit captures omit Play steps. In Play, each required step must appear in order with its one-based `i`, `ok: true` and the requested repetition count. Repeated steps report `times` and include `done` if they stopped early. An optional failure can leave Play successful but prevents a performance reference.
- Missing required work, a `time cap` stop with steps or `log_incomplete` on any device fails the run and blocks a new `perf_id`. Keep the partial measurements. Check the host and binary versions, allow time for the actions to finish or reduce noisy output, then repeat the affected scenario. A run without steps can finish normally at its requested duration.
- A click that lands is a pass even when the button did nothing. Assert the result: `expect` on the step, `until` for the outcome of the run, `watch` for the values along the way.
- Read `errors` and `warnings` in the short scripted report or `problems` in plain and full reports. Game errors can coexist with `ok: true` in ordinary Play. [Check mode](#check-a-local-file) fails on reported script errors. Inspect `stopped`, `steps_skipped`, optional failures, `kicked` and any `probe` result. For plain runs compare `played_seconds` with the request.
- `stop_reason` says what ended a run before its steps or seconds were done, also when `stopped` names the step it ended in: `game_time` (the cap in `seconds`), `real_time` (`real_seconds` or the host's own deadline), `memory`, `engine_stopped`, `lost_output`, `process_died` or `unknown`. `memory` needs evidence: the process ended within a sixteenth of its limit, or Windows refused it more. Without that evidence the reason stays `process_died`, with the exit code.
- Four verdicts stay apart: `steps_ok` (the actions), `render_incomplete` (the pictures), `errors` (the console) and `engine_gaps` (what the engine lacks). Asset failures alone do not change `steps_ok`.
- Report applicable `not_covered` items, `engine_gaps` and missing evidence. Preserve the reproduction for checks that need Studio. Use a separate disposable place for authorized parity tests.

### Strict API diagnostics

Add `"strict_apis":true` on the initial request. By itself it keeps the plain clock. A `pass` covers only recorded gaps. Check elapsed game time and probe completion. Edit captures provide no Play API coverage.

Check [the strict verdict](api-diagnostics.md#how-the-host-checks-a-pass) for every requested device. Each run needs `api_diagnostics.complete: true`. For multiple devices, the root summary must also pass with zero failed and inconclusive runs. Missing or contradictory evidence blocks approval even if the summary says `pass`. Both `fail` and `inconclusive` set `ok: false` and block a new `perf_id`. Keep any returned measurements. A binary that omits the root `api_diagnostics` field triggers a compatibility error.

The [six default scenarios](api-diagnostics.md#differential-fixtures) cover scheduling, deferred events, raycasts, input, MemoryStore expiry and streaming. The pinned engine can miss expiry and streaming behavior silently. MemoryStore uses a local contract. A matching streaming request leaves delivery inconclusive.

The [four optional cases](api-diagnostics.md#optional-cases) cover RemoteEvent and RemoteFunction routing, visibility and instance lifecycle. Matching routes establish only who received those calls. Matching visibility remains inconclusive in the shared DataModel. Use independently recorded observations from authorized disposable Studio sessions for comparisons. Recording a candidate alone cannot establish parity.

## Isolated replication

On Windows, the isolated binary uses its temporary support folder for `LOCALAPPDATA` and clears `KIUSTUDIO_STUDIO_DIR` inside the child process. This keeps client startup independent of scripts discovered through those settings. Ordinary Play keeps its usual Studio discovery.

This opt-in `play_test` mode runs one authoritative server and a separate DataModel for each client. It leaves the local file and any Studio playtest alone. To work in a running Studio session, use [Studio's Edit, Server or Client target](mcp.md#choose-and-verify-one-datamodel).

Use an MCP host that exposes `replication` or the [Play CLI](mcp.md#cli-and-mcp-coverage) and a [compatible binary](mcp.md#binaries). For the CLI pass `--file sample.rbxlx`, the `replication` object as `--replication` and the `steps` array as `--steps`. Each JSON value is one argument. If the host reports an old binary (`file is required`) or missing isolation evidence, check the selected executable. There is no fallback to shared Play.

Start with a blank disposable `sample.rbxlx` in the workspace. In a [multi-project MCP catalog](mcp.md#route-isolated-play), add `"place":"sandbox/demo"` at the top level using your project and alias. With one registered project the route is optional. Omit it outside a catalog.

Here the server creates a RemoteFunction, client 1 reads its identity and client 2 checks which sender the server saw.

```json
{
  "file": "sample.rbxlx",
  "replication": {"mode": "isolated", "clients": 2, "latency_frames": 12},
  "steps": [
    {"on": "server", "run": "local who = Instance.new('RemoteFunction')\nwho.Name = 'Who'\nwho.OnServerInvoke = function(sender) return sender.UserId end\nwho.Parent = game:GetService('ReplicatedStorage')"},
    {"on": "client", "as": 1, "run": "return game:GetService('Players').LocalPlayer.UserId"},
    {"on": "client", "as": 2, "run": "local who = assert(game:GetService('ReplicatedStorage'):WaitForChild('Who', 2))\nlocal ok, id = pcall(function() return who:InvokeServer() end)\nassert(ok, id)\nassert(id == game:GetService('Players').LocalPlayer.UserId)\nreturn id"}
  ]
}
```

MCP uses `place` only to select the workspace. It resolves relative `file` paths from that project's root. Only `file`, `replication` and `steps` go inside the binary's envelope. Use a trusted local `.rbxl` or `.rbxlx`. Avoid links, network paths and `..` components. Keep the file unchanged until the run finishes. Omit `source`, `players`, overlays, profiles, devices, captures, `perf` and `strict_apis`. Stores are disposable and in-game HTTP is disabled.

- Choose 1–8 fixed synthetic clients. Client `N` is `PlayerN` with UserId `-N`. In each `run`, `on` defaults to `"server"`. Only `"client"` accepts `as`, a one-based index that defaults to 1.
- Supply 1–200 steps. Use Luau `run` with an optional `timeout` of 0.1–3600 simulated seconds (default 5), or a standalone numeric wait such as `{"wait":1}` (0–3600 seconds). Use Luau assertions to check effects. A failed step stops the scenario.
- `latency_frames` adds 0–120 whole frames (default 0) **each way** at 60 Hz. Here a request and reply incur 12 frames each, plus scheduling time. Even at zero latency a reply can take another frame. Allow for half a simulated second of warm-up and another half after each successful `run`.
- The binary reserves the last 10 of 100 wall-clock seconds for shutdown. Loading, startup and play share the first 90 seconds. All worlds share whatever time remains for shutdown. `time.real` ends before shutdown. The host sets a separate 120-second process timeout and a 2-second cleanup budget.
- Omit top-level `wait` on launch. If MCP returns `running`, [poll or cancel](mcp.md#route-isolated-play) with the exact `run_id` and the same catalog route if used.

### Read the evidence

Check `ok`, `stopped: "steps done"`, each step's index and verdict, and any errors by world. Verify `on` and client `as` for each `run`. In this example steps 2 and 3 should return `-1` and `-2`. In `replication` look for `mode: "isolated"`, `version: 1`, two clients, three worlds, the requested latency and elapsed `frames`.

Check for script errors even with `ok: true`. The report limits error samples in two places.

- Each entry in `errors_unsampled[]` names a `world`. Its `count` is the exact number of error occurrences omitted from that world's sample. `groups` counts distinct omitted groups. With `groups_is_lower_bound: true`, only a minimum is known. For example, `count: 3` with `groups: 0` means three errors occurred without a known grouping.
- The top-level `errors` list combines up to 12 sampled groups across worlds. `errors_more` counts additional sampled groups beyond that limit. Even a short list without `errors_more` can have unsampled errors.

If MCP returns `truncated`, its preview can show interrupted deliveries, worlds with unconfirmed shutdown and error counts, including omissions. It omits error messages. [Retrieve all pages](mcp.md#reading-or-cancelling-play) with the exact `run_id` before assessing errors or shutdown. Pagination recovers only the retained report. Its `summary` already includes the omitted occurrences. Never add preview, group or step counts to that total.

Read the counters under `replication` separately.

- **Remotes.** `delivered` counts messages handed to the receiving side, including replies and one delivery per broadcast recipient. `pending` counts messages still in transit. `dropped` counts messages discarded because the remote target was unavailable. With just this call and reply, expect two delivered and zero pending. A run can pass with queued messages. Allow a bounded wait and check the recipient's state to verify a handler ran.
- **Scene changes.** `changes_delivered` counts batches of server changes applied per client. `changes_pending` counts batches still in transit. One moving part can keep these updates flowing.
- **Interrupted delivery.** On failure, `undelivered` counts messages taken from a mailbox or queue without confirmed delivery. `changes_undelivered` counts scene batches removed from the queue but never applied. The binary includes each integer only when positive. An empty queue alone cannot establish delivery.

On failure, check `stopped` and the optional top-level `not_stopped` array. It lists worlds that failed to confirm shutdown, for example `["server","client 2"]`. The host rejects a success report with a nonempty list or either interrupted delivery count above zero. A startup error or host timeout can leave no simulation report.

### Limits of the simulation

- The run stops if the server finds more than 100,000 destroyed instances awaiting reclamation. Continuous scene changes can delay cleanup. Destroy fewer instances per run or split the steps. This count neither measures nor caps memory use and cannot establish a leak.
- Clients receive filtered server state. ServerStorage and ServerScriptService contents stay hidden. Local client edits stay local and later server changes can overwrite them. Clients send remotes to the server. Instance arguments unavailable to the recipient can arrive as `nil`.
- The roster cannot change mid-run. Click, key and touch steps, streaming, runtime Terrain edits and client physics ownership are outside this mode. Each world simulates physics and the server's result wins.
- UnreliableRemoteEvent uses ordered, reliable transport. Events can be lost before a listener connects or, with deferred signals, in the frame that creates the remote. Connect listeners before sending and check a response. See the [local scenarios](../tests/fixtures/replication/scenarios.py) for visibility, routing and timing controls. Studio parity remains unverified.

## Which place it plays

| `source` | Place |
| --- | --- |
| `"live"` (default) | The live Team Create place. Needs `connect`. |
| `"saved"` | The version last saved to Roblox, downloaded with the Open Cloud key. No `connect`, and it works while Roblox Studio has the place open. |
| `"last"` | The copy the last live run exported, `.studio-workflow/play/<place>-last.rbxl`. |

Use `file` for a local `.rbxl` or `.rbxlx` and omit `source`. Use `saved` only with permission to retrieve the place. Verify the version or export age in `place_source` where available. A prior export or cloud save can lag behind the workspace.

`saved` first asks Roblox which version is the latest. When a saved copy of the place is already on this computer and Roblox gives no answer in 5 seconds or fails with a 5xx error, the newest copy is played instead. `place_source.not_latest` then says so with its version and age (`saved_seconds_ago`, or `used_seconds_ago` when only its last use is known), also in a `verdict` report. A later save would be missing from that Play. Without a copy, or when Roblox refuses the key, the call fails. Once Roblox has named a newer version, an older copy is never played: a failed download is tried once more and then the call fails.

Ordinary jobs requesting the same saved version on one server can share a download. A [clean check](#guest-workers-and-fresh-runs) can also reuse a result. Leave saved copies unchanged throughout all device runs. File identity and size checks cannot detect every same-size edit. For a reproducible comparison across servers or CLI processes use a single stable local file with a known digest outside the saved-version cache. Retrieval of a newer version can remove a cached file still needed by another process.

Only the newest saved version of a place is kept, in `.studio-workflow/play` for ordinary runs and in `.studio-workflow/captures/saved` for captures and `seed_assets`. Using a newer version deletes the older copies there, except one that a run is playing. In `captures/saved` an older copy also stays for an hour after its last use. In `play` that hour is only for a copy that another server downloaded or used. Copy a file elsewhere to replay that version with `file`.

`local_scripts: true` plays the workspace's script files (`studio/<place>/Files`) over the scripts of that place, in memory. With `source: "saved"` this tests what you just edited before Roblox has saved it, and nobody's Studio session is touched. A file with no script in that version becomes a new script when its parent is there (class and run context come from the file name). Only scripts are covered: an instance or property changed since the save stays as that version has it. With `file`, give `place` too. The report's `local_scripts` has `changed`, `created`, `same`, `skipped` (with the reason) and `only_in_place` (scripts with no file, played as they are).

Play uses local DataStores. Leave `allow_http` off. Asset fetches and host requests such as obtaining a saved place are separate. `profile` names a local save that persists between runs. It can change the initial state. Omit it for disposable runs. A concurrent profile reader can get a snapshot. `reset_profile` discards local save state and `seed_from_real` reads real player data into a profile. Neither belongs in routine tests. Never use them without explicit authorization.

## Plain and scripted runs

Scripted Play can slow game time while a script awaits a file or a step waits for a condition during downloads. The runner sleeps between frames during these waits. It stops slowing the clock after 10 seconds without download progress or when the wait budget runs out. Runs with `perf` skip this automatic pacing.

With `asset_auth: "studio"`, concurrent jobs share [transfer limits and cooldowns](#asset-scope-and-diagnostics). Allow time for retries after temporary failures.

With only `seconds` and an optional `probe`, the run plays that many seconds of game time at real speed and returns grouped errors, output and engine gaps. The time the place takes to start is not counted: `played_seconds` is the game time played and `real_seconds` what the run took. `stopped` appears when a place slow to start or to step used up the real time allowed (as long again as `seconds`, at least a minute) before playing them. In a plain run the `probe` starts with the run and its return ends it, so to look at the game later, wait inside the probe (`task.wait`).

Supplying `mode`, `steps`, `watch`, `report` (even `"short"`), `until`, `speed`, `real_seconds`, `device` or `players` selects the scripted path. Enabling `perf` does too. `wait` and `run_id` are MCP controls. `seconds` alone selects plain Play.

Scripted Play starts paused and is stepped at a fixed 60 Hz. Game clocks (`task.wait`, `task.delay`, `Heartbeat`, `time()`, `os.clock`, `os.time`, `tick`, `DateTime.now`, `Workspace:GetServerTimeNow`) follow stepped time. Calls within a tick may return equal times. Wait for a bounded condition or another step. Never spin waiting for the clock to change. The `probe` runs after the steps.

| Field | Meaning |
| --- | --- |
| `steps` | Actions in order, one per object. The run stops at the first that fails, unless that step is `optional`. |
| `watch` | `{"name": "Luau expression"}`, read along the run and reported as `from`, `to`, `changes` and, when it took a few values, `seen`. |
| `until` | Luau condition that ends the run after the steps. The run fails when it is not true within `seconds`. |
| `seconds` | Cap of game time: default 300 with `steps` or `until` (10 without), at most 3600. A plain run plays that much game time: default 10, at most 300. |
| `speed` | `"max"` (default) or game seconds per real second. `1` is real time. |
| `real_seconds` | Wall time per scripted run, 1–600 seconds. The default is 600 for [video](recording.md#cost-and-limits). Other runs default to 45 seconds plus explicit asset waits once per capture step and can use up to 90 extra seconds for downloads, GPU setup and still captures, with a 600-second ceiling. An explicit limit includes these waits. |
| `wait` | Seconds the call waits for the report: default 45, at most 600. A run that outlasts it goes on and the call answers `running` with a `run_id`. |
| `run_id`, `cancel`, `report_offset` | [Read or cancel](mcp.md#reading-or-cancelling-play) an existing job in this workspace and session. Poll with the ID alone, adding catalog routing when needed. Use `cancel: true` to stop it. For a paged report start at `report_offset: 0` and follow `next_offset`. |
| `device` | The player's screen and input (below), or a list to play the scenario once per device. |
| `players` | How many players (`2`), or who they are with the first included (`["Builderman", 156, null]`). Each has its own client, character, PlayerGui and save. |
| `report` | `"short"` (default), `"full"` or [compact `"verdict"`](#check-a-local-file) for ordinary scripted runs. |
| `on` | Where Luau conditions and `run` execute: `"server"` (default) or `"client"`. |

## Save a report and compare errors

Set `save_report: true` on a new request to keep a compact summary across host restarts. Copy the returned `report_id` (32 lowercase hexadecimal digits) into the commands below in place of `REPORT_ID`. Run all three in the same workspace. Make the change under test before the last command.

```sh
studioworkflow play-test --file sample.rbxl --mode check --seconds 3 --save-report
studioworkflow play-report --id REPORT_ID
studioworkflow play-test --file sample.rbxl --mode check --seconds 3 --force --baseline REPORT_ID
```

`play-report` reads the saved verdict and selected counters without running the game. A failed verdict gives a nonzero exit. The host stores compact records with hashed failure groups under `.studio-workflow/play-reports` and prunes older records toward the newest 100. Raw output, probe values, error text and images stay out of this history. Keep the original report for investigation.

Use the top-level `baseline` with a saved `report_id`. A missing, expired or invalid ID stops the request before Play. Keep the source, scenario, device order and report format stable. Read `comparison_errors.status` separately from `ok`.

- `ok` means the reports could be compared. Inspect the `errors` and `assets` groups for `new`, `worsened` (more occurrences), `recurring` (still present with the same or fewer occurrences) and `resolved`. Samples give before and after counts.
- `incompatible` indicates a different scenario, source or console format. `insufficient` signals missing or incomplete evidence, for example truncated error groups.

A known error still fails check mode. To [poll a job](mcp.md#reading-or-cancelling-play) use `run_id`. For [performance comparisons](#diagnose-lag-and-memory-growth) use `perf.baseline` with a `perf_id`. For [pixels](#compare-a-frame) use `capture.compare` with the capture run and frame.

## Diagnose lag and memory growth

Collection is off by default. For a small CPU-only comparison run the first request, change only the code under investigation, then replace the illustrative `baseline` in the second with the returned `perf_id`. These examples use the same local path and overlay on both sides.

```json
{"file":"sample.rbxl","place":"demo","local_scripts":true,"steps":[{"wait":10}],"perf":{"top":5,"samples":8}}
```

```json
{"file":"sample.rbxl","place":"demo","local_scripts":true,"steps":[{"wait":10}],"perf":{"top":5,"samples":8,"baseline":"perf-3f6c0a9d2b7e4c18a5d0e1f2b3c4d5e6"}}
```

Replace the wait with the same reproducible workload on both sides when investigating an action. Include cleanup and idle time for retention checks. Keep the machine, engine, device, initial state and inputs fixed. The scenario key includes the file path or source and the scenario options. It cannot certify identical file contents, save contents or machine load.

1. Read `perf` or each `runs[].perf`. Schema 1 covers warm-up, steps and waits through the scenario, before the final probe and automatic layout audit. `perf: true` uses the defaults. Choose `scripts`, `memory` and `physics` independently, `top` from 1 to 50 and `samples` from 4 to 32. Omit captures for timing.
2. Compare `metrics` and `frames` first. A `scripts` row charges the whole resume to its starting site. Inclusive API times overlap. Do not sum them with script time. Check `physics_ms` and awake counts, then remote message counts by direction. Byte sizes are estimates of arguments. They cannot measure network traffic.
3. Inspect `trends.series` for heap, live tasks, connections and instances. [Suspects](performance.md#suspects) flag sustained task or connection growth over at least four comparable observations. Sparse sampling near the end can leave a trend inconclusive. Signal and VM totals include the test's own work. Repeat equal action and cleanup cycles after loading and inspect the named sites. Caches, spawning and delayed garbage collection can all raise counts. Growth alone cannot establish a leak. VM series cover the server and first client. Client script times aggregate all clients.
4. Check `not_measured` on each device. When script collection was requested, [`scripts_unavailable`](performance.md#script-data-that-could-not-be-read) (`busy`, `foreign` or `interrupted`) means script cost is unknown. Other measurements remain usable. This alone can leave Play successful, but one affected device makes the comparison inconclusive and blocks a new `perf_id`. A missing requested script list without a valid reason, or a marker alongside script results, is a report error.

MCP saves eligible references in the same workspace for up to seven days, keeping the newest 32. `perf.baseline` is for a new run with matching scenario options, separate from `profile` and `run_id`. If no `perf_id` was returned, inspect script errors, skipped work, the probe and storage diagnostics. Never invent a replacement ID.

Read `perf_comparison.status` and each device's reason. `changed` describes differences. `equal` concerns comparable measurements only. An otherwise eligible run can receive a `perf_id` even if the binary identity or the API gap signature needed for comparison is unavailable. An `inconclusive` comparison establishes neither equality nor regression. Check the binary, frames, asset and HTTP counts, API gaps, profile access, metrics and ranked sites. Restore comparable conditions and repeat. Treat `possible_regression` as a lead to reproduce. See [comparing two runs](performance.md#comparing-two-runs) and [measuring process cost](measure-play.md).

## Steps

| Step | What it does |
| --- | --- |
| `{"click": "Reroll"}` | Presses a GUI object as the player does: the mouse (a finger on a touch device) goes down and up at its visible centre, and the engine's own hit test decides what it reaches. The target is a button's visible text, a name, or the end of a path (`ShopPanel.Buy`). It waits up to `timeout` for the target to be on screen and scrolls a ScrollingFrame to it. |
| `{"prompt": "Open"}` | Holds a ProximityPrompt (ActionText, ObjectText, its name, its parent's name or a path) until it triggers. The character is put within reach and the camera turned to it. A prompt that is disabled, out of reach, behind a wall or never shown fails with that reason. |
| `{"fire": "BuyItem", "args": [5, "sword"]}` | `FireServer` from the player's client, or `InvokeServer` for a RemoteFunction (the answer is the step's `value`). `args` is a JSON list or a Luau argument list (`"player, 5"`). |
| `{"key": "E", "hold": 0.5}` | A key by KeyCode name. `MouseButton1` to `MouseButton3` press at the middle of the screen. |
| `{"action": "Sprint", "hold": 1}` | A ContextActionService action (its first bound key is pressed) or a Bool InputAction (fired). When another action bound to the same key gets the press first, the step's `note` names it. |
| `{"text": "hello", "into": "NameBox"}` | Focuses the TextBox (name, path or placeholder), replaces its text and presses Enter. |
| `{"wait": 2}`, `{"wait": "<Luau>"}` | Game seconds, or until the condition is true (`timeout`, default 60 s). |
| `{"run": "<Luau>"}` | Runs code. What it returns is the step's `value`. |
| `{"layout": true}` | Audits the visible GUI now. `"layout": "ShopPanel"` audits one GUI. |

Ordinary steps accept `times` and `every` for repetitions (typically 0.5 s apart), `expect` for a Luau condition, `timeout` (5 simulated seconds by default), `on`, `optional` and `wait` next to another action. A step waits for its target up to `timeout` even if optional, so use a short timeout for a target that may be absent.

For [video](recording.md#record-at-60-fps), `capture.fps` schedules simulation samples and controls playback. Use `{"capture":{"video":true,"fps":60,"duration":1}}` for one second or `{"capture":{"video":true,"fps":60},"times":60}` for a count. Avoid combining duration and count. Remove a conflicting `every` before a new recording. With only `every`, the video uses that cadence.

Luau in `wait`, `expect`, `watch`, `run` and `probe` sees `player`, `gui` (its PlayerGui) and `character`. With several players, `"as": 2` in a step makes the second one act, and Luau also sees `p1` to `pN`.

## Examples

A tower defence run to wave 5, on a persistent profile:

```json
{"profile": "td", "steps": [{"click": "Play"}, {"click": "Start Wave"}],
 "until": "workspace:GetAttribute('Wave') >= 5 or workspace:GetAttribute('GameOver')", "seconds": 1800,
 "watch": {"wave": "workspace:GetAttribute('Wave')", "hp": "workspace.Base.Health.Value"}}
```

The same scenario on two devices:

```json
{"device": ["phone", "pc"], "steps": [{"click": "Shop"}]}
```

A trade between two players:

```json
{"players": 2, "steps": [{"fire": "TradeRequest", "args": "p2"}, {"as": 2, "click": "Accept"},
 {"click": "Confirm"}, {"as": 2, "click": "Confirm"},
 {"wait": "p1.leaderstats.Gems.Value == 90 and p2.leaderstats.Gems.Value == 110", "timeout": 5}]}
```

Edits that are not saved yet, without touching anyone's Studio session:

```json
{"source": "saved", "local_scripts": true, "steps": [{"click": "Play", "expect": "player:GetAttribute('InMatch')"}]}
```

## The report

The short report has:

- `ok`, the scenario's verdict, and a one-line `summary`.
- Each step with `ok` and, when it failed, `why` and `similar`: the names that come close (the visible buttons, the remotes, the bound actions).
- `visual.captures[].path`, the pictures.
- What `watch` saw, and why the run `stopped`, with `stop_reason` when it ended early.
- `time`: `played` game seconds, `real` seconds and `speed_achieved`, the game seconds per real second the run really reached, loading included.
- `queue_ms` and `queue_reason` when it waited for a [Play slot](play-control.md#diagnose-a-delayed-launch), and `prepare_ms` when the export, the download and the script check before the game took one second or more.
- `memory_mb`, the most memory the process held, from 2,048 MB up. `report: "full"` always has it. Near that size `visual.memory_mb` lists the memory before and after each picture. A reused process on Windows ends at 3,072 MB. `worker: "dedicated"` has no such limit.
- The most frequent `errors` and `warnings` of the game, grouped, with script and line.
- The `engine_gaps` the game touched and `not_covered`.

Assets that did not load and web calls refused because HTTP is off are counted in `assets_failed` and `http_off` separately. `report: "full"` adds bounded output, problem groups, gaps and run details.

- **Display limits.** `output_dropped`, `problems.more`, `errors_more` and `warnings_more` alone do not fail Play. `problems.note` says how many different messages were left out and which `limit` lists more. For a compact visual reply inspect the full report at `log`.
- **Lost evidence.** Look for `log_incomplete` directly on a single run or inside each `runs[]` entry. Inspect `sequence_gap`, `signals_lost`, `kicks_incomplete` and `ungrouped`. Counts cover observed lines only. The marker survives a compact capture reply and disqualifies the run as a reference. Reduce noisy output or shorten the scenario before retrying.

**What MCP leaves out.** A default report over 1,200 characters is shortened, and `omitted` names each shortened or removed field (a zero `asset_retry_count` or `steps_skipped` just goes):

- `steps` keeps the steps that failed, answered a value or carry a warning. `summary` counts them all.
- A capture keeps its path, size, frame, `run` and what it lacks, with three sample IDs for each reason. The camera, the timings and a list equal to the one of an earlier frame go.
- Repeated lists can point back to another frame through `missing_visible_as_frame` or `missing_ui_as_frame`. The short report limits failure samples to three per reason and shows up to five new failures without an ID. Use the full log when a count or truncation flag shows missing details.
- Advice about assets, engine warnings and `engine_gaps` are told once per session. An error, a failed step, a kick, the hints about them and why `ok` is false are always told.

`play_test` with that `run_id` and `report: "full"` returns the same report whole, without another Play. It expires as an unread report does. Performance runs, video recordings and `capture.compare` are never shortened.

An invalid request can fail before Play. Read the diagnostic and correct the field or selector. If the response was truncated, [retrieve the existing report](mcp.md#reading-or-cancelling-play) before considering another run.

## Devices and the layout audit

A device sets `Camera.ViewportSize`, the safe-area insets, `TouchEnabled`, `PreferredInput` and the screen orientation:

| `device` | Screen |
| --- | --- |
| `phone` | iPhone 14, landscape: 844x390, 750x390 between the notch insets, touch. `phone portrait` is 390x844 (390x763 inside the insets). `phone small` is 667x375 with no insets. |
| `tablet` | iPad: 1180x820, touch. |
| `pc`, `laptop` | 1920x1080 and 1366x768, mouse and keyboard. |
| `console` | 1920x1080, ten-foot interface, gamepad connected and preferred, no mouse or keyboard. |
| `1280x720` | Any size, with `portrait` or `touch` after it when needed. |

With a `device` and no captures, a completed run ends with a layout audit of what is on screen then (a `layout` step audits at that point instead). It lists GUI **cut** by the screen's edge, **text** that does not fit its object (`TextFits`), and buttons or texts that **overlap**, counting only what the player can see.

Text is measured with the fonts of the Roblox Studio installed on the machine, or those of [`studio-fonts`](setup.md#linux) on Linux. Without them the text checks are skipped and the report says so. Findings that repeat (the cells of a list) come once with a count, Roblox's own controls are left out, and images that run past the edge are only counted (`images_cut`). `layout_caution` names what the game read that the engine does not emulate, when a GUI sized from it may be laid out differently on Roblox.

## What a headless run does not cover

Short MCP reports can fold repeated `not_covered` topics within the same workspace and session. `report: "full"` repeats them on a new scripted run.

- Without captures nothing is drawn. Sound and exact Roblox asset loading, animations and renderer behavior still need verification in Studio.
- Ordinary `players` share one DataModel. They can exercise actions and remote handlers. Use [isolated replication](#isolated-replication) for local visibility and delay scenarios. Neither mode establishes Roblox network ownership.
- Roblox services stay local or absent: real DataStores, purchases, badges, teleports, chat filtering.
- Scripted Play time is simulated in fixed 60 Hz frames. HTTP (with `allow_http`) still answers in real time, so use `speed: 1` for flows that wait on it. Code that spins on `os.clock()` for longer than one frame never finishes.
- A `prompt` step moves the character next to the prompt, so walking there is not tested. A `click` goes where the engine's hit test sends it, which follows Roblox's rules as far as they are known.
- The layout audit uses the engine's own layout and text measuring, not Roblox's renderer: confirm what it flags in Studio's device emulator. A console's gamepad buttons and GUI selection are not emulated, and clicks use the pointer.
- In ordinary Play extra players share the first player's camera, screen and device.
- `engine_gaps` reports known gaps encountered. An empty list cannot establish Roblox parity.
- A file has no place ID, so `game.PlaceId` is 0. Without `device` the screen is 1280x720. Heartbeat is exactly 60 Hz, and `Stats` has no CPU or GPU times. `not_covered` names these values for each run. They say nothing about hardware, teleports or the real place.

### Differences seen in real projects

These were reported from games on earlier versions, and not each was reproduced on this one. The engine decides them, so a step cannot correct them. When a scenario depends on one, compare it with Studio before changing the game.

| Area | What can differ here |
| --- | --- |
| Two inputs in one frame | `os.clock()` and `time()` do not advance inside a frame. A reactive library that orders changes by the clock can keep the first value. Put the second input in its own step, or wait one frame. |
| Avatar | R6 or other avatar rules of the place can be ignored, a character can return with `CharacterAutoLoads` off, and a second jump in the air can get no impulse. |
| Animation and sound | `mode: "check"` moves no limbs. An animation or a sound can arrive after the step that needs it. Playing a sound again while it plays can count fewer events. |
| Mirrored and cropped images | A negative size, or an offset in a sheet that is not 1,024 px wide, can show the wrong part. `ResampleMode.Pixelated` can look blurred. |
| Thumbnails and clothing | `rbxthumb://` in a Decal or Texture can be missing. R6 clothing can be cropped differently. WrapLayer (layered clothing and hair) can be missing. |
| Meshes and interface | Corners can be ignored, parts can look stretched, and a HUD layer can appear twice. Warnings of a few pixels in the layout audit can come from a 3D frame or a glow. |

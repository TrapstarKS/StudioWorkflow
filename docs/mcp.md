# Agent tools

The skill describes how to work in a game folder. The MCP server exposes the file bridge, headless tests and a proxy to Roblox Studio's own MCP. For a playtest already running in Studio, [target that session](#target-a-running-studio).

## Claude Code plugin

```sh
studioworkflow claude-plugin --install
```

This writes a local marketplace (`~/.studio-workflow/claude-marketplace`) with the `studioworkflow` plugin: the skill, the `/studioworkflow:setup` command and an MCP server (`python -m studioworkflow.mcp`, standard library only). The server runs with this installation's Python and finds the game from the folder Claude Code was opened in, or from `STUDIOWORKFLOW_ROOT`. One installation serves every game on the computer.

- `--install` needs the `claude` command on PATH. Without the flag the command prints the two `claude plugin` commands to run yourself.
- `--config-dir DIR`, repeated, installs into several Claude Code configurations (`CLAUDE_CONFIG_DIR`).
- The plugin loads in place from the marketplace folder, and its version carries a digest of its contents. Run the command again after you update StudioWorkflow and every configuration is refreshed.
- Restart Claude Code afterwards. The tools and the skill load in any StudioWorkflow game folder.

To set up a game from Claude Code, open its folder and run `/studioworkflow:setup`. MCP `setup` calls `init --agent none`. It installs a Studio plugin, writes the workspace configuration and can add places. It does not install native tools, a project skill or an MCP client. Provide `startup: true` only for requested login startup. `team_create_observer: "ready"` indicates binary discovery only. For a trial with a temporary plugin destination, use [isolated setup](setup.md#isolated-setup) instead.

Opened in a [projects catalog](setup.md#several-games) folder, the server reaches every registered game. Use `project/alias` for `place`. Ordinary routing also accepts an unambiguous alias or project name. [Isolated Play](#route-isolated-play) has stricter rules. `status` without a place covers all projects. There `setup` registers a new game as a project. Outside a game folder or a catalog, the tools explain how to set one up.

## Other MCP clients

Codex discovers the project skill in `.agents/skills/studioworkflow/SKILL.md` after `init --agent codex` or `--agent both`. Claude Code gets a local copy under `.claude` with `--agent claude` or `--agent both`. The skill supplies instructions. To enable tools, configure the MCP client once with the following stdio settings.

| Setting | Value |
| --- | --- |
| Command | Absolute path to the checkout's `.venv\Scripts\python.exe` on Windows or `.venv/bin/python` on macOS |
| Argument list | `["-m","studioworkflow.mcp"]` |
| Environment | `STUDIOWORKFLOW_ROOT` set to the absolute game folder or projects catalog |

Pass paths as single values, including any spaces or Unicode. Include any approved binary overrides or local manifest settings in the server environment. Restart the client, inspect the tool list and call `status` with the intended `place`.

Clients prefix the tool names. The Claude Code plugin exposes `mcp__plugin_studioworkflow_studioworkflow__<tool>`, and a Synara connector `mcp__studioworkflow_connector__<tool>`. The server's instructions say so, so an agent calls the tools directly and does not register the server a second time.

## Tools

| Group | Tools |
| --- | --- |
| Session | `setup`, `update`, `status`, `studio` (open the right place, save, saved, close) |
| Scripts | `search`, `read_script`, `changes`, `apply`, `hold`, `wait_synced`, `verify_sync`, `history`, `pause_sync`, `checkpoint` |
| Studio Output | `console`: Output from Edit and Play, only the new lines, repeats folded, a Play line once |
| Offline | `check_syntax` compiles every file like `loadstring`. `rbxl_query` runs tree, find, get and export inside a `.rbxl` or `.rbxm` file, with enums by name, and keeps the file decoded between calls |
| Roblox Studio's own MCP | `studio_tools` discovers the installed tools. `studio_call` invokes one by name. |
| Open Cloud | `cloud_luau`, `game_passes`, `developer_products`, `datastore`, `publish_message`, `badges`, `bans`, `experience`, `packages` |
| Team Create observer | `connect`, `disconnect`, `explorer`, `find_instances`, `get_instance`, `set_properties`, `create_instance`, `delete_instance`, `undo`, `live_luau` |
| Headless Play and Edit captures | `play_test`, see [isolated replication](play-test.md#isolated-replication) and [viewport PNGs](play-test.md#viewport-captures) |

The offline tools need binaries from `tools/`. The Team Create observer and headless `play_test` need binaries from `tc/`. [Selection and compatibility](#binaries) apply independently to each tool. The Studio proxy uses [Studio's launcher](studio.md#studiomcp-discovery).

Use JSON booleans. A string or number cannot authorize an action. Require explicit permission for the exact target and action even when a tool has no confirmation switch. For `experience` publishing or server restarts and `packages` publishing, omit `confirm` for a preview. Review the result before ever passing `confirm: true`. Other protected writes, such as data store updates, refuse unconfirmed requests. Treat `cloud_luau` as live execution.

## Target a running Studio

Use an authorized, disposable Studio session for these examples. Leave its playtest running. Call `studio_tools` with `{"names_only":true}` to refresh the catalog. Then call it with `{"tool":"multi_edit"}` to read `tools[0].inputSchema`, including any required fields and the format of each edit. Repeat for other tools as needed. Omit both options for short descriptions and argument names. If the schema is incomplete, never guess the shape of an edit.

The following are separate `studio_call` requests. Replace `demo` with the configured alias. In a projects catalog, pass `place: "project/alias"` to both `studio_tools` and `studio_call`. Keep Studio's arguments inside `arguments`. First list the windows.

```json
{"place":"demo","tool":"list_roblox_studios","arguments":{}}
```

Match the intended window in `studios` and its `placeId` to the configured place. The proxy can select a unique match automatically. For an ongoing test, pin the exact `id` as `arguments.studio_id` wherever shown as `WINDOW_ID`. Never select by order or display name alone. Stop on an unknown, duplicate or stale ID. See [Start Page and place changes](studio.md#start-page-and-place-changes) for windows without a place ID.

```json
{"place":"demo","tool":"get_studio_state","arguments":{"studio_id":"WINDOW_ID"}}
```

Check that the intended test is still running and that Studio offers the DataModel you need. The proxy rechecks state and session identity before `multi_edit` and `execute_luau`. During Play both require an explicit `datamodel_type`. Missing or conflicting evidence can block the call. An active Team Create observer on that place blocks both calls. Coordinate with its users and never disconnect it automatically.

### Choose and verify one DataModel

Use `arguments.datamodel_type` on tools that advertise it. To find an object on the test client, select `"Client"` in both `search_game_tree` and the subsequent `execute_luau` call if both schemas and the session allow it. The observed schemas for `script_read` and `inspect_instance` omit this selector. A project read alone cannot verify a change in the simulation.

Suppose the disposable place has a single Part named `Marker` directly under Workspace. Choose **one** available target for the whole example. These are alternatives within the same running playtest.

| `datamodel_type` | Where to change and read back the marker |
| --- | --- |
| `"Edit"` | The place being edited. Its new value remains after Stop. Saving is separate. |
| `"Server"` | The running server. Its temporary change can [replicate to clients](https://create.roblox.com/docs/projects/client-server). Verify any client effect with a separate Client read. |
| `"Client"` | The current test client. Its local preview ends with Play. It establishes nothing about other clients. |

For example, with permission to inspect the server, read the original value.

```json
{"place":"demo","tool":"execute_luau","arguments":{"studio_id":"WINDOW_ID","datamodel_type":"Server","code":"return workspace.Marker.Transparency"}}
```

If the marker is opaque (`0`) and the change is authorized, send the same request once with `code` set to `workspace.Marker.Transparency = 0.5`. Repeat the **read** with the same window and target to check for `0.5`. To work in Edit or Client, choose that value in all three requests from the start. Never copy a runtime change into Edit automatically or switch targets if one is unavailable.

### Correct a script in Edit

Suppose an existing menu script displays a misspelled title. Read that script in Studio before editing it.

```json
{"place":"demo","tool":"script_read","arguments":{"studio_id":"WINDOW_ID","target_file":"game.StarterPlayer.StarterPlayerScripts.Menu","should_read_entire_file":true}}
```

For the [authorized correction](studio.md#edit-during-a-studio-playtest), use `tool: "multi_edit"`. In `arguments`, supply the same `studio_id`, `datamodel_type: "Edit"`, the verified Studio `file_path` and one precise replacement in `edits` using the installed schema. For example, replace the single title spelling `Inventroy` with `Inventory`. Stop if the path or old text is uncertain. A missing path can create a script. Read the source again to verify the edit.

For a separately authorized runtime check, a client with a `Menu.Title` text label can report its current value.

```json
{"place":"demo","tool":"execute_luau","arguments":{"studio_id":"WINDOW_ID","datamodel_type":"Client","code":"return game.Players.LocalPlayer.PlayerGui.Menu.Title.Text"}}
```

A correct label verifies only that client's display. Loaded scripts and cached modules can still run old code. Report the source edit and runtime observation separately. If a tool is missing, state is ambiguous or a response is lost, inspect Studio before proceeding. Never retry a possible write automatically.

### Other Studio calls

Keep StudioWorkflow options at the top level of `studio_call`. Send only Studio's advertised fields inside `arguments`.

| Option | When to use it |
| --- | --- |
| `confirm: true` | Only after approval for the exact action. Required for `open_place`, `close_place`, `save_place`, `start_stop_play`, `request_permission_change`, `open_plugin` and plugin action execution. It cannot override a missing permission or unsafe state. |
| `template: true` | Only for `open_place` using a template ID from the latest matching `list_place` page. |
| `local_file` | For an already open local file, supply its absolute workspace path and the explicit `arguments.studio_id`. The proxy must verify the exact path before editing. Use `arguments.file_path` instead to open a file. |

For [place and permission workflows](studio.md#start-page-and-place-changes), check the current catalog and session again after each transition. The proxy restricts actions even when Studio lists them. It does not provide a route to publish or install plugins.

## Small local requests

Examples below are arguments to the named MCP tools. Substitute a configured alias and a trusted disposable file in the workspace. Start with `search` using `{"place":"demo","query":"Inventory","limit":5}`, then `read_script` with a returned `path` and `lines: 40`. For generic `truncated` replies narrow the read. For uncertain writes inspect the actual state before doing anything else.

For `play_test` choose the least expensive run that answers the question.

| Need | Arguments |
| --- | --- |
| Startup errors in real time | `{"file":"sample.rbxl","seconds":3}` |
| Test held edits in memory | `{"file":"sample.rbxl","place":"demo","local_scripts":true,"steps":[{"wait":2}],"strict_apis":true}` |
| Profile a small scripted run | `{"file":"sample.rbxl","seconds":8,"perf":{"top":5,"samples":4}}` |
| Read the second isolated client's identity | `{"file":"sample.rbxl","replication":{"mode":"isolated","clients":2,"latency_frames":12},"steps":[{"run":"return game:GetService('Players').LocalPlayer.UserId","on":"client","as":2}]}` |

No `connect` is needed for these examples. Ordinary Play uses a shared DataModel and defaults to live Team Create without `file` or `source`. Read [Play](play-test.md) for clock selection, [API diagnostics](api-diagnostics.md) for partial coverage and [performance](performance.md) for how to interpret a comparison.

The isolated example checks identity only. Expect `-2` in the step's `value`. To exercise the delay, [send a remote](play-test.md#isolated-replication), inspect the receiving world and read `replication.delivered` and `replication.pending`. If the schema lacks `replication` or the binary cannot produce isolated evidence, stop and check [compatibility](#binaries). Never retry with `players`.

### Route isolated Play

In a catalog with multiple projects, supply `place` as `project/alias` on launch and repeat it on every poll, page or cancellation. The route is optional with one registered project. Omit it outside a catalog. Isolated Play rejects bare names, unregistered projects and unknown aliases even with `run_id: "last"`. An invalid isolated route fails without reading, cancelling or switching to another job.

For example, if `sandbox` has a configured `demo` alias, start `play_test` with the following arguments.

```json
{"place":"sandbox/demo","file":"sample.rbxl","replication":{"mode":"isolated","clients":2},"steps":[{"wait":1}]}
```

MCP uses `place` to select the workspace and removes it before sending the scenario to the binary. Only the disposable local `file` supplies the world. Here `sample.rbxl` is relative to the `sandbox` project root. This leaves Studio's Edit, Server and Client targets untouched.

If the reply includes a `run_id`, replace `RUN_ID` with that exact ID in the same MCP session. Leave `file`, `replication` and `steps` out of follow-up calls.

| Action | Arguments |
| --- | --- |
| Poll a running job | `{"place":"sandbox/demo","run_id":"RUN_ID"}` |
| First page after `truncated: true` | `{"place":"sandbox/demo","run_id":"RUN_ID","report_offset":0}` |
| Cancel | `{"place":"sandbox/demo","run_id":"RUN_ID","cancel":true}` |

### Reading or cancelling Play

- `wait` limits the current call (0–600 seconds, default 45). An isolated launch always uses the default. `running: true` returns a `run_id`. Poll `play_test` in the same MCP session and workspace with the exact `run_id` and any catalog route used at launch.
- On each poll, page request or cancellation, `run_id: "last"` selects the newest pending or unread run in the chosen workspace root and MCP session, shared or isolated. A newer job can change which run you get. Use the exact returned ID to stay on the same run.
- To stop a job, send its `run_id` with `cancel: true` and omit `report_offset`. The call waits at most ten seconds. If `cancelling`, poll the ID again. A reply with `discarded: true` means the job finished and its `perf_id` remains saved. Cancelling the initial MCP request through the client can abandon the job. Cancelling a later poll can leave the report available. Retry that ID before starting more work.
- Play reports over 60,000 characters return `truncated`, `run_id` and `next_offset: 0`. Request `report_offset: 0` with the ID, then follow each character offset in `next_offset` until null. Save each `report_json` chunk in order, concatenate and parse once. Normal retrieval or reading the last chunk consumes the report. Completed reports expire 30 minutes after completion or when the session ends. Pending runs and unread reports count toward four per workspace and sixteen per server session.
- For isolated Play, a `truncated` reply can preview valid `replication` counters (including `undelivered` and `changes_undelivered`), `failed_step`, `steps_skipped`, `log_incomplete`, `not_stopped`, `errors_more` and `errors_unsampled`. Its `errors` entries contain only `world` and `count` for up to 12 sampled groups. Read all pages for retained messages, step details and the [error total](play-test.md#read-the-evidence). The preview repeats part of the report, so never add its counts to the total.
- Pagination requires a complete report. The host stops the child if stdout exceeds 64 MiB or stderr exceeds 1 MiB. Reduce output or split the scenario after a pipe limit error. For a returned report, distinguish [lost evidence from display limits](play-test.md#the-report).
- Do not repeat run options when polling. For a **new** run of the same scenario use `perf.baseline` with the saved `perf_id`. For [visual comparison](visual-comparison.md), use `capture.compare` with a prior frame's `run` and `frame`. Neither reference uses the polling token.

## Waiting for a save

After editing files, an agent calls `wait_synced` once with every saved path.

- It polls from 0.1 s up to once a second, never faster than a poll takes, and returns soon after the confirmation. `waited_seconds` is there when it really waited, and the call honours its timeout.
- When the bridge is not running or the place is `offline`, it answers `offline` at once. It does not hand back a confirmation from an earlier save.
- When the bridge is not running, `status` says so in `next`: `connect` or `studio action=open` starts it.

`verify_sync` (CLI: `verify --place ALIAS`) only reads. It compares every local file with the last observed place source and lists:

- files that differ, with their sync state;
- files that exist only locally, and scripts with no local file;
- ambiguous scripts (siblings that share a name, which never sync), grouped by the duplicated name with a rename suggestion. `ambiguous_groups` counts the names and `ambiguous_scripts` the scripts in them.

## Team Create observer

`tc/` builds `studioworkflow-tc`, an observer that joins the place's Team Create session directly instead of through the Studio plugin. It speaks the plugin's localhost protocol, so files, merges, history and automatic sync work the same: collaborators' edits land in `studio/ALIAS/Files`, and saved local edits are committed to the live place. The Studio plugin is still what syncs while Studio has the place open. The observer covers the time Studio is closed.

Use a compatible [verified package](setup.md#native-tools) when available. Only a [source build](#binaries) needs private kiustudio access. Joining is a real session and can deliver pending work. Check the alias, local changes and other users first.

For example, with the default build directory on macOS, a read-only join uses the following command. On Windows use `.\tc\target\release\studioworkflow-tc.exe`.

```sh
tc/target/release/studioworkflow-tc --root "GAME_FOLDER" --place lobby --read-only
```

How it behaves:

- It uses the account signed in to Roblox Studio. Team Create allows one session per account, so it refuses to start while Studio has the place open. `--take-over` disconnects that Studio, and whoever works there loses the session. When Studio joins later, the server ends the observer's session: it exits with code 3 and the Studio plugin takes over.
- From files it changes the source of existing scripts only. Creating, renaming and deleting instances use live tools. Use [local Play](play-test.md) for disposable scenarios and Studio for behavior requiring Roblox fidelity.
- The observer caches script paths and metadata between tree changes. Confirm delivery through the bridge. If a transport timeout or disconnect leaves the result unclear, inspect the operation and fresh observed source before considering any retry. See [uncertain writes](workflow.md#investigate-an-uncertain-write).
- Status, collaborators and last write are recorded in `.studio-workflow/tc-ALIAS.json`. Use `disconnect` to release your session. Writing `.studio-workflow/tc-ALIAS.stop` directly requests shutdown for everyone and bypasses shared usage tracking.
- Team Create is a private Roblox protocol. A Studio update can break the observer until the engine catches up, and an unofficial client carries account risk. Prefer a dedicated collaborator account.

`connect` and `disconnect`:

- The observer is shared. Every session that calls `connect` is counted in `users`, and `disconnect` stops it only once no other running session uses it. `force` stops it for everyone, and so does `studio action=open`.
- `connect` accepts a join `timeout` (default 45 seconds). A join can continue after the call returns. Check `status` before trying to connect again.
- While Roblox Studio has the place open `connect` refuses, because `take_over` disconnects that Studio.
- `status` checks observer freshness without building. A packaged observer or explicit override skips source age checks. For a stale local build, `connect` can [rebuild before joining](#source-builds). `rebuild: false` allows the existing binary. Check `observer_build_error` even after a successful join.
- Process identity includes PID and available executable and start information. Resolve uncertainty about an active process before taking over. Joining an existing observer records your use without changing its mode.
- `connect` and `disconnect` report `waited_seconds`. A `disconnect` whose observer is still running after 30 s returns an `error` with the next step.
- Errors from the live DataModel tools include the observer's state and its last error. Those tools reach the local observer directly even when `HTTP_PROXY` or a system proxy is set.

The `studio` action `open` interrupts the shared observer. Coordinate first. The separate `studio_call` tool `open_place` refuses to open a configured place with an active observer. After an authorized `studio` close with `reconnect: true`, check both the [close result](studio.md#open-save-and-close) and `reconnected`. An uncertain close blocks the requested rejoin.

`live_luau` runs Luau in Edit context on the live DataModel, like the command bar. It needs `confirm` unless `read_only` is set.

## Binaries

| Binary | Override | Source crate |
| --- | --- | --- |
| `studioworkflow-tc` | `STUDIOWORKFLOW_TC` | `tc/` |
| `play_test` | `STUDIOWORKFLOW_PLAY_TEST` | `tc/` |
| `rbx_query` (`rbxl_query`) | `STUDIOWORKFLOW_RBX_QUERY` | `tools/` |
| `luau_check` (`check_syntax`) | `STUDIOWORKFLOW_LUAU_CHECK` | `tools/` |

Lookup runs separately for each executable on the host running the CLI or MCP server.

1. A nonempty override selects that file directly. Use a native absolute path such as `C:\Local Tools\play_test.exe` on Windows or `/opt/Local Tools/play_test` on macOS. Relative paths, including `C:play_test.exe`, stop lookup. The server does not expand `~` or variables. Unset the override or leave it empty to resume discovery. MCP `play_test` rejects executable arguments.
2. For MCP Play only, check the [workspace-specific binary](#workspace-specific-play-binary).
3. Check the [selected package](prebuilt.md) in the venv. Execution rehashes the requested tool. An integrity failure or an unusable [local manifest installation](setup.md#qualify-an-offline-package) blocks fallback.
4. With no selected installation, use the newest release build under `tc/target`, `tools/target` or `CARGO_TARGET_DIR`. Relative target directories resolve against the repository used for discovery. Prefer an absolute target directory when sharing builds.
5. Finally search absolute PATH directories in order for the exact executable name (`.exe` on Windows), skipping entries without execute access.

Version 1.2.0 pins the Windows x64 ZIP and all four tools. Supply the matching local ZIP during qualification. For macOS arm64 use a qualified native build. Intel is experimental. Confirm the selected build supports the request before interpreting results. A missing schema or frame result calls for a compatible binary.

Verify the origin, digest, architecture and execute permissions of overrides, staged copies and local builds independently. A selected but unusable file can fail at launch. Restart MCP after changing binaries or environment settings.

### Source builds

Skip compilation when a compatible verified package is available. For an authorized build, follow the [serial build instructions](../CONTRIBUTING.md#tests) with `CARGO_BUILD_JOBS=1` and `RAYON_NUM_THREADS=1`. From the checkout, `cargo build --release --locked -j 1 --manifest-path tools/Cargo.toml` builds the offline tools from public crates. Use `tc/Cargo.toml` instead only for the observer or Play with private engine access.

The MCP observer rebuild looks for `cargo.exe` on Windows or `cargo` on macOS in absolute PATH directories. It uses the locked release build with one job and one Rayon thread. MCP servers sharing a target directory coordinate through `.studioworkflow-build.lock` and the recorded process identity. A build can continue after the 15-second wait. If `rebuilding: true`, wait about a minute before repeating the authorized `connect`. Avoid concurrent manual builds. Inspect `.studio-workflow/tc-build.log` locally on failure and keep its contents private.

## Open Cloud

The Open Cloud tools use the key configured with `init --package-key-file` ([setup](setup.md#open-cloud-key)). Add the scopes each API needs:

| Tools | Scopes |
| --- | --- |
| `game_passes` | `game-pass:*` |
| `developer_products` | `developer-product:*` |
| `cloud_luau` | `universe.place.luau-execution-session:write` |
| `datastore` | `universe-datastores.*` |
| `publish_message` | `universe-messaging-service:publish` |
| `bans` | `universe.user-restriction:*` |
| `badges` | `legacy-universe.badge:*` |
| `packages` | `asset:read`, `asset:write` |

## Workspace-specific Play binary

Stage a trusted build for one workspace at the path returned by `studioworkflow.playtest.workspace_binary(root)` in the MCP user's home directory. The path is keyed by the resolved workspace. The file is `play_test.exe` on Windows or `play_test` on macOS. Check its SHA-256 and execute permissions independently. An explicit `STUDIOWORKFLOW_PLAY_TEST` takes precedence. Remove only your staged file to resume normal discovery. A visual run's `report.json` records the selected `binary`.

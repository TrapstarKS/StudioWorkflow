# StudioWorkflow

Roblox scripts as local files, kept in sync with Roblox Studio.

[Install](#install) · [Setup and configuration](docs/setup.md) · [Install on a Mac](docs/mac.md) · [Commands and recovery](docs/workflow.md) · [Agent tools](docs/mcp.md) · [Headless Play tests](docs/play-test.md) · [Studio, packages and publishing](docs/studio.md) · [Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md)

StudioWorkflow mirrors observed scripts as local `.luau` files. Its Python bridge works with either the Studio plugin or the [Team Create observer](docs/mcp.md#team-create-observer). The same [instance tools](docs/backends.md) can inspect and edit an open Studio through the updated plugin, even without Studio MCP. With Studio closed, the observer can join Team Create using the signed-in Studio account. See [compatibility before and after](docs/compatibility.md) and [engine requirements](docs/kiustudio-integration.md). Automatic sync can send eligible files when the bridge has a fresh Edit inventory.

Before each file write to Studio the bridge checks that the script is still the version you edited. If two people change it, the bridge can merge or report a conflict. For an active Studio playtest, see [Which targets are available during Play?](#targets-during-play).

```mermaid
flowchart LR
    Studio[Roblox Studio plugin] <-->|localhost HTTP with a private key| Bridge[Python bridge]
    TeamCreate[Team Create] <--> Observer[Team Create observer]
    Observer <-->|same bridge protocol| Bridge
    Bridge <--> Files[studio/place/Files]
    Files <--> Editor[Editor or coding agent]
    Agent[CLI or MCP] --> Router{Place and capability}
    Router -->|Structured Edit requests| Bridge
    Router -->|Team Create| Observer
    Router -->|Verified window or runtime| StudioMCP
    Router -->|Read only| Copy[Saved copy]
    Bridge --> State[Observed source, index and history]
```

## What is in the box

| Part | What you get | Needs |
| --- | --- | --- |
| Studio plugin and bridge | Two-way script sync, search, checkout, merge, script history and structured DataModel operations | Roblox Studio, Python 3.11+ |
| Agent integration | A skill for Claude Code and Codex, and an MCP server with tools for status, sync, Studio control and the Studio console | Claude Code or another MCP client |
| Open Cloud tools | Packages, publishing, server restarts, data stores, game passes, products, badges, bans, Luau on a Roblox server | An Open Cloud API key |
| Offline tools (`tools/`) | `check_syntax` compiles scripts, `rbxl_query` reads place and model files | Matching native tools or Rust |
| Team Create observer and headless Play (`tc/`) | Sync with Studio closed, live DataModel tools, `play_test` | Matching native tools or a private engine build |

The default bridge uses only the Python standard library and calls no model and no cloud service. It syncs script sources and a little script metadata. Creating or deleting a file does not create or delete an instance, assets and terrain stay in Studio, and nothing is published unless you run a publish command with `--confirm`.

For several games, the experimental [shared Rust service](docs/setup.md#shared-bridge) keeps a separate port and index for each workspace. After repeated failures, only the affected workspace switches back to Python once its writer stops. Python remains the default.

### Native tools

Both setup scripts look for a [native tools package](docs/prebuilt.md) matching the Python version and platform. Require verified SHA-256 pins for the ZIP and all four executables. For intentional [plugin-only setup](docs/setup.md#repair-and-selection) set `STUDIOWORKFLOW_SKIP_BINARIES=1` for that invocation. See [installation and repair](docs/setup.md#native-tools).

[1.8.8](docs/release-1.8.8.md) has native tools for Windows x64 and Linux x64, and experimental ones for Apple Silicon. Keep the [1.6.1 environment](docs/release-1.6.1.md) intact for rollback. macOS is [experimental](docs/mac.md): nobody has confirmed it yet on a Mac with Studio open. Sync and Studio control need no native tools. Only source builds of `tc/` need the private kiustudio repository.

Check [which executable the host selects](docs/mcp.md#binaries) before troubleshooting a missing feature. An explicit absolute path or workspace Play copy can override the verified package. Coordinate any MCP reload after changing tools or environment variables. MCP `status.binaries` reports the Play and observer paths, ages, hashes and freshness separately. With permission, [repair native tools only](docs/mcp.md#binary-diagnostics-and-repair) using MCP `update` with `{"binaries":true,"confirm":true}`.

## Install

Use Git and Python 3.11 or newer on Windows, macOS or [Linux](docs/setup.md#linux). Install Roblox Studio for the Studio plugin. Studio has no Linux version: there, Play runs headless and files sync with a Studio on another computer. Local Play on a disposable file needs a compatible binary and a configured workspace, with no Studio session or Open Cloud key required.

### Let your agent do it

Paste this into Claude Code, Codex, Cursor or another coding agent:

```text
Install StudioWorkflow from https://github.com/TrapstarKS/StudioWorkflow for my Roblox game.
Read its README and follow "Install steps for agents" in order.
Before you start, ask me for my game folder and my places (alias=PLACE_ID).
Report the selected platform, whether setup verified the native tools and any missing capabilities.
Install the requested agent skill. For Claude Code, include its plugin and MCP server if requested.
Leave login startup off unless I requested it.
Never ask me to paste an API key in the chat. Ask for the path of the key file.
Do not publish, save or change anything in my game.
When you finish, tell me what I still have to do in Roblox Studio.
```

### Install steps for agents

Replace `PYTHON` with the setup interpreter in the checkout (`.\.venv\Scripts\python.exe` on Windows, `.venv/bin/python` on macOS and Linux). Replace `GAME_FOLDER` with the user's game folder.

1. Check `git --version` and Python 3.11 or newer (`py -3 --version` on Windows, `python3 --version` on macOS and Linux). If one is missing, stop and tell the user what to install.
2. Ask the user for two things:
   - The game folder. A local folder for this game's files, one per game, outside OneDrive, iCloud and other synced folders. Setup creates it.
   - The places, as `alias=PLACE_ID`. The Place ID is the number in `roblox.com/games/<id>/...`, or what `print(game.PlaceId)` prints in Studio's command bar. It is not the Universe ID. An alias is a short lowercase name such as `lobby` or `arena`.
3. Clone the repository into a folder that will stay there. The checkout is the installation.

   ```sh
   git clone https://github.com/TrapstarKS/StudioWorkflow.git
   cd StudioWorkflow
   ```

4. Run setup from the checkout. It creates `.venv`, installs the package, checks for native tools, writes `studio-workflow.json` in the game folder and installs the Studio plugin. Choose `--agent codex`, `--agent claude` or `--agent both` as requested. Add `--startup` only to start the bridge now and at login. For an isolated trial, use the [temporary plugin instructions](docs/setup.md#isolated-setup).

   ```powershell
   .\setup.ps1 "$env:USERPROFILE\Roblox\My Game" --place lobby=123456 --agent both
   ```

   ```sh
   sh setup.sh "$HOME/Roblox/My Game" --place lobby=123456 --agent both
   ```

   Replace the example mapping and repeat `--place` per place. Check `place_ids` and `port` in the final JSON. Quote the real folder and key file paths wherever you substitute them.
5. Check setup's native tools message on stderr. `Windows tools ready` identifies the verified installation directory. On macOS, `Skipping native tools` or `does not start` means that setup finished without them: continue, and tell the user that headless Play, syntax checks and place file queries are missing. For an unpublished Windows candidate, use a [reviewed local manifest](docs/setup.md#qualify-an-offline-package). For integrity errors, stop and follow [repair](docs/setup.md#native-tools). Never substitute a different platform or assume a successful install supports new requests.
6. For a requested Claude Code plugin install, use the setup interpreter. The plugin brings the MCP server, the skill and the `/studioworkflow:setup` command.

   ```sh
   PYTHON -m studioworkflow claude-plugin --install
   ```

   This needs `claude` on PATH. Without it, omit `--install` to generate the marketplace and read `next`. Restart the client. For [Codex or another MCP client](docs/mcp.md#other-mcp-clients), register `PYTHON -m studioworkflow.mcp` over stdio with `STUDIOWORKFLOW_ROOT` set to the game folder, unless already connected.
7. For requested Open Cloud access, use the path of the user's private key file. `init` checks the configured key against Roblox, including on later runs. Skip this step for a local-only installation.

   ```sh
   PYTHON -m studioworkflow --root "GAME_FOLDER" init --package-key-file "KEY_FILE"
   ```

   Report the missing scopes in `api_key`. Use `key-check` for a separate authorized recheck.
8. Run `PYTHON -m studioworkflow --root GAME_FOLDER doctor`. Review `next` within the agreed scope. Without login startup or another supervisor the bridge may be stopped. A place may be `offline` until opened.
9. Report what was installed and the [remaining Studio steps](#finish-in-studio). Leave opening, joining, saving and editing the game to a separately authorized task.

Do not run `studio-publish`, `servers-restart`, `package-publish --confirm` or any tool with `confirm: true` during an install.

### By hand

```sh
git clone https://github.com/TrapstarKS/StudioWorkflow.git
cd StudioWorkflow
sh setup.sh            # Windows: .\setup.ps1
```

For a new folder in a terminal, guided setup asks for places, the agent skill, login startup and an optional key. Supply the folder and explicit `--place` arguments for unattended setup. See [setup and configuration](docs/setup.md) for options, multiple games and updates.

### Finish in Studio

1. For a new Studio plugin installation, first check the [current Edit owner](docs/studio.md#work-alongside-the-owner). If an observer already serves this place, leave it running and skip this plugin walkthrough. Otherwise, start `PYTHON -m studioworkflow --root GAME_FOLDER run` in a terminal unless the bridge already runs. Restart Studio when safe to load the plugin.
2. Open the configured place in Edit mode. Allow the plugin to reach localhost and to edit scripts when Studio asks.
3. Run `PYTHON -m studioworkflow --root GAME_FOLDER doctor`. Wait for `ready` before editing. The scripts are in `GAME_FOLDER/studio/<alias>/Files/`. A save there can change the place automatically.

If the plugin did not load, see [setup](docs/setup.md#the-plugin-does-not-load).

## Daily use

Start with `status` for your place. Use `{"mode":"health"}` where supported or CLI `studioworkflow status --mode health`. Check the [loaded schema](docs/mcp.md#cli-and-mcp-coverage), versions, bridge and active session. Use full MCP `status` for tool paths, conflicts and pending delivery. A Studio window on another place does not change who owns Edit here. Reuse a healthy observer whether Studio is running or closed.

Check `places[alias].routes.operations` for the available reads and writes. An authorized `connect` reuses a verified window or a current observer. It can report access while sync still waits for Edit. Keep the current session open. `studio-open` will refuse to displace an observer.

For example, inspect a door and, **only with permission to edit it**, anchor it if it still has the value you saw. These calls use the short MCP names through the CLI. The conditional write needs the updated plugin or Studio MCP. Read it back on the same live source. Saving is separate.

```sh
studioworkflow call instances '{"action":"get","place":"lobby","path":"Workspace.Door","properties":["Anchored"]}'
studioworkflow call instances '{"action":"set","place":"lobby","path":"Workspace.Door","if_properties":{"Anchored":false},"properties":{"Anchored":true}}'
```

To copy an archivable subtree in Edit, get approval for that source and destination. Check `routes.operations.clone`. This example uses the short name for `clone_instance`. Omit `parent` to keep the same parent. Use a distinct name so existing sibling paths stay meaningful.

```sh
studioworkflow call instances '{"action":"clone","place":"lobby","path":"Workspace.Door","parent":"Workspace.Map","name":"SideDoor","confirm":true}'
```

Read back the returned `path`. A missing reply can mean the copy already exists. Never repeat an uncertain clone. Check [instance history](docs/backends.md#recover-a-lost-reply) for plugin requests. The observer cannot clone a subtree containing scripts. In Studio, scripts need verifiable identity and editor contents.

If the owner opens or closes this place, [follow the verified session](docs/studio.md#work-alongside-the-owner). [Automatic recovery](docs/studio.md#after-a-manual-close) requires a verified handoff and proof that the identified Studio process exited. A possible conflict with any place in the same universe stops the observer even on the first rejoin. During Play or uncertainty, preserve queues and holds, label cached reads and work outside the mirror. After a handoff or Play, require matching identity, place, session, epoch and a new complete Edit inventory. Never take over, force a disconnect or rejoin on heartbeat loss.

On Windows and macOS, the bridge stops process-based recovery after 90 seconds of uncertainty with `studio_identification_timeout`. Restarting the bridge preserves the deadline and any decision to stop. Keep pending edits and wait for a verified session. A manual `connect` can identify a matching Studio MCP window even without the plugin. If the observer reports `waiting`, let it [check again](docs/studio.md#after-a-manual-close) by itself. Let the new Edit inventory reconcile uncertain deliveries. Never resend them.

Read and edit the files under `studio/<alias>/Files/` with any tool. With automatic sync and a ready Edit inventory, the bridge normally sends a saved file about a second and a half later. Changes from Studio arrive in the same files.

```sh
studioworkflow search "Inventory" --place lobby --limit 5
studioworkflow read --place lobby --path ReplicatedStorage/Inventory.luau --start 20 --lines 40
```

`search` looks in the current files, your unsent edits included, and returns short excerpts. On macOS it checks that indexed matches still exist before showing them. `read` returns a numbered range, not the whole script. Both keep an agent's context small.

Where available, use [batch reads and `place_diff`](docs/workflow.md#read-several-scripts) to track several scripts. For a small approved edit in a clean Edit session, [`change`](docs/workflow.md#change-scripts) checks syntax before writing. It defaults to automatic delivery and no save. Inspect each stage after a failure and preserve any delivered work.

If `change` is unavailable or you need to review and test first, hold the base before reading for an edit. Check syntax and the intended diff before applying.

```sh
studioworkflow checkout --place lobby --path ReplicatedStorage/Inventory.luau
# edit studio/lobby/Files/ReplicatedStorage/Inventory.luau
studioworkflow apply --place lobby --path ReplicatedStorage/Inventory.luau
```

`apply` checks the base and normally waits for a reply. If a recognized local module is pending or blocked, even a forced apply can be refused. [Resolve the dependency first](docs/workflow.md#deliver-linked-edits). For `applied` check observation, identity and `confirmed_sha256` against the intended source. Never resend an uncertain write.

In MCP pass every expected path to [`wait_synced`](docs/mcp.md#waiting-for-a-save). A save made with no editor open waits on disk as `waiting_for_editor` and goes by itself when one opens the place. For `in_sync` check the file's `sha256` and the age of the current Edit inventory. `nothing_pending` alone leaves individual files unchecked. [Verify delivery, the save request and saved contents separately](docs/workflow.md#what-the-evidence-proves).

**Save once in the current Edit session.** Check the route below and any pending request first. After validation and delivery, use `studioworkflow studio-save --place lobby` or MCP `studio(action="save", place="lobby")` if authorized. Skip this call if a final `change` already requested the save. Honor standing save permission within its scope. Publishing always requires its own approval.

- **Team Create observer owns Edit (1.6.1 or later, live behavior unverified).** The [observer route](docs/studio.md#save-through-team-create) requests a version on the same Team Create connection. It requires an updated host and observer, one active writable Edit owner and completed sync. No new session, Studio launch or local upload is needed. Stop on missing support, blocked sync or unclear ownership. Inspect the direct receipt or [batch receipt](docs/workflow.md#change-scripts). Preserve the session after an uncertain result.
- **Studio already owns Edit.** With Play stopped, keep the existing [Studio save path](docs/studio.md#save-once-in-edit). Inspect the receipt. Never repeat an uncertain request or try a second save method. On both routes `studio-resolve-save` settles a lost answer by reading the saved versions, and edits wait until then.
- **Saved content.** Plain `studio-saved` checks timing only. With read access, [compare exact bytes](docs/workflow.md#verify-a-saved-script) using `studio-saved --place lobby --version N --path ReplicatedStorage/Inventory.luau` or MCP `studio` action `saved` with `paths` and the receipt's `version`. Where advertised, add [typed `targets`](docs/workflow.md#verify-saved-properties-and-attributes) for selected properties or attributes. Report unsupported or missing evidence separately. A receipt alone cannot verify content.

Run commands in the game folder or pass `--root GAME_FOLDER`. Output is JSON. `studioworkflow` is on PATH inside the checkout's `.venv`; outside it, call `PYTHON -m studioworkflow`. [Commands and recovery](docs/workflow.md) lists every command.

## With an agent

The skill ([SKILL.md](studioworkflow/skill/SKILL.md)) tells an agent how to work in a game folder: where the files are, when to hold a file, how to confirm a save, what needs your approval. It is a short page that names [longer ones](studioworkflow/skill/pages), read only when the task needs them. `--agent` at setup copies it into the game folder for Claude Code and Codex.

The Claude Code plugin adds an MCP server. [Independent calls run together](docs/mcp.md#calls-that-run-together), and edits to one place keep their order. Use ordinary files for bridge edits. During a Studio playtest, check available targets through StudioWorkflow.

| Group | Tools |
| --- | --- |
| Session | `setup`, `update`, `status`, `studio` (open, save, resolve_save, saved, close, wait), `help` |
| Scripts | `search`, `read_script`, `read`, `place_diff`, `change`, `changes`, `apply`, `hold`, `wait_synced`, [`finish`](docs/mcp.md#finish-a-task-in-one-call), `verify_sync`, `history`, `pause_sync`, `checkpoint`, `console` |
| Offline, built from `tools/` | `check_syntax`, `rbxl_query` |
| Roblox Studio's own MCP | `studio_tools`, `studio_call` |
| Open Cloud | `cloud_luau`, `game_passes`, `developer_products`, `datastore`, `publish_message`, `badges`, `bans`, `experience`, `packages` |
| [Short list](docs/mcp.md#the-short-list), optional with `--tools short` | 13 tools with actions in place of the 46 names in this table: `status`, `read`, `edit`, `sync`, `instances`, `luau`, `play`, `studio`, `place_file`, `console`, `cloud`, `admin`, `help` |
| Instances, with the place in the observer, in Studio or closed | `explorer`, `find_instances`, `get_instance`, `set_properties`, `create_instance`, `clone_instance`, `delete_instance`, `live_luau`. [Every read says who answered and how old it is](docs/mcp.md#instances-in-any-state) |
| Team Create and headless Play | `connect`, `disconnect`, `undo`, `play_test`, `seed_assets` |

Authorize the exact target and action before changing live state. Use literal `confirm: true` only when required and authorized. See [agent tools](docs/mcp.md).

### Targets during Play

**Edit may be unavailable during Play.** Leave the test running. In StudioWorkflow, use [`studio_tools` and `studio_call`](docs/mcp.md#target-a-running-studio) to check the tool schema, identify the responsive window with `list_roblox_studios` and inspect `get_studio_state`. Pin the verified `arguments.studio_id`. Stop if the session, mode or target is unclear.

For a structured inspection use `get_instance`, `find_instances` or `explorer` with `target: "Server"` or `target: "Client"` and the verified `studio_id`. This needs Studio MCP and an unambiguous target. A runtime read never substitutes Edit or a file.

If Studio lists only Server and Client, `multi_edit` cannot change the project. Authorized `execute_luau` experiments on an explicitly available Server or Client are temporary. Read back the same target. Keep proposed source changes outside the synced tree until the owner ends Play. Never take over the session or copy a runtime experiment into Edit automatically.

Only consider a direct project edit if Studio explicitly offers Edit and the tool and permissions allow it. [Recheck the source after Play](docs/studio.md#edit-during-a-studio-playtest). Save only with permission after Play stops. Bridge delivery waits for a fresh Edit inventory. Headless `play_test` runs a separate simulation.

### Local Play first

Use `validate_only: true` to check the request structure before starting a Play. To group several cases offline, use `studioworkflow play-plan PLAN.json`. Only eligible local checks run with `--run`. For a busy machine, [limit concurrent Plays](docs/play-control.md) across CLI and MCP and set `queue_wait` in seconds on requests that can wait.

Capture reports include `quality`. Add `sheet: true` for an HTML contact sheet. Use `save_report: true` to retain a summary, then pass its `report_id` as `baseline` for the same scenario. Recurring errors still count toward the verdict.

For a short example use MCP `help` with `{"topic":"play_test","compact":true}`. Scripted Play reports [phase timings and process reuse](docs/play-test.md#where-play-spends-time). Use `every: 0` on a synchronous read when the next step needs no game time to pass.

For a [render-free check](docs/play-test.md#check-a-local-file), run `studioworkflow play-test --file sample.rbxl --mode check --seconds 3 --report verdict`. In MCP use `{"file":"sample.rbxl","mode":"check","seconds":3,"report":"verdict"}`. Check `reused` and add `force: true` when a fresh execution matters.

Start with a small trusted fixture in the game folder. Call the `play_test` MCP tool with `{"file":"sample.rbxl","seconds":3}`. No observer, GPU or persistent save is needed. For local edits, hold the files before editing. On a shared mirror, [select only your scripts](docs/recording.md#overlay-selected-scripts), for example `"place":"lobby","local_scripts":["ReplicatedStorage/Inventory.luau"]`. Check which scripts actually overlaid. Omitting both `file` and `source` selects live Team Create.

For a private asset in a trusted local copy, request `{"file":"sample.rbxl","seconds":3,"asset_auth":"studio"}` only with permission to use the local Studio account for asset access. Leave out `user` and profiles for a guest. Set `user` to a username or UserId string to simulate that player independently, including yourself. This does not sign in the player or import saves. See [asset access and player identity](docs/play-test.md#asset-access-and-player-identity) for CLI usage and limits.

From the setup venv, try `studioworkflow --root "WORKSPACE" play-test --file sample.rbxl --seconds 3`. Add `--asset-auth studio` only for authorized access. This covers supported static IDs in the saved document. Script-generated IDs remain outside that scope. Check [preparation limits and diagnostics](docs/play-test.md#asset-scope-and-diagnostics) before testing a large place.

For [five independent Plays by default](docs/mcp.md#independent-plays), give each caller its own `play_test` request and keep each exact `run_id`. Use `wait: 0` for ordinary launches. Omit `wait` when starting isolated replication. MCP `seed_assets` shares those five slots. Poll or cancel only your own ID with the same tool. Check any `hints` alongside the report. Leave Studio running. A failed job needs no Studio restart or account switch.

[Scripted Play](docs/play-test.md) simulates time. Opt into [performance reports](docs/performance.md) with `perf: true` and compare the same scenario using `perf.baseline` from a previous `perf_id`. `profile` stores saves separately. [Strict API diagnostics](docs/api-diagnostics.md) cover recorded gaps only. Review script errors and assertions even on success.

By default `players` share a DataModel. For client visibility, remote routing or simulated latency, see the [two-client replication example](docs/play-test.md#isolated-replication). It requires a disposable local file, an MCP host that exposes `replication` and a compatible `play_test` binary. An unsupported request must stop without falling back to shared Play. Studio parity remains unverified.

On Windows, isolated Play uses temporary local application data for client startup, including when invoked directly.

In a [multi-project catalog](docs/mcp.md#route-isolated-play), add `"place":"project/alias"` to select the workspace for isolated Play. Keep `file` as the local fixture. The route is optional in a one-project catalog. Omit it outside a catalog. Repeat any route with the exact `run_id` to poll, read pages or cancel. MCP refuses `run_id: "last"` when more than one job or unread report is available.

Check [each device's verdict](docs/play-test.md#what-a-pass-means). Missing required actions or repetitions, a time cap with steps or `log_incomplete` fail Play and prevent a new `perf_id`. With `strict_apis: true`, every requested run and any aggregate must also pass. An otherwise eligible run can receive an ID even if the binary identity or API gap signature needed for comparison is unavailable. Restore comparable conditions and [repeat the comparison](docs/performance.md#comparing-two-runs) before claiming equality or a regression.

If a device reports [`scripts_unavailable`](docs/performance.md#script-data-that-could-not-be-read), keep the other measurements. Play can succeed, but the comparison is inconclusive and no new reference is saved. For a paged response, [retrieve the existing report](docs/mcp.md#reading-or-cancelling-play) before repeating work.

### Viewport PNGs

[Visual steps](docs/play-test.md#viewport-captures) reuse the same `play_test` process throughout a run. Only a capture initializes the GPU. No window or desktop input is involved.

To ask several questions about one local file, use [`studioworkflow rbxl-batch --file sample.rbxl plan.json`](docs/mcp.md#read-one-file-several-times). Up to 64 read requests share a reader, including read-only Luau scripts. This works outside a game folder.

In Play, the HUD can draw a [3D preview](docs/play-test.md#3d-previews) inside a `ViewportFrame` with a valid `CurrentCamera`. Simple `AlwaysOnTop` previews in `BillboardGui` and `SurfaceGui` can also draw within [these limits](docs/play-test.md#3d-previews). Even with `visual.first_frame_complete: true`, check `viewport_frames` and `viewport_frames_not_rendered` for each capture. The first-frame flag measures asset readiness.

For a saved copy with restricted content, [inspect the stored references](docs/mcp.md#inspect-an-asset-reference) offline. Both MCP `rbxl_query` and CLI `rbxl` can [page text and decode attributes](docs/mcp.md#read-long-text-and-attributes) with `get`. With authorization, use `seed_assets` with `{"file":"sample.rbxl","asset_auth":"studio"}` to prepare supported assets without running scripts. `asset_account` is an alias of `asset_auth`. Use one spelling. Check the [preparation report](docs/recording.md#investigate-missing-content) for partial access and request permission explicitly again on the recording. PNG capture needs no video encoder.

For [a specific screen](docs/play-test.md#select-assets-for-one-screen), use `asset_paths` with the same explicit Studio access on `seed_assets` and `play_test`. Choose `asset_rest: "skip"` to restrict selection. Compare `asset_report.used_bytes`, `cache_hits` and per-tier failures with each capture’s `missing_visible` and `viewport_frames_not_rendered`. A script literal, selected path or cached file cannot grant permission. Keep failure logs private. [Targeted retries](docs/recording.md#retry-a-subset) with `from_run` use only transient failures from an intact workspace log. They skip 401/403 and require fresh authorization.

A game with a Shop button and a ShopPanel directly under PlayerGui can check the transition in one `play_test` call.

```json
{"source":"saved","steps":[{"capture":true},{"click":"Shop","on":"client","expect":"gui.ShopPanel.Visible"},{"capture":true}]}
```

For a Part or Model already in the file, this call frames it in Edit.

```json
{"file":"sample.rbxl","steps":[{"capture":{"focus":"Workspace.Map.Sign","padding":1.2}}]}
```

Inspect the full report at `log` for each `visual.captures[].path`. A large short reply shows a sample. [`missing_ui`](docs/play-test.md#viewport-captures) names each thumbnail, font or video the interface is drawn without. Use `mode: "play"` for a runtime target. Ordinary PNG steps share a 100-frame limit even in a video run. Run [pixel comparisons](docs/visual-comparison.md) separately from video using each reference capture's `run` and `frame`. The MCP `run_id` is for reading or cancelling jobs. For [MP4](docs/recording.md#choose-png-or-mp4), check `video.ok` and `video.path` separately. If the optional encoder is unavailable, check `video.error` and keep the PNGs.

For a short preview use `{"video":true,"preview":true,"duration":1,"wait_assets":5}` inside `capture`. The defaults are 15 fps and half scale. Inspect `visual.first_frame_complete` and `visual.video_cost_ms`. MCP `status.encoder` and setup report discovery. [FFmpeg discovery](docs/setup.md#optional-recording-tools) checks `STUDIOWORKFLOW_FFMPEG`, workspace `video.ffmpeg`, then PATH. An invalid environment override stops discovery. See [preview limits](docs/recording.md#preview-and-first-frame).

For [60 fps recording](docs/recording.md#record-at-60-fps) check for a matching 1.8.8 host and binary plus an external FFmpeg with libx264. Start with a disposable file, `"mode":"play"`, `"device":"1280x720"` and `"steps":[{"capture":{"video":true,"fps":60,"duration":1}}]`. Expect 60 simulation samples and 60 decoded frames over one second. A [21.6-second clip](docs/recording.md#longer-recording) requires 1,296 samples. Rendering can take longer than playback. If the source has gaps, record it again. Changing a movie's frame rate cannot recover missed motion.

## When something is wrong

`doctor` checks the installation and connection. Review its suggestions before acting. If the connector expires, a Studio window stops responding or sync goes offline, [diagnose the affected layer](docs/workflow.md#recover-without-interrupting-other-sessions). Preserve pending work and avoid automatic restarts.

| State | Meaning |
| --- | --- |
| `ready` | Studio has the place open in Edit mode and the inventory is complete. |
| `offline` | Check the bridge, the plugin's loopback permission and the [last heartbeat](docs/workflow.md#recover-an-expired-heartbeat). Review MCP `status` suggestions in `next`. For a brief gap with a running bridge, [`wait_synced` with `offline_wait`](docs/mcp.md#waiting-for-a-save) can wait for pending work. |
| `index_busy` | Let the current transaction finish. [Inspect operations](docs/workflow.md#recover-without-interrupting-other-sessions) before retrying anything that could write. |
| `refreshing` | An inventory is arriving. Writes wait for it. See [incomplete snapshots and Unicode collisions](docs/workflow.md#recover-an-incomplete-inventory). |
| `play` | Studio is in Play. Bridge writes wait for a fresh, complete Edit inventory. |
| `restart_required` | Compare the loaded connector, installation and plugin versions. Preserve pending work. Coordinate maintenance with the owner before changing or restarting anything. |
| conflict | The base or instance changed. [Review both versions](docs/workflow.md#resolve-a-conflict). |
| `Reduce the local edit` | The bridge refused the size before creating an operation. Keep the checkout, check `status` for an autosync block and [shorten the local edit](docs/workflow.md#reduce-an-oversized-local-edit). |
| `uncertain` | A write may have reached Studio. [Investigate the operation](docs/workflow.md#investigate-an-uncertain-write). Never resend it. |

Logs are in `GAME_FOLDER/.studio-workflow/` (`serve.log`, `supervisor.log`, `launcher.log`). They can contain paths and script names, so read them before you attach one to a bug report.

### Team Create observer errors

`status` shows `observer.last_end`: [why the last Team Create session ended](docs/mcp.md#session-ends-and-a-settled-copy) and how much of the last write had left.

`doctor` checks each place for broken observer records and identifies the saved-place reader selected by this Python. It also lists the version of every part that runs here. For a stopped observer from an older installation, or a record that a crash left damaged, preview [its recovery](docs/setup.md#recover-a-stopped-legacy-observer) with `studioworkflow recover-observer --place ALIAS`. Keep the original status file in place.

The observer connects directly to the local bridge on `127.0.0.1`, bypassing proxy settings.

The [Team Create observer](docs/mcp.md#team-create-observer) reports `bridge_error`, its last failed exchange with the bridge. The Studio plugin has no such field. The MCP tools `status` and `connect` show it under `observer`, and the observer records it in `.studio-workflow/tc-ALIAS.json`. Plain CLI `status` omits `bridge_error`. Use `status --mode health` for observer diagnostics. The next successful exchange clears it.

With `bridge_error`, a verified live observer advertising `offline_reads: true` still supports [limited session reads](docs/mcp.md#read-the-observer-during-a-bridge-error) and disposable Luau probes with `read_only: true`. Writes and exports stay blocked. A local result cannot prove bridge recovery or delivery.

- **A message naming a script and the 16 MB limit.** That script's record is over 16,000,000 bytes. The observer sent no inventory request, but it can still end its bridge session, so the place is not `ready` until the owner splits or shortens the script in Studio.
- **Removed paths that do not fit one 768 KiB request** are not an error. The observer sends a complete inventory in the same session instead, and nothing is removed before it is complete.

If the observer has an invalid session lease, resolve it with the other sessions before reconnecting. After a `bridge_error`, wait for a fresh, complete Edit inventory: `wait-ready --place ALIAS` on the CLI, or `ready` in MCP `status`. Then check the operation, the observed source and the instance identity (CLI `operation ID`, MCP `history` with `operation`) before any `apply`. A write that expired as `not_delivered` may already have a new operation from automatic sync, listed in the file's `history`: inspect that one instead of applying again. Never resend an `uncertain` write, force it or remove history. See [observer transport](docs/workflow.md#team-create-observer-transport).

## Update

For this checkout, [update the Python package, workspace plugin and agent skills](docs/setup.md#update), then reload MCP and the plugin when safe. Until a new inventory advertises instance access, script sync can work without the plugin route. **No new native release is implied by this checkout.**

`studioworkflow update --binaries` previews native repair. Applying the repair requires `--confirm`.

Review [duplicate names](docs/workflow.md#review-duplicate-names) in `verify_sync` by category and distinguish unresolved scripts from those identified by the observer. For an [offline observer](docs/workflow.md#recover-an-expired-heartbeat) check `last_error` and `exit_reason` when present. A missing reason leaves the cause unknown.

The plugin uses `localhost`. Check `status.startup` for the Windows login path, Python module directory and version. During [shared Studio sessions](docs/studio.md#work-alongside-the-owner), wait for a fresh inventory and coordinate before changing any service. Review [bridge recovery](docs/setup.md#login-and-bridge-recovery) if an update reports an error.

For active projects, [stage a separate installation](docs/setup.md#stage-a-separate-installation) before changing a connector or workspace. For a coordinated in-place upgrade follow [Update](docs/setup.md#update). [Uninstall](docs/setup.md#uninstall) removes the owned plugin and login startup and keeps your files.

## Limits

- It is a source bridge. It is not a full place exporter, a backup or a Rojo project generator.
- Duplicate names remain blocked when identity is ambiguous. The Studio plugin and Team Create observer can identify eligible duplicates outside packages by a unique saved `ScriptGuid`. Use the exact path from the current inventory.
- Each script record is limited to 16,000,000 bytes of UTF-8 JSON, including metadata and escapes. Before queuing a write the bridge uses the edited source and last observed fields. Leave room for metadata changes.
- With automatic sync, eligible local changes can reach Studio quickly. Use `checkout` before editing when you want to review first.
- Mocked services cannot verify native permissions, login startup or Team Create. Use only mocks or a disposable place for testing.

More in [commands and recovery](docs/workflow.md#limits).

## Contributing

[CONTRIBUTING.md](CONTRIBUTING.md) has the layout, the tests and the rules for a change. Coding agents working on this repository read [AGENTS.md](AGENTS.md).

The [MIT license](LICENSE) covers StudioWorkflow. Redistributing compiled KiuStudio components requires separate permission from the rights holder. See the third-party notices in the native tools ZIP.

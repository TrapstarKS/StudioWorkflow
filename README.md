# StudioWorkflow

Roblox scripts as local files, kept in sync with Roblox Studio.

[Install](#install) · [Setup and configuration](docs/setup.md) · [Commands and recovery](docs/workflow.md) · [Agent tools](docs/mcp.md) · [Headless Play tests](docs/play-test.md) · [Studio, packages and publishing](docs/studio.md) · [Contributing](CONTRIBUTING.md)

StudioWorkflow is a Studio plugin plus a small service that runs on your computer. Every script of your place becomes a `.luau` file on disk. You, your editor or a coding agent search and edit those files. A save goes to Studio, and a change made in Studio or by a Team Create collaborator comes back to the file.

Before each file write to Studio the bridge checks that the script is still the version you edited. If two people change it, the bridge can merge or report a conflict. For an active Studio playtest, see [Edit while Play continues](#edit-while-play-continues).

```mermaid
flowchart LR
    Studio[Roblox Studio plugin] <-->|localhost HTTP with a private key| Bridge[Python bridge]
    Bridge <--> Files[studio/place/Files]
    Files <--> Editor[Editor or coding agent]
    Bridge --> State[Observed source, index and history]
```

## What is in the box

| Part | What you get | Needs |
| --- | --- | --- |
| Studio plugin and bridge | Two-way script sync, search, bounded reads, checkout and apply, three-way merge, source history | Roblox Studio, Python 3.11+ |
| Agent integration | A skill for Claude Code and Codex, and an MCP server with tools for status, sync, Studio control and the Studio console | Claude Code or another MCP client |
| Open Cloud tools | Packages, publishing, server restarts, data stores, game passes, products, badges, bans, Luau on a Roblox server | An Open Cloud API key |
| Offline tools (`tools/`) | `check_syntax` compiles scripts, `rbxl_query` reads place and model files | Matching native tools or Rust |
| Team Create observer and headless Play (`tc/`) | Sync with Studio closed, live DataModel tools, `play_test` | Matching native tools or a private engine build |

The bridge uses only the Python standard library and calls no model and no cloud service. It syncs script sources and a little script metadata. Creating or deleting a file does not create or delete an instance, assets and terrain stay in Studio, and nothing is published unless you run a publish command with `--confirm`.

### Native tools

Both setup scripts check for a matching [native tools package](docs/prebuilt.md). **Version 1.2.0 pins the Windows x64 ZIP and its four tools by SHA-256.** Before release, supply the matching local ZIP via `STUDIOWORKFLOW_PREBUILT_ZIP`. macOS Apple Silicon requires local qualification. Intel Mac builds are experimental. With no matching pin, setup warns and continues with the plugin. See [installation and repair](docs/setup.md#native-tools).

Use the 1.2.0 tools for profiling, isolated multiplayer, strict API diagnostics and frame comparisons. The 1.1.0 ZIP belongs to the earlier package. Windows headless checks have run locally. macOS and GPU capture remain unverified. Only building `tc/` from source requires access to the private kiustudio repository.

Check [which executable the host selects](docs/mcp.md#binaries) before troubleshooting a missing feature. An explicit absolute path or workspace Play copy can override the verified package. Restart MCP after changing tools or environment variables. MCP `status` checks observer freshness without building or joining.

## Install

Use Git and Python 3.11 or newer on Windows or macOS. Install Roblox Studio for the Studio plugin. Local Play on a disposable file needs a compatible binary and a configured workspace, with no Studio session or Open Cloud key required.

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

Replace `PYTHON` with the setup interpreter in the checkout (`.\.venv\Scripts\python.exe` on Windows, `.venv/bin/python` on macOS). Replace `GAME_FOLDER` with the user's game folder.

1. Check `git --version` and Python 3.11 or newer (`py -3 --version` on Windows, `python3 --version` on macOS). If one is missing, stop and tell the user what to install.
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
5. Check setup's native tools message on stderr. `Windows tools ready` identifies the verified installation directory. A missing pin leaves plugin sync available. For integrity errors, stop and follow [repair](docs/setup.md#native-tools). Never substitute a different platform or assume a successful install supports new requests.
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

1. For Studio sync, start `PYTHON -m studioworkflow --root GAME_FOLDER run` in a terminal unless the bridge already runs. Restart Studio when safe to load the plugin.
2. Open the configured place in Edit mode. Allow the plugin to reach localhost and to edit scripts when Studio asks.
3. Run `PYTHON -m studioworkflow --root GAME_FOLDER doctor`. Wait for `ready` before editing. The scripts are in `GAME_FOLDER/studio/<alias>/Files/`. A save there can change the place automatically.

If the plugin did not load, see [setup](docs/setup.md#the-plugin-does-not-load).

## Daily use

Read and edit the files under `studio/<alias>/Files/` with any tool. With automatic sync and a ready Edit inventory, the bridge normally sends a saved file about a second and a half later. Changes from Studio arrive in the same files.

```sh
studioworkflow search "Inventory" --place lobby --limit 5
studioworkflow read --place lobby --path ReplicatedStorage/Inventory.luau --start 20 --lines 40
```

`search` looks in the current files, your unsent edits included, and returns short excerpts. `read` returns a numbered range, not the whole script. Both keep an agent's context small.

For a long edit, or when someone else may touch the same script, hold the base before you read:

```sh
studioworkflow checkout --place lobby --path ReplicatedStorage/Inventory.luau
# edit studio/lobby/Files/ReplicatedStorage/Inventory.luau
studioworkflow apply --place lobby --path ReplicatedStorage/Inventory.luau
```

`apply` checks the base, sends the file and waits until Studio shows the new source. A saved file alone is not proof of delivery: `confirmed_sha256` in the answer is.

Run commands in the game folder or pass `--root GAME_FOLDER`. Output is JSON. `studioworkflow` is on PATH inside the checkout's `.venv`; outside it, call `PYTHON -m studioworkflow`. [Commands and recovery](docs/workflow.md) lists every command.

## With an agent

The skill ([SKILL.md](studioworkflow/skill/SKILL.md)) tells an agent how to work in a game folder: where the files are, when to hold a file, how to confirm a save, what needs your approval. `--agent` at setup copies it into the game folder for Claude Code and Codex.

The Claude Code plugin adds an MCP server. Use ordinary files for bridge edits and Roblox Studio's own MCP for work inside a running Studio playtest.

| Group | Tools |
| --- | --- |
| Session | `setup`, `update`, `status`, `studio` (open, save, close) |
| Scripts | `search`, `read_script`, `changes`, `apply`, `hold`, `wait_synced`, `verify_sync`, `history`, `pause_sync`, `checkpoint`, `console` |
| Offline, built from `tools/` | `check_syntax`, `rbxl_query` |
| Roblox Studio's own MCP | `studio_tools`, `studio_call` |
| Open Cloud | `cloud_luau`, `game_passes`, `developer_products`, `datastore`, `publish_message`, `badges`, `bans`, `experience`, `packages` |
| Team Create and headless Play | `connect`, `disconnect`, `explorer`, `find_instances`, `get_instance`, `set_properties`, `create_instance`, `delete_instance`, `undo`, `live_luau`, `play_test` |

Authorize the exact target and action before changing live state. Use literal `confirm: true` only when required and authorized. See [agent tools](docs/mcp.md).

### Edit while Play continues

To fix a script **without stopping a Studio playtest**, [discover the installed Studio tools](docs/mcp.md#target-a-running-studio) with `studio_tools`. Request `{"tool":"multi_edit"}` for the current input schema. Through `studio_call`, use `list_roblox_studios` to identify the intended window and `get_studio_state` to check Play and the available DataModels. Keep the verified `arguments.studio_id` on subsequent calls.

For an authorized script fix that should remain after Play, read the source and use `multi_edit` with `datamodel_type: "Edit"`. For a property change, [choose Edit, Server or Client](docs/mcp.md#choose-and-verify-one-datamodel) in `execute_luau` and read back the result on that same target. Server and Client changes are temporary. Loaded scripts may still run old code. Leave Play running. Save only on explicit request after Play ends. See the [Studio workflow and limits](docs/studio.md#edit-during-a-studio-playtest).

This requires the relevant Studio tools and permissions. The bridge still waits for Edit, and headless `play_test` runs a separate simulation.

### Local Play first

Start with a small trusted fixture in the game folder. Call the `play_test` MCP tool with `{"file":"sample.rbxl","seconds":3}`. No observer, GPU or persistent save is needed. For local edits, hold the files before editing and add `"place":"lobby","local_scripts":true`. Check which scripts actually overlaid. Omitting both `file` and `source` selects live Team Create.

[Scripted Play](docs/play-test.md) simulates time. Opt into [performance reports](docs/performance.md) with `perf: true` and compare the same scenario using `perf.baseline` from a previous `perf_id`. `profile` stores saves separately. [Strict API diagnostics](docs/api-diagnostics.md) cover recorded gaps only. Review script errors and assertions even on success.

By default `players` share a DataModel. For client visibility, remote routing or simulated latency, see the [two-client replication example](docs/play-test.md#isolated-replication). It requires a disposable local file, an MCP host that exposes `replication` and a compatible `play_test` binary. An unsupported request must stop without falling back to shared Play. Studio parity remains unverified.

On Windows, isolated Play uses temporary local application data for client startup, including when invoked directly.

In a [multi-project catalog](docs/mcp.md#route-isolated-play), add `"place":"project/alias"` to select the workspace for isolated Play. Keep `file` as the local fixture. The route is optional in a one-project catalog. Omit it outside a catalog. Repeat any route with the exact `run_id` to poll, read pages or cancel. `run_id: "last"` can select a different run on the next call.

Check [each device's verdict](docs/play-test.md#what-a-pass-means). Missing required actions or repetitions, a time cap with steps or `log_incomplete` fail Play and prevent a new `perf_id`. With `strict_apis: true`, every requested run and any aggregate must also pass. An otherwise eligible run can receive an ID even if the binary identity or API gap signature needed for comparison is unavailable. Restore comparable conditions and [repeat the comparison](docs/performance.md#comparing-two-runs) before claiming equality or a regression.

If a device reports [`scripts_unavailable`](docs/performance.md#script-data-that-could-not-be-read), keep the other measurements. Play can succeed, but the comparison is inconclusive and no new reference is saved. For a paged response, [retrieve the existing report](docs/mcp.md#reading-or-cancelling-play) before repeating work.

### Viewport PNGs

[Visual steps](docs/play-test.md#viewport-captures) reuse the same `play_test` process throughout a run. Only a capture initializes the GPU. No window or desktop input is involved.

A game with a Shop button and a ShopPanel directly under PlayerGui can check the transition in one `play_test` call.

```json
{"source":"saved","steps":[{"capture":true},{"click":"Shop","on":"client","expect":"gui.ShopPanel.Visible"},{"capture":true}]}
```

For a Part or Model already in the file, this call frames it in Edit.

```json
{"file":"sample.rbxl","steps":[{"capture":{"focus":"Workspace.Map.Sign","padding":1.2}}]}
```

Open each `visual.captures[].path` in a local image viewer and inspect the full report at `log`. Use `mode: "play"` for a runtime target. [Pixel comparisons](docs/visual-comparison.md) use each reference capture's `run` and `frame`. The MCP `run_id` is for reading or cancelling jobs.

## When something is wrong

`doctor` checks the installation and the connection. Each failing check has a `fix` you can paste, and `next` is the first one. `status` and `changes` describe the files.

| State | Meaning |
| --- | --- |
| `ready` | Studio has the place open in Edit mode and the inventory is complete. |
| `offline` | No plugin is reporting. Open the place, or check the plugin's permissions. |
| `refreshing` | An inventory is arriving. Writes wait for it. See [incomplete snapshots and Unicode collisions](docs/workflow.md#recover-an-incomplete-inventory). |
| `play` | Studio is in Play. Bridge writes wait for a fresh, complete Edit inventory. |
| `restart_required` | The tool was updated. Run `update`, then reopen Studio. |
| conflict | The base or instance changed. [Review both versions](docs/workflow.md#resolve-a-conflict). |
| `Reduce the local edit` | The bridge refused the size before creating an operation. Keep the checkout, check `status` for an autosync block and [shorten the local edit](docs/workflow.md#reduce-an-oversized-local-edit). |
| `uncertain` | A write may have reached Studio. [Investigate the operation](docs/workflow.md#investigate-an-uncertain-write). Never resend it. |

Logs are in `GAME_FOLDER/.studio-workflow/` (`serve.log`, `supervisor.log`, `launcher.log`). They can contain paths and script names, so read them before you attach one to a bug report.

### Team Create observer errors

The observer connects directly to the local bridge on `127.0.0.1`, bypassing proxy settings.

The [Team Create observer](docs/mcp.md#team-create-observer) reports `bridge_error`, its last failed exchange with the bridge. The Studio plugin has no such field. The MCP tools `status` and `connect` show it under `observer`, and the observer records it in `.studio-workflow/tc-ALIAS.json`. CLI `status` omits `bridge_error`. The next successful exchange clears it.

- **A message naming a script and the 16 MB limit.** That script's record is over 16,000,000 bytes. The observer sent no inventory request, but it can still end its bridge session, so the place is not `ready` until the owner splits or shortens the script in Studio.
- **Removed paths that do not fit one 768 KiB request** are not an error. The observer sends a complete inventory in the same session instead, and nothing is removed before it is complete.

After a `bridge_error`, wait for a fresh, complete Edit inventory: `wait-ready --place ALIAS` on the CLI, or `ready` in MCP `status`. Then check the operation, the observed source and the instance identity (CLI `operation ID`, MCP `history` with `operation`) before any `apply`. A write that expired as `not_delivered` may already have a new operation from automatic sync, listed in the file's `history`: inspect that one instead of applying again. Never resend an `uncertain` write, force it or remove history. See [observer transport](docs/workflow.md#team-create-observer-transport).

## Update

Follow [Update](docs/setup.md#update) from the checkout, then refresh each workspace and client. Coordinate bridge restarts with other users. [Uninstall](docs/setup.md#uninstall) removes the owned plugin and login startup and keeps your files.

## Limits

- It is a source bridge. It is not a full place exporter, a backup or a Rojo project generator.
- Two scripts with the same name under the same parent cannot be told apart, so they are reported as ambiguous and never written.
- Each script record is limited to 16,000,000 bytes of UTF-8 JSON, including metadata and escapes. Before queuing a write the bridge uses the edited source and last observed fields. Leave room for metadata changes.
- Automatic sync trusts the files. An agent's save is a Studio edit about a second later. Use `checkout`, or turn automatic sync off, when you want to review first.
- Mocked services cannot verify native permissions, login startup or Team Create. Use only mocks or a disposable place for testing.

More in [commands and recovery](docs/workflow.md#limits).

## Contributing

[CONTRIBUTING.md](CONTRIBUTING.md) has the layout, the tests and the rules for a change. Coding agents working on this repository read [AGENTS.md](AGENTS.md).

The [MIT license](LICENSE) covers StudioWorkflow. Redistributing compiled KiuStudio components requires separate permission from the rights holder. See the third-party notices in the native tools ZIP.

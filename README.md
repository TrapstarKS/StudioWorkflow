# StudioWorkflow

Roblox scripts as local files, kept in sync with Roblox Studio.

[Install](#install) · [Setup and configuration](docs/setup.md) · [Commands and recovery](docs/workflow.md) · [Agent tools](docs/mcp.md) · [Headless Play tests](docs/play-test.md) · [Studio, packages and publishing](docs/studio.md) · [Contributing](CONTRIBUTING.md)

StudioWorkflow is a Studio plugin plus a small service that runs on your computer. Every script of your place becomes a `.luau` file on disk. You, your editor or a coding agent search and edit those files. A save goes to Studio, and a change made in Studio or by a Team Create collaborator comes back to the file.

Before each write the bridge checks that the script in Studio is still the version you edited. Two people working on the same script end in a merge or a reported conflict, not in a lost edit.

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
| Offline tools (`tools/`) | `check_syntax` compiles every script, `rbxl_query` reads `.rbxl` and `.rbxm` files | Windows x64 setup or Rust |
| Team Create observer and headless Play (`tc/`) | Sync with Studio closed, live DataModel tools, `play_test` | Windows x64 setup or a private engine build |

The bridge uses only the Python standard library and calls no model and no cloud service. It syncs script sources and a little script metadata. Creating or deleting a file does not create or delete an instance, assets and terrain stay in Studio, and nothing is published unless you run a publish command with `--confirm`.

### Windows binaries

On Windows x64, `setup.ps1` downloads the [four tools](https://github.com/TrapstarKS/StudioWorkflow/releases/download/v1.1.0/StudioWorkflow-windows-x64.zip) from the matching GitHub Release and checks their SHA-256 archive digest. No Rust installation, GitHub account or kiustudio access is needed. The Studio plugin comes with the checkout and setup configures it locally.

On macOS or [without the download](docs/setup.md#windows-tools), the Studio plugin handles sync while Studio is open. The offline tools build from public crates. Building `tc/` from source for Team Create and headless Play requires access to the private kiustudio repository.

## Install

You need Roblox Studio, Python 3.11 or newer and Git, on Windows or macOS.

### Let your agent do it

Paste this into Claude Code, Codex, Cursor or another coding agent:

```text
Install StudioWorkflow from https://github.com/TrapstarKS/StudioWorkflow for my Roblox game.
Read its README and follow "Install steps for agents" in order.
Before you start, ask me for my game folder and my places (alias=PLACE_ID).
On Windows x64, verify that setup.ps1 automatically installs studioworkflow-tc.exe, play_test.exe, luau_check.exe and rbx_query.exe.
Install the agent skill and, if I use Claude Code, the Claude Code plugin with its MCP server.
Never ask me to paste an API key in the chat. Ask for the path of the key file.
Do not publish, save or change anything in my game.
When you finish, tell me what I still have to do in Roblox Studio.
```

### Install steps for agents

`PYTHON` is the interpreter that setup creates in the checkout: `.venv\Scripts\python.exe` on Windows, `.venv/bin/python` on macOS. `GAME_FOLDER` is the folder the user gave you.

1. Check `git --version` and Python 3.11 or newer (`py -3 --version` on Windows, `python3 --version` on macOS). If one is missing, stop and tell the user what to install.
2. Ask the user for two things:
   - The game folder. A local folder for this game's files, one per game, outside OneDrive, iCloud and other synced folders. Setup creates it.
   - The places, as `alias=PLACE_ID`. The Place ID is the number in `roblox.com/games/<id>/...`, or what `print(game.PlaceId)` prints in Studio's command bar. It is not the Universe ID. An alias is a short lowercase name such as `lobby` or `arena`.
3. Clone the repository into a folder that will stay there. The checkout is the installation.

   ```sh
   git clone https://github.com/TrapstarKS/StudioWorkflow.git
   cd StudioWorkflow
   ```

4. Run setup from the checkout. It creates `.venv`, installs the package, writes `studio-workflow.json` in the game folder and installs the Studio plugin. `--agent` (`claude`, `codex` or `both`) adds the skill to the game folder. `--startup` starts the bridge now and at every login.

   ```powershell
   .\setup.ps1 "C:\Roblox\MyGame" --place lobby=123456 --agent both --startup
   ```

   ```sh
   ./setup.sh "$HOME/Roblox/MyGame" --place lobby=123456 --agent both --startup
   ```

   Repeat `--place` for each place. The answer is JSON: check that `place_ids` and `port` are what you expect.
5. If the user works in Claude Code, install the plugin. It brings the MCP server, the skill and the `/studioworkflow:setup` command, for every game on this computer.

   ```sh
   PYTHON -m studioworkflow claude-plugin --install
   ```

   This needs the `claude` command on PATH. Without it, leave out `--install` and run the two commands the answer lists in `next`. The tools load in the next Claude Code session opened in the game folder. For another MCP client, register `PYTHON -m studioworkflow.mcp` as a stdio server with `STUDIOWORKFLOW_ROOT` set to the game folder.
6. On Windows x64, check that setup reported `Windows tools ready`. For a failed download, follow [Windows tools](docs/setup.md#windows-tools). On other platforms, if Cargo is installed, build the two offline tools. Skip this when Rust is unavailable.

   ```sh
   cargo build --release --manifest-path tools/Cargo.toml
   ```

   Only build `tc/` when the user has access to the private engine.
7. Ask whether the user wants packages, publishing or the Open Cloud tools. If so, ask for the path of a file that holds an Open Cloud API key, then:

   ```sh
   PYTHON -m studioworkflow --root GAME_FOLDER init --package-key-file KEY_FILE
   PYTHON -m studioworkflow --root GAME_FOLDER key-check
   ```

   Tell the user exactly which scopes `key-check` reports as missing. Skip this step when they do not need it.
8. Run `PYTHON -m studioworkflow --root GAME_FOLDER doctor`. If the answer has `next`, run that command and call `doctor` again. A place that is `offline` is expected until Studio opens it.
9. Tell the user what is left for them, which is [Finish in Studio](#finish-in-studio) below.

Do not run `studio-publish`, `servers-restart`, `package-publish --confirm` or any tool with `confirm: true` during an install.

### By hand

```sh
git clone https://github.com/TrapstarKS/StudioWorkflow.git
cd StudioWorkflow
./setup.sh            # Windows: .\setup.ps1
```

With no arguments, setup asks for the game folder, the places, the agent skill, login startup and the Open Cloud key. With arguments it runs unattended, as in step 4 above. Run it again after `git pull` to update the installed package. [Setup and configuration](docs/setup.md) has every option, several games on one computer, and how to update or uninstall.

### Finish in Studio

1. Close and reopen Roblox Studio so it loads the new local plugin.
2. Open a configured place in Edit mode. Allow the plugin to reach localhost and to edit scripts when Studio asks.
3. Run `studioworkflow --root GAME_FOLDER doctor`. The open place should be `ready`.
4. The scripts are in `GAME_FOLDER/studio/<alias>/Files/`. Edit one and save it.

If the plugin did not load, see [setup](docs/setup.md#the-plugin-does-not-load).

## Daily use

Read and edit the files under `studio/<alias>/Files/` with any tool. A saved file is sent to Studio about a second and a half later. Changes from Studio arrive in the same files.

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

The Claude Code plugin adds an MCP server. Script reads and edits stay plain file operations, and the tools cover the rest:

| Group | Tools |
| --- | --- |
| Session | `setup`, `update`, `status`, `studio` (open, save, close) |
| Scripts | `search`, `read_script`, `changes`, `apply`, `hold`, `wait_synced`, `verify_sync`, `history`, `pause_sync`, `checkpoint`, `console` |
| Offline, built from `tools/` | `check_syntax`, `rbxl_query` |
| Roblox Studio's own MCP | `studio_tools`, `studio_call` |
| Open Cloud | `cloud_luau`, `game_passes`, `developer_products`, `datastore`, `publish_message`, `badges`, `bans`, `experience`, `packages` |
| Team Create and headless Play | `connect`, `disconnect`, `explorer`, `find_instances`, `get_instance`, `set_properties`, `create_instance`, `delete_instance`, `undo`, `live_luau`, `play_test` |

A tool that affects live players or spends Robux needs `confirm: true`, and an agent should pass it only when you asked for that action. [Agent tools](docs/mcp.md) explains each group.

### Viewport PNGs

[Visual steps](docs/play-test.md#viewport-captures) reuse the isolated `play_test` process. Only a capture initializes the GPU. No window or desktop input is involved.

A game with a Shop button and a ShopPanel directly under PlayerGui can check the transition in one `play_test` call.

```json
{"source":"saved","steps":[{"capture":true},{"click":"Shop","on":"client","expect":"gui.ShopPanel.Visible"},{"capture":true}]}
```

For a Part or Model already in the file, this call frames it in Edit.

```json
{"file":"sample.rbxl","steps":[{"capture":{"focus":"Workspace.Map.Sign","padding":1.2}}]}
```

Read `visual.captures` for paths, dimensions and timings. Use `mode: "play"` for a runtime target.

## When something is wrong

`doctor` checks the installation and the connection. Each failing check has a `fix` you can paste, and `next` is the first one. `status` and `changes` describe the files.

| State | Meaning |
| --- | --- |
| `ready` | Studio has the place open in Edit mode and the inventory is complete. |
| `offline` | No plugin is reporting. Open the place, or check the plugin's permissions. |
| `refreshing` | An inventory is arriving. Writes wait for it. |
| `play` | Studio is in Play. Writes wait until it is back in Edit mode. |
| `restart_required` | The tool was updated. Run `update`, then reopen Studio. |
| conflict, uncertain | Both sides changed, or a write was not confirmed. See [recovery](docs/workflow.md#resolve-a-conflict). |

Logs are in `GAME_FOLDER/.studio-workflow/` (`serve.log`, `supervisor.log`, `launcher.log`). They can contain paths and script names, so read them before you attach one to a bug report.

## Update

```sh
git pull --ff-only
./setup.sh GAME_FOLDER            # Windows: .\setup.ps1 GAME_FOLDER
studioworkflow --root GAME_FOLDER update
```

`update` reinstalls that game's Studio plugin and skill from the new code and restarts its bridge. Reopen the place when it says the plugin changed. Run `claude-plugin --install` again to refresh the Claude Code plugin, and rebuild `tools/` if you build from source and it changed. [Uninstall](docs/setup.md#uninstall) removes the plugin and the login startup and keeps your files.

## Limits

- It is a source bridge. It is not a full place exporter, a backup or a Rojo project generator.
- Two scripts with the same name under the same parent cannot be told apart, so they are reported as ambiguous and never written.
- A script record is limited to 16 MB of JSON.
- Automatic sync trusts the files. An agent's save is a Studio edit about a second later. Use `checkout`, or turn automatic sync off, when you want to review first.
- The tests use mocked Roblox services. Studio permissions, login startup and Team Create behave as they do on your machine, so try a new setup on a place you can afford to break.

More in [commands and recovery](docs/workflow.md#limits).

## Contributing

[CONTRIBUTING.md](CONTRIBUTING.md) has the layout, the tests and the rules for a change. Coding agents working on this repository read [AGENTS.md](AGENTS.md).

MIT license, see [LICENSE](LICENSE).

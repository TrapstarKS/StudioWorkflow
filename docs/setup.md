# Setup and configuration

The [README](../README.md#install) has the short path. This page has the options and the cases it leaves out.

`studioworkflow` below is the command inside the checkout's `.venv`. Activate the environment, or call `.venv/bin/python -m studioworkflow` (`.venv\Scripts\python.exe -m studioworkflow` on Windows). Setup records the interpreter and the folder to run it from in `GAME_FOLDER/.studio-workflow/installation.json`, so an agent's skill finds the right environment without guessing PATH.

## What setup does

`setup.sh` and `setup.ps1` create `.venv` in the checkout, install the package into it and run `studioworkflow --root GAME_FOLDER init` with the rest of the arguments.

```sh
./setup.sh "$HOME/Roblox/MyGame" --place lobby=123456 --place arena=987654 --agent both --startup
```

```powershell
.\setup.ps1 "$env:USERPROFILE\Roblox\MyGame" --place lobby=123456 --place arena=987654 --agent both --startup
```

Keep the checkout and the game folder in stable local folders. The game folder holds private source, configuration and history. Use one per game, keep it out of cloud-synced folders and do not share a live one between computers.

- `--place alias=PLACE_ID` maps a place. Use the Place ID, not the Universe ID. To find it, open the place in Studio and run `print(game.PlaceId)` in the command bar. `0` means the place was never saved to Roblox, and such a place cannot be mapped.
- `--agent codex|claude|both` copies StudioWorkflow's own skill into the game folder and adds a small marked block to its `AGENTS.md` or `CLAUDE.md`. What is already in those files stays, and other skills are never replaced.
- `--startup` starts the supervisor and installs login startup. Without it, run the bridge in a terminal with `studioworkflow --root GAME_FOLDER run`.
- With no `--place`, a new setup in a terminal asks for the aliases and IDs. An agent or a script must pass `--place` for a new game folder.

A second `init` keeps the IDs, the installation identity, the key and the settings. It refreshes the plugin and the instructions you select.

### Add a place

```sh
studioworkflow --root GAME_FOLDER init --place trade-hub=987654
```

The aliases you leave out stay configured. An alias cannot change its Place ID, and one Place ID cannot have two aliases. A running bridge keeps its old configuration, so restart the bridge and reopen Studio afterwards. The answer lists every alias, `place_ids` and `port`.

### The plugin does not load

Use the **Plugins Folder** button in Studio to find the real folder and run `init --plugins-dir /that/folder`. Roblox documents [local plugins](https://create.roblox.com/docs/studio/plugins), the [localhost permission](https://create.roblox.com/docs/cloud-services/http-service#use-in-plugins) and [editor-aware source updates](https://create.roblox.com/docs/reference/engine/classes/ScriptEditorService#UpdateSourceAsync).

With an explicit `--place`, setup never prompts for an Open Cloud key. To configure one, pass `--package-key-file` or add it later.

## Windows tools

On Windows x64, `setup.ps1` installs `luau_check.exe`, `rbx_query.exe`, `studioworkflow-tc.exe` and `play_test.exe` in the checkout's virtual environment. It verifies the ZIP against the SHA-256 pinned in `studioworkflow/prebuilt.py` before extracting the tools. The same package is reused across games. Setup never connects to Team Create or starts a Play test.

To retry only the download, run the first command below from the checkout. If you have a local copy of the [release ZIP](https://github.com/TrapstarKS/StudioWorkflow/releases/download/v1.1.0/StudioWorkflow-windows-x64.zip), use the second command instead. Both use the same checksum. If setup stopped before configuring the game, repeat the original setup command afterwards.

```powershell
.\.venv\Scripts\python.exe -m studioworkflow.prebuilt
.\.venv\Scripts\python.exe -m studioworkflow.prebuilt "$HOME\Downloads\StudioWorkflow-windows-x64.zip"
```

A checksum mismatch stops installation. Download a fresh copy for the checked-out version. To skip the download for plugin-only setup, set `$env:STUDIOWORKFLOW_SKIP_BINARIES = "1"` before setup. This leaves previously installed tools in place. Use `Remove-Item Env:STUDIOWORKFLOW_SKIP_BINARIES` to enable downloads again.

## Open Cloud key

The key is optional. Packages, `studio-close`, `studio-publish`, `servers-restart` and the Open Cloud tools need it.

Create it at <https://create.roblox.com/dashboard/credentials>, owned by the account or group that owns the game, and save only the key in a private file (`chmod 600`). The guided setup asks for that file's path. If you paste the key instead, the input is hidden and it is saved to `GAME_FOLDER/.studio-workflow/opencloud-api-key`. To set or switch it later:

```sh
studioworkflow --root GAME_FOLDER init --package-key-file /path/to/key.txt
studioworkflow --root GAME_FOLDER key-check
```

`key-check` tells whether the key is enabled, whether it reaches every configured place, and which of these scopes are missing:

| Scope | Used by |
| --- | --- |
| `asset:read` | `studio-saved`, `studio-close`, `studio-publish`, packages |
| `asset:write` | Publishing packages |
| `legacy-asset:manage` | Downloading a saved place version: `studio-publish`, `play_test` with `source: "saved"` |
| `universe-places:write` | `studio-publish` |
| `universe:write` for the game's universe | `servers-restart` |

The key is never copied into the Studio plugin. An agent should ask for the file's path, never for the key.

Each Open Cloud tool needs its own scopes, listed in [agent tools](mcp.md#open-cloud).

## Configuration

`studio-workflow.json` belongs to the game folder, not to the installed package. Setup generates the installation ID and a separate private key. Run `init` again to change a setting. Restart the bridge and Studio if the port changed.

| Setting | Default | Purpose |
| --- | --- | --- |
| `port` | A free local port | Loopback-only HTTP endpoint. `init --port 8647` picks one. |
| `auto_sync` | `true` | `init --no-auto-sync` sends only on `apply`. |
| `sync_debounce_seconds` | `1.5` | `init --debounce 2` waits longer for saves to settle. |
| `heartbeat_timeout_seconds` | `20` | A plugin silent for this long blocks writes. 5 to 300 seconds. |
| `places` | From setup | Alias to Place ID, separate for each game folder. |
| `minimum_observer_protocol` | `3` | Blocks writes from older plugins. Setup restores the supported version. |

```sh
studioworkflow --root GAME_FOLDER init --place lobby=123456 --no-auto-sync --debounce 2 --plugins-dir /path/to/Plugins
```

Each installation gets a plugin with its own name. Different games use separate folders, ports and plugins. Keep one bridge in charge of a place on each computer: a second observer for the same place is rejected.

Setup looks at the other StudioWorkflow plugins in the plugins folder, the older plugin format included. It refuses a Place ID or an explicitly chosen port that another installation already uses, even when that bridge is stopped. Automatic port selection avoids them. To clear a conflict, uninstall the other installation through its own game folder.

## Several games

One checkout and one Python environment serve any number of games. Give each game its own folder with `init`, using the same interpreter for every `--root`. Places of one game can share its folder, and different games may use the same aliases.

To run several together, register the folders in a collection directory:

```sh
studioworkflow --root /path/to/MyGames projects add game-a /path/to/GameA
studioworkflow --root /path/to/MyGames projects add game-b /path/to/GameB
studioworkflow --root /path/to/MyGames projects list
studioworkflow --root /path/to/MyGames projects run game-a game-b
```

Keep `projects run` open and open the games in separate Studio windows. It supervises the selected bridges together, each with its own key, files, queue, history and logs. Ctrl+C stops the supervisors this command started. From another terminal:

```sh
studioworkflow --root /path/to/MyGames projects status --all
studioworkflow --root /path/to/MyGames projects stop game-b
```

- For a new game, run `init` in a fresh folder. Do not copy another game's `studio-workflow.json` or `.studio-workflow/`: they identify one installation and hold private state. The catalog refuses the same installation under two names.
- The catalog is a local `studio-workflows.json` with names, folders and installation identities. Adding an entry starts nothing, and `projects remove NAME` removes only the entry.
- `run`, `stop` and `status` take project names or an explicit `--all`. Startup refuses shared folders, installation identities, ports or Place IDs before it launches anything.
- `projects list` reads only the catalog and returns 50 entries by default (`--limit`, `--offset`). `projects status` reads compact state. For a live check use the game's own `doctor`.
- Source commands still go to the game's folder: `studioworkflow --root /path/to/GameA search "Inventory" --place lobby`.
- Login startup or a plain `run` for one game still works. Pick one owner for each game folder instead of also starting it through a group.
- A big catalog does not need every game running. Each active bridge uses resources, and how many Studio windows fit depends on the machine.

## Update

```sh
git pull --ff-only
.venv/bin/python -m pip install --upgrade .          # Windows: .venv\Scripts\python.exe
studioworkflow --root GAME_FOLDER update
```

On Windows x64, run `.\.venv\Scripts\python.exe -m studioworkflow.prebuilt` after upgrading the package to refresh the tools. Run `update` in each game (or call the MCP `update` tool). It reinstalls that game's Studio plugin and skill from the current code and restarts its bridge. Reopen the place in Studio when the answer has `plugin_updated`. `status` and `doctor` warn when a running bridge or the installed plugin comes from another copy or version, which happens when several checkouts serve different games.

After an update also run `studioworkflow claude-plugin --install` if you use the Claude Code plugin, and rebuild `tools/` if you build from source and it changed.

### Updating visual Play on macOS

On a Mac with Rust and read access to kiustudio, run these commands from the updated checkout to build the native tools one at a time. The Windows ZIP is specific to Windows x64.

```sh
cargo build --locked --release -j 1 --manifest-path tc/Cargo.toml --bin play_test --bin studioworkflow-tc
cargo build --locked --release -j 1 --manifest-path tools/Cargo.toml
SW_TEST_GPU=1 .venv/bin/python -m unittest discover -s tests -p test_playtest.py -k VisualPlayTest
```

The visual tests use a disposable place and require a GPU. Restart your MCP client after updating. If you previously staged a [workspace-specific Play binary](mcp.md#workspace-specific-play-binary), replace it too or remove the override. Check the `binary` field in the visual run's `report.json` to see which executable ran.

## Uninstall

```sh
studioworkflow --root GAME_FOLDER stop
studioworkflow --root GAME_FOLDER uninstall
```

`uninstall` removes the Studio plugin and the login startup that this installation owns. It keeps your source, configuration, key and history, and the skill and instruction block in the game folder: delete those marked entries yourself if you no longer want them. Files that were modified or that it does not own are left alone. You can run `init` in the same folder again later.

`stop` asks a running supervisor to exit. It does not remove login startup, which may start it again, and it does not stop a `serve` process you launched yourself.

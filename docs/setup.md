# Setup and configuration

The [README](../README.md#install) has the short path. This page has the options and the cases it leaves out.

`studioworkflow` below is the command inside the checkout's `.venv`. Activate the environment, or call `.venv/bin/python -m studioworkflow` (`.venv\Scripts\python.exe -m studioworkflow` on Windows). Setup records the interpreter and the folder to run it from in `GAME_FOLDER/.studio-workflow/installation.json`, so an agent's skill finds the right environment without guessing PATH.

## What setup does

Use a writable checkout with Git and Python 3.11+. `setup.sh` (macOS) and `setup.ps1` (Windows) create `.venv`, upgrade the Python package, check [native tools](#native-tools), then run `studioworkflow --root GAME_FOLDER init` with the remaining arguments. Run as the normal user. Use absolute, quoted paths for folders and file arguments, including spaces and Unicode. Keep platform security policies enabled. If local script execution is restricted, use the individual venv, pip, prebuilt and init steps with an approved interpreter.

```sh
sh setup.sh "$HOME/Roblox/My Game" --place lobby=123456 --place arena=987654 --agent both
```

```powershell
.\setup.ps1 "$env:USERPROFILE\Roblox\My Game" --place lobby=123456 --place arena=987654 --agent both
```

Keep the checkout and the game folder in stable local folders. The game folder holds private source, configuration and history. Use one per game, keep it out of cloud-synced folders and do not share a live one between computers.

- `--place alias=PLACE_ID` maps a place. Use the Place ID, not the Universe ID. To find it, open the place in Studio and run `print(game.PlaceId)` in the command bar. `0` means the place was never saved to Roblox, and such a place cannot be mapped.
- `--agent codex|claude|both` copies `skills/studioworkflow/SKILL.md` under `.agents/` for Codex or `.claude/` for Claude Code. It maintains a marked block in `AGENTS.md` or `CLAUDE.md` and preserves unrelated instructions. The [Claude plugin and MCP registration](mcp.md) are separate. MCP `setup` itself passes `--agent none`.
- `--startup` starts the supervisor and installs login startup. Without it, run the bridge in a terminal with `studioworkflow --root GAME_FOLDER run`.
- With no `--place`, a new setup in a terminal asks for the aliases and IDs. An agent or a script must pass `--place` for a new game folder.

A second `init` keeps the IDs, the installation identity, the key and the settings. It refreshes the plugin and the instructions you select.

### Isolated setup

For a local trial, use a fresh temporary checkout and a separate empty directory. Keep both the workspace and plugin destination inside the trial. These examples use a placeholder mapping, disable automatic delivery and omit login startup. They do not launch Studio or contact the mapped place. Setup may download packaging dependencies and verified native tools.

```powershell
$trial = Join-Path ([System.IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
.\setup.ps1 "$trial\Café Trial" --place demo=123456 --plugins-dir "$trial\Test Plugins" --agent both --no-auto-sync
```

```sh
trial=$(mktemp -d) || exit 1
sh setup.sh "$trial/Café Trial" --place demo=123456 --plugins-dir "$trial/Test Plugins" --agent both --no-auto-sync
```

Check the JSON mapping and plugin destination. Use only local fixtures with `file`, no cloud key, live observer or login startup. Never use a real Studio plugins directory for tests. MCP `setup` has no `--plugins-dir` option, so use the setup script or CLI for this trial.

### Add a place

```sh
studioworkflow --root GAME_FOLDER init --place trade-hub=987654
```

The aliases you leave out stay configured. An alias cannot change its Place ID, and one Place ID cannot have two aliases. A running bridge keeps its old configuration, so restart the bridge and reopen Studio afterwards. The answer lists every alias, `place_ids` and `port`.

### The plugin does not load

For an authorized Studio installation, inspect **Plugins Folder** in Studio. Setup reads `PluginsDir` from Roblox settings when available. Defaults are the user's local app data under `Roblox\Plugins` on Windows and `~/Documents/Roblox/Plugins` on macOS. If necessary, run `init --plugins-dir "ABSOLUTE_FOLDER"` for the intended workspace. Allow localhost and script editing when Studio prompts. See Roblox's [local plugins](https://create.roblox.com/docs/studio/plugins), [localhost permission](https://create.roblox.com/docs/cloud-services/http-service#use-in-plugins) and [editor-aware source updates](https://create.roblox.com/docs/reference/engine/classes/ScriptEditorService#UpdateSourceAsync).

An explicit `--place` avoids the optional key prompt. A configured key triggers an Open Cloud key check during `init`. Use a fresh workspace with no key for a local trial.

## Native tools

Both scripts run `python -m studioworkflow.prebuilt` inside the setup venv. It selects by Python package version and interpreter architecture. It never builds from source. A missing pin warns and continues to plugin setup. Providing an unverifiable ZIP stops setup before `init`.

| Host | What to expect |
| --- | --- |
| Windows x64 | v1.2.0 pins the ZIP and all four tools. Before publication, set `STUDIOWORKFLOW_PREBUILT_ZIP` to the absolute path of the matching local ZIP. Look for `Windows tools ready` and the directory on stderr. |
| macOS Apple Silicon | Use native arm64 Python. A translated x86_64 interpreter may select Intel. No arm64 pin yet. |
| macOS Intel | Experimental only. Requires a separate x64 build and native qualification. |

A matching archive provides `luau_check`, `rbx_query`, `studioworkflow-tc` and `play_test` (Windows adds `.exe`). Installing these tools needs no private access. The v1.1.0 archive remains tied to that package version. Windows headless checks have run locally. macOS and GPU capture remain unverified.

Network downloads have a five-minute budget and a 60-second socket inactivity timeout. Detection can wait for a blocked read to return. The installer discards late downloads. For offline installation on either platform, pass the matching ZIP to `prebuilt` or set `STUDIOWORKFLOW_PREBUILT_ZIP` to its absolute path for setup. The command argument takes precedence. Clear the variable after installation.

### Windows tools

From the checkout, choose one command. The first reuses a verified installation or downloads the pinned ZIP. The second checks a local copy even if the tools already exist.

```powershell
.\.venv\Scripts\python.exe -m studioworkflow.prebuilt
.\.venv\Scripts\python.exe -m studioworkflow.prebuilt "$HOME\Downloads\StudioWorkflow-windows-x64.zip"
```

### macOS tools

Run `.venv/bin/python -m studioworkflow.prebuilt` to check availability. With no published pin, use the local qualification procedure below for a trusted native build.

Mac tools must be native executables on a volume that permits execution. The installer sets mode `0755`. For permission failures check the selected architecture, execute access and OS approval. Obtain trusted artifacts through the normal platform approval process. Do not disable security controls.

### Qualify an offline package

On either platform, maintainers can [prepare a candidate](prebuilt.md#prepare-one-offline-candidate) from four qualified executables and reviewed notices. Review the ZIP, manifest and hashes independently. The generated checksum file alone cannot establish trust.

Use a separate setup venv on the matching host and [install the local ZIP](prebuilt.md#qualify-a-local-archive). Set `STUDIOWORKFLOW_PREBUILT_MANIFEST` to the absolute path of the reviewed manifest and `STUDIOWORKFLOW_PREBUILT_MANIFEST_SHA256` to its independently approved digest. Keep the file accessible and both variables set for the CLI and MCP server. The version and target must match. A local manifest never triggers a download.

Clear executable overrides and set aside any workspace Play copy you own before qualifying the package. At package lookup, either manifest setting outside a venv, an invalid pair or a missing local installation stops discovery before builds or PATH. Unset both settings to resume published package selection. Restart MCP after changing the environment.

### Repair and selection

- On a checksum, format or target error, stop. Obtain the correct archive from a trusted source. Never change the pin to match a download. If the installed folder is damaged, close the affected tools and move only the identified directory aside before retrying. Repeat the original setup if `init` did not run.
- For plugin-only setup, set `$env:STUDIOWORKFLOW_SKIP_BINARIES = "1"` in PowerShell or prefix `sh setup.sh` with `STUDIOWORKFLOW_SKIP_BINARIES=1` on macOS. In PowerShell, restore normal behavior with `Remove-Item Env:STUDIOWORKFLOW_SKIP_BINARIES`. Skipping leaves existing binaries available.
- Use [binary selection](mcp.md#binaries) to check overrides, staged Play builds and packaged tools before assuming a rebuild is in use. Restart the MCP client after a change. If a requested report is missing, check the selected executable and obtain a compatible build. Reinstalling the same older ZIP cannot add a feature.
- A public Rust build can supply the two offline tools. Building `tc/` needs authorized private engine access. Neither build is required for plugin sync.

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

Coordinate with active sessions first. From the checkout, use `git pull --ff-only` only on a clean branch intended for that update. Use the setup venv for the following steps, one at a time.

```powershell
.\.venv\Scripts\python.exe -m pip install --upgrade .
.\.venv\Scripts\python.exe -m studioworkflow.prebuilt
.\.venv\Scripts\python.exe -m studioworkflow --root "$env:USERPROFILE\Roblox\My Game" update
```

```sh
.venv/bin/python -m pip install --upgrade .
.venv/bin/python -m studioworkflow.prebuilt
.venv/bin/python -m studioworkflow --root "$HOME/Roblox/My Game" update
```

Substitute the configured folder. Skip the prebuilt command for an intentional plugin-only install. Resolve any integrity error before proceeding. Repeat `update` per workspace. It refreshes the owned Studio plugin and skill copies and normally restarts a running bridge. A stopped bridge can stay stopped. Check `plugin_updated`, `skills_updated` and the bridge result. Reopen Studio when safe if the plugin changed. Use `doctor` to investigate mismatched copies.

Refresh the Claude Code plugin separately with `studioworkflow claude-plugin --install` if installed. Refresh any [workspace-specific Play binary](mcp.md#workspace-specific-play-binary) and restart MCP. For builds from source and platform qualification, see [contributing](../CONTRIBUTING.md#release-checks).

## Uninstall

```sh
studioworkflow --root GAME_FOLDER stop
studioworkflow --root GAME_FOLDER uninstall
```

`uninstall` removes the Studio plugin and the login startup that this installation owns. It keeps your source, configuration, key and history, and the skill and instruction block in the game folder: delete those marked entries yourself if you no longer want them. Files that were modified or that it does not own are left alone. You can run `init` in the same folder again later.

`stop` asks a running supervisor to exit. It does not remove login startup, which may start it again, and it does not stop a `serve` process you launched yourself.

# Setup and configuration

The [README](../README.md#install) has the short path. This page has the options and the cases it leaves out.

`studioworkflow` below is the command inside the checkout's `.venv`. Activate the environment, or call `.venv/bin/python -m studioworkflow` (`.venv\Scripts\python.exe -m studioworkflow` on Windows). Setup records the interpreter and the folder to run it from in `GAME_FOLDER/.studio-workflow/installation.json`, so an agent's skill finds the right environment without guessing PATH.

## What setup does

Use a writable checkout with Git and Python 3.11+. `setup.sh` (macOS and Linux) and `setup.ps1` (Windows) create `.venv`, upgrade the Python package, check [native tools](#native-tools), then run `studioworkflow --root GAME_FOLDER init` with the remaining arguments. Run as the normal user. Use absolute, quoted paths for folders and file arguments, including spaces and Unicode. Keep platform security policies enabled. If local script execution is restricted, use the individual venv, pip, prebuilt and init steps with an approved interpreter.

```sh
sh setup.sh "$HOME/Roblox/My Game" --place lobby=123456 --place arena=987654 --agent both
```

```powershell
.\setup.ps1 "$env:USERPROFILE\Roblox\My Game" --place lobby=123456 --place arena=987654 --agent both
```

Keep the checkout and the game folder in stable local folders. The game folder holds private source, configuration and history. Use one per game, keep it out of cloud-synced folders and do not share a live one between computers.

- `--place alias=PLACE_ID` maps a place. Use the Place ID, not the Universe ID. To find it, open the place in Studio and run `print(game.PlaceId)` in the command bar. `0` means the place was never saved to Roblox, and such a place cannot be mapped.
- `--agent codex|claude|both` copies `skills/studioworkflow/SKILL.md` and its `pages/` under `.agents/` for Codex or `.claude/` for Claude Code. It maintains a marked block in `AGENTS.md` or `CLAUDE.md` and preserves unrelated instructions. The [Claude plugin and MCP registration](mcp.md) are separate. MCP `setup` itself passes `--agent none`.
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

The aliases you leave out stay configured. An alias cannot change its Place ID, and one Place ID cannot have two aliases. A running bridge keeps its old configuration, so coordinate a maintenance window for the new configuration. Leave existing sessions intact while work is active. The answer lists every alias, `place_ids` and `port`.

### The plugin does not load

For an authorized Studio installation, inspect **Plugins Folder** in Studio. Setup reads `PluginsDir` from Roblox settings when available. Defaults are the user's local app data under `Roblox\Plugins` on Windows and `~/Documents/Roblox/Plugins` on macOS. If necessary, run `init --plugins-dir "ABSOLUTE_FOLDER"` for the intended workspace. Allow localhost and script editing when Studio prompts. See Roblox's [local plugins](https://create.roblox.com/docs/studio/plugins), [localhost permission](https://create.roblox.com/docs/cloud-services/http-service#use-in-plugins) and [editor-aware source updates](https://create.roblox.com/docs/reference/engine/classes/ScriptEditorService#UpdateSourceAsync).

An explicit `--place` avoids the optional key prompt. A configured key triggers an Open Cloud key check during `init`. Use a fresh workspace with no key for a local trial.

## Native tools

Both scripts verify or download the native tools inside the setup venv before pip replaces an older version, then run `python -I -m studioworkflow.prebuilt` once more. It selects by Python package version and interpreter architecture. It never builds from source. Before native setup, verify a matching release pin or use an approved [local manifest](#qualify-an-offline-package) and archive. For Windows x64 1.8.8, native setup stops without a matching pin or verified local package. An older ZIP and its executables cannot substitute. For [plugin-only setup](#repair-and-selection) skip native installation explicitly. A supplied archive that fails verification stops setup before `init`.

| Host | What to expect |
| --- | --- |
| Windows x64 | For 1.8.8 verify the pins for the Windows ZIP and all four executables. For offline setup, supply the matching ZIP. A verified installation prints `Windows tools ready` and the directory on stderr. |
| macOS Apple Silicon | Use native arm64 Python. A translated x86_64 interpreter may select Intel. The 1.8.8 package is experimental: see [Install on a Mac](mac.md). |
| macOS Intel | Experimental only. Requires a separate x64 build and native qualification. |
| Linux x64 | Needs glibc 2.28 or newer (RHEL 8, Debian 10, Ubuntu 20.04). See [Linux](#linux). |

A matching archive provides `luau_check`, `rbx_query`, `studioworkflow-tc` and `play_test` (Windows adds `.exe`). Installing these tools needs no private repository access. Check [release notes](release-1.8.8.md) for availability. Require native qualification on each host. An older package does not supply the new Play contract.

Network downloads have a five-minute budget and a 60-second socket inactivity timeout. Detection can wait for a blocked read to return. The installer discards late downloads. For offline installation on either platform, pass the matching ZIP to `prebuilt` or set `STUDIOWORKFLOW_PREBUILT_ZIP` to its absolute path for setup. The command argument takes precedence. Clear the variable after installation.

### Windows tools

From the checkout, choose one command. With a matching published pin the first reuses a verified installation or downloads the pinned ZIP. The second checks a local copy even if the tools already exist. Without a published pin use the [offline manifest procedure](#qualify-an-offline-package).

```powershell
.\.venv\Scripts\python.exe -I -m studioworkflow.prebuilt
.\.venv\Scripts\python.exe -I -m studioworkflow.prebuilt "$HOME\Downloads\StudioWorkflow-windows-x64.zip"
```

### macOS tools

Run `.venv/bin/python -I -m studioworkflow.prebuilt` to check availability. After installing them, setup starts each tool once. When macOS refuses one, setup prints the reason, leaves the whole package out and goes on: sync and Studio control work without it. A later run tries again. With no published pin, use the local qualification procedure below for a trusted native build.

Mac tools must be native executables on a volume that permits execution. The installer sets mode `0755`. For permission failures check the selected architecture, execute access and OS approval. Obtain trusted artifacts through the normal platform approval process. Do not disable security controls.

### Linux

Install Git, Python 3.11 or newer and its `venv` module (`sudo apt-get install git python3-venv` on Debian and Ubuntu), then run `setup.sh` as your normal user. Nothing else needs administrator rights.

```sh
sh setup.sh "$HOME/Roblox/My Game" --place lobby=123456 --agent both --startup
```

- **No Studio.** Roblox Studio has no Linux version. `play_test`, search, `check_syntax` and `rbxl_query` work on local files. `connect` does not: the observer signs in with the session that Studio keeps on the same computer.
- **Native tools.** `play_test`, `check_syntax` and `rbxl_query` come in the Linux package, from 1.8.1 on. Without a package for your version setup says so and installs the rest: sync and search work, and maintainers can [build the tools](prebuilt.md#build-for-linux).
- **Sync with a Studio on another computer.** Setup writes the plugin to `~/.local/share/studioworkflow/plugins`. Copy that file to the plugins folder of the Windows or macOS computer that has Studio, and keep it private: it holds the key of this game folder. On that computer, forward the port that setup printed with `ssh -N -L PORT:127.0.0.1:PORT USER@LINUX_HOST`, then reopen Studio. The bridge listens only on the Linux computer itself, so nothing is exposed to the network.
- **Pictures.** A Play without `capture` needs nothing more. A picture needs the Vulkan loader and a driver, and no graphics card: Mesa's software driver draws it on the CPU, which can take tens of seconds. Interface text and the default sky also need the files described below. On Debian and Ubuntu run `sudo apt-get install libvulkan1 mesa-vulkan-drivers`. Setup names the packages for your distribution under `pictures` when they are missing.
- **Login startup.** `--startup` writes `~/.config/systemd/user/studioworkflow-<id>.service`, starts it and enables it for your user. When setup runs in a terminal with no desktop session, such as SSH, it also asks systemd to keep your services after logout (`loginctl enable-linger`). If your system refuses, `startup_note` gives the command to run. `uninstall` removes the service, and the last one restores that setting. Without a systemd user session, as in most containers, setup starts the bridge in the background and says that it will not start at login.
- **Interface text and sky.** Play draws text with the fonts of Roblox Studio, and a place without a `Sky` object with its default sky. The face of the default character is a file of Studio too. Without those files a picture shows empty labels, a plain gradient and no face, and its report says that it is incomplete. Setup and `doctor` say so under `interface_text`. `studioworkflow studio-fonts` tells the size, the address and the folder without downloading anything. With `--confirm` it downloads the files (about 18 MB, 31 MB on disk) from the address Roblox installs Studio from, checks them against the sums Roblox publishes and puts them in `~/.local/share/studioworkflow/studio`, where every game folder finds them. They belong to Roblox and StudioWorkflow does not include them. Run it again to update them, or delete that folder to remove them. If you already have a copy of a Studio folder with `content/fonts`, set `KIUSTUDIO_STUDIO_DIR` to it instead.

### Qualify an offline package

On either platform, maintainers can [prepare a candidate](prebuilt.md#prepare-one-offline-candidate) from four qualified executables and reviewed notices. Review the ZIP, manifest and hashes independently. The generated checksum file alone cannot establish trust.

Use a separate setup venv on the matching host and [install the local ZIP](prebuilt.md#qualify-a-local-archive). Set `STUDIOWORKFLOW_PREBUILT_MANIFEST` to the absolute path of the reviewed manifest and `STUDIOWORKFLOW_PREBUILT_MANIFEST_SHA256` to its independently approved digest. Keep the file accessible and both variables set for the CLI and MCP server. The version and target must match. A local manifest never triggers a download.

Clear executable overrides and set aside any workspace Play copy you own before qualifying the package. At package lookup, either manifest setting outside a venv, an invalid pair or a missing local installation stops discovery before builds or PATH. Unset both settings to resume published package selection. Restart MCP after changing the environment.

### Repair and selection

- On a checksum, format or target error, stop. Obtain the correct archive from a trusted source. Never change the pin to match a download. If the installed folder is damaged, close the affected tools and move only the identified directory aside before retrying. Repeat the original setup if `init` did not run.
- For plugin-only setup, set `$env:STUDIOWORKFLOW_SKIP_BINARIES = "1"` in PowerShell or prefix `sh setup.sh` with `STUDIOWORKFLOW_SKIP_BINARIES=1` on macOS and Linux. In PowerShell, restore normal behavior with `Remove-Item Env:STUDIOWORKFLOW_SKIP_BINARIES`. Skipping leaves existing binaries available.
- Use [binary selection](mcp.md#binaries) to check overrides, staged Play builds and packaged tools before assuming a rebuild is in use. Restart the MCP client after a change. If a requested report is missing, check the selected executable and obtain a compatible build. Reinstalling the same older ZIP cannot add a feature.
- A public Rust build can supply the two offline tools. Building `tc/` needs authorized private engine access. Neither build is required for plugin sync.

## Optional recording tools

With the owner's approval, add a top-level `video` entry to the existing `studio-workflow.json`, for example `"video":{"ffmpeg":"C:/Tools/ffmpeg/bin/ffmpeg.exe"}`. Keep other settings intact. The path must be absolute and local, outside the workspace before and after resolution, with no `..` components. Verify the executable independently. An entry in a project file cannot establish trust.

Setup reports encoder status on stderr. In MCP, inspect `status.encoder` with `mode: "full"` from the launcher that will record. Discovery checks these sources in order.

1. `STUDIOWORKFLOW_FFMPEG` in the process environment. An unusable override, even an empty one, returns `invalid_override` and ends the search. Unset it to allow the next sources.
2. Workspace `video.ffmpeg`. The resolved executable must be named `ffmpeg.exe` on Windows or `ffmpeg` elsewhere. An unusable path sets `video_ffmpeg: "ignored"` and permits PATH discovery. Malformed configuration can also fail workspace validation.
3. Trusted absolute PATH directories. On macOS also `/opt/homebrew/bin`, `/usr/local/bin` and `/opt/local/bin`, because apps start with a short PATH. If the search fails, expect `invalid_config` after an ignored workspace setting or `missing` otherwise.

Check `source` even with `status: "found"`. Discovery leaves `libx264` null. Codec verification runs only for a requested recording.

Headless Play, `seed-assets` and PNG capture require no video encoder. The [MP4 integration](recording.md#choose-png-or-mp4) is optional and separate from the ZIP and Python dependencies. It uses an external FFmpeg build with `libx264`. Check for `ffmpeg.exe` on Windows or executable `ffmpeg` on macOS in a trusted absolute local directory on the launcher's PATH, outside the workspace. A GUI client can inherit a different environment from the terminal. Do not change the global PATH, disable platform protections or fetch tools automatically. Missing encoder support should leave ordinary Play and PNG capture usable.

For a [60 fps clip](recording.md#record-at-60-fps), verify both the loaded host and the native simulation support the duration and rate. Check encoder paths and permissions. For MP4 packet inspection the host looks for `ffprobe` beside the selected FFmpeg and then on the launcher's trusted PATH. If absent, it uses FFmpeg's `framecrc` with stream copy. Failed inspection leaves video unverified. For [independent verification](release-1.3.0.md#qualify-60-fps-recording), locate a trusted decoder separately and use its absolute path. Packet timestamps alone cannot verify motion.

## Open Cloud key

The observer uses the signed-in Studio account for Team Create. The [Team Create save](studio.md#save-through-team-create) reuses its existing writable Edit connection. Direct Studio `save_place` uses the open Studio session. Neither path calls for Open Cloud write access. Use the optional Open Cloud key for separate tasks including saved-version reads, packages, `studio-close`, `studio-publish` and `servers-restart`. Configure only the permissions needed for the authorized task.

Create it at <https://create.roblox.com/dashboard/credentials>, owned by the account or group that owns the game, and save only the key in a private file (`chmod 600`). The guided setup asks for that file's path. If you paste the key instead, the input is hidden and it is saved to `GAME_FOLDER/.studio-workflow/opencloud-api-key`. To set or switch it later:

```sh
studioworkflow --root GAME_FOLDER init --package-key-file /path/to/key.txt
studioworkflow --root GAME_FOLDER key-check
```

A network failure during `init` or `key-check` can leave permissions unknown. On `cloud_unreachable` check connectivity and retry only `key-check`. For `key_rejected`, review access and ownership privately. Never put the key in a diagnostic report.

`key-check` tells whether the key is enabled, whether it reaches every configured place, and which of these scopes are missing:

| Scope | Used by |
| --- | --- |
| `asset:read` | Version lookup for `studio-saved`, `studio-close`, `studio-publish` and packages |
| `asset:write` | Publishing packages |
| `legacy-asset:manage` | Downloading a version for `studio-saved --path`, `studio-publish` or `play_test` with `source: "saved"` |
| `universe-places:write` | `studio-publish` |
| `universe:write` for the game's universe | `servers-restart` |

The key is never copied into the Studio plugin. An agent should ask for the file path only. If an authorized read is denied, report the missing evidence. Never request publication access to verify a save.

Each Open Cloud tool needs its own scopes, listed in [agent tools](mcp.md#open-cloud).

## Configuration

`studio-workflow.json` belongs to the game folder, not to the installed package. Setup generates the installation ID and a separate private key. Run `init` again to change settings exposed by its flags. Edit the other settings in the workspace JSON during coordinated maintenance. Restart the bridge and Studio if the port changed.

| Setting | Default | Purpose |
| --- | --- | --- |
| `port` | A free local port | Loopback only. Windows automatic selection avoids the dynamic range. `init --port 8647` requests a specific port. |
| `core` | `"python"` | Use `"rust"` to try the [shared bridge](#shared-bridge) with `run`. |
| `auto_reconnect` | `true` | Allow [recovery after verified manual closure](studio.md#after-a-manual-close) where supported. Set to `false` to disable automatic rejoining. Apply configuration changes at a safe bridge restart. Managed close uses a separate opt-in. |
| `play_test.max_project_plays` | `5` | Integer 1–16. [MCP active jobs](mcp.md#independent-plays) per workspace, including preparation and `seed_assets`. The server limit stays at 16. |
| `play_test.play_wait_seconds` | `45` | Integer 0–600. Default wait per MCP Play or asset preparation call. A shorter wait returns a handle sooner. It leaves the simulation budget unchanged. |
| `play_test.capture_days` | `0` | Integer 0–365. Days that ordinary PNGs stay in `.studio-workflow/captures`, counted from the last change or comparison of their run. `0` never deletes them. The middle frames of a finished video [go after a day](recording.md#what-stays-on-disk) with any value. |
| `auto_sync` | `true` | `init --no-auto-sync` sends only on `apply`. |
| `sync_debounce_seconds` | `1.5` | How long a file saved again and again has to stay quiet before it is sent. A single save goes after 0.3 seconds. A value above 1.5, such as `init --debounce 2`, applies to every save. |
| `heartbeat_timeout_seconds` | `20` | A plugin silent for this long blocks writes. 5 to 300 seconds. |
| `places` | From setup | Alias to Place ID, separate for each game folder. |
| `minimum_observer_protocol` | `3` | Blocks writes from older plugins. Setup restores the supported version. |

The Play settings belong inside the existing `play_test` object, for example `"play_test":{"max_project_plays":2,"play_wait_seconds":5}`. Preserve other keys. Coordinate changes with active sessions and refresh the MCP connector after draining jobs.

For example, configure a place for manual sync with the CLI.

```sh
studioworkflow --root GAME_FOLDER init --place lobby=123456 --no-auto-sync --debounce 2 --plugins-dir /path/to/Plugins
```

Each installation gets a plugin with its own name. Different games use separate folders, ports and plugins. Keep one bridge in charge of a place on each computer: a second observer for the same place is rejected.

On Windows the bridge and the MCP server run a little above normal priority, so a busy PC does not hold a saved script or a call. What they start runs at normal priority, and a bridge started below normal stays there.

Setup looks at the other StudioWorkflow plugins in the plugins folder, the older plugin format included. It refuses a Place ID or an explicitly chosen port that another installation already uses, even when that bridge is stopped. Automatic port selection avoids them. To clear a conflict, uninstall the other installation through its own game folder.

For new Windows workspaces the allocator uses the system IPv4 TCP dynamic range when available (fallback 49152–65535). It prefers ports 20000–40000 outside that range and probes loopback availability. Existing configurations retain their port across upgrades. A probe cannot reserve the port after setup.

### Shared bridge

Use an initialized disposable workspace for the experimental service. Set `"core": "rust"` while the bridge is stopped, then use the normal `run` command. The `sw_core` daemon shares a Python helper across workspaces. Each workspace retains its own supervisor, port, key, files and SQLite index. Keep the workspace on Python while it has pending edits or leases.

The supervisor records its selection and reason in `.studio-workflow/core-runtime.json`. Leave that file and the database intact.

| Reason | What happens |
| --- | --- |
| `edits_pending` | Python keeps serving the workspace. Check pending deliveries and leases before switching. |
| `daemon_outdated` | Another package is still in use. Python serves this workspace without forcing other games to close. |
| `rust_fallback` | Three failed starts or crashes in ten minutes, persistent helper failures or a listener that stopped answering health checks selected Python for this release. A new version can try Rust again at the next start. |

The supervisor waits for the listener and any outstanding writer to release the workspace. If the service is frozen, leave the locks in place and check the supervisor log. A damaged selection record can be rebuilt under both locks when Python takes over.

To stay on Python, set `"core": "python"` and use `run` after a coordinated stop. Wait for the current writer to release the index. A Rust update allows 50 seconds for shutdown by default. If the stop is unconfirmed, check [bridge recovery](#login-and-bridge-recovery) before starting anything else. If storage is full or locked, restore access first. After a lost reply or sleep, check the operation and the fresh Edit inventory before sending another change.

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
- `projects list` returns 50 entries of the catalog by default (`--limit`, `--offset`). `unregistered` adds up to eight other games found on this computer, each with the command that registers it: the ones whose bridge ran once, in the folders beside the catalog or started at login. It opens no index. The bridge keeps that memory in `.studioworkflow/workspaces.json` of your user folder. `projects status` reads compact state. For a live check use the game's own `doctor`.
- Source commands still go to the game's folder: `studioworkflow --root /path/to/GameA search "Inventory" --place lobby`.
- Login startup or a plain `run` for one game still works. Pick one owner for each game folder instead of also starting it through a group.
- A big catalog does not need every game running. Each active bridge uses resources, and how many Studio windows fit depends on the machine.

### Work from another folder

An agent can be opened in a folder that is no game, such as the folder of a team or of a chat. Its tools then answer `workspace_missing` and list the games found on this computer, from the folders right inside that one, the catalogs beside known games, the folders that `setup` linked and the login launchers. Each game comes with its command:

```sh
studioworkflow --root FOLDER_OF_THE_AGENT projects add game-a /path/to/GameA
```

It only writes `studio-workflows.json` and its lock file in the folder of the agent. The game is not changed and nothing starts. The next call finds it, with no restart of the MCP server. A game that is not listed takes the same command. With more than one game linked, `place` is `project/alias`.

## Stage a separate installation

Use this path to prepare 1.8.8 alongside a working 1.6.1. Keep the old interpreter, checkout and tool directory at their original paths. Work outside both checkouts and the game. Do not run setup, `init` or `update` to stage a wheel. Those commands can change the workspace and installed Studio plugin.

1. Record the current interpreter and module directory from `.studio-workflow/installation.json` and the actual MCP launch command, working directory and workspace route. A shared connector can serve other projects. Check [overrides and the workspace Play copy](mcp.md#binaries) under the connector's OS user. Keep a private backup of owned skills, instructions, staged executable, their permissions and the previous launch settings. Record hashes before switching. Keep credentials, plugin contents and game data out of reports and release files.
2. Obtain the reviewed wheel and native ZIP for the host. Verify both against independently approved release hashes before use. Use `Get-FileHash -Algorithm SHA256 -LiteralPath PATH` on Windows or `shasum -a 256 "PATH"` on macOS. Check the wheel's version and the ZIP's architecture. For an unpublished candidate, configure the [approved local manifest](#qualify-an-offline-package) for this process only. A ZIP alone cannot establish trust.
3. In a new private folder containing just the approved artifacts, use the Windows example below. The macOS example requires a separately qualified local build and manifest. Use native Python 3.11+ and a **new** environment. Stop on any error. These commands only install into the separate environment.

```powershell
if (Test-Path -LiteralPath .\sw-188) { throw "Use a fresh destination" }
py -3 -I -m venv .\sw-188
if ($LASTEXITCODE) { throw "venv failed" }
$python = (Get-Item -LiteralPath .\sw-188\Scripts\python.exe).FullName
& $python -I -m pip --isolated install --no-index --no-deps .\studioworkflow-1.8.8-py3-none-any.whl
if ($LASTEXITCODE) { throw "wheel failed" }
& $python -I -m studioworkflow.prebuilt .\StudioWorkflow-windows-x64.zip
if ($LASTEXITCODE) { throw "native tools failed" }
& $python -I -m studioworkflow --version
```

```sh
(
  set -e
  mkdir sw-188
  python3 -I -m venv sw-188
  python="$PWD/sw-188/bin/python"
  "$python" -I -m pip --isolated install --no-index --no-deps ./studioworkflow-1.8.8-py3-none-any.whl
  "$python" -I -m studioworkflow.prebuilt ./StudioWorkflow-macos-arm64.zip
  "$python" -I -m studioworkflow --version
)
```

Expect `1.8.8` and a verified tool directory under `sw-188/studioworkflow-bin/<target>/<ZIP SHA-256>/`. Confirm all four file hashes. Test the new interpreter and MCP configuration on a [disposable workspace](#isolated-setup) with a temporary plugin destination and a local fixture. Keep all four overrides clear for that trial. Use the new interpreter directly for the trial's `init` command in place of the setup scripts.

### Activate and roll back

- For headless work during another session, use the new CLI on a trusted local copy. Leave the shared server, active bridge, Studio, accounts, workspace settings and old binaries alone. If the server is shared across projects, keep the change scoped to the intended project or defer switching the shared server.
- Before changing the connector, drain active jobs and collect outstanding reports. Ending the MCP session cancels pending Plays and loses unread reports. Preserve the previous launcher. In the intended connector only, select the absolute new interpreter with `-I -m studioworkflow.mcp` and the same `STUDIOWORKFLOW_ROOT`. Carry over approved manifest settings when required. Resolve stale overrides first. A verified absolute `STUDIOWORKFLOW_PLAY_TEST` in a dedicated launcher can override a stale workspace copy without replacing it. Keep that file backed up and untouched while in use.
- Start a fresh client session when safe. Check [health](mcp.md#health-and-recovery) for `versions.restart_required`, the loaded `play_test` schema for `mode: "check"`, `report: "verdict"` and `asset_auth`, the interpreter's `--version`, the actual Play path and its SHA-256. Before relying on new recording features, check `seed_assets`, `asset_account`, path lists and capture options in the loaded client. MCP `serverInfo.version`, discovery of the observer and a new wheel on disk cannot prove the loaded Play contract. Keep the previous setup if the client still exposes the old schema. Never switch Studio accounts, take over Team Create or stop another job to resolve it.
- Refresh only owned project skills. Look for `.studioworkflow-owned` under `.agents/skills/studioworkflow/` and `.claude/skills/studioworkflow/`. Preserve custom edits and unrelated skills. If a full workspace update is authorized, use [Update](#update) in a maintenance window. Even `update --no-restart` rewrites the installation record, plugin, managed files and configuration. It leaves the running bridge on the old code. The shared Claude marketplace is a separate installation.
- To roll back a staged switch, drain the new session, restore the old launcher, override and manifest settings and any owned copies changed during activation. Recheck paths, hashes and schema in a fresh client. A full workspace update also requires a coordinated return to the old installation via its own `update`. Never replace workspace history, save data or the live SQLite database to revert the tool.

## Recover a stopped legacy observer

Run `studioworkflow doctor` with the Python used by the failing command. Each `observer` failure names its place even if a different place is ready. In the `rbx_query` check, compare the interpreter, source, executable path and freshness reason. A newer source timestamp is a clue. A known release hash gives stronger evidence. A missing optional reader does not prevent Studio sync.

For `observer_record_invalid`, leave the state file intact. Preview with `studioworkflow recover-observer --place ALIAS`. Recovery supports the old stopped record format without a session, epoch or lifetime lock. It checks the place identity, process exit, locks, outstanding operations, receipts and local index. An existing indexed observer must match the process and time range and have no heartbeat.

After approval for that place, add `--confirm` to recheck under lock and archive the record beside the original. An indexed session is retired with a matching stopped record. History and the indexed epoch stay in place. After success, connect once. If recovery refuses, keep the files and review the reported reason.

`observer_record_damaged` is another case: a crash or a power cut left the state file of any version empty, cut or full of NUL bytes. It no longer tells which process wrote it, so the same command looks for the proof elsewhere. It needs all of these:

- The observer named by the index or the log has ended. Its PID is free or belongs to a process with another start time, or this computer started again after the last sign of the observer. The answer gives this as `proof`.
- Its lifetime lock exists and is free, and nobody asked it to stop or to hand the place over.
- No save without a receipt, no open Studio operation and no write that this session sent without an answer. Settle a save first with [`studio-resolve-save`](studio.md#save-through-team-create), which also works with a damaged record.

The first proof that is missing is named by `code`, and nothing changes. With `--confirm` the original bytes stay beside the record as `tc-ALIAS.damaged-*.bak`, the session is retired in the index, and a stopped record takes the place of the damaged one. An interrupted recovery is finished by running the same command again. Then connect once.

## Update

Preview the selected Play and observer executables with `studioworkflow update --binaries`. A successful preview returns `state: "dry_run"` and `confirm_required: true`. It performs no download, build or installation. This preview applies only to the binaries-only CLI command.

For **native tools only**, use `studioworkflow update --binaries --confirm` or [MCP binary repair](mcp.md#binary-diagnostics-and-repair) with explicit approval. Drain jobs and let idle workers exit first. This can replace an owned workspace Play executable and keep a backup. It leaves the Studio plugin, bridge and workspace configuration alone. Plain CLI `update` and the following procedure are for a full workspace update.

Coordinate with active sessions first. From the checkout, use `git pull --ff-only` only on a clean branch intended for that update. Use the setup venv for the following steps, one at a time.

```powershell
.\.venv\Scripts\python.exe -m pip install --upgrade .
.\.venv\Scripts\python.exe -I -m studioworkflow.prebuilt
.\.venv\Scripts\python.exe -I -m studioworkflow --root "$env:USERPROFILE\Roblox\My Game" update
```

```sh
.venv/bin/python -m pip install --upgrade .
.venv/bin/python -I -m studioworkflow.prebuilt
.venv/bin/python -I -m studioworkflow --root "$HOME/Roblox/My Game" update
```

Substitute the configured folder. Skip the prebuilt command for an intentional plugin-only install. Resolve any integrity error before proceeding. Repeat `update` per workspace. It refreshes the owned Studio plugin and skill copies and normally restarts a running bridge. A stopped bridge can stay stopped. Check `plugin_updated`, `skills_updated` and the bridge result. Reopen Studio when safe if the plugin changed. Use `doctor` to investigate mismatched copies.

For the [structured instance protocol](backends.md#plugin-transport), use this reviewed checkout as the package source. A binary repair alone leaves the old plugin installed. To stage the plugin and skill without restarting a shared bridge, use `update --no-restart`, then coordinate a normal bridge restart and reload MCP. Allow the owner to reopen Studio when safe. The existing plugin can continue syncing scripts. A new complete Edit inventory must negotiate `instances` before the bridge accepts structured requests. Check `doctor`, `status --mode health` and `routes.backends.plugin`. `sync_only` means the instance transport is unavailable on that inventory. For cloning through the plugin, check `routes.operations.clone`. Both `instances` and `instance_clone` must be negotiated. A version string alone cannot identify the loaded plugin. On the optional Rust service use a compatible core and Python helper or stay on the default Python bridge.

Refresh the Claude Code plugin separately with `studioworkflow claude-plugin --install` if installed. Refresh any [workspace-specific Play binary](mcp.md#workspace-specific-play-binary) and restart MCP. For builds from source and platform qualification, see [contributing](../CONTRIBUTING.md#release-checks).

### One version everywhere

A computer can hold several copies of StudioWorkflow: the one that set a game up, the one behind an MCP connector and the one a running bridge started from. `status` compares them in both modes, and each warning ends with the command to run.

| What differs | What happens |
| --- | --- |
| The bridge or the Studio plugin is older than the MCP server | The warning gives `update` and its command line, with this server's Python. Run it when authorized and outside Play. |
| The game was set up by an older copy and its bridge is stopped | The server starts the bridge, with its own version unless a login supervisor of that copy still runs. The answer carries `versions` with the same `update` step. |
| The bridge runs other code than the MCP server, or the files of the server's copy were replaced while it runs | Reading goes on. Edits, instance writes and saves through that server are refused before anything is sent: `bridge_differs` gives the `update` command, `server_outdated` asks to restart the MCP connector. |
| The game was set up by a newer copy, or its bridge is newer | An older server never starts that bridge: the call fails with `server_older`. Do not call `update` from there, it would take the game back. Run `claude-plugin --install` with the newer copy's Python, or make that Python the connector's command, and restart the session. |

The copy that set a game up is the `module_directory` of `.studio-workflow/installation.json`. A copy that is no longer on the disk is not compared.

`doctor` lists in `parts` everything that runs or is selected for this workspace: this package, the bridge, the plugin, the observer of each place, and the native readers. Each one has its `version`, `source`, the start of its hash (`sha`) and `state`: `same`, `differs`, `unknown`, `missing` or `not_running`. `unknown` means that the part does not tell, never that it is right. `stops` names the writes that a difference holds back. `status` with `mode: "full"` shows the parts that differ in `versions.differ`.

### Login and bridge recovery

The setup scripts use the installed Python package in isolated mode after pip finishes. For Windows login, the installer resolves the user's Startup known folder independently of process `APPDATA`. New launchers select the package directory without appending the caller's `PYTHONPATH`. Check `status.startup` with `mode: "full"` after switching environments. Its version comes from the recognized module's file without running it. Missing or unrecognized launchers can have null fields. Verify the running bridge separately.

When the recorded path is in a legacy Startup folder, migration requires a matching workspace and installation, the old file hash and recognizable generated launchers. A modified, redirected or unrecognized file can block migration. Preserve both copies and check ownership before retrying. Never delete an unknown file to clear a warning.

The MCP server starts a bridge that stopped, once per workspace however many calls notice it. `status`, `wait_synced`, `apply`, `hold`, `change`, `changes`, `verify_sync` and `checkpoint` wait up to 5 seconds for it and carry `bridge_start`. The other tools go on meanwhile. Nothing is resent. It stays stopped, and `bridge_start.reason` says why, when someone stopped it on purpose, when an update is under way, when another program has its port, when the configuration changed or when an edit was sent and its result is unknown. `connect` starts it after you check. A folder where no bridge ever ran is left alone. `call TOOL` on the command line does the same.

The bridge and the Team Create observer run outside the process tree of the program that asked for them. On Windows they start below the desktop shell (`explorer.exe`), elsewhere below init, so ending a session, a terminal or an MCP server that sat idle leaves them running. Without a desktop shell, or when it runs with other rights than the caller, as under an administrator prompt, Windows starts them below the caller as before. When a supervisor ended without a goodbye, the next one names it in `supervisor.log` with the time it was last seen.

An `init` or `update` that was cut off, by a crash or a power loss, can be run again with the same version. It recognizes the files it had already written and starts a bridge it had stopped. Finish it before going back to 1.7.2 or older, which refuses a plugin that its record does not list.

For a coordinated update, inspect JSON even after a successful process exit. The plugin and skills may already have changed when the launcher fails. Check `ok: false`, `error`, `bridge.restarted`, `bridge.current` and `bridge.status`.

| Bridge status | Next action |
| --- | --- |
| `kept` | No stop was requested. Check launcher ownership, directory access and bridge health. If a launcher was removed, only use `init --startup` with explicit approval to enable login again. |
| `offline` | No running bridge or configured launcher. Start the intended supervisor when needed. |
| `bridge_bind_failed` | Check `port`, `errno`, `action` and any reported owner. Resolve the collision or access refusal before restarting. |
| `restarted` | Check the code fingerprint and fresh Edit inventory before relying on sync. |
| `restarted_without_startup` | Direct recovery answered the health check. Resolve the launcher failure before relying on login. |
| `stop_unconfirmed` | The request could still take effect. Recheck health and supervisor state before starting anything. |
| `recovery_failed` | Inspect `bridge.recovery_error`, `.studio-workflow/supervisor.log` and `update-bridge.log` privately. If stopped, use the intended interpreter with `-I -m studioworkflow --root GAME_FOLDER run` when authorized. |

The supervisor records accepted requests in UTC with the caller PID and command category when available. Older requests can have unknown origin. Check any rollback warning and preserve concurrent edits.

The supervisor writes `.studio-workflow/supervisor.heartbeat` about every five seconds while active. Check `supervisor.state`, `last_seen` and `age_seconds` in MCP status. A heartbeat over 20 seconds old can be stale. Compare the bridge health and private log. A direct bridge can run without a supervisor. An abrupt termination can leave no final log entry.

A confirmed bind failure stops the supervisor's restart loop. Check `startup.bind_failure` in full MCP status when available. A reported owner may have changed. Never terminate an unknown process. If the port must change, coordinate downtime, stop only the intended supervisor with approval, then run `studioworkflow --root GAME_FOLDER init --port N` with an unused port outside the dynamic range. This regenerates the plugin. Run the authorized workspace update, start the intended bridge if needed, reload Studio when safe and verify `doctor` and fresh Edit sync before resuming.

The Studio plugin uses `http://localhost:PORT`. Existing `localhost` and legacy `127.0.0.1` plugins still reserve places and ports. The installation record must match the installed bytes, including a local fix. Back up edits privately and resolve any ownership error before updating. Keep the plugin source and key private. Reload the place only when authorized. For a blocked connection inspect plugin transport warnings, local permissions and inventory freshness.

## Uninstall

```sh
studioworkflow --root GAME_FOLDER stop
studioworkflow --root GAME_FOLDER uninstall
```

`uninstall` removes the Studio plugin and the login startup that this installation owns. It keeps your source, configuration, key and history, and the skill and instruction block in the game folder: delete those marked entries yourself if you no longer want them. Files that were modified or that it does not own are left alone. You can run `init` in the same folder again later.

`stop` asks a running supervisor to exit. It does not remove login startup, which starts it again at the next login, and it does not stop a `serve` process you launched yourself.

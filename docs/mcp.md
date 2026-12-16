# Agent tools

StudioWorkflow reaches a coding agent in two ways. The skill is a text file that tells the agent how to work in a game folder. The MCP server gives it tools for what plain file edits cannot do. Script reads and edits stay ordinary file operations either way.

## Claude Code plugin

```sh
studioworkflow claude-plugin --install
```

This writes a local marketplace (`~/.studio-workflow/claude-marketplace`) with the `studioworkflow` plugin: the skill, the `/studioworkflow:setup` command and an MCP server (`python -m studioworkflow.mcp`, standard library only). The server runs with this installation's Python and finds the game from the folder Claude Code was opened in, or from `STUDIOWORKFLOW_ROOT`. One installation serves every game on the computer.

- `--install` needs the `claude` command on PATH. Without the flag the command prints the two `claude plugin` commands to run yourself.
- `--config-dir DIR`, repeated, installs into several Claude Code configurations (`CLAUDE_CONFIG_DIR`).
- The plugin loads in place from the marketplace folder, and its version carries a digest of its contents. Run the command again after you update StudioWorkflow and every configuration is refreshed.
- Restart Claude Code afterwards. The tools and the skill load in any StudioWorkflow game folder.

To set up a new game from Claude Code, open it in the game folder and run `/studioworkflow:setup`, or just ask. It asks for the Place ID, writes `studio-workflow.json`, installs the Studio plugin and starts using the folder. The `setup` tool also adds places to a configured game.

Opened in a [projects catalog](setup.md#several-games) folder, the server reaches every registered game. `place` takes `project/alias`, or a bare alias or project name when that is unambiguous, and `status` without a place covers them all. There `setup` registers a new game as a project. Outside a game folder or a catalog, the tools explain how to set one up.

## Other MCP clients

Register `PYTHON -m studioworkflow.mcp` as a stdio server, with `STUDIOWORKFLOW_ROOT` set to the game folder (`PYTHON` is the interpreter in the checkout's `.venv`). For Codex and other agents that read a skill file, `init --agent codex` copies the skill into the game folder.

Clients prefix the tool names. The Claude Code plugin exposes `mcp__plugin_studioworkflow_studioworkflow__<tool>`, and a Synara connector `mcp__studioworkflow_connector__<tool>`. The server's instructions say so, so an agent calls the tools directly and does not register the server a second time.

## Tools

| Group | Tools |
| --- | --- |
| Session | `setup`, `update`, `status`, `studio` (open the right place, save, saved, close) |
| Scripts | `search`, `read_script`, `changes`, `apply`, `hold`, `wait_synced`, `verify_sync`, `history`, `pause_sync`, `checkpoint` |
| Studio Output | `console`: Output from Edit and Play, only the new lines, repeats folded, a Play line once |
| Offline | `check_syntax` compiles every file like `loadstring`. `rbxl_query` runs tree, find, get and export inside a `.rbxl` or `.rbxm` file, with enums by name, and keeps the file decoded between calls |
| Roblox Studio's own MCP | `studio_tools` (`names_only` for just the names), `studio_call` (fills `studio_id` for the place) |
| Open Cloud | `cloud_luau`, `game_passes`, `developer_products`, `datastore`, `publish_message`, `badges`, `bans`, `experience`, `packages` |
| Team Create observer | `connect`, `disconnect`, `explorer`, `find_instances`, `get_instance`, `set_properties`, `create_instance`, `delete_instance`, `undo`, `live_luau` |
| Headless Play and Edit captures | `play_test`, see [viewport PNGs](play-test.md#viewport-captures) |

The offline tools need the binaries from `tools/`. The last two groups need the ones from `tc/`, which most people cannot build. See [binaries](#binaries).

An action that affects live players or spends Robux requires `confirm: true`. An agent passes it only when the user asked for that action.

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

Windows x64 [setup](setup.md#windows-tools) includes the observer. To build it yourself, you need access to the private kiustudio repository.

```sh
cargo build --release --manifest-path tc/Cargo.toml
tc/target/release/studioworkflow-tc --root GAME_FOLDER --place lobby [--read-only]
```

How it behaves:

- It uses the account signed in to Roblox Studio. Team Create allows one session per account, so it refuses to start while Studio has the place open. `--take-over` disconnects that Studio, and whoever works there loses the session. When Studio joins later, the server ends the observer's session: it exits with code 3 and the Studio plugin takes over.
- From files it changes the source of existing scripts only. Creating, renaming and deleting instances go through the live DataModel tools. Real play tests, terrain and publishing still need Studio.
- It keeps each script's path, full name, children and package root until the place's tree changes (an insert, removal, move or rename by anyone). Other edits, such as a collaborator's camera or a part's properties, only re-read the scripts' own properties and text, so an active session stays cheap on a large game. A file write is reported to the bridge right after Team Create confirms it.
- Status (state, collaborators and the script and line each is editing, last write) is in `.studio-workflow/tc-ALIAS.json`. Create `.studio-workflow/tc-ALIAS.stop` to stop it cleanly.
- Team Create is a private Roblox protocol. A Studio update can break the observer until the engine catches up, and an unofficial client carries account risk. Prefer a dedicated collaborator account.

`connect` and `disconnect`:

- The observer is shared. Every session that calls `connect` is counted in `users`, and `disconnect` stops it only once no other running session uses it. `force` stops it for everyone, and so does `studio action=open`.
- `connect` waits up to `timeout` seconds for the join (default 45, under the minute after which MCP clients drop a call). The join goes on by itself, and `status` tells when it is live.
- While Roblox Studio has the place open `connect` refuses, because `take_over` disconnects that Studio.
- `status` warns when `studioworkflow-tc` is older than its source (`observer_outdated` for a running one). `connect` rebuilds a stale binary with cargo before it starts. The build runs in the background: when it is not done within 15 s, `connect` answers `rebuilding: true`, and a later `connect`, about a minute on, joins. `rebuild: false` joins with the binary there is. A build that failed is reported in `observer_build_error` while the join goes on.
- A running observer is checked by PID, executable and start time, so a PID that Windows reused for another program reads as exited.
- `connect` and `disconnect` report `waited_seconds`. A `disconnect` whose observer is still running after 30 s returns an `error` with the next step.
- Errors from the live DataModel tools include the observer's state and its last error. Those tools reach the local observer directly even when `HTTP_PROXY` or a system proxy is set.

For a play test in Studio, `studio action=open` stops the observer, and `studio action=close reconnect=true` saves, quits and starts it again.

`live_luau` runs Luau in Edit context on the live DataModel, like the command bar. It needs `confirm` unless `read_only` is set.

## Binaries

| Binary | Crate | Builds for you |
| --- | --- | --- |
| `luau_check` (`check_syntax`), `rbx_query` (`rbxl_query`) | `tools/` | Yes, with Rust installed |
| `studioworkflow-tc`, `play_test` | `tc/` | Only with access to the private engine |

```sh
cargo build --release --manifest-path tools/Cargo.toml
```

An explicit path in `STUDIOWORKFLOW_TC`, `STUDIOWORKFLOW_PLAY_TEST`, `STUDIOWORKFLOW_RBX_QUERY` or `STUDIOWORKFLOW_LUAU_CHECK` takes priority. Next comes the matching Windows release in the virtual environment. The packaged observer skips Cargo rebuilds. For source builds, StudioWorkflow picks the newest build in the crate target folders or `CARGO_TARGET_DIR`, then falls back to PATH.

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


### Workspace-specific Play binary

To stage a release for one workspace, copy the release `play_test` to the path returned by `studioworkflow.playtest.workspace_binary(root)` in the MCP user's home directory. It is keyed by the resolved workspace path. The MCP checks this location before normal Cargo discovery. An explicit `STUDIOWORKFLOW_PLAY_TEST` takes precedence. Remove that one staged file to resume normal discovery. A visual report records the executable in its on-disk log.

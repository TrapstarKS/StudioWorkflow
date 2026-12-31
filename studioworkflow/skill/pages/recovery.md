# Recovery, setup and versions

Start with the answer that you have: its reason, code and `next` usually are the whole recovery. Then `status(mode="health")` once.

## What an answer means

Run `doctor` under the failing Python to check every place and the selected `rbx_query`. Preview native repair with `update --binaries`. For `observer_record_invalid` preview `recover-observer --place ALIAS` on an old stopped observer. Both need approval before `--confirm`. Keep the files intact.

| Answer | Do |
|---|---|
| `bridge_start: restarted` or `starting` | Nothing, or wait a few seconds. For `stopped` read `reason` before `connect` |
| `index_busy`, `busy` | Wait `retry_after`, then read the operation. Do not apply again |
| `session expired` | This connector ended for this chat. Use the other prefix, or the CLI `call TOOL --json '{...}'` (`play-test` for a Play). Read the target before any write. `status` again on the same one does not help |
| `session_lost`, a timeout of a write | Jobs can be lost. Read `history(operation=ID)` and the target. Never send it by another connector |
| `studio_open` (exit 4) | Leave Studio running. The answer names its PID and the reason. Read the saved copy, and `connect` once it closed |
| `studio_unidentified` (exit 5) | That PID did not say its place. Use the saved copy, and `connect` once it opens one or closes |
| `editor_differs` | Nothing was sent: `expect` named another editor. Read the target and `edit_session` in `status` |
| `studio_identification_timeout` | Automatic recovery ended for that session, also across restarts. Keep the edits and wait for a new verified session |
| `already active` | The place has an owner: keep it |
| `Observer session ended` | That session never comes back. Go on with a new one and its complete inventory. `superseded` there means equal text, not an earlier delivery |
| `not_delivered`, `epoch_fenced` | Look in `history` for the operation that followed by itself |
| `rust_fallback` | Python took over the shared bridge here. Keep the index and check pending operations |
| `observer.unsent` | Changes not sent: they hold a save until a new session |
| `observer.bridge_error` | With `offline_reads: true` only reads work: `explorer`, `get_instance`, `find_instances`, `live_luau` with `read_only: true` |

Never restart a shared server, remove a lock, kill the owner of a port or clear state to get out of a refusal.

## Refused `connect`

One call checks every proof, and the same call gets the same refusal until something changes. `status` shows it in `edit_refusal`: `code`, `reason`, `next`, `works` and `blocked`. Do that step, or go on with what works. With `server_older`, give the user the command from the message and do not call `update`. `recovering` after an observer that `exited` with `unrecorded`, or a Studio closed by hand: one `connect` checks the proof, and joins or refuses.

## Conflicts

- **The place and the file both changed.** `hold(action="rebase", path=PATH)` without `keep` merges and holds the file: review it, then `apply`. When it cannot merge, compare base, local and place, then `keep: "local"` and `apply`, or `keep: "studio"`. The other version stays in `history`. `apply` with `force` needs approval for that file.
- **Closed without saving.** `sync_issues` says that Studio took the edit and closed without a save. The file keeps it. Ask which version the user wants: `apply` sends it again, `keep: "studio"` drops it. After a crash it goes again by itself.
- **Required modules.** `required_module_pending` or `required_module_blocked`: settle the module first, then the script that requires it. `force` does not skip this.
- **Equal names.** `ambiguous` siblings never sync. Ask the owner to rename them in Studio. Do not rename files or pick one by its number.
- **Too big.** `Reduce the local edit` sent nothing: bring the script below 16 MB and use `hold(action="resume")`. A script of 16 MB named in `bridge_error` has to be split in Studio.
- **Incomplete inventory.** Keep the files, run `doctor` and wait for a new one. Do not join parts of two sessions.

An older version comes back with the CLI `export-version HASH --output NEW_FILE`.

## Setup and version mismatches

- A StudioWorkflow command named in the project's CLAUDE.md or AGENTS.md comes first. Else the CLI is in `.studio-workflow/installation.json`: add the subcommand to `command` and run it in `module_directory`.
- Set up a game only with approval: `setup`, or `init --place ALIAS=PLACE_ID --agent claude|codex|both`. One workspace per game. For a trial use a new folder and `--plugins-dir`. Never read a key: ask for the path of its file. On `cloud_unreachable` check the network before you blame the key.
- `update` needs approval and running jobs finished first. It also rewrites the plugin and the skill copies, and an update that was cut off can run again with the same version. On `stop_unconfirmed` or `recovery_failed` read the health first. `restarted_without_startup` needs the login start repaired.
- `restart_required`, or a tool without a field named here: an older server is loaded. Say it, and go on with what it has.
- Full `status` has `binaries` with path, version and `stale`. For tools only: `update` with `{"binaries":true,"confirm":true}`, with nothing running. Wait on `binary_in_use` and `rebuilding: true`, and keep `replaced[].backup`. A failed check of a package stops there: do not go around it with another binary.
- `bridge_bind_failed`: read the port and `errno`. Another port needs approval, `init --port N` and a reload of the plugin.
- Linux has no Studio: use `play_test` with `file`, `search`, `check_syntax` and `rbxl_query`. For a picture without Vulkan give the user the command from the error. For missing fonts or sky run the CLI `studio-fonts`, show its size, address and folder, and repeat it with `--confirm` only when they agree.
- macOS is experimental. `does not start` or `Skipping native tools` means that everything but the native tools was installed.

More in `docs/setup.md` and `docs/workflow.md`.

---
name: studioworkflow
description: Edit, hotfix, test or optimize Roblox game scripts in a StudioWorkflow workspace. Use for sync and recovery, Studio control and playtest targets, headless play_test, lag and memory diagnosis, API and viewport comparisons, and authorized Team Create or Open Cloud tasks.
---

## Start

- Work from the game's root. The alias is in its `studio-workflow.json`, or `place: "project/alias"` in a projects catalog.
- Call `status(mode="health", place=ALIAS)` once. Its `place_id` must be the game you were asked about. If `versions.restart_required` is true, tell the user before writing. Call it again only when an answer's `next` says so. A Play of a file and `rbxl_query` need no status.
- Saving under `studio/ALIAS/Files/` sends code to the live place. `studio/ALIAS/Source/` is a read-only mirror: never edit it and leave it out of searches.
- Opening, closing, connecting, taking over, saving, publishing, changing Play and resuming sync need the user's permission. Ask once, in one message, for all that the task needs. A permission for the same kind of action and place lasts for the whole task and its subagents: do not ask again. Publishing, takeover, closing Studio, stopping a Play, live player data and Robux are approved each time. Pass `confirm: true` only for an action that was approved.

## The shortest way

Follow the line of your task and stop at **Done**. Send independent calls in one message.

1. **Edit scripts.** Make every edit under `Files/` with your file tools, then one `wait_synced` with all the `paths` and `check_syntax: true`. **Done:** each file is `in_sync` or `applied`, none has `local_matches_place: false`, and `syntax.ok` is true.
2. **New scripts.** Write all the new files, `check_syntax` on their `paths`, then one `apply` with `create: true` and the same `paths`. Only then edit the existing scripts that require them, and follow line 1 for those. **Done:** each new file is `created` with `confirmed: true`. A saved file alone never creates its script, and a deleted file never deletes one.
3. **Interface or behavior.** One `play_test` with `source: "saved"`, or a `file`, and the changed files in `local_scripts`. Put every screen, check and camera angle in its `steps`. Pictures take one device per run: launch two runs together. List all that is wrong, fix it all, run once more, then line 1. **Done:** the last run shows it. If the code must not reach the place before the test, take `hold(action="checkout", path=PATH)` before the edit and deliver with `apply`.
4. **Instances.** `find_instances` or `explorer` for the exact paths, then `set_properties`, or one `live_luau` that makes all the changes and returns the values that it reads back. **Done:** the values are right and `delivery.status` is not `partial`.
5. **Read a place or model.** `rbxl_query` with `action: "scan"` answers one question about the whole file in one call: every use of an asset, every value of a property. `explorer`, `find_instances` and `get_instance` read the place in the observer, in Studio or closed.
6. **Save.** After the last delivery, `studio(action="save", place=ALIAS)` once. **Done:** `state` is `saved` or `nothing_new`, without `receipt_confirmed: false` or `read_only: true`. Only else, or when asked what it contains, read the version with `action: "saved"`. A save is not a publication.

## Do not do again

- `verify_sync` after a good `wait_synced`. It compares the whole place: use it when you do not know what differs.
- `wait_synced` file by file, or for files already delivered.
- `play_test` when nothing changed since a good run. Wait inside the call, then by its `run_id`.
- A call that was refused. The refusal names its reason, a code in brackets and `Next:`. It never justifies another account, another tool or a workaround.
- Waiting for what comes by itself: `waiting_for_editor`, `blocked_by: "play"`, a background job. Report it as pending.
- Opening Studio for what `play_test` shows. Open it, with permission, for terrain, plugins or a real network.

| `wait_synced` says | Do |
|---|---|
| `waiting_for_editor` | Nobody has the place open. It goes by itself later |
| `pending` with `blocked_by: "play"` | Leave Play running. It goes when Edit is back |
| `offline` | Not delivered. The file is kept: do what `next` says |
| `local_only` | A new file: line 2 |
| `blocked`, `unbased`, `place_ahead` | Read `detail` and `next`. Settle it with `hold`, never by force |
| `continues` | Call it again with the same paths |
| `uncertain` | It was sent and the answer is unknown. Compare the script in the place |

## Rules that hold everywhere

- **Never repeat a write whose result is unknown**: `delivery_unknown`, `uncertain`, `unconfirmed`, a timeout or a lost reply. Read the target, `history(operation=ID)` or the saved version first.
- Never stop a Play, close a window or disconnect a session that someone else uses. On `studio_open`, leave Studio running and work on the saved copy.
- `saved_version` and `last_export` in `source` are a file, not the place now. Read `age_seconds`.
- Always name the place, and pin `arguments.studio_id` in `studio_call`.
- `ok: false` with `steps_ok: true` and no `errors` is not a failed test: only a picture or an asset is missing. Say which.
- Keep keys, workspace state and player data out of chat and shared files. Use `asset_auth` only on a trusted copy, with permission.

## Subagents

- **Hand over** the alias, the exact files that each one owns (no file for two), the facts already known, what to check, what is approved, and what to return. Say that they do not save.
- **A worker** starts at its files, without `status` or these pages. It follows its line, waits for its own runs before it ends, and returns paths with states, the verdict, pictures and what is pending. It does not save, connect or open Studio unless told to, and touches no file of another.
- **The main agent** does not check a delivered path again. It saves once, after the last worker.

## Pages

The lines above need no page. Open one, beside this file or with `help`, for its case:

- [pages/edit.md](pages/edit.md): `change`, proof of one delivery, conflicting answers.
- [pages/save.md](pages/save.md): a save without receipt, what a version contains.
- [pages/studio.md](pages/studio.md): open, close or drive Studio, edits during its Play.
- [pages/instances.md](pages/instances.md): `connect`, live writes, packages, cloud actions.
- [pages/play.md](pages/play.md): modes, steps, reports, separate server and clients.
- [pages/performance.md](pages/performance.md): lag and memory growth.
- [pages/assets.md](pages/assets.md): long reads of a file, private assets, pictures and video.
- [pages/recovery.md](pages/recovery.md): offline, conflict, lost session, setup and versions.

With `--tools short`, `help` tells which tool and action each name here is.

At the end say what was delivered, tested and saved, what is pending, and what could not be checked.

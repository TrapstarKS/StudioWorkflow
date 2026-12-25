---
name: studioworkflow
description: Edit, hotfix, test or optimize Roblox game scripts in a StudioWorkflow workspace. Use for sync and recovery, Studio control and playtest targets, headless play_test, lag and memory diagnosis, API and viewport comparisons, and authorized Team Create or Open Cloud tasks.
---

## Start

- Work from the game's root. The alias is in its `studio-workflow.json`, or `place: "project/alias"` in a projects catalog.
- Call `status(mode="health", place=ALIAS)` once. Its `place_id` must be the game you were asked about. If `versions.restart_required` is true, tell the user before writing. Call it again only when a `next` says so.
- Saving under `studio/ALIAS/Files/` sends code to the live place. `studio/ALIAS/Source/` is a read-only mirror: never edit it and leave it out of searches.
- Opening, connecting, saving, starting a Play and resuming sync need the user's permission. Ask once, in one message: it lasts for this task, place and subagents, so do not ask again. Ask **each time, for the exact target**, to delete, overwrite with `force`, publish, restart servers, ban, message, change player data, prices, passes or badges, run cloud code, spend Robux, take over, close Studio or stop a Play. Pass `confirm: true` only for the exact action that was approved.

## The shortest way

Follow the line of your task and stop at **Done**. Send independent calls in one message.

1. **Edit scripts.** Make every edit under `Files/` with your file tools, then one `finish` with all the `paths`: it compiles, delivers and proves them. **Done:** `verdict: "in_place"`. If `syntax` is `not_checked`, say so.
2. **New scripts.** Write all the new files, `check_syntax` on their `paths`, then one `apply` with `create: true` and the same `paths`. Only then edit the existing scripts that require them, and follow line 1 for those. **Done:** each new file is `created` with `confirmed: true`. A saved file alone never creates its script, and a deleted file never deletes one.
3. **Interface or behavior.** One `play_test` with `source: "saved"`, or a `file`, and the changed files in `local_scripts`. Put every screen, check and camera angle in its `steps`. Pictures take one device per run: launch two runs together. List all that is wrong, fix it, run once more, then line 1. **Done:** the last run shows it. If the code must not reach the place before the test, take `hold(action="checkout", path=PATH)` before the edit and deliver with `apply`.
4. **Instances.** `find_instances` or `explorer` for the exact paths, then one `set_properties` or `create_instance` with all the changes in `edits`, and one `get_instance` with all the `paths`. `live_luau` only for what these cannot do. **Done:** the values are right and `delivery.status` is not `partial`.
5. **Read a place or model.** `rbxl_query` with `action: "scan"` answers one question about the whole file in one call: every use of an asset, every value of a property. `action: "run"` runs a Luau script on the file, in place of Lune. `explorer`, `find_instances` and `get_instance` read the place in the observer, in Studio or closed.
6. **Save.** Give the last `finish` `save: true, confirm: true`, or without scripts call `studio(action="save", place=ALIAS)` once. **Done:** `verdict` is `saved`, or `state` is `saved` or `nothing_new` without `receipt_confirmed: false` or `read_only: true`. `content_saved` proves only the scripts: do what `next` says. A save is not a publication.

## Do not do again

- `verify_sync` or `check_syntax` around a `finish`. The first compares the whole place: use it when you do not know what differs.
- `finish` file by file or for delivered files.
- `play_test` when nothing changed since a good run. Wait inside the call, then by its `run_id`.
- A call that was refused. The refusal names its reason, a code in brackets and `Next:`. It never justifies another account, another tool or a workaround.
- Waiting for what comes by itself: `waiting_for_editor`, an edit during Play, a background job. Report it as pending.
- Opening Studio for what `play_test` shows. It is for terrain, plugins or a real network.

| A file in `finish` is | Do |
|---|---|
| `waiting_for_editor` | Nobody has the place open. It goes by itself later |
| `pending` | In Play, leave it running and report. Else `finish` again |
| `pending`, `sync: "held"` | Your hold: `apply` sends it |
| `offline` | Not delivered, file kept: do what `next` says |
| `local_only` | A new file: line 2 |
| `blocked`, `unbased`, `place_ahead` | Read `detail` and `next`. Settle it with `hold`, never by force |
| `uncertain` | Sent, answer unknown. Compare the script in the place |

## Rules that hold everywhere

- **Never repeat a write whose result is unknown**: `delivery_unknown`, `uncertain`, `unconfirmed`, a timeout or a lost reply. Read the target, `history(operation=ID)` or the saved version first.
- Never stop a Play, close a window or disconnect a session that someone else uses. On `studio_open`, leave Studio running and work on the saved copy.
- `saved_version` and `last_export` in `source` are a file, not the place now. Read `age_seconds`.
- Name the place, and pin `arguments.studio_id` in `studio_call`.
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

`help` has the whole text of a tool.

At the end say what was delivered, tested and saved, what is pending, and what was not checked.

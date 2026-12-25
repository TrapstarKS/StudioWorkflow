---
name: studioworkflow
description: Edit, hotfix, test or optimize Roblox game scripts in a StudioWorkflow workspace. Use for sync and recovery, Studio control and playtest targets, headless play_test, lag and memory diagnosis, API and viewport comparisons, and authorized Team Create or Open Cloud tasks.
---

## Before you act

- Work from the game's root and take the alias from its `studio-workflow.json`. In a projects catalog use `place: "project/alias"`. Never borrow another place's ID.
- Start with `status(mode="health", place=ALIAS)`. Follow `next`, and read `versions.restart_required` before writing anything.
- Writing `studio/ALIAS/Files/` can send code to the live place. `studio/ALIAS/Source/` is a read-only mirror: never edit it and leave it out of searches.
- Opening, closing, connecting, taking over, saving, publishing, changing Play and resuming sync each need their own permission. A standing permission for the same work and place counts. Pass `confirm: true` only for the exact action that was approved.
- Never stop a Play, close a window or disconnect a session that someone else uses.
- Keep keys, workspace state, reports and player data out of chat and shared files. Test only on trusted disposable copies.

## Which call

| Goal | Call |
|---|---|
| Find and read scripts | Your file tools under `Files/`. `search` for the last observed copy, `changes` for unsent work, `history` for older versions |
| Change scripts | Edit under `Files/`, then one `wait_synced` with every saved path in `paths`. For small exact replacements use `change` |
| Look at instances | `explorer`, `find_instances`, `get_instance`. They work with the place in the observer, in Studio or closed |
| Change instances | `set_properties`, `create_instance`, `delete_instance`, `live_luau` |
| Run the game without Studio | `play_test` with `file`, or `source: "saved"` while Studio has the place |
| Use the open Studio | `studio_tools`, then `studio_call` with a pinned `studio_id` |
| Save the place once | `studio(action="save", place=ALIAS)`, then `studio(action="saved", ...)` to check |
| Look inside a place or model file | `rbxl_query`. `action: "scan"` answers about the whole file, such as every use of an asset. It stays open between calls, while a Lune script opens it again |
| Roblox cloud | `cloud_luau`, `datastore`, `game_passes`, `developer_products`, `experience` and others |

Inspect the loaded schema before using an option. An older connector can miss a field that this page names.

A server started with `--tools short` shows 13 tools with an `action` instead. This skill and the server's answers use the longer names. `help(topic=NAME)` translates any of them and shows its fields.

| Short tool | Actions |
|---|---|
| `read` | `read` is `read_script`, `search`, `changes`, `diff` is `place_diff`, `history`, `syntax` is `check_syntax` |
| `edit` | `change`, `apply`, `checkpoint`, the four actions of `hold`, `pause` and `unpause` for `pause_sync` |
| `sync` | `wait` is `wait_synced`, `verify` is `verify_sync`, `connect`, `disconnect` |
| `instances` | `tree` is `explorer`, `find`, `get`, `set`, `create`, `delete`, `undo`, `redo`, `undo_history` |
| `luau`, `play` | `live` is `live_luau`, `cloud` is `cloud_luau`. `run` is `play_test`, `assets` is `seed_assets` |
| `studio` | Its own actions, `tools` is `studio_tools`, `call` is `studio_call` |
| `place_file`, `admin` | `rbxl_query`. `setup` and `update` |
| `cloud` | `datastore.get`, `experience.publish` and the like: the tool, a dot, its action |

## Edit, check, save

1. Read the script and what depends on it. For work that spans several files, or that needs tests before delivery, take `hold(action="checkout", place=ALIAS, path=PATH)` first and release it with `apply`.
2. Edit only what the task needs, under `Files/`. A saved new file never creates its script: when the user wants it in the place, call `apply` once with `create: true` and all the new `paths`. Deleting a file never deletes the script.
3. Held files: call `check_syntax` on the changed `paths`, then the project's own tests or `play_test`, then `apply`. Files without a hold are sent as you save them, so check them with `check_syntax: true` in step 4.
4. Call `wait_synced` once with all the `paths`. Only `in_sync` and `applied` are delivered, file by file.
5. Save once if that is authorized. A delivery is not a save and a save is not a publication.

| `wait_synced` says | Do |
|---|---|
| `in_sync`, `applied` | Delivered. Compare `sha256` when the exact text matters |
| `waiting_for_editor` | Nobody has the place open. The file is kept and goes by itself later. Report it as pending and do not save it again |
| `pending` with `blocked_by: "play"` | Leave Play running. It goes when Edit is back |
| `blocked`, `unbased` | Read `detail` and `next`. Settle it with `hold`, never by force |
| `local_only` | A new file. `apply` with `create: true` creates its script |
| `continues` | Call it again with the same paths |
| `uncertain` | It was sent and the answer is unknown. Compare the script in the place first |

## Rules that hold everywhere

- **Never repeat a write whose result is unknown**: `delivery_unknown`, `uncertain`, `unconfirmed`, a timeout or a lost reply. Read the target, `history(operation=ID)` or the saved version first.
- Read `source` and `age_seconds` on every instance answer. `saved_version` and `last_export` are a file, not the place now.
- Two games can be open at once. Always name the place, and pin `arguments.studio_id` in `studio_call`.
- On `studio_open` (exit 4), leave Studio running. Another place in the same universe can block the join. Use the saved copy for reads.
- On `studio_unidentified` (exit 5), the observer spent 20 seconds waiting for identification across join attempts. Use the saved copy. Retry `connect` once Studio opens a place or closes and the observer has exited. Check uncertain deliveries against the new Edit inventory. Never resend them.
- On `studio_identification_timeout`, automatic recovery stopped for that session, even across bridge restarts. Keep pending edits and wait for a new verified session.
- `bridge_start` in an answer means that the sync bridge had stopped. `restarted` needs nothing from you, and `starting` only a few seconds. For `stopped`, read `reason` before `connect`.
- With the shared bridge, `rust_fallback` means Python took over this workspace. Keep the index and receipts. Check pending operations before retrying an edit.
- Send independent reads together. Edits to one place run in the order sent.
- A refusal names its reason, a code in brackets and `Next:`. Follow it, and do not repeat the call before. It never justifies another account, another tool or a workaround.
- `ok: false` with `steps_ok: true` and no `errors` is not a failed test: only a picture or an asset is missing. Report what `missing` and `assets_failed` name and go on. Run again only if that picture is what you were asked to show.

## Pages

Read the page before the first action of its kind in a task. They are files beside this one.

| Page | Read it to |
|---|---|
| [pages/edit.md](pages/edit.md) | Hold files, batch edits with `change`, prove each delivery |
| [pages/save.md](pages/save.md) | Save through the right session and check the saved version |
| [pages/studio.md](pages/studio.md) | Open, close or drive Studio, and work during a Studio playtest |
| [pages/instances.md](pages/instances.md) | Edit instances, connect the observer, packages and live cloud actions |
| [pages/play.md](pages/play.md) | Use `play_test`: modes, steps, reports, separate server and clients |
| [pages/performance.md](pages/performance.md) | Find lag and memory growth |
| [pages/assets.md](pages/assets.md) | Query place files, prepare private assets with `asset_auth`, take pictures and video |
| [pages/recovery.md](pages/recovery.md) | Handle offline sync, conflicts, lost sessions, setup and version mismatches |

## Before finishing

Report the source, version, checks, coverage, errors, pending paths and evidence for each requested outcome. State what could not be verified and why.

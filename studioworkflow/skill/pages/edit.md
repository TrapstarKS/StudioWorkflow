# Edit scripts and prove delivery

The usual way is in the skill: edit, one `finish`, stop. This page is for the rest.

## Before an edit

- The bridge checks the Edit owner, session, epoch, inventory and base, and refuses by itself. Do not check them by hand, and never connect a second writer. After Play or a change of owner it waits for a new complete Edit inventory.
- Scope a search to `studio/ALIAS/Files/` or a folder in it. `search` (`query`, `place`, `limit`, `observed: true` for the last observed copy) lists in `unread` what it could not search.
- `read` takes 1–16 `paths` in one call, each a string or `{path, start, lines}` (up to 200 lines).
- `hold(action="checkout")` comes before reading a file that must be tested before delivery, or while someone else edits it. While the sync is offline it is refused and holds nothing: work outside the synced tree.
- `status` lists collaborators with a script open. Do not edit the script that a person is editing.
- For what other people change while you work, take a `place_diff` cursor first and pass it later as `since`. It covers observed scripts only.

## Ways to deliver

- **Automatic.** The save of a file sends it. A larger edit in several steps goes out half done, unless the file is held.
- **Held.** `check_syntax` on the `paths`, the tests, then `apply` once per file. Never drop a hold only to use `change`.
- **Paused.** With `pause_sync` files, `changes`, `check_syntax` and reads work and nothing leaves. `paused: false` names the files saved meanwhile, and sends them only with `confirm: true`, when the user releases them.
- **`change`.** 1–16 clean scripts without a hold, in one call: `edits` with `path`, a unique `old`, `new` and, better, `sha256`. It compiles before it writes. `sync` must match `auto_sync`. Up to 1 MiB in total. With an approved save, `"save": true, "confirm": true` also saves after delivery. Then no other wait, check or save is needed: read `phase`, `delivery`, `save` and `rollback`.
- **New scripts.** `apply` with `create: true` takes up to 100 `paths` and makes parents and required modules first, so give together the files that require each other. A script with children is `Shop.luau` beside the folder `Shop/`. Answers, file by file: `created`, `already_exists`, `refused` (nothing was sent, read `reason`) and `unknown` (look for it with `get_instance`, do not repeat).

After a failed `change`, rollback is local only. On `preserved_conflict` or unknown delivery keep the files, read `changes` and `history`, and never replay the batch.

## Proof

- `wait_synced` without `paths` takes the files that differ, and with none it says `nothing_pending` and `all_synced: false`: nothing was proven. `place_in_sync: null` is not a yes: read `place_unknown`.
- `updating`: the list of scripts is still arriving. Call again, and compare the count with what you expect.
- `applied` with `local_matches_place: false`: the place was not seen with this text yet. Call `wait_synced` again, it sends nothing.
- `confirmed: false` after `apply`: read `history(operation=ID)`. It is proven by `observed` with `current_identity_matches` and `source_matches_requested`. Do not send it again.
- When the exact bytes matter, compare `sha256` and read the inventory age.
- `verify_sync` answers for the whole place. It is valid only with `inventory.state: "current"`, and its lists can be cut by `limit`. Files that others are saving show as `waiting`.
- `offline`: skip the wait. `offline_wait` only covers a short drop with progress. Read `next`, keep the files and go on with work that needs no place.

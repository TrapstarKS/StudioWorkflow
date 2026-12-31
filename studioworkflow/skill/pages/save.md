# Save the place and check what was saved

## Save once and verify separately

Always give `action`: without it `studio` opens Studio. Save after all deliveries, outside Play, with approval, and only once. Skip it when `change` or another agent already saved.

| Who has the place in Edit | What the save does | It is saved when |
|---|---|---|
| Team Create observer | Asks for a version on the same connection. Leave `notes` out | `via: "team-create"`, `state: "saved"`, `receipt_confirmed: true` and a positive `version` |
| Studio | Asks Studio's `save_place` once | `saved` without `receipt_confirmed: false`, or `nothing_new` when nothing changed |
| Studio without that tool | Reads once whether the autosave came (Windows) or uses the File menu (macOS) | Never by this answer: `read_only: true` saved nothing, and the rest proves only the time. Check the content |

- `blocked` was refused before it left, and `failed` is a definite failure. The reason says what to do, and `pending` names the files it waits for.
- `unconfirmed`, a lost reply, a timeout or success without a version: it may have saved. Never send it again, by any way, and do not close, reconnect or clear records. `studio(action="resolve_save", place=ALIAS)` settles it on both routes: it reads the saved versions, saves nothing and needs no open Studio or key. `saved` names the version, `not_saved` allows one new approved save, and `blocked` changes nothing: follow its `next`.
- `previous_save_unconfirmed` then blocks every save, edit and managed close of that place, also in other processes. A check of selected files does not clear it, `resolve_save` can. With `observer: "restart_required"` the observer has to connect again before the next save. `prior_save_uncertain` is the same guard in the observer, and `resolve_save` tells it how that save ended. `request_limit` lasts until the observer starts again. Report the block, never go around it.
- Never use `open`, `connect`, takeover, an upload, a publication or an invented edit to cause a save. The first save of a new place is manual.
- With several Studio windows, match `list_roblox_studios` with the place and pin `arguments.studio_id`. An unclear, busy or playing target blocks the save.
- An exported file, a later timestamp or an echo of the server does not prove a save. Neither does `safe_to_close`.

## When saved content matters

1. Use the `version` of the receipt. Without one, `studio(action="saved", place=ALIAS)` with nothing else gives `latest_version` and `script_edits`.
2. `studio(action="saved", place=ALIAS, version=N, paths=[...])` compares 1–32 scripts per call. Each call downloads the place, so put all the paths in one. `contained: true` means the same bytes, `false` different and null unknown. The expected hash is that of the local file now: pin `sha256` for a single path.
3. Properties and attributes: `targets` in the same call, up to 32, such as `{"path":["Workspace","Door"],"class":"Part","property":"Anchored","type":"Bool","expected":true}`. One stored Bool property, or one attribute (Bool, String, Int32, Float64) per target.
4. Check a version once. Look again only when a new version exists. No timers and no repeated download.

A match proves the content of that version only. Say apart what was delivered, saved, compared and published.

`checkpoint` commits the observed scripts to the local git. Use it only when asked. After a timeout look at the last commit in `.studio-workflow/git/ALIAS` before another try.

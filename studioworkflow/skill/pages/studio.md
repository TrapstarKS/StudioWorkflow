# Control an open Studio

## StudioMCP controls

- In health, check `workspace.root_id` and the target `place_id`. If `STUDIOWORKFLOW_EXPECT_PLACE_ID` is set, stop unless `workspace.guard` is `matched` for your alias.
- `studio_tools(names_only=true)` lists tools. Use `tool` for one schema. Call `list_roblox_studios` once and pin `arguments.studio_id`. Relist only if sessions change.
- Set `arguments.datamodel_type` where offered. Batch reads in one `execute_luau` returning a table.
- `open_place`, `close_place`, `save_place`, `start_stop_play`, `request_permission_change`, `open_plugin` and plugin actions need approval and a top-level `confirm: true`. Never repeat one without an answer, and never use Luau or the cloud to go around a refusal.
- Use absolute `local_file` for local places. Pin the verified Start Page ID for `list_place` and `open_place` there.
- For `studio` open or close with `background: true` or `running` after 50 s, use `action: "wait"` with `job_id` (0–50 s). Never resubmit, edit during close or handle `dialog_open` for the user.
- Close needs approval for save and close. It saves once if needed. Never force quit. Only `closed` or `not_open` allows approved `reconnect: true`.
- On macOS `accessibility_required`, let the plugin connect or ask for Accessibility.

## During a Studio playtest

1. Leave Play running. Do not save, close, change place, reconnect or start `play_test` to fix this session.
2. Leave `Files/` alone. For approved edits use `multi_edit` in `datamodel_type: "Edit"` only if listed. Use `script_read` first because a missing path creates a script. Running code may stay old.
3. Temporary `execute_luau` changes affect `"Server"` (may replicate) or one `"Client"`. Inspect with `get_instance`, `find_instances` or `explorer` using the same `target` and `studio_id`.
4. `console` with `level: ["error","warning"]` reads new lines. In disposable sessions `freshRequire(module)` tests a clone with cached dependencies.
5. Once the owner ends Play, await fresh Edit inventory before delivery or save.

## Check a Team Create save

- On `sync_pending`, read `sync.reason`, `sync.dispatch` and `action` when present. `not_sent` means blocked. For `sent`, `unknown` or a lost receipt, never resend or close. Follow [save recovery](save.md).
- With permission to use the Studio account, run `studioworkflow studio-saved --place lobby --version 42 --all-scripts --studio-auth` once for your alias and receipt version. Only `match` proves watched `Files/` paths and hashes agree. It cannot confirm a receipt or instance edits.

## Publishing

On `publish_server_busy`, leave the observer connected. Wait a couple of minutes and preview the versions again. Get fresh approval for another publish.

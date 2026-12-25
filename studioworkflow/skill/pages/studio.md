# Control an open Studio

## StudioMCP controls

- `studio_tools(names_only=true)` lists what Studio offers now, and `tool` gives one schema. Call `list_roblox_studios` once, pin its ID in `arguments.studio_id` and list again only after Studio opened, closed or changed place.
- Give `arguments.datamodel_type` where the schema has it. One `execute_luau` can answer every question: return a table with all the values instead of a call for each.
- `open_place`, `close_place`, `save_place`, `start_stop_play`, `request_permission_change`, `open_plugin` and plugin actions need approval and a top-level `confirm: true`. Never repeat one without an answer, and never use Luau or the cloud to go around a refusal.
- For a local place give the absolute `local_file` and the exact `arguments.studio_id`. For the Start Page (`list_place`, `open_place`) pin its verified ID.
- `studio` open and close: pass `background: true`, work on something else, then `action: "wait"` with the `job_id` (0–50 s). A plain call answers `running` with a `job_id` after 50 s: do not call it again. While a place closes send it no edit. Leave `dialog_open` to the user.
- Close needs approval for the save and for the close. It saves once if needed. A lost receipt gives `not_saved`. Never force quit. Only `closed` or `not_open` allows an approved `reconnect: true`.
- `accessibility_required` on macOS: nothing identified the window. Let the plugin connect, or ask the user to allow Accessibility.

## During a Studio playtest

1. Keep Play running, and do not save, close, change place, reconnect or start a `play_test` to fix that session.
2. Leave `Files/` alone. An approved edit goes with `multi_edit` in `datamodel_type: "Edit"`, only if Edit is listed. Read the script first with `script_read`: a missing path creates one. Code already running can stay old.
3. A temporary change uses `execute_luau` with `"Server"` (it may replicate) or `"Client"` (one client). It does not change the project. Read it back in the same session and target.
4. `console` with `level: ["error","warning"]` gives only new lines. `freshRequire(module)` in `execute_luau` tests a clone in disposable sessions, and its dependencies stay cached.
5. After the owner ends Play, wait for the new Edit inventory before delivery and save.

# Instances, Team Create observer, packages and cloud

## Read and edit

- Check `routes.operations`. Keep `backend` automatic, or pin `plugin`, `studio` (Studio MCP), `observer` or `saved` (reads only). A refusal is final. Use `expect` with the `edit_session` from status to pin edits.
- `source` identifies the editor. `saved_version` and `last_export` are files. Check `age_seconds` and `live`. A file refuses `~2` and usually matches exact classes.
- Use `find_instances` with `properties` or `get_instance` with `paths`. For a single Studio `set_properties` pass `if_properties` with expected values just read. A mismatch stops the edit.
- Batch up to 100 changes in `edits` for `set_properties` or `create_instance`, or `paths` for `delete_instance` (always with `confirm: true`). Inspect every result. Only `refused` or `not_sent` can go again. Use the returned `parent` and look up any `path_changed` first.
- Check `delivery.status`. `sent` or `applied_in_studio` still need readback. `partial` may have changed some values. `failed` changed nothing. For `unconfirmed`, `session_ended` or `delivery_unknown`, do not repeat or switch tools. Read the instance and `history(operation=ID)` for a plugin `instance_request_id`. For a lost ID use `history(instances=true, place=ALIAS)`.
- `live_luau` needs an observer or Studio MCP. An error can leave changes. Only the observer has a `read_only: true` scratch copy. Stop if unconfirmed.
- `undo` shares the observer history with every agent. Check `undo(action="history")` and undo only your own step. In Studio check `undo_step` and leave undo to the owner. Saving is separate.
- Use `apply` with `create: true` for new script files.

## Connect

- With permission, `connect` reuses Studio or the observer, or joins with the Studio account. Pending files can go out. `connected` can coexist with `edit_refusal`. Studio MCP alone has no file sync.
- Wait through `joining` or `reconnecting`. Check `observer.copy.still_s` and `observer.last_end`. Only a fresh session shows what the server kept.
- After Studio closes, check `auto_reconnect`. `waiting_for_edit` needs an Edit inventory after Play. Leave `unverified` alone. See [refused connect](recovery.md#refused-connect). Never use `take_over` or force a disconnect. `disconnect` releases your use.

## Packages and cloud

- Edit a package only in its `package_owner`. In offline mode the edits stay local until the package is published. `package-refresh` keeps the published base through Studio. See `package-publish --place OWNER --package NAME` without confirmation first.
- Cloud code, data stores, bans, messages, badges, passes, products, publishing and restarts act on the live game. Each call needs approval for that target and cost, never as a test. Without `confirm: true` only `experience` `publish` and `restart_servers` and `packages` `publish` answer a preview: never send another one to see what it would do. An answer `running` with a `job_id` goes on by itself: read it with `studio(action="wait")`. Read a `cloud_luau` that still runs with its `task`, never with the script again.
- `studio-publish --place DEST --from SOURCE` sends the **whole saved place**. Check the version and the script differences first. Between places it needs `--only PATH ...`, or an empty `--only` for none.
- `key-check` tells what the key can do. Its denial is not a reason to try another key.

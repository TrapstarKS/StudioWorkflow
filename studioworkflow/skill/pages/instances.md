# Instances, Team Create observer, packages and cloud

## Read and edit

- Check `routes.operations`. Use `backend` `auto`, `plugin`, `studio` (Studio MCP), `observer` or `saved` (reads only). Pin edits with `expect` set to `edit_session`. Respect refusals.
- Check `source`, `age_seconds` and `live`. Files (`saved_version`, `last_export`) refuse `~2` and usually match exact classes.
- Use `find_instances` with `properties` or `get_instance` with `paths`. Guard one Studio `set_properties` with `if_properties` from that read. A mismatch stops the edit.
- `clone_instance` (`instances` action `clone`) needs approval, `path` and `confirm: true`. Copy one archivable tree in Edit to a parent outside it. Omitted `parent` and `name` keep the originals. The plugin needs `instances` and `instance_clone`. Studio checks script source against editor text and requires unique script GUIDs. The observer uses a fixed Edit run and refuses scripts. Read back `cloned_from` and `path`.
- Batch up to 100 `edits` for `set_properties` or `create_instance`, or `paths` for `delete_instance` (always with `confirm: true`). Inspect each result. Use the returned `parent` and look up any `path_changed` first. Only `refused` or `not_sent` can go again.
- Check `delivery.status`. Read back `sent`, `applied_in_studio` and `partial`. Some changes can be missing. For `unconfirmed`, `session_ended` or `delivery_unknown`, do not repeat or switch tools. Inspect the instance and `history(operation=ID)` for a plugin `instance_request_id`. For a lost ID use `history(instances=true, place=ALIAS)`.
- `live_luau` needs an observer or Studio MCP. An error can leave changes. Only the observer has a `read_only: true` scratch copy. Stop if unconfirmed.
- `undo` shares the observer history with every agent. Check `undo(action="history")` and undo only your own step. In Studio check `undo_step` and leave undo to the owner. Saving is separate.
- Use `apply` with `create: true` for new script files.

## Connect

- With permission, `connect` reuses Studio or the observer, or joins with the Studio account. Pending files can go out. Check `edit_refusal` even if `connected`. Studio MCP alone has no file sync.
- Wait through `joining` or `reconnecting`. Check `observer.copy.still_s` and `observer.last_end`. Only a fresh session shows what the server kept.
- After Studio closes, check `auto_reconnect`. `waiting_for_edit` needs an Edit inventory after Play. Leave `unverified` alone. See [refused connect](recovery.md#refused-connect). Never use `take_over` or force a disconnect. `disconnect` releases your use.

## Packages and cloud

- Edit a package only in its `package_owner`. In offline mode the edits stay local until the package is published. `package-refresh` keeps the published base through Studio. See `package-publish --place OWNER --package NAME` without confirmation first.
- Cloud code, data stores, bans, messages, badges, passes, products, publishing and restarts act on the live game. Get approval for each target and cost. Never test on live data. Without `confirm: true` only `experience` `publish` and `restart_servers` and `packages` `publish` answer a preview. Poll a running `job_id` with `studio(action="wait")` and `cloud_luau` with its `task`, never with the script again.
- `studio-publish --place DEST --from SOURCE` sends the **whole saved place**. Check the version and the script differences first. Between places it needs `--only PATH ...`, or an empty `--only` for none.
- `key-check` tells what the key can do. Its denial is not a reason to try another key.

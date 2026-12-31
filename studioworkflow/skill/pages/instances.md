# Instances, Team Create observer, packages and cloud

## Reads and writes in any state

- `observer` and `studio` in `source` are the place now. `saved_version` and `last_export` are a file: `age_seconds` says how old it is, and `live` why no editor answered. In a file a class matches its exact name, except bases such as `BasePart` and `GuiObject`, and a path with `~2` is refused.
- `set_properties`, `create_instance`, `delete_instance` and `live_luau` go once to the editor that has the place. Without an editor, in Play or during a handoff nothing is sent and the error says so: do not look for another way in.
- Read `delivery.status`, not `ok`: `sent` (observer) or `applied_in_studio` left whole, `partial` names what did not, `failed` changed nothing. `session_ended` and the code `delivery_unknown` are unknown: read the instance back, never repeat it and never send it through another tool. `unconfirmed` is still leaving: do not repeat it. `first_error` names what did not go, `not_left` what a cut left behind.
- Up to 100 changes go in one call: `edits` in `set_properties` and `create_instance`, `paths` in `delete_instance` (always with `confirm: true`). Each result has its own status. Send again only what says `refused` or `not_sent`, under the `parent` of its result when it has one, and find a result with `path_changed` again before using its path. `get_instance` with `paths` and `find_instances` with `properties` read many at once. In `live_luau` an error in the middle keeps what already ran.
- `read_only: true` runs on a scratch copy. Check `read_only: true` in the answer. On `scratch_confirmed: false` stop: the place may have changed.
- `undo` works on one list of steps that every agent and session of the place shares. When the answer of your edit names an undo of that call, use that one. Else `undo(action="history")` names the next step: go one at a time, and only while it is yours. In Studio an edit is one undo step there. Nothing is saved until the place is.
- A saved script file becomes a script with `apply` and `create: true`, not with `create_instance`: do not paste its source again.

## The observer

- `connect(place=ALIAS)` joins without Studio with the account signed in to it, and starts the bridge. It needs approval, reuses a live owner and sends the files that wait. `already_running` with `joining` or `reconnecting` goes on by itself.
- `observer.copy` in `status` replaces fixed waits: after a join read once `still_s` passes a few seconds, before a disconnect wait for `outgoing` 0. Neither proves that the server kept a change: only a new `session` shows that. `observer.last_end` says why the last session ended and how much of the last write had left.
- A refusal keeps its reason until something changes: see [refused connect](recovery.md#refused-connect). Never use `take_over`, force a disconnect or open Studio to get the place back.
- After Studio closes, the bridge joins again by itself once the end of Edit is proven, or after about 20 seconds without it. `auto_reconnect` in `status` gives `state` and `reason`. With `waiting_for_edit` it waits for an Edit inventory after a Play, and `unverified` keeps everything as it is.
- `disconnect` releases the place. Ask first when others use it.

## Packages and cloud

- Edit a package only in its `package_owner`. In offline mode the edits stay local until the package is published. `package-refresh` keeps the published base through Studio. See `package-publish --place OWNER --package NAME` without confirmation first.
- Cloud code, data stores, bans, messages, badges, passes, products, publishing and restarts act on the live game. Each call needs approval for that target and cost, never as a test. Without `confirm: true` only `experience` `publish` and `restart_servers` and `packages` `publish` answer a preview: never send another one to see what it would do. An answer `running` with a `job_id` goes on by itself: read it with `studio(action="wait")`. Read a `cloud_luau` that still runs with its `task`, never with the script again.
- `studio-publish --place DEST --from SOURCE` sends the **whole saved place**. Check the version and the script differences first. Between places it needs `--only PATH ...`, or an empty `--only` for none.
- `key-check` tells what the key can do. Its denial is not a reason to try another key.

# Studio control, packages and publishing

These instructions describe the Windows and macOS paths in this checkout. Native validation of the new session and shutdown behavior is pending. For local tests start with a disposable [headless Play](play-test.md) file. Studio control is a separate action on an actual session. Use only an authorized place and account. StudioWorkflow's separate saved-version checks and Open Cloud operations require the [configured key](setup.md#open-cloud-key).

## Work alongside the owner

1. Check `status`, `changes`, the configured place and the intended scripts before editing. Coordinate ownership and use holds. Opening Studio can displace Team Create and leave an interval with no connection while the plugin inventories the place. Wait for fresh Edit inventory, `studio-plugin` and ready sync. During Play, wait for the owner to finish.
2. For an independent run, use a trusted disposable `file` or authorized `source: "saved"` with no takeover. Saved content excludes unsaved changes. Use a narrow [local overlay](recording.md#overlay-selected-scripts) for your edits. Do not call open, save, close, `start_stop_play`, `execute_luau`, disconnect, takeover or update as a side effect of a test.
3. If Studio closes manually, check [automatic recovery](#after-a-manual-close) before requesting another connection. An observer can show `live` while delivery is blocked. Check `bridge_running`, `bridge_error` and inventory age. Only when authorized and Studio is closed, use `connect` without takeover to restore the observer. Verify `wait_synced` and `verify_sync` before reporting delivery.
4. For a multi-line Studio state or a name ending in `(placeId: N)`, match an unambiguous configured place and selected Studio ID. Stop on conflicting IDs, unknown mode or unavailable targets. A display name alone cannot authorize save or close.

### After a manual close

On Windows the bridge can restore a previous Team Create observer after a verified handoff. Workspace `auto_reconnect` defaults to `true`. Set it to `false` in `studio-workflow.json` and restart the bridge in a maintenance window to disable this. The previous observer must have yielded to Studio. The bridge must observe a fresh, complete Edit inventory and identify a single Studio process. A missing heartbeat by itself never triggers a join.

Check `places[alias].auto_reconnect.state` in [health](mcp.md#health-and-recovery). `monitoring` tracks the handoff. `verifying_exit` waits for all Studio processes to remain absent for at least 20 seconds and the heartbeat timeout to elapse. A verified packaged observer is required. Recovery keeps read-only mode when applicable and never requests takeover. `joining` is still in progress. Even after `connected`, verify a fresh inventory and delivery. On `unverified`, an absent status or a new session, inspect Studio and observer ownership before any authorized manual connection. A managed close has its own approval and reconnect rules.

## StudioMCP discovery

| Host | Launcher searched by StudioWorkflow |
| --- | --- |
| Windows | `Roblox\mcp.bat` in the user's local app data, via the system `cmd.exe` |
| macOS | Executable `RobloxStudio.app/Contents/MacOS/StudioMCP` under `/Applications`, then `~/Applications` |

The launcher belongs to Studio. The StudioWorkflow plugin handles sync separately. A missing launcher does not prevent local Play. Check the installed application and its permissions before using the proxy. On macOS, window inspection and menu automation require access through System Events, including Accessibility permission for the calling host. If denied, leave the session open for manual review.

Check [Roblox's Studio MCP guide](https://create.roblox.com/docs/studio/mcp) and the [Studio update announcement](https://devforum.roblox.com/t/studio-updates-better-studio-performance-and-new-mcp-capabilities/5035671) for the rollout. Use [`studio_tools` and `studio_call`](mcp.md#target-a-running-studio) to check the installed build. A catalog entry does not verify execution during Play on either platform.

## Edit during a Studio playtest

**Edit may be unavailable during Play.** A tool schema can name Edit even when the selected window offers only Server and Client. Keep the user's simulation running. Do not start another test, call `start_stop_play`, switch places, close Studio, save or take over a session as part of a fix. Headless `play_test` runs separately. The Team Create observer and `live_luau` cannot target that running Studio client.

1. **Identify the session.** Use StudioWorkflow's [discovery and state calls](mcp.md#target-a-running-studio). Match a responsive window to the configured place and pin the verified `arguments.studio_id`. Check `get_studio_state` for active Play and available DataModels. Recheck after a disconnect or state change. If the target or context is unclear, [stop and diagnose](workflow.md#recover-without-interrupting-other-sessions).
2. **Protect existing work.** For a synced place check `status`, `changes`, pending writes, holds and collaborators. The bridge's last observation may be stale during Play. Follow [heartbeat recovery](workflow.md#recover-an-expired-heartbeat) if sync is offline. Before editing a script, read it with `script_read` and stop if you cannot identify the Edit source. Resolve conflicts and respect package ownership. Never edit the same script in `Files/` and Studio concurrently.
3. **Decide whether a project edit is possible.** `multi_edit` requires Edit. If Edit is absent, keep the proposed correction outside the synced tree for review. Report the project change as pending. If Studio explicitly lists Edit and the tool, permissions and session guards allow it, an authorized correction can target `datamodel_type: "Edit"`. Match the existing script and original text. Read back the full source immediately. Leave persistence unconfirmed until checked after Play.
4. **Test only the authorized target.** For a temporary experiment, use `execute_luau` on [one explicitly available Server or Client](mcp.md#choose-and-verify-one-datamodel). Server changes may reach clients. Read back the same target and check any relevant client separately. Loaded scripts and cached modules may still run old code. Never propagate a runtime change to Edit automatically.
5. **After the user ends Play**, recheck the window, stopped state, Edit target, identity and complete source. For a synced place, require a fresh, complete inventory. Check `changes` and `verify_sync`. [Resolve conflicts](workflow.md#resolve-a-conflict) before any authorized delivery. Review deferred proposals against the new base. Never replay a pending or [uncertain write](workflow.md#investigate-an-uncertain-write). Save only if explicitly requested and [verify the saved version separately](workflow.md#what-the-evidence-proves).

Runtime DataModel changes last only for this test. Code may still have external effects. Keep probes local to the authorized fixture. A direct Studio edit does not run the bridge's compare-and-swap or confirm a file operation. Bridge delivery still requires Edit mode, matching session, epoch, instance and base, with history and pause controls intact.

## Start Page and place changes

Studio's own `list_place` and `open_place` work from the Start Page when available. Select its explicit `studio_id` from `list_roblox_studios`. The observed Start Page entry had an empty `name`, `mode: "Unavailable"`, `state: "Place is not open"` and no `placeId`. A local file can also lack a place ID. If an older proxy reports `Invalid placeId` or the session cannot be verified, stop. Never invent an ID or substitute another window.

- Use `list_place` to find a destination. Studio can offer recent places, group or shared experiences, local files and templates. Both `list_place` and `open_place` require the explicit Start Page ID. Review the [proxy options and confirmations](mcp.md#other-studio-calls) before acting.
- For `open_place`, supply exactly one destination. A Roblox `place_id` must match the configured scope and cannot already be open. Resolve any active Team Create observer with its users first. For a template, use the listed template ID as `place_id` with top-level `template: true`. A template or a `universe_id` requires a match from the latest listing on that connection, same window and scope, within 120 seconds.
- A local `file_path` must be an existing absolute `.rbxl` or `.rbxlx` path in this workspace without links or redirected directories. Do not combine it with a template or universe. For subsequent local edits, Studio must report the matching file path. A display name is insufficient.
- `close_place` returns to the Start Page and may prompt the user about unsaved work. Require separate approval. A [pending save receipt](#close-after-verification) blocks this action. Never close a place just to list others. After closing or opening, call `list_roblox_studios` again and verify the target and state before continuing. The window ID can change.
- `save_place` saves a file or a Roblox place version without publishing. The user must make the first save of a new place. Agents cannot save during Play or publish a place in a Team Create session. The proxy requires Play to be stopped with only Edit available before saving or closing.

For `studio_call` with `save_place`, inspect Studio's `status`. `Saved` and `NotNeeded` indicate success or nothing to save. Resolve `Busy`, `Failed` or `NeedsUserAction` with the user. If the reply is lost or unrecognized, inspect Studio and the saved file or version. Never send another save automatically.

## Permissions, skills and plugins

Users can manage defaults and experience permissions under **Start Page → MCP → Permissions** and disable requests. Through the proxy, use a configured open Roblox place for `get_permissions` and `request_permission_change`. If supplying `experience_id`, it must match the experience Studio reports. Explain the exact access needed, obtain approval to request it, then wait for the user to approve in Studio and verify access again. Permission to use a tool does not authorize a specific save or publication.

Studio's MCP requires an open place for its skills and Open Cloud calls. Discover `list_roblox_skills` and `get_roblox_skill` before relying on a skill. Never use Luau or Open Cloud to work around a refusal.

The catalog observed on December 17, 2026 included `list_plugin_actions`, `list_plugin_guis`, `open_plugin` and `capture_plugin_gui`. Check the advertised arguments for each one. In that catalog `open_plugin` used `data_model`. Capture a GUI only on explicit request. There was no dedicated tool for creating, reloading or publishing a plugin, or for publishing a place. Do not assume a `/plugins` skill or a complete plugin authoring workflow.

## Open, save and close

These commands and the StudioWorkflow `studio` actions manage configured places. They are separate from `studio_call` requests to Studio's own place tools. In particular, `studio` action `open` disconnects the shared observer and `close` can save and quit Studio. Leave both alone during Play.

Managed open, save, close and connect share a per-place lock and a recorded operation state. Check `places[alias].lifecycle` in [health](mcp.md#health-and-recovery). An active or pending request can outlast the call that started it. Inspect the original operation before repeating anything. For MCP [background open or close](mcp.md#monitor-an-approved-studio-operation), poll with the returned `job_id`.

`studioworkflow studio-open --place lobby` requests Edit. On Windows it launches minimized and watches for a fresh Edit heartbeat from a new plugin session. The focus guard can finish on that heartbeat, after a 20-second settling interval following window detection or at the 90-second watch limit. It respects explicit window selection. Check `focus_guard` and `timings`. With `plugin_ready`, wait for the complete inventory using `wait-ready --place lobby`. Even with `ready`, check current sync before editing. For `plugin_timeout`, `opened_in_existing_process`, `needs_login` or an unconfirmed launch, inspect the intended window, plugin and bridge before opening again. Headless Play needs no Studio launcher.

### Save once in Edit

With approval to save, use `studioworkflow studio-save --place lobby` or the [MCP `studio` save action](mcp.md#save-or-inspect-a-cloud-version). To request a version title, add `--notes "title"` to the command. On Windows and macOS, StudioWorkflow selects one matching cloud place, verifies that Play has stopped and rechecks the session. Seeing Edit in the list of targets alone cannot establish that Play has stopped. When Studio offers `save_place`, StudioWorkflow **asks once**. This also applies when a save is needed before closing. Saving never publishes.

Inspect `via` and `state` even after CLI exit zero. With `via: "studio-mcp"` and a direct receipt, `saved` means Studio reported a save and `nothing_new` means it found nothing to save. Inspect any `version`, `message` or `notesError`. Stop on `busy`, `needs_user_action`, `not_open` or `failed`. A lost or unrecognized reply can yield `unconfirmed`. Check the original session, dialogs and saved content. Never repeat a save or switch methods while the outcome is uncertain.

After a lost reply, a pending recorded script edit can trigger up to 18 seconds of read-only cloud checks within the remaining deadline. This requires a baseline and a stable, verified session. A **standalone save** can return `state: "saved"` with `version`, `proof: "cloud_version_after_script_edit"`, `receipt_confirmed: false` and `safe_to_close: false`. Only the timing is known. A newer cloud version followed the request and the edit. Its writer, notes, exact contents and instance edits remain unknown. A malformed or non-advancing receipt can leave the result `unconfirmed`.

Keep the session open in either case. With read permission, inspect the version and [compare the selected script hashes](workflow.md#verify-a-saved-script). Check instance edits separately. Matching hashes establish the script contents at that version. They cannot confirm the receipt or lift the [close block](#close-after-verification).

An ambiguous window, unreadable state or failed save cannot trigger a fallback. If a verified session lacks `save_place`, Windows can check Team Create autosave. On macOS, `via: "file_menu"` uses **File > Save to Roblox** and watches for a newer cloud version for up to 90 seconds. A missing StudioMCP launcher allows only a read-only check on Windows and requires user action on macOS.

### Interpret the Windows autosave fallback

With `via: "autosave"`, a standalone CLI or MCP request reads the latest cloud version once. It writes nothing and starts no background job. Neither interface offers an autosave timeout. Read `save_status.script_edits` to understand the result.

On this route MCP adds `read_only: true` and `next` even for `saved`. Follow `next` to check the saved scripts. If `instance_edits_from_this_server.pending_save` is true, the latest version may still lack an instance edit sent through this MCP server. Check the instance separately. A successful close can report the age of that edit and a next step without proving it was saved.

| `script_edits` | Standalone `state` | Evidence and next step |
| --- | --- | --- |
| `saved` | `saved` | The cloud version is strictly newer than the last applied script edit recorded here. Verify the intended content separately. |
| `pending` | `waiting_for_autosave` | The version is older than the edit or has the same timestamp. Leave Studio open and check again later. |
| `unsettled` | `waiting_for_autosave` | A script operation is queued, delivered without confirmation or uncertain. Inspect `changes` and [operation history](workflow.md#investigate-an-uncertain-write) before relying on a save. |
| `none` | `unverified` | There is no recorded script edit to compare. Waiting cannot establish what changed. Inspect the saved copy. |

Only the `saved` fallback result includes a top-level `version`. `save_status.latest_version` identifies the latest version observed, even when the edit remains unverified. A failed cloud read leaves the result unknown.

With cloud read permission, recheck using `studioworkflow studio-saved --place lobby` or MCP `studio` with `{"action":"saved","place":"lobby"}`. These reads return `script_edits` and `latest_version` directly. `safe_to_close` compares timestamps and can be true with `none` or `unsettled`. [Compare script hashes by path](workflow.md#verify-a-saved-script) and inspect instance properties and manual edits in that exact version.

### Close after verification

`studioworkflow studio-close --place lobby` requires separate authorization to save and to close. For an open window it requires StudioMCP, a fresh complete Studio plugin session in Edit, matching epoch and snapshot, and no outstanding sync work. Verify object changes independently before requesting closure.

Check `places[alias].lifecycle.code` in [MCP health](mcp.md#health-and-recovery) first. With `lifecycle_invalid` or `lifecycle_unavailable`, the record cannot establish whether an operation is running or a receipt was lost. Preserve the session and record. Inspect Studio and the saved version read-only. Do not retry, delete the record, close Studio or reconnect. With a valid record, `unconfirmed_receipt: true` means a previous save still lacks a receipt. Both `close` and `close_place` are blocked even if a later read shows `script_edits: "saved"` or `safe_to_close: true`. For that open session, managed close stops before another save or quit request. Keep Studio open and preserve the lifecycle record.

When no receipt is pending, managed close checks the cloud version.

- With `script_edits: "saved"`, closing can skip the save request.
- With `none`, closing requires a direct `save_place` response of `Saved` or `NotNeeded` even if `safe_to_close` is true. Without that tool, closing stops with `not_saved` on either platform. No menu or autosave wait follows.
- With `pending`, closing asks Studio to save once if possible. Only when the verified session lacks `save_place` does it use the platform fallback. On Windows the default autosave wait here is up to 300 seconds. A pending or unsettled edit at expiry yields `not_saved`. Unconfirmed operations can block closure before any save attempt.

If the save reply is lost **during close**, look for `state: "not_saved"`, `code: "save_unconfirmed"` and `save.state: "unconfirmed"`. A newer cloud version may appear as `save.observed_version`. With read permission, use that number as `version` to [compare script hashes](workflow.md#verify-a-saved-script). Verify instance edits separately. A match cannot clear the missing receipt. The window stays open. Never repeat the save, clear state or force a close.

After a confirmed `saved` or `nothing_new`, closing checks the cloud timing again. A stale version blocks closing even after a direct save. StudioWorkflow rechecks Play state, session, original window and process identity before requesting a graceful exit. It never forces a quit.

On Windows, `dialog_open` can identify a blocking dialog on the selected window. Leave the process running and let the owner resolve it. Recheck the window, mode and saved version before any further action. Never use a timeout to infer closure.

On macOS a second graceful quit requires an explicit plugin disconnect and confirmation of the original app's sole start window. Missing heartbeats alone cannot establish exit. Treat `not_saved`, `still_open`, errors and timeouts as unresolved. Leave the session intact, check the bridge, permissions and Studio dialogs, and do not reconnect. Only `closed` or verified `not_open` can allow an explicitly requested MCP `reconnect: true`. Inspect `reconnected` separately.

## Compare and publish

This is a separate Open Cloud workflow. Never use it to bypass Studio's restrictions on publication during a Team Create session.

- `studioworkflow payload-diff --place lobby --from lobby-test` compares the last observed script sources and metadata of two places, additions and removals included. The result identifies the snapshot used on each side.
- `studioworkflow studio-publish --place lobby --from lobby-test` previews the script comparison, the last local publication and the current published version.
- `studioworkflow publish-history --place lobby` reads the local publication receipts and the last cloud version this workspace saw, with its timestamp, offline.

Confirm the exact source, destination and action with the owner before publishing. For a cross-place publication, pass `--only PATH ... --confirm` with each expected difference, or an empty `--only` for none. Confirmation refuses unexpected paths. In MCP `experience` use `action: "publish"` with the destination `place`, source `from` and an `only` array. Preview without `confirm` first. Only literal `confirm: true` authorizes the tool.

Open Cloud publishes the entire saved source place. The observer covers scripts and selected metadata, while the saved asset can include other edits, instances and terrain. The key needs `universe-places:write` and `legacy-asset:manage`.

## Restart servers

```sh
studioworkflow servers-restart --place lobby [--place arena] [--bleed-minutes N] [--all-versions]
```

This is a dry run. Add `--confirm` only for an explicitly authorized restart of those places. The key needs `universe:write`.

## Shared packages

When several places share code through Roblox packages (`PackageLink`), pick one place where the packaged scripts are edited and give StudioWorkflow an Open Cloud key to publish package versions:

```sh
studioworkflow --root GAME_FOLDER init --package-owner lobby --package-key-file ~/.config/roblox/api_key.txt
```

The key belongs to the package owner (your user or the group) and needs the Assets API with `asset:read` and `asset:write`.

- Scripts inside a package carry its root and ID in their metadata. Outside the owner place they are read-only: `apply` and automatic sync refuse them, and a search across all places skips those duplicate copies. Scripts outside packages stay editable in every place.
- `studioworkflow packages --place lobby` lists the packages that contain scripts.
- `studioworkflow package-publish --place lobby --package Shared` is a dry run. It lists the scripts changed, added or removed since the last publish through StudioWorkflow, and refuses while local edits have not reached Studio.
- With `--confirm` it exports the package from the open Studio session (`SerializationService`), skips the upload when the bytes match the last publish, and otherwise uploads a new asset version (`PATCH /assets/v1/assets/{id}`). The exported `.rbxm` is kept under `.studio-workflow/packages/`.
- `studioworkflow package-refresh --place lobby --package Shared` (or `--package all`) caches the published version of a package as the base for editing it offline. It needs the place open in Studio, which downloads it.
- `studioworkflow package-create --file Thing.rbxm --name Thing --group GROUP_ID` is a dry run too. With `--confirm` it uploads the file as a new package (`POST /assets/v1/assets`, asset type Model) and caches it as the offline base. Insert the new package into each place from Studio to get its `PackageLink`, then enable AutoUpdate on the copies.

Publishing a package version does not change live servers. Copies with **AutoUpdate** enabled pick it up when they are open in Studio, and players see it only after each place is published. Nested packages and packages without scripts are published from Studio as usual.

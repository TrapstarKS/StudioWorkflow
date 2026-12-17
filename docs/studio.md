# Studio control, packages and publishing

These instructions describe the Windows and macOS paths in this checkout. Native validation of the new session and shutdown behavior is pending. For local tests start with a disposable [headless Play](play-test.md) file. Studio control is a separate action on an actual session. Use only an authorized place and account. StudioWorkflow's separate saved-version checks and Open Cloud operations require the [configured key](setup.md#open-cloud-key).

## StudioMCP discovery

| Host | Launcher searched by StudioWorkflow |
| --- | --- |
| Windows | `Roblox\mcp.bat` in the user's local app data, via the system `cmd.exe` |
| macOS | Executable `RobloxStudio.app/Contents/MacOS/StudioMCP` under `/Applications`, then `~/Applications` |

The launcher belongs to Studio. The StudioWorkflow plugin handles sync separately. A missing launcher does not prevent local Play. Check the installed application and its permissions before using the proxy. On macOS, window inspection and menu automation require access through System Events, including Accessibility permission for the calling host. If denied, leave the session open for manual review.

Check [Roblox's Studio MCP guide](https://create.roblox.com/docs/studio/mcp) and the [Studio update announcement](https://devforum.roblox.com/t/studio-updates-better-studio-performance-and-new-mcp-capabilities/5035671) for the rollout. Use [`studio_tools` and `studio_call`](mcp.md#target-a-running-studio) to check the installed build. A catalog entry does not verify execution during Play on either platform.

## Edit during a Studio playtest

Keep the user's simulation running. Do not start another test, call `start_stop_play`, switch places, close Studio, save or take over a session as part of a fix. Headless `play_test` runs separately. The Team Create observer and `live_luau` cannot target that running Studio client.

1. **Identify the session.** Discover tools, list Studio instances and pin the verified `arguments.studio_id` for the configured place. Check `get_studio_state` for active Play and available DataModels. Recheck after a disconnect or state change. If the target or context is unclear, stop and report it.
2. **Protect existing work.** For a synced place check `status`, `changes`, pending writes, holds and collaborators. The bridge's last observation may be stale during Play. Before editing a script, read it with `script_read` and stop if you cannot identify the Edit source. Resolve conflicts and respect package ownership. Never edit the same script in `Files/` and Studio concurrently.
3. **Choose the target.** For an authorized source fix, call `multi_edit` with `datamodel_type: "Edit"`. Match the existing script and original text, then read back the changed source. It remains after Play ends. For a temporary experiment, skip the source edit. Never apply a runtime change to Edit automatically.
4. **Verify the effect.** With authorization, use `execute_luau` to [read, change and reread a property in the same DataModel](mcp.md#choose-and-verify-one-datamodel). Server changes may reach clients. Check the relevant client separately if its view matters. A source edit alone cannot prove that a running script or cached module picked up the fix. Repeat the triggering action and report any behavior that still needs a later run.
5. **After the user ends Play**, verify the session and Edit state again. For a synced place, wait for a fresh, complete inventory. Check `changes` and `verify_sync`. Preserve local edits and [resolve conflicts](workflow.md#resolve-a-conflict) before resuming file delivery. Never replay a pending or [uncertain write](workflow.md#investigate-an-uncertain-write). Save only if explicitly requested.

Runtime DataModel changes last only for this test. Code may still have external effects. Keep probes local to the authorized fixture. A direct Studio edit does not run the bridge's compare-and-swap or confirm a file operation. Bridge delivery still requires Edit mode, matching session, epoch, instance and base, with history and pause controls intact.

## Start Page and place changes

Studio's own `list_place` and `open_place` work from the Start Page when available. Select its explicit `studio_id` from `list_roblox_studios`. The observed Start Page entry had an empty `name`, `mode: "Unavailable"`, `state: "Place is not open"` and no `placeId`. A local file can also lack a place ID. If an older proxy reports `Invalid placeId` or the session cannot be verified, stop. Never invent an ID or substitute another window.

- Use `list_place` to find a destination. Studio can offer recent places, group or shared experiences, local files and templates. Both `list_place` and `open_place` require the explicit Start Page ID. Review the [proxy options and confirmations](mcp.md#other-studio-calls) before acting.
- For `open_place`, supply exactly one destination. A Roblox `place_id` must match the configured scope and cannot already be open. Resolve any active Team Create observer with its users first. For a template, use the listed template ID as `place_id` with top-level `template: true`. A template or a `universe_id` requires a match from the latest listing on that connection, same window and scope, within 120 seconds.
- A local `file_path` must be an existing absolute `.rbxl` or `.rbxlx` path in this workspace without links or redirected directories. Do not combine it with a template or universe. For subsequent local edits, Studio must report the matching file path. A display name is insufficient.
- `close_place` returns to the Start Page and may prompt the user about unsaved work. Require separate approval. Never close a place just to list others. After closing or opening, call `list_roblox_studios` again and verify the target and state before continuing. The window ID can change.
- `save_place` saves a file or a Roblox place version without publishing. The user must make the first save of a new place. Agents cannot save during Play or publish a place in a Team Create session. The proxy requires Play to be stopped with only Edit available before saving or closing.

For `studio_call` with `save_place`, inspect Studio's `status`. `Saved` and `NotNeeded` indicate success or nothing to save. Resolve `Busy`, `Failed` or `NeedsUserAction` with the user. If the reply is lost or unrecognized, inspect Studio and the saved file or version. Never send another save automatically.

## Permissions, skills and plugins

Users can manage defaults and experience permissions under **Start Page → MCP → Permissions** and disable requests. Through the proxy, use a configured open Roblox place for `get_permissions` and `request_permission_change`. If supplying `experience_id`, it must match the experience Studio reports. Explain the exact access needed, obtain approval to request it, then wait for the user to approve in Studio and verify access again. Permission to use a tool does not authorize a specific save or publication.

Studio's MCP requires an open place for its skills and Open Cloud calls. Discover `list_roblox_skills` and `get_roblox_skill` before relying on a skill. Never use Luau or Open Cloud to work around a refusal.

The catalog observed on December 17, 2026 included `list_plugin_actions`, `list_plugin_guis`, `open_plugin` and `capture_plugin_gui`. Check the advertised arguments for each one. In that catalog `open_plugin` used `data_model`. Capture a GUI only on explicit request. There was no dedicated tool for creating, reloading or publishing a plugin, or for publishing a place. Do not assume a `/plugins` skill or a complete plugin authoring workflow.

## Open, save and close

These commands and the StudioWorkflow `studio` actions manage configured places. They are separate from `studio_call` requests to Studio's own place tools. In particular, `studio` action `open` disconnects the shared observer and `close` can save and quit Studio. Leave both alone during Play.

- `studioworkflow studio-open --place lobby` opens the place in Edit mode in the background. On Windows it starts Studio minimized. For up to 150 s while the place loads, it minimizes any new Studio window that takes the foreground by itself (not the ones you click or type into), so focus returns to the app you were using. `focus_guard` reports how many times it did.
- `studioworkflow studio-save --place lobby [--notes "title"]` requests a save without publishing. On either platform StudioWorkflow looks for one matching cloud place, checks that Play has stopped and rechecks the session before calling `save_place`. Edit can be available during Play, so its presence alone is insufficient. Check `state` and any `version`, `message` or `notesError`. `saved` and `nothing_new` are successful save states. Resolve `busy`, `needs_user_action`, `not_open` or `failed` before continuing.
- If the launcher or `save_place` is missing, Windows can wait for a Team Create autosave. On macOS the **File > Save to Roblox** fallback requires a working StudioMCP session with verified idle state and no `save_place` tool. A missing launcher requires user action there. A lost or unrecognized reply after a save attempt can return `unconfirmed`. Check dialogs, session identity and the saved version. Never repeat a save or switch methods while its outcome is uncertain.
- `studioworkflow studio-saved --place lobby` checks whether the latest saved version is newer than the last applied script operation, or there was no such operation. `safe_to_close` covers that comparison only. Verify pending files separately and check any unsaved manual changes with the user.
- `studioworkflow studio-close --place lobby` can save before closing. Request it only with authorization for both. To close an open window, the tool requires StudioMCP and checks a fresh, complete Studio Edit session, epoch, snapshot, outstanding operations and cloud save. It rechecks Play state, the original window and process identity before a graceful close. Ambiguous windows, changed edits, reused process IDs or expired waits can block completion. It never forces a quit.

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

# Studio control, packages and publishing

If an observer reports `script_path_collision`, two scripts map to the same file path. The observer stops the snapshot or update before sending any files from that scan. Check the original instance names with the owner and resolve the ambiguity before syncing again.

These instructions describe the Windows and macOS paths in this checkout. Native validation of the new session and shutdown behavior is pending. For local tests start with a disposable [headless Play](play-test.md) file. Studio control is a separate action on an actual session. Use only an authorized place and account. Save timing, selected content checks and other Open Cloud operations require the [configured key](setup.md#open-cloud-key). The [full script comparison](#compare-all-scripts-in-one-saved-version) uses the existing Studio account with explicit permission.

## Work alongside the owner

The [backend guide](backends.md) shows how to use structured instance operations without starting another editor. During Play, select an explicit Server or Client for inspection via Studio MCP. Recheck the Edit inventory once the owner finishes the test.

**Keep the current Edit session for the configured place.** Check `status` and `changes` for that alias, including inventory age, `bridge_running`, `bridge_error`, holds and pending operations.
A `live` process can still have blocked sync. Preserve other users' work, MCP clients, leases, holds, history and queued operations.

| What the owner does | How to continue |
| --- | --- |
| Keeps Studio open or opens another place | Leave the windows and a healthy [Team Create observer](workflow.md#edit-with-studio-closed) alone. A process, Start Page or authenticated account alone cannot identify an Edit owner. A login failure needs the account owner's attention. |
| Opens this place manually | Team Create may displace the observer. Never force that transition. If the plugin becomes the owner, require matching place and process identity, current `studio-plugin` session and epoch, and a fresh complete Edit snapshot before writing. Recheck conflicts and operations against the new inventory. |
| Starts Play here or ownership becomes unclear | Leave Play running. Withhold new writes and saves for this place. Use authorized reads, mark stale observations and keep proposed changes outside the synced tree. For independent tests use a trusted disposable file and a [narrow local overlay](recording.md#overlay-selected-scripts). |
| Closes a window manually | Reuse any valid observer. Otherwise inspect [recovery](#after-a-manual-close). A missing heartbeat, window or plugin alone cannot prove exit. |

Between starting an observer and receiving its first status, `tc-PLACE.launch.json` can reserve the place. The host checks the executable, PID and process start time. While that child is running, `starting` with `launch_pending` prevents another start. This record alone cannot authorize an edit or a stop. After the process exits, the place lock holder can remove the stale reservation. Let the original join settle and check client leases before any recovery.

Two games can be open at once, each in its own window with its own workspace. A place is matched by Place ID, never by which window is in front, so a call for one game never reads or edits the other. With two windows open, `studio action=close` and the save through the menu refuse when nothing proves which window has the place: the process of the plugin session, the process that StudioMCP reports, or the other windows naming other places. Wait for the plugin to connect, or close the other window by hand. When one of the two closes, only its place looks for the observer again. `auto_reconnect.state` is `waiting_other_studio` while the bridge cannot tell yet.

Do not open or close Studio, start a second connection, enable takeover, force a disconnect or switch accounts to resolve a transition. Reconcile [uncertain writes](workflow.md#investigate-an-uncertain-write) by ID. Never replay them.

For Studio controls, match a responsive window to the configured place and selected Studio ID. Stop on conflicting IDs, unknown mode or unavailable targets. A display name alone cannot authorize save or close.

### After a manual close

An open Studio does not make `connect` fail. What it does depends on that Studio:

| Studio | `connect` |
| --- | --- |
| Has this place, and its plugin calls in | Uses the plugin at once. During Play or a refresh `connected` is true and `edit_refusal` says what the writes wait for |
| Is on its start page, in a local file or in another place | Joins only if the observer can exclude a conflicting place or experience and the previous session has settled |
| Had this place and left it | Check the exit, locks, pending edits and leases before another join |
| Has this place without a working plugin, with verifiable Studio MCP | Returns `connection: "studio-mcp"` with the available targets. This gives no file inventory. Inspect [routes](backends.md) for specific operations |
| Has this place without either transport | The observer can report `waiting` and check again when Studio leaves. Ambiguous or busy Studio MCP sessions can instead refuse access |
| Does not say which place it has | The same, until it can be told apart |

While it waits, `status` shows `join_stage: "waiting_studio"` and [what ties that Studio to the place](mcp.md#health-and-recovery), with its PID. `last_error` is `studio_place_or_universe_conflict` or `studio_unidentified`. Local files, search, syntax checks and `play_test` with `source="saved"` keep working. There is nothing to repeat: a second `connect` joins the same wait, and `disconnect` ends it.

The observer looks at every open Studio before it joins and again before it sends the ticket, because a second session of one account ends the first. It joins only on a clear answer about all of them, never on a missing one. If the plugin of this place starts to call in, the observer leaves with exit code 4 (`studio_open`) and Studio is the editor. After that Studio closes, automatic recovery can start the observer again if enabled and verified. An uncertain plugin receipt for this inventory blocks the handoff with `instance_delivery_unknown`. Check [instance history](backends.md#recover-a-lost-reply).

A new attempt requires a verified exit of the last observer and a free observer lock. Preserve pending operation IDs for comparison with the new Edit inventory. Never resend an uncertain delivery. Observers up to 1.8.6 do not wait: they leave with code 4, or with code 5 (`studio_unidentified`) after 20 seconds of doubt.

When the plugin was tied to a specific process, the bridge allows 90 seconds to identify an unreadable process, an unknown window or the original Studio back on its start page. The first inconclusive check starts the clock. At the deadline, `auto_reconnect.state` becomes `unverified` with reason `studio_identification_timeout`. An observer that the bridge started and that leaves with exit code 5 ends the attempt with the same reason. The workspace index preserves the deadline and the decision across bridge restarts. That session cannot trigger another automatic attempt. Preserve pending edits and wait for a new verified session. A known window still on the place continues to block the join for as long as it stays open.

**Windows and macOS.** The bridge can group session changes, Edit snapshots and plugin unloads when reassessing a place. These signals alone cannot prove exit. The thresholds below are design limits. Native behavior and recovery times remain unverified.

With workspace `auto_reconnect` enabled (the default), automatic recovery requires evidence from the same bridge run.

1. The previous observer completed its Edit inventory for the recorded session and epoch. An initial refusal to join or a terminal status alone is insufficient.
2. The handoff to Studio matched the observer's departure. The plugin completed an Edit snapshot and the bridge identified a single Studio process by PID, name and start time while the plugin was present. A bridge restart, reused PID or ambiguous windows can leave this link unverified. Another alias can keep working, but the bridge cannot reliably map every window to a place.
3. During Play or an incomplete refresh, `state: "monitoring"` with `reason: "waiting_for_edit"` means automatic rejoining is suspended. After Play, the bridge must observe a new complete Edit inventory in a later epoch of the same plugin session while that same Studio process is still alive. Closing in Play or before this proof prevents automatic recovery for this handoff.
4. If the bridge verifies process exit less than 10 seconds after accepting an Edit unload for the current place, session and epoch, a recovery attempt can start in that cycle if all other guards pass. Without an unload, the process must remain absent for at least 20 seconds of observation and the heartbeat must expire. Reducing `heartbeat_timeout_seconds` cannot shorten that minimum.

Read `places[alias].auto_reconnect.state` and any `reason` in [health](mcp.md#health-and-recovery) where available. `monitoring`, `verifying_exit` and `joining` do not authorize writes. Let the bridge work without rapid polling or a second join. A missing report leaves recovery unknown. `unverified` stops automatic recovery. Preserve leases, holds and any unresolved work. Pauses, conflicts, pending operations or an uncertain save can block the attempt.

Respect `auto_reconnect: false`. `managed_close` follows the [managed close](#close-after-verification) approval and reconnect policy. After `connected`, respect the original read-only setting. Require the expected observer identity, place, session, epoch and a new complete Edit inventory. Reconcile operations and conflicts before writing.

## StudioMCP discovery

| Host | Launcher searched by StudioWorkflow |
| --- | --- |
| Windows | `Roblox\mcp.bat` in the user's local app data, via the system `cmd.exe` |
| macOS | Executable `RobloxStudio.app/Contents/MacOS/StudioMCP` under `/Applications`, then `~/Applications` |

The launcher belongs to Studio. The StudioWorkflow plugin handles sync separately. A missing launcher does not prevent local Play. Check the installed application and its permissions before using the proxy. On macOS, reading Studio windows needs **Accessibility** permission for the program that runs StudioWorkflow (System Settings > Privacy & Security > Accessibility). Without it, open, save and close still work when the plugin is connected, because the plugin's own connection identifies the Studio process. Otherwise the reply is `accessibility_required`: allow the program or wait for the plugin, then retry. Opening or connecting a place is also refused while another open Studio does not show which place it has, because a second copy of the same place would end one of the sessions.

Check [Roblox's Studio MCP guide](https://create.roblox.com/docs/studio/mcp) and the [Studio update announcement](https://devforum.roblox.com/t/studio-updates-better-studio-performance-and-new-mcp-capabilities/5035671) for the rollout. Use [`studio_tools` and `studio_call`](mcp.md#target-a-running-studio) to check the installed build. A catalog entry does not verify execution during Play on either platform.

## Edit during a Studio playtest

**Edit may be unavailable during Play.** A tool schema can name Edit even when the selected window offers only Server and Client. Keep the user's simulation running. Do not start another test, call `start_stop_play`, switch places, close Studio, save or take over a session as part of a fix. Headless `play_test` runs separately. The Team Create observer and `live_luau` cannot target that running Studio client.

1. **Identify the session.** Use StudioWorkflow's [discovery and state calls](mcp.md#target-a-running-studio). Match a responsive window to the configured place and pin the verified `arguments.studio_id`. Check `get_studio_state` for active Play and available DataModels. Recheck after a disconnect or state change. If the target or context is unclear, [stop and diagnose](workflow.md#recover-without-interrupting-other-sessions).
2. **Protect existing work.** For a synced place check `status`, `changes`, pending writes, holds and collaborators. The bridge's last observation may be stale during Play. Follow [heartbeat recovery](workflow.md#recover-an-expired-heartbeat) if sync is offline. Before editing a script, read it with `script_read` and stop if you cannot identify the Edit source. Resolve conflicts and respect package ownership. Never edit the same script in `Files/` and Studio concurrently.
3. **Decide whether a project edit is possible.** `multi_edit` requires Edit. If Edit is absent, keep the proposed correction outside the synced tree for review. Report the project change as pending. If Studio explicitly lists Edit and the tool, permissions and session guards allow it, an authorized correction can target `datamodel_type: "Edit"`. Match the existing script and original text. Read back the full source immediately. Leave persistence unconfirmed until checked after Play.
4. **Test only the authorized target.** For a temporary experiment, use `execute_luau` on [one explicitly available Server or Client](mcp.md#choose-and-verify-one-datamodel). Server changes may reach clients. Read back the same target and check any relevant client separately. Loaded scripts and cached modules may still run old code. Never propagate a runtime change to Edit automatically.
5. **After the user ends Play**, recheck the window, stopped state, Edit target, identity and complete source. For a synced place, require a fresh, complete inventory. Check `changes` and `verify_sync`. [Resolve conflicts](workflow.md#resolve-a-conflict) before any authorized delivery. Review deferred proposals against the new base. Never replay a pending or [uncertain write](workflow.md#investigate-an-uncertain-write). Save only with authorization and [verify the saved version separately](workflow.md#what-the-evidence-proves).

Runtime DataModel changes last only for this test. Code may still have external effects. Keep probes local to the authorized fixture. A direct Studio edit does not run the bridge's compare-and-swap or confirm a file operation. Bridge delivery still requires Edit mode, matching session, epoch, instance and base, with history and pause controls intact.

## Start Page and place changes

Studio's own `list_place` and `open_place` work from the Start Page when available. Select its explicit `studio_id` from `list_roblox_studios`. The observed Start Page entry had an empty `name`, `mode: "Unavailable"`, `state: "Place is not open"` and no `placeId`. A local file can also lack a place ID. If an older proxy reports `Invalid placeId` or the session cannot be verified, stop. Never invent an ID or substitute another window.

- Use `list_place` to find a destination. Studio can offer recent places, group or shared experiences, local files and templates. Both `list_place` and `open_place` require the explicit Start Page ID. Review the [proxy options and confirmations](mcp.md#other-studio-calls) before acting.
- For `open_place`, supply exactly one destination. A Roblox `place_id` must match the configured scope and cannot already be open. Resolve any active Team Create observer with its users first. For a template, use the listed template ID as `place_id` with top-level `template: true`. A template or a `universe_id` requires a match from the latest listing on that connection, same window and scope, within 120 seconds.
- A local `file_path` must be an existing absolute `.rbxl` or `.rbxlx` path in this workspace without links or redirected directories. Do not combine it with a template or universe. For subsequent local edits, Studio must report the matching file path. A display name is insufficient.
- `close_place` returns to the Start Page and may prompt the user about unsaved work. Require separate approval. A [pending save receipt](#close-after-verification) blocks this action. Never close a place just to list others. After closing or opening, call `list_roblox_studios` again and verify the target and state before continuing. The window ID can change.
- `save_place` saves a file or a Roblox place version without publishing. The user must make the first save of a new place. Agents cannot save during Play or publish a place in a Team Create session. The proxy requires Play to be stopped with only Edit available before saving or closing.

For `studio_call` with `save_place`, use `confirm: true` only with save permission. Inspect Studio's `status`. `Saved` reports a save. `NotNeeded` indicates Studio found nothing to save. Check property changes independently, including attribute-only edits. Never create another edit to trigger a save. Resolve `Busy`, `Failed` or `NeedsUserAction` with the user. If the reply is lost or unrecognized, inspect Studio and the saved file or version. Never send another save automatically.

## Permissions, skills and plugins

Users can manage defaults and experience permissions under **Start Page → MCP → Permissions** and disable requests. Through the proxy, use a configured open Roblox place for `get_permissions` and `request_permission_change`. If supplying `experience_id`, it must match the experience Studio reports. Explain the exact access needed, obtain approval to request it, then wait for the user to approve in Studio and verify access again. Permission to use a tool does not authorize a specific save or publication.

Studio's MCP requires an open place for its own skills and Open Cloud calls. StudioWorkflow can read authorized saved versions independently. Discover `list_roblox_skills` and `get_roblox_skill` before relying on a skill. Never use Luau or Open Cloud to work around a refusal.

The catalog observed on December 17, 2026 included `list_plugin_actions`, `list_plugin_guis`, `open_plugin` and `capture_plugin_gui`. Check the advertised arguments for each one. In that catalog `open_plugin` used `data_model`. Capture a GUI only on explicit request. There was no dedicated tool for creating, reloading or publishing a plugin, or for publishing a place. Do not assume a `/plugins` skill or a complete plugin authoring workflow.

## Open, save and close

These commands and the StudioWorkflow `studio` actions manage configured places. They are separate from `studio_call` requests to Studio's own place tools. Managed `open` reuses an identified Studio or refuses an active observer. Never use a launch to evict someone. The `close` action can save and quit Studio. Leave both alone during Play.

Managed open, save, close and connect share a per-place lock and a recorded operation state. A `connect` while another one runs waits for that one and answers with its state. Check `places[alias].lifecycle` in [health](mcp.md#health-and-recovery). An active or pending request can outlast the call that started it. Inspect the original operation before repeating anything. Use MCP [background open or close](mcp.md#monitor-an-approved-studio-operation) only if the schema supports jobs and `wait`. Poll with the returned `job_id`.

`studioworkflow studio-open --place lobby` requests Edit. On Windows it launches minimized, [outside the process tree](setup.md#login-and-bridge-recovery) of the caller so that ending the session does not end Studio, and watches for a fresh Edit heartbeat from a new plugin session. The focus guard can finish on that heartbeat, after a 20-second settling interval following window detection or at the 90-second watch limit. It respects explicit window selection. On macOS it launches hidden, without taking focus, and watches for the same heartbeat, a Studio that never started or closed, and a login window. Check `focus_guard` (Windows) or `launch_watch` (macOS) and `timings`. With `plugin_ready`, wait for the complete inventory using `wait-ready --place lobby`. Even with `ready`, check current sync before editing. For `plugin_timeout`, `opened_in_existing_process`, `needs_login`, `launch_failed` or an unconfirmed launch, inspect the intended window, plugin and bridge before opening again. Headless Play needs no Studio launcher.

### Save once in Edit

First distinguish [delivery, the save request and the saved version](workflow.md#what-the-evidence-proves). Honor existing save authorization for the covered task and place. Keep technical permissions and required tool confirmations. Publishing always requires separate explicit permission.

Once validation and delivery finish, verify which session owns Edit and inspect any prior request, including one from `change`. If authorized and still needed, use `studioworkflow studio-save --place lobby` or the [MCP `studio` save action](mcp.md#save-or-inspect-a-cloud-version) **once**. Never open Studio, create or take over a connection, close another session or upload a local file to obtain a save.

#### Save through Team Create

**1.6.1 or later.** The observer can exchange edits while Studio is closed and request a saved version on the same Team Create connection. Live behavior remains unverified. It does not publish or require an Open Cloud write. Omit `--notes` and MCP `notes` on this route.

- Verify the configured place, updated host and observer, a single active writable Edit owner, the same session and epoch, and fresh complete inventory. Require the intended edits to be observed with no pending writes, conflicts, sync blocks or outstanding save. An observer capability flag such as `save_version: true` only describes the binary. The public `save` action predates this capability.
- With an old or read-only observer, unsupported host, ambiguous ownership or stale sync, inspect status and the diagnostic. Preserve the session. Do not update, restart or switch routes automatically.

For the `via: "team-create"` response, inspect the current request's `state`, `receipt_confirmed` and `version` together.

| `state` | How to interpret the result |
| --- | --- |
| `saved` | Require `receipt_confirmed: true` and a positive integer `version`. Use that exact version for [script verification](workflow.md#verify-a-saved-script) and [supported fields](workflow.md#verify-saved-properties-and-attributes). |
| `blocked` | Refused before dispatch. Inspect the code and the affected prerequisite. With `file_held` a hold keeps a file, also one that equals the place: `held` names the files and `action` the call that ends the hold. With `sync_paused` the sync of the place is paused. With `sync_pending`, `pending` names up to five files and the kind of work that each waits for. |
| `failed` | An explicit failure. Preserve already delivered edits and inspect the diagnostic. |
| `unconfirmed` | A save may have taken effect. Keep the session intact and use only authorized reads. |

The observer process remembers up to 4,096 distinct save request IDs in memory without eviction. Even a request refused as `save_busy` can use a slot. At capacity it blocks new saves (`request_limit`). Reconnecting in the same process preserves the IDs, last confirmed version and any uncertainty block (`prior_save_uncertain`), which `resolve_save` lifts once the save is settled. Report the blocker and preserve the session. Never restart, reconnect or switch routes to bypass it.

Before sending a save the host rechecks the observer, inventory revision, snapshot, local file stamps and lifecycle record. A change during preparation can block the request. A returned version must advance beyond the last one known here. An unrecognized refusal or a contradictory receipt leaves the result unconfirmed.

Treat a lost reply, timeout after dispatch, stale or mismatched result, or apparent success without a valid version as unconfirmed. The observer may not detect a reply lost in transit. Local IDs cannot prevent duplicate saves on the server. Never resend, even after a process change. An echo, observer reread, local export, accepted task or later version cannot confirm this request.

**Workspace protection.** If StudioWorkflow cannot link a result to the original Team Create request, `previous_save_unconfirmed` blocks new saves and managed close for that place in this workspace. The block has no automatic expiry. It survives process changes and a switch to Studio, even if the observer reports no uncertainty. Edits of the place wait too, because an edit after the lost answer would hide which version the save made: automatic delivery stops, and `apply` and `change` refuse with the way out. A content match of selected files cannot clear it: only the check below does. Pending saves of unknown origin have the same protection. A save asked through Studio (`via: "studio-mcp"`) whose answer was lost has the same block and the same way out.

**Settle an unconfirmed save.** `studioworkflow studio-resolve-save --place lobby` or MCP `studio` with `{"action":"resolve_save","place":"lobby"}` settles a save of either route. It reads the saved versions since the request with the Studio account of this computer, the one that joins the place. It needs neither an open Studio nor an Open Cloud key. It never saves, publishes or closes.

The time comes first. If the newest version is from before the request, nothing was saved. Otherwise up to three versions from after the request are read, and all their scripts are compared with those that the place had when the save was asked, and with those it has now. An edit made after the save does not hide it, and the place does not have to be connected.

| `state` | What was proven |
| --- | --- |
| `saved` | `version` was made after the request and holds every script of the place, as it was then or as it is now. The block is gone. `different` and `paths` name the scripts that changed since. `newest_version` is there when a later version exists, which nothing here compared. |
| `not_saved` | The newest version is from before the request. The block is gone and one new save may be requested, with the usual approval. |
| `blocked` | Nothing was proven and nothing changed. Read `code` and `next`. |

| `code` | Why nothing was proven |
| --- | --- |
| `too_soon` | No version yet, and the save can still land for three minutes. |
| `saved_scripts_differ` | There are versions after the request, but the ones read hold neither the scripts of the request nor those of the place now. |
| `version_time_uncertain` | The version is so close to the request that the two clocks do not tell which came first. After a restart of the computer, that is within a minute. |
| `request_time_unknown` | An older StudioWorkflow recorded the save without its time, and no version is surely newer. |
| `sync_pending` | The place is not connected, and the scripts recorded with the request are in none of the versions, or were not recorded by an older StudioWorkflow. Connect, wait for a complete inventory and ask again. |
| `observer_busy` | The observer still waits for Team Create, or is reconnecting. |
| `saved_versions_older` | Roblox listed fewer versions than it had already named here, so the list proves nothing. Ask again in a minute. |
| `studio_account_unavailable`, `saved_versions_refused` | No Roblox Studio is signed in on this computer, or its account cannot list the versions of this place. |
| `observer_update_required` | The reader of saved versions is missing or older. `update --binaries` replaces it. |

A later save by Team Create itself, which follows an edit, or one that the user makes in Studio settles `saved_scripts_differ`, `version_time_uncertain` and `request_time_unknown`. After one of those three edits are sent again, so that this save can come, while saves and closing stay blocked. `connect` is not refused while a Team Create save waits, since joining saves nothing.

The answer covers scripts. Instance edits stay unverified (`instance_edits_verified: false`): one made after the version is not in it, and `instance_edits_from_this_server` names one sent from here. `observer: "restart_required"` means that the running observer did not take the message and still refuses saves. Asking again repeats the message, and a disconnect and connect always helps.

#### Save through an already open Studio

On Windows and macOS, StudioWorkflow selects one matching cloud place, verifies that Play has stopped and rechecks the session. Seeing Edit in the list of targets alone cannot establish that Play has stopped. When Studio offers `save_place`, StudioWorkflow **asks once**. Use `--notes "title"` only to request a version title through this direct Studio tool. This path also applies when Studio needs to save before an authorized close.

Inspect `via` and `state` even after CLI exit zero. With `via: "studio-mcp"` and a direct receipt, `saved` means Studio reported a save and `nothing_new` means it found nothing to save. Inspect any `version`, `message` or `notesError`. Stop on `busy`, `needs_user_action`, `not_open` or `failed`. A lost or unrecognized reply can yield `unconfirmed`. Check the original session, dialogs and saved content. Never repeat a save or switch methods while the outcome is uncertain. A second save of the place is refused with `previous_save_unconfirmed` until `resolve_save` [settles it](#save-through-team-create).

After a lost reply, a pending recorded script edit can trigger up to 18 seconds of read-only cloud checks within the remaining deadline. This requires a baseline and a stable, verified session. A **standalone save** can return `state: "saved"` with `version`, `proof: "cloud_version_after_script_edit"`, `receipt_confirmed: false` and `safe_to_close: false`. Only the timing is known. A newer cloud version followed the request and the edit. Its writer, notes, exact contents and instance edits remain unknown. A malformed or non-advancing receipt can leave the result `unconfirmed`.

Keep the session open in either case. With read permission, inspect the version and [compare the selected script hashes](workflow.md#verify-a-saved-script). Check instance edits separately. Matching hashes of selected files establish their contents at that version. They cannot confirm the receipt or lift the [close block](#close-after-verification). `resolve_save` compares every script and can.

An ambiguous window, unreadable state or failed save cannot trigger a fallback. If a verified session lacks `save_place`, Windows can check Team Create autosave. On macOS, `via: "file_menu"` uses **File > Save to Roblox** and watches for a newer cloud version for up to 90 seconds. That version can be an autosave, so MCP adds `receipt_confirmed: false` and `next`: compare its content before you report a save. An MCP call that waits longer than 50 seconds answers `running` with a `job_id` for action `wait`, and the save is not asked again. A missing StudioMCP launcher allows only a read-only check on Windows and requires user action on macOS.

### Interpret the Windows autosave fallback

This read-only fallback belongs to the Studio path. Never use it to retry or replace a Team Create request. With `via: "autosave"`, a standalone CLI or MCP request reads the latest cloud version once. It writes nothing and starts no background job. Neither interface offers an autosave timeout. Read `save_status.script_edits` to understand the result.

On this route MCP adds `read_only: true` and `next` even for `saved`. Follow `next` to check the saved scripts. If `instance_edits_from_this_server.pending_save` is true, the latest version may still lack an instance edit sent through this MCP server. Check the instance separately. A successful close can report the age of that edit and a next step without proving it was saved.

| `script_edits` | Standalone `state` | Evidence and next step |
| --- | --- | --- |
| `saved` | `saved` | The cloud version is strictly newer than the last applied script edit recorded here. Verify the intended content separately. |
| `pending` | `waiting_for_autosave` | The version is older than the edit or has the same timestamp. Leave Studio open and check again later. |
| `unsettled` | `waiting_for_autosave` | A script operation is queued, delivered without confirmation or uncertain. Inspect `changes` and [operation history](workflow.md#investigate-an-uncertain-write) before relying on a save. |
| `none` | `unverified` | There is no recorded script edit to compare. Waiting cannot establish what changed. Inspect the saved copy. |

Only the `saved` fallback result includes a top-level `version`. `save_status.latest_version` identifies the latest version observed, even when the edit remains unverified. A failed cloud read leaves the result unknown.

Recheck using `studioworkflow studio-saved --place lobby` or MCP `studio` with `{"action":"saved","place":"lobby"}`. With a `package_api_key_file` the workspace reads through Open Cloud. Without one it reads with the Studio account signed in on this computer, and a failure names what is missing. When Roblox does not answer, the error gives the last version known here with its age. That is not a proof. These reads return `script_edits` and `latest_version` directly. `safe_to_close` compares timestamps and can be true with `none` or `unsettled`. [Compare script hashes by path](workflow.md#verify-a-saved-script) and inspect instance properties and manual edits in that exact version.

### Compare all scripts in one saved version

With permission to read the place using this computer's Studio account, use the exact version number from the save receipt. This CLI example checks version 42 of `lobby`.

```sh
studioworkflow studio-saved --place lobby --all-scripts --version 42 --studio-auth
```

This compares a snapshot of watched `.luau` scripts under `studio/lobby/Files` with the saved inventory by path and source hash. It requires both `--version` and `--studio-auth`. Run [selected script checks](workflow.md#verify-a-saved-script) and [property or attribute checks](workflow.md#verify-saved-properties-and-attributes) separately. Omit `--path`, `--sha256` and `--targets` here.

| `state` | Meaning |
| --- | --- |
| `match` | All script paths and hashes agree. Only a match returns `ok: true` and exit code 0. |
| `mismatch` | Check `changed_count`, `only_local_count` and `only_saved_count`. The report lists up to 32 paths in `differences`. Check `truncated` before treating the list as complete. |
| `unknown` | The comparison could not establish a result. This includes two empty inventories or a `~N` suffix that cannot identify a sibling reliably. Inspect `reason` and keep the version unverified. |

The local snapshot can include edits made after the save. A match says nothing about model or property changes, the writer or the current live session. This read never saves, publishes, closes Studio or clears a pending receipt.

### Close after verification

`studioworkflow studio-close --place lobby` requires separate authorization to save and to close. For an open window it requires StudioMCP, a fresh complete Studio plugin session in Edit, matching epoch and snapshot, and no outstanding sync work. Verify object changes independently before requesting closure.

Check `places[alias].lifecycle.code` in [MCP health](mcp.md#health-and-recovery) first. With `lifecycle_invalid` or `lifecycle_unavailable`, the record cannot establish whether an operation is running or a receipt was lost. Preserve the session and record. Inspect Studio and the saved version read-only. Do not retry, delete the record, close Studio or reconnect. With a valid record, `unconfirmed_receipt: true` means a previous save still lacks a receipt. While Studio is open, both `close` and `close_place` are blocked even if a later read shows `script_edits: "saved"` or `safe_to_close: true`. Keep Studio open and preserve the lifecycle record. [`resolve_save`](#save-through-team-create) settles it on both routes. During managed close, verified absence can clear a pending StudioMCP block without confirming the save. It cannot clear the Team Create block.

When no receipt is pending, managed close checks the cloud version.

- With `script_edits: "saved"`, closing can skip the save request.
- With `none`, closing requires a direct `save_place` response of `Saved` or `NotNeeded` even if `safe_to_close` is true. Without that tool, closing stops with `not_saved` on either platform. No menu or autosave wait follows.
- With `pending`, closing asks Studio to save once if possible. Only when the verified session lacks `save_place` does it use the platform fallback. On Windows the default autosave wait here is up to 300 seconds. A pending or unsettled edit at expiry yields `not_saved`. Unconfirmed operations can block closure before any save attempt.

If the save reply is lost **during close**, look for `state: "not_saved"`, `code: "save_unconfirmed"` and `save.state: "unconfirmed"`. A newer cloud version may appear as `save.observed_version`. With read permission, use that number as `version` to [compare script hashes](workflow.md#verify-a-saved-script). Verify instance edits separately. A match of selected files cannot clear the missing receipt: `resolve_save` reads every script and can. The window stays open. Never repeat the save, clear state or force a close.

After a confirmed `saved` or `nothing_new`, closing checks the cloud timing again. A stale version blocks closing even after a direct save. StudioWorkflow rechecks Play state, session, original window and process identity before requesting a graceful exit. It never forces a quit.

`dialog_open` can identify a blocking dialog on the selected window. On macOS this needs Accessibility. Leave the process running and let the owner resolve it. Recheck the window, mode and saved version before any further action. Never use a timeout to infer closure.

On macOS a second graceful quit requires an explicit plugin disconnect and confirmation of the original app's sole start window. Missing heartbeats alone cannot establish exit. Treat `not_saved`, `still_open`, errors and timeouts as unresolved. Leave the session intact, check the bridge, permissions and Studio dialogs, and do not reconnect. Only `closed` or verified `not_open` can allow an explicitly requested MCP `reconnect: true`. Inspect `reconnected` separately. A Studio closed by hand counts as closed once the plugin has disconnected and the exact process it ran in has exited: `close` then answers `not_open` and an explicit `connect` can join, also in a place that never had an observer. If that process cannot be checked, the place stays `recovering`. An observer that ended without a goodbye, as when its process tree is killed, frees the place for an explicit `connect` in the same way: its exact process is gone, its lock is free, its last session is the indexed one and no operation, export or change of owner is unanswered.

## Compare and publish

The preview mentions a verified observer connected to the destination. Publishing leaves the connection in place. When Roblox returns its busy save server message with HTTP 400, `publish_server_busy` advises waiting a couple of minutes and checking the saved and published versions again before another confirmation. This response alone cannot establish the cause. The tool never retries the upload automatically.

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

This is a dry run. Add `--confirm` only for an explicitly authorized restart of those places. `--bleed-minutes` takes 1 to 60. Without it, or with 0, the players are disconnected at once. The key needs `universe:write`.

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

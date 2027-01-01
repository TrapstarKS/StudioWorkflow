# Tool compatibility by Studio session

Start with `status(mode="health", place=ALIAS)` or `studioworkflow status --mode health --place ALIAS`. Check the workspace, Place ID and versions. In a catalog use `project/alias`. A successful connection can give access to one Studio window while file sync is still unavailable.

This compares [1.8.7](release-1.8.7.md) with this checkout. **StudioMCP** means Roblox Studio's own server. StudioWorkflow's MCP server and CLI can both run without StudioMCP. The tables describe the routes in the code. See [what the tests cover](#what-the-tests-cover) for the limits of that evidence.

## Which session can answer?

Read each row for **one configured place**. A ready plugin or Team Create observer has a fresh, complete Edit inventory for that place, session and epoch. A copy is a saved version or a previous export, if one exists and `rbx_query` can read it. Check `source`, `age_seconds` and any `not_latest` before relying on a result.

| Session | 1.8.7 | This checkout | File delivery and saving |
| --- | --- | --- | --- |
| Studio in Edit, plugin and StudioMCP | StudioMCP handled instance calls | The plugin can handle structured reads and writes by default. Clone support is negotiated separately. StudioMCP still handles direct Studio tools and live code | Plugin sync. StudioMCP can request a save |
| Studio in Edit, plugin only | Instance reads needed a copy. Instance writes and creation from new files needed StudioMCP | The updated plugin can read, set, create, clone and delete instances and create scripts from files. No arbitrary Luau | Plugin sync. No plugin save command |
| Studio in Edit, StudioMCP only | Studio tools and instance calls could work. An observer could wait for Studio to leave | `connect` can identify a stable window as `studio-mcp` without joining Team Create. Cloning requires `execute_luau` in Edit | No file sync. A separately verified Studio save can work. Managed close needs the plugin |
| Studio in Edit, neither interface | Copy reads only. No live instance writes | Same. A possible owner keeps a new observer waiting or blocks the join | No file delivery or direct save |
| Studio closed, writable observer | Observer reads, writes, scratch Luau, undo and live export | Also clones archivable trees without scripts. A requested Studio route cannot displace the observer | Observer sync and one supported Team Create save |
| Studio closed, read-only observer | Observer reads, scratch Luau and eligible live exports | Same. No mutation or undo | No delivery or save |
| Studio closed, no observer | Copy reads only. An authorized `connect` can join | Same. No instance edit waits for a future editor | Eligible existing script edits can wait on disk. No save |
| Play offers Server or Client only | Direct Studio calls could address an offered target. Structured reads could only ask for Edit or a copy | Structured reads can select an available Server or Client through StudioMCP. Never substitute Edit, a copy or a different runtime | No delivery, save or close |
| Play also offers Edit | Direct Studio tools could explicitly target Edit | Edit reads still require Edit to be available for a live answer. Only separately authorized direct Studio tools can change Edit during Play | No bridge or structured instance writes. No save or close |
| Play without StudioMCP | Plugin Output where available, local files and copies | Same. No access to the running DataModels through the plugin | Wait for a fresh Edit inventory after Play |
| No network to Roblox | Local files, index, retained copies and local checks | Same. A working local Studio connection can still answer for its own DataModel. Remote access and persistence remain unverified | A local observation proves no cloud save |

A missing StudioMCP launcher allows a read-only autosave check on Windows. On macOS the File menu route requires a verified StudioMCP session without `save_place`. A failed or uncertain save never switches methods. See [save once in Edit](studio.md#save-once-in-edit).

### Choose the source

- Check the **loaded** schemas in `tools/list` and `help`. An older server may ignore a new selector on a read. Use only fields it advertises. Schedule any [update and reload](setup.md#update) with the owner.
- Read `places[ALIAS].routes` in status. Its `authority` identifies the sync editor. The short status shows `read`, `runtime_read`, `write`, `clone` and `sync`. Health and full modes also show `live_luau`, `scratch`, `undo`, `live_export`, `save`, backend details and checks in `verify`. A null `backend` comes with a reason in `code`. A route marked `check_session` or `check_copy` still needs verification.
- On `connect`, check `connection`, `edit_state` and any `edit_refusal`. With `connection: "studio-mcp"`, `connected: true` means the window was verified. Read `studio.tools` and `studio.targets`. It grants no sync lease or permission to act. `instance_api` describes the observer's API only.
- With `backend: "auto"`, a structured Edit read can try the eligible observer or plugin, StudioMCP, then a copy if a transport is unavailable. An editor's answer that a child is missing is final. Choose `observer`, `plugin`, `studio` or `saved` to require one route. A copy reports `saved_version` or `last_export` and can omit every recent change.
- A write selects one editor before dispatch. `expect: "studio"` accepts either Studio transport. For a specific Edit session use the `edit_session` from status. A backend selects the transport. A session check cannot detect a collaborator changing a value inside that session.
- For StudioMCP, inspect `studio_tools`, then use `studio_call` with `list_roblox_studios` and `get_studio_state`. Match a responsive window to the Place ID. Pin `arguments.studio_id` on direct calls. On structured reads, `studio_id` and `target` go at the top level. The default `target: "Edit"` leaves automatic source selection in effect. A window ID or runtime target requires StudioMCP's `execute_luau` and the exact offered DataModel.

A running or joining observer, including one in `waiting_studio`, can block Studio MCP's `execute_luau`. Window discovery and `get_studio_state` can still work while `routes.backends.studio` says `observer_in_use`. Preserve the session. An outstanding plugin edit in the same inventory blocks a competing direct Studio Edit call, save or close. Inspect [instance history](backends.md#recover-a-lost-reply) first.

For example, after identifying the window, replace both placeholders in this read. It cannot return a saved copy.

```json
{"place":"ALIAS","backend":"studio","studio_id":"WINDOW_ID","target":"Server","path":"Workspace","depth":1}
```

Pass this to `explorer`, or use `studioworkflow call explorer --json @request.json` with the same JSON in a file. A different Studio client can see a different tree. Verify each requested target separately.

### Compatible bridges and plugins

The plugin and bridge negotiate `instances` at the start of a protocol 3 inventory. Wait for a complete Edit inventory with `routes.backends.plugin` equal to `ready`. With `sync_only`, script sync can work but the plugin cannot handle instance requests. Cloning through the plugin requires a second negotiated capability, `instance_clone`. With only `instances`, automatic selection can still choose StudioMCP before dispatch. Use `routes.operations.clone` to check the available route. Check StudioMCP availability separately.

The default Python bridge supports the exchange. The [shared Rust service](setup.md#shared-bridge) also needs a compatible listener and Python helper. Updating the helper alone cannot add endpoints to an older listener. At the bridge protocol level, check for `instances` in both the routes advertised by `/health?status=0` and the session capabilities in `/status`. Keep the local authentication key private.

## Tool matrix

The [MCP catalog](../studioworkflow/mcp.py) grows from 45 names in 1.8.7 to 46 here. The [13 short forms](mcp.md#the-short-list) grow from 78 actions to 79. Both versions have [57 CLI commands](../studioworkflow/__main__.py) plus three aliases. A dot separates a short tool from its `action`. For example, `instances.get` means tool `instances` with `action: "get"`. In the CLI column, `call` means `studioworkflow call TOOL --json @request.json`. Dedicated commands can expose fewer fields. Where one behavior is listed it applies to both versions.

### Instances and running code

| MCP | Short form | CLI | Where it works and what changed |
| --- | --- | --- | --- |
| `explorer` | `instances.tree` | `call` | Tree under a path. Adds the negotiated plugin, explicit backend and runtime reads to observer, Studio Edit and copy reads |
| `find_instances` | `instances.find` | `call` | Same sources as `explorer`. Property reads now stay on the selected backend and target. Check `properties_error` and truncation. Files have limited class and duplicate-name support |
| `get_instance` | `instances.get` | `call` | Same sources, for `path` or `paths`. Check each result and `not_read`. Read back edits on the same live target |
| `set_properties` | `instances.set` | `call` | Writable observer or StudioMCP in Edit, now also the plugin. A single Studio edit can require `if_properties`. The observer and batches cannot make that comparison |
| `create_instance` | `instances.create` | `call` | Same Edit writers, including the plugin now. Check the returned path and actual parent. For a new script file use `apply` with `create: true` |
| `clone_instance` | `instances.clone` | `call` | New [single-tree copy](mcp.md#clone-an-instance) in Edit. Requires `path`, approval and `confirm: true`. `parent` and `name` default to the original values. The observer accepts trees without scripts. Studio checks source and script identity. Verify `path` and `cloned_from` |
| `delete_instance` | `instances.delete` | `call` | Same Edit writers. Requires approval for the exact deletion and `confirm: true`, also for a list of paths |
| `live_luau` | `luau.live` | `live-luau`, alias `live_luau` | Confirmed code runs in a writable observer or verified StudioMCP Edit session. The plugin never runs caller code. `read_only: true` requires the observer's scratch copy |
| `undo` | `instances.undo`, `instances.redo`, `instances.undo_history` | `call` | The observer owns one shared stack. Read `history` and check the step or call ID before undo or redo. Studio keeps its own history |
| `studio_tools` | `studio.tools` | `call` | Lists StudioMCP's advertised tools or one schema. Discovery alone gives no execution permission |
| `studio_call` | `studio.call` | `call` | Direct proxy for the installed StudioMCP tools. Each call must satisfy the current schema, window, permissions and target checks |

For `set_properties`, pass the values just read by `get_instance` in `if_properties`, for example `{"Anchored":false}` before setting `Anchored` to true. An unmatched condition stops the edit. Studio compares the returned representation of the named properties. A number rounded to three decimals can hide a smaller change. Conditions require a nonempty object, no nulls at any depth and numbers strictly between −2⁵³ and 2⁵³. Omit `Source`, `ScriptGuid` and `LinkedSource`. Use script sync for an existing script's source.

Plugin instance edits require Studio to start an undo recording. StudioMCP can edit without a separate undo step. Check `undo_step`, the returned note and any `unverified_properties`. For lists of edits inspect every result, including `partial`, `unknown`, `not_sent` and `path_changed`. A failed rollback can leave changes in the place.

The 1.8.7 `live-luau` CLI could report an incomplete reply after Studio had already run the code. This checkout accepts a Studio result with `delivery.status: "returned"` and adds `--backend` with `auto`, `observer` or `studio`. Verify effects separately. Never repeat code after an incomplete reply.

### Scripts and Output

Local reads work in Edit, Play or with Studio closed when the requested files or index exist. The **last observation** can be old. Sync operations need a ready bridge editor, and delivery requires a writable one.

| MCP | Short form | CLI | Scope and evidence |
| --- | --- | --- | --- |
| `search` | `read.search` | `search` | Current `Files/`, including unsent edits, or last observed sources with `observed: true`. Check `unread` |
| `read_script` | `read.read` | `read` | Bounded local lines for one script or several ranges |
| `read` | `read` | `read --batch` | Batch of local paths or ranges, up to 16 |
| `place_diff` | `read.diff` | `place-diff`, alias `place_diff` | Indexed script events since a cursor. Does not track every instance edit |
| `changes` | `read.changes` | `changes` | Local edits against the observed inventory. Check age and `updating` |
| `verify_sync` | `sync.verify` | `verify` | Whole-place script comparison. Require a current inventory and check omitted counts |
| `history` | `read.history` | `history`, `operation` | Local archived script versions or a delivery by ID. Adds plugin write receipts by ID or place, even offline |
| `console` | `console` | `console` | Stored Output forwarded by the plugin. Filter by `edit`, `server` or `client`. Old lines can remain after disconnect |
| `check_syntax` | `read.syntax` | `syntax` | Local files with `luau_check`. Does not execute the game |
| `hold` | `edit.checkout`, `edit.rebase`, `edit.resume`, `edit.release` | `checkout`, `rebase`, `resume`, `release` | Checkout, rebase and resume require ready Edit. Release removes a local hold. Automatic delivery can follow |
| `change` | `edit.change` | `change` | Clean existing scripts, ready writable Edit and successful syntax check. `sync` must match `auto_sync`. If a batch rollback encounters a conflict, inspect the new `held` list before releasing anything |
| `apply` | `edit.apply` | `apply`, `call` for creation | An existing script with a known base can wait as `waiting_for_editor`. Force cannot bypass readiness. Creation needs ready Edit and an instance writer, now including the negotiated plugin. The parent check and creation stay with one editor. Verify each observed source |
| `wait_synced` | `sync.wait` | `call` | Check every expected path, identity and hash. `nothing_pending` alone proves no file. `offline_wait` covers a short interruption with the bridge running |
| `finish` | `sync.finish` | `finish` | Combines syntax and delivery checks. Read `verdict` and any `syntax: "not_checked"`. A requested save waits for proof and a successful compile |
| `pause_sync` | `edit.pause`, `edit.unpause` | `pause-outbound`, `unpause-outbound` | Can pause offline. Inbound observations continue. Sending files changed during the pause requires `confirm: true` or `--send` |
| `checkpoint` | `edit.checkpoint` | `checkpoint` | Ready inventory and Git. Commits observed scripts to the workspace's private history when requested |

A save inside `change` or `finish` requires `save: true, confirm: true`. Count it as the one save request. This checkout's `finish` rejects a read-only response as a Studio save receipt, requires a positive version for a new Studio save and checks the exact list of scripts in a saved comparison. Editing, creating or deleting a file by itself never creates or deletes a Studio instance. See [commands and recovery](workflow.md#what-the-evidence-proves).

### Setup, connections and saves

Always give the `studio` action explicitly. Open, connect, save, start Play and resume sync need permission for this task and place. Close can save first and needs approval for both actions. Keep any running Play intact.

| MCP | Short form | CLI | Scope and evidence |
| --- | --- | --- | --- |
| `setup` | `admin.setup` | `init` | Configures a workspace. CLI also offers a temporary plugin directory and project skills. No open place required |
| `update` | `admin.update` | `update` | Coordinated installation change. Ordinary updates can restart the bridge. Native repair is separate and requires confirmation |
| `status` | `status` | `status` | Local observations and health. MCP and CLI `--mode health` or `--mode full` now show routes by place. Plain CLI status has less detail |
| `connect` | `sync.connect` | `call` | Reuses the current editor or joins Team Create when safe. Adds StudioMCP discovery. No takeover. Joining can release eligible edits |
| `disconnect` | `sync.disconnect` | `call` | Releases the caller's observer lease. Other users can keep the session running. Now shares the place lock with lifecycle operations and checks the observer again before stopping it |
| `studio` open | `studio.open` | `studio-open` | Reuses a verified open place or requests a Studio launch. Now checks for an existing StudioMCP window even without a plugin. An active observer blocks a second session |
| `studio` save | `studio.save` | `studio-save` | One request through the writable observer or verified stopped Studio, subject to sync and receipt checks. Check `via`, `state`, receipt and version |
| `studio` saved | `studio.saved` | `studio-saved` | Authorized cloud read with Studio open or closed. Plain call compares timing. Use version and paths or typed targets for content. CLI also supports `--all-scripts --studio-auth` |
| `studio` resolve_save | `studio.resolve_save` | `studio-resolve-save` | Reads version evidence for an outstanding receipt with the local Studio account. Needs no Studio window. Never sends a save |
| `studio` close | `studio.close` | `studio-close` | Managed close requires verified StudioMCP, the plugin, stopped Play and settled work. Only verified absence or closure can lead to a separately approved observer reconnect |
| `studio` wait | `studio.wait` | MCP job | Follow the original `job_id` on its server. Inspect lifecycle state if the handle was lost. Never submit the action again to retrieve the reply |
| `help` | `help` | `call help` | Local schema, short action, guide or index. CLI `--help` describes the installed parser |

For direct `studio_call` requests, use the [Studio controls](studio.md#start-page-and-place-changes). The Start Page requires its own ID for `list_place` and `open_place`. A local file needs a verified absolute workspace path. `close_place` returns to the Start Page. Managed close can quit Studio. Direct transitions, saves, permission changes, opening plugins and plugin actions require approval and top-level `confirm: true`.

### Files, headless Play and assets

| MCP | Short form | CLI | Scope and evidence |
| --- | --- | --- | --- |
| `rbxl_query` | `place_file` | `rbxl` | Local `tree`, `find`, `scan`, `get`, `export` or read-only Luau `run` with `rbx_query`. Export writes an output file |
| `play_test` | `play.run` | `play-test` | `validate_only` checks structure offline. Execution needs a matching binary. Use a trusted `file`, `source: "saved"` for a Roblox version, or a live observer for `"live"`. MCP also accepts `"last"` for its previous export. Dedicated and pooled runs now reject duplicate JSON keys, non-finite numbers and contradictory success reports |
| `seed_assets` | `play.assets` | `seed-assets`, alias `seed_assets` | Asset preparation from a file or saved version with explicit `asset_auth: "studio"` and account permission. Needs network access for authorization. Runs no game scripts |

MCP defaults to a live export when `play_test` has neither a file nor a source. The dedicated CLI requires an explicit input. A plugin cannot provide a live observer export. Saved downloads need cloud access. Check `place_source` for an older copy. A local guest check can run independently of Studio, though assets and optional services can need the network. For [isolated replication](play-test.md#isolated-replication), use a disposable local file and an explicit client number. Simulated players never select Studio windows.

### Open Cloud and packages

These operations are independent of the running Studio test unless an export is needed. They can affect the real game even while Studio is closed. Verify the exact target, key permissions and approval first. Without confirmation, publication and restart requests can preview. Other live writes refuse. A preview can still read Roblox's APIs.

| MCP | Short form | CLI | Scope and evidence |
| --- | --- | --- | --- |
| `cloud_luau` | `luau.cloud` | `call` | Confirmed script on Roblox with real data stores. Poll by `task` alone |
| `game_passes` | `cloud.game_passes.*` | `call` | `list`, `get`. Confirm each `create` or `update` |
| `developer_products` | `cloud.developer_products.*` | `call` | `list`, `get`. Confirm each `create` or `update` |
| `datastore` | `cloud.datastore.*` | `call` | `list_stores`, `list`, `get`. Confirm each `set`, `increment` or `delete` |
| `publish_message` | `cloud.publish_message` | `call` | Confirm each message to live servers |
| `badges` | `cloud.badges.*` | `call` | Confirm each `create` or `update`. Creation can spend Robux |
| `bans` | `cloud.bans.*` | `call` | `list`, `get`. Confirm each `ban` or `unban` |
| `experience` | `cloud.experience.*` | `call`, `key-check`, `publish-history`, `studio-publish`, `servers-restart` | `info` and `key_check` read online. `publish_history` is local. Confirm `update_place`, `publish` and `restart_servers`. Publication sends the whole saved place |
| `packages` | `cloud.packages.*` | `packages`, `package-publish` | `list` uses the script index. Confirmed `publish` needs the owner's Studio plugin export or a cached base with Lune in offline package mode. Both upload through Open Cloud |

For `cloud`, replace `*` with the action, for example `{"action":"datastore.get"}`. Use literal JSON `true` for an approved confirmation or the dedicated CLI's `--confirm`.

### Remaining CLI operations

| Command | Where it works |
| --- | --- |
| `call` | Runs an MCP tool in a new process. Waits for Play reports. Cannot poll another process's run or manage a background Studio job |
| `claude-plugin` | Generates a local marketplace. `--install` also requires Claude Code |
| `serve` | Runs the local HTTP bridge directly |
| `run` | Supervises the workspace bridge |
| `stop` | Requests supervisor shutdown. Independently started `serve` processes are outside its control |
| `doctor` | Checks configuration, installation, index and bridge state even if Studio is closed |
| `uninstall` | Removes owned integration files and startup while preserving workspace data |
| `recover-observer` | Previews recovery for a stopped observer with damaged or old records. Applying requires proof of exit and confirmation |
| `projects` | `add`, `remove` and `list` manage a catalog. `status`, `run` and `stop` address selected projects or explicitly `--all` |
| `wait-ready` | Waits for complete, fresh Edit and a matching owner |
| `export-version` | Writes an archived script to a new local file |
| `payload-diff` | Compares two observed inventories. A historical snapshot can outlive its session |
| `package-refresh` | Needs Studio plugin export, the configured package and cloud access to refresh the cached published base |
| `package-create` | Previews a local model as a package. Upload requires cloud access and confirmation |
| `studio-fonts` | Previews Linux font and sky installation. Download requires confirmation |
| `rbxl-batch` | Shares one local reader across up to 64 queries. Excludes export |
| `play-control` | Local queue status, pause, resume, configure and reset. Confirm changes. Shared limits can affect other projects |
| `play-plan` | Checks requests offline. `--run` executes eligible local checks |
| `play-report` | Reads retained local summaries by report ID |
| `play-sheet` | Builds a local contact sheet from existing captures |

## Several sessions and interrupted work

| Situation | What to do in this checkout |
| --- | --- |
| Another place or project is open | Compare `workspace.root_id` and the configured Place ID. A known different place, even in the same experience, can keep its own editor. An unidentified window can block a join. Never borrow another project's session or copy |
| Several windows, one place | Pin the verified Studio ID for a read or direct call. Automatic selection needs one matching window. Stop on conflicting identity, changed mode, an unavailable target or an ambiguous writer |
| Several Studio clients in Play | Use each verified window and its offered `Client` target. Duplicate entries for that target in one window are ambiguous. Stop if discovery or the read refuses. `source: "client"` in console filters lines only |
| Runtime experiment | With explicit permission, direct `execute_luau` can use an offered Server or Client. Read back on that target. Server effects may replicate. Never copy them into Edit automatically |
| Edit is explicitly available in Play | Read the Edit source first with `script_read`. An approved `multi_edit` requires Edit. Verify again after Play. Running scripts can retain old code. Leave `Files/` alone until the owner ends Play |
| Bridge or plugin stops responding | Inspect health and pending operations. Keep holds and proposed changes outside the mirror. A missing heartbeat cannot prove exit. Local history and copy reads remain available |
| Outbound sync is paused | The bridge stops sending files and plugin instance writes. Observer mutations and undo also wait. Direct StudioMCP and cloud calls have their own controls. Respect the pause across tools |
| Observer reports `bridge_error` | Only a verified live observer offering `offline_reads` can still answer tree, get, find, undo history and scratch Luau locally. Writes, undo, redo, export and save wait |
| Handoff, reconnect or refresh | Keep the existing owner. After a change, verify place, process, session, epoch and a fresh complete Edit inventory. An unresolved plugin write can now stop automatic rejoining with `instance_delivery_unknown`. Reconcile pending work first |
| Two workers edit the same target | Coordinate file ownership. Use checkout before reading an existing script and retain its base. Check identity, source hash, conflicts, holds and dependencies. For one Studio property change, use `if_properties` to catch stale input |
| CLI `apply --places` | Can open offline destinations. Review the whole list first. It pins the first source and skips later places if the source fails. A normal apply now rechecks the editor and detects same-session replacement even when the source hash matches. Inspect each result separately. Force requires approval for the exact overwrite |
| A write loses its reply | Treat `delivery_unknown`, `uncertain`, `unconfirmed` or a session ending during the call as unresolved. Inspect script `history` or read the affected instances in the same live session. Never resend through a second route |
| A save loses its receipt | Keep the session and lifecycle record. Use `studio.resolve_save` to read version evidence. Never repeat the save, close or reconnect to recover a receipt |

Within one MCP server, independent reads can overlap and edits for a place keep their order. Other clients and people can still change the place. A plugin request is bound to its ID, place, session, epoch and inventory. A replacement inventory refuses queued requests and leaves already dispatched work uncertain. Polling for the result never authorizes a second mutation.

For a plugin write, pass the returned `instance_request_id` to `history(operation=ID)` or `studioworkflow operation ID`. If the reply was lost, use `history(place=ALIAS, instances=true)` or `studioworkflow history --place ALIAS --instances`. Pass `next_before` as `before` for an older page. Read both `state` and `outcome`. A completed request can still have an unknown outcome. Verify the instance in Edit.

`applied_in_studio` describes a local Studio edit. Observer `sent` describes what left its queue. Check the live values, the save receipt, the exact contents of a version and publication separately. See [delivery evidence](workflow.md#what-the-evidence-proves) and [handoff and recovery](studio.md#after-a-manual-close).

## What the tests cover

| Evidence | Scope |
| --- | --- |
| Source inspection | The tables compare the [CLI parser](../studioworkflow/__main__.py), [short actions](../studioworkflow/mcp_tools.py), [operation selection](../studioworkflow/capabilities.py), [dispatch](../studioworkflow/mcp_route.py) and the command handlers against 1.8.7 |
| Loopback protocol | [Instance integration](../tests/test_instance_integration.py) exercises MCP, the Python HTTP bridge and SQLite with simulated editors, including creation from files, handoff, concurrent clients and lost replies. [Concurrent clones](../tests/test_clone_integration.py), [bridge requests](../tests/test_bridge_instances.py), [core protocol](../tests/test_core_protocol.py) and [history](../tests/test_instance_history.py) cover negotiation, dispatch and receipts. [Transport recovery](../tests/test_transport_recovery.py) checks script delivery |
| Simulated sessions | [Capabilities](../tests/test_capabilities.py), [Studio sessions](../tests/test_mcp_studio_session.py), [discovery](../tests/test_session_access.py), [routing](../tests/test_mcp_route.py), [plugin requests](../tests/test_mcp_plugin.py), [observer replies](../tests/test_observer_reply.py) and [Play workers](../tests/test_play_worker_reply.py) check selection and refusal paths |
| Simulated edits | [Batches](../tests/test_mcp_batch.py), [new scripts](../tests/test_new_scripts.py), [concurrent file edits](../tests/test_sync_races.py) and [multiple places](../tests/test_multi_apply.py) exercise changes with simulated collaborators. [Observer clone](../tests/test_observer_clone.py), [Studio instance](../tests/test_studio_instances.py) and [plugin](../tests/test_observer_lifecycle.py) Luau fixtures require Lune |
| Optional local engine | [Clone probe](../tests/test_clone_native.py) runs the observer's static Luau on a disposable local model when a compatible `play_test` binary is available. It does not connect to Team Create |
| Native verification still needed | Real Studio permissions, Windows and macOS window discovery, multi-client Play, Studio undo, script GUID assignment on clone, connected observer cloning, Team Create replication and cloud receipts require authorized disposable fixtures. Linux has no native Studio. See [engine verification](kiustudio-integration.md#verification-and-open-work) for the limits of headless simulation |

These are coverage boundaries. A test file in the checkout does not establish that a particular run passed or that its optional binaries were available.

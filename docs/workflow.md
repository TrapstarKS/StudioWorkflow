# Commands and recovery

Run in the game workspace, or use `studioworkflow --root /path/to/game COMMAND`. `--root` may also go after the command (`studioworkflow status --root /path/to/game`); two different values are an error, and without it the current directory is used. All command output is JSON except interactive setup prompts and running service logs. An unknown `--place` error lists the configured aliases, also as a `places` field.

Setup is in [setup and configuration](setup.md), the agent tools in [agent tools](mcp.md), `play_test` in [headless Play tests](play-test.md), and Studio control, packages and publishing in [their own page](studio.md).

## Files and identity

```text
game-workspace/
├── studio-workflow.json          Place IDs and nonsecret settings
├── studio/<alias>/
│   ├── Files/                    Current editable scripts
│   └── Source/                   Last observed Studio sources; generated
└── .studio-workflow/             Private key, database, logs and history
```

`Source/` and `studio/sync-status.json` are regenerated. Each full snapshot re-checks every mirror file and rewrites a copy that differs, is truncated or is not valid UTF-8. If a local file changes while a snapshot is refreshing it, the snapshot is rolled back and Studio sends it again; the local edit is kept.

The first complete inventory uses a shorter path if both script folders are absent and the index has no prior scripts, bases, identities, holds or operations for that place. It groups file creation, retains the flush to durable storage for editable files and stops if a destination appears unexpectedly. An interrupted import can leave some files on disk. Keep them and let the next full inventory compare their contents. Removing local files to trigger this optimization can discard edits.

Relative script paths come from `search` or the mirrored tree. They are file paths such as `ReplicatedStorage/Inventory.luau`, not dot-separated instance paths. Script kinds have different suffixes: `.luau`, `.local.luau`, `.legacy.luau` or a RunContext suffix. Unsafe name characters are percent-encoded; use the returned path unchanged.

`search` matches word prefixes across the path and source, with all query terms required. It searches registered current files in path order, capped at 50 results and 500 characters per excerpt. `--observed` uses the ranked Studio source index. Neither search mutates sync state. `--full` adds diagnostic information; use it when the compact state is insufficient.

The index records the size, modification time, SHA-256 and either the change time (POSIX) or file ID (Windows) of each file the bridge reads. Search includes unsent edits. If another program locks a file or its text is invalid UTF-8, `unread` gives the count and first paths. `verify` checks every script, using recorded hashes for unchanged files and opening files whose records cannot establish a match. On Windows it opens them all without a working folder watch.

`read` defaults to 60 lines and 16,000 source characters; maximums are 200 lines and 64,000 characters. `next_line` identifies remaining text. `partial_line` means the last line was cut by the character cap; increase the cap or read that line with local tools. The observed hash refers to Studio's indexed version, not the current local file.

## Shortest way per task

An agent gets these sequences from the skill, and the same order works from a terminal. Each ends at its last answer: the bridge checks the owner, the session, the inventory and the base of an edit by itself, and a refusal names what is missing.

| Task | Calls, in order | It is done when |
| --- | --- | --- |
| Edit scripts | Edit all the files, then one `finish` with `paths` | `verdict: "in_place"` |
| New scripts | `check_syntax`, one `apply` with `create: true`, then edit the scripts that require them and one `finish` | Each new file is `created` with `confirmed: true` |
| Interface or behavior | One `play_test` with `local_scripts` and every check in `steps`. Fix all that it shows and run once more, then deliver | The last run passes and its pictures show the change |
| Instances | One read for the exact paths, one `set_properties` or `create_instance` with `edits`, and one `get_instance` with `paths` | The values are right and `delivery.status` is not `partial` |
| Read a file | One `rbxl_query` with `action: "scan"` per question | `truncated` is false |
| Save | The last `finish` with `save: true` and `confirm: true`, or `studio` with `action: "save"` | `verdict` is `saved`, or `state` is `saved` or `nothing_new` without `receipt_confirmed: false` or `read_only: true`. `content_saved` proves only the scripts |

`status` is needed once, to see which game this is. After a `finish` with `in_place`, `verify_sync` finds nothing new about those files: it is for a place whose state nobody knows.

When several agents work on one place, give each its own files and what is already known. Each one delivers and reports its files. Only the agent that divided the work saves, once, after the last of them.

## Command reference

| Command | Purpose |
| --- | --- |
| `init --place lobby=123 --agent both --startup` | Configure plugin/workspace and explicitly enable agent integration/login startup. |
| `init --place trade-hub=456` | Add a place while preserving existing mappings; restart the game's bridge and Studio afterward. |
| `run` | Supervise the bridge in the foreground; one supervisor per workspace. |
| `serve` | Run only the HTTP bridge, useful with your own process manager. |
| `stop` | Request supervisor shutdown; login startup starts it again at the next login. |
| `doctor` | Read-only configuration, index, plugin and authenticated service diagnostics, with a `fix` for each failing check. |
| `status [--place lobby]` | Full observed freshness, pending work and blocked-file details. |
| `status --mode health [--place lobby]` | [Compact diagnostics](mcp.md#health-and-recovery). Use `--mode full` or `--tools` for MCP-style status and effective binaries. |
| `wait-ready --place lobby [--timeout 120] [--progress]` | Wait for a complete, fresh Edit-mode inventory. During transfer, counts show received and expected scripts. |
| `search "term" [--place lobby] [--limit 5] [--observed]` | Search current Files or indexed Source. |
| `read --place lobby --path PATH [--start 1] [--lines 60]` | Read current Files with bounded output. |
| `read --place lobby --batch -` | Read a JSON array of up to 16 paths or ranges from stdin. |
| `place-diff --place lobby [--since N] [--limit 40]` | Page through observed script events. Alias `place_diff`. |
| `change --json -` | [Replace text in existing scripts](#change-scripts) using a JSON object from stdin. Can send edits immediately. |
| `call TOOL [JSON]` | Run a StudioWorkflow MCP tool by name and wait for its answer, with its JSON arguments and normal approvals. `play_test` and `seed_assets` run to the end and print the whole report. A `run_id` or `job_id` belongs to the MCP server that gave it, so a background Studio job needs MCP. |
| `finish [--place lobby] [--path PATH ...] [--save --confirm]` | [Last command of a script task](mcp.md#finish-a-task-in-one-call): syntax, delivery, the same text in the place and, when asked, one save. |
| `changes --place lobby` | Compare editable files to observed Studio versions. |
| `verify [--place lobby] [--limit 20]` | Compare every local file with the last observed place source, and list ambiguous scripts. Read-only. |
| `console [--place lobby] [--since SEQ] [--level error] [--source edit\|server\|client] [--contains TEXT]` | Studio Output lines the plugin forwarded, from Edit and Play. `--since` takes the previous answer's `next`. |
| `syntax [--place lobby] [--path PATH ...]` | Compile every local script like `loadstring` and list syntax errors. Needs `luau_check` from `tools/`. |
| `rbxl --file FILE [--action tree\|find\|scan\|get\|export\|run]` | Inspect a `.rbxl`, `.rbxm`, `.rbxlx` or `.rbxmx` file offline. `--run SCRIPT` [runs your Luau over it](mcp.md#run-a-script-over-a-file). See [text pages and typed attributes](mcp.md#read-long-text-and-attributes) for `get`. Needs `rbx_query` from `tools/`. |
| `checkout --place lobby --path PATH` | Hold the base before reading and editing. |
| `apply --place lobby --path PATH [--wait [SECONDS]]` | Queue one compare-and-swap update and wait for matching source observation. The default is 20 seconds, a bare flag gives 60 seconds and zero returns immediately. |
| `call apply --json '{"place":"lobby","create":true,"paths":[PATH]}'` | [Create the scripts](#create-scripts-from-new-files) that exist only as files. |
| `apply --places lobby,arena --path PATH` | Deliver the first alias's local source to each listed place. Open offline places as needed and report each confirmed hash or failure. |
| `operation ID` | Inspect the actual delivery outcome. |
| `rebase --place lobby --path PATH` | Prepare a three-way merge; a clean result stays held for review. |
| `rebase --place lobby --path PATH --keep local\|studio` | Settle a reviewed conflict with one whole version (also binds a changed Studio identity); `local` then needs `apply`. |
| `play-test --file sample.rbxl --seconds 3` | Run a [headless test](play-test.md#asset-access-and-player-identity) and print JSON. Use `--source saved --place lobby` instead of `--file` only for an authorized Open Cloud download. |
| `seed-assets --file sample.rbxl --asset-auth studio` | [Prepare static assets](recording.md#prepare-assets-without-play) without running scripts. Requires explicit permission, a matching native tool and a workspace cache. CLI alias `seed_assets`. |
| `update --binaries --confirm` | [Repair native tools](mcp.md#binary-diagnostics-and-repair) after approval. Can replace an idle workspace Play executable. Omit `--no-restart`. |
| `update [--no-restart]` | Reinstall the Studio plugin and owned skills. The flag leaves the bridge running its current code. [Stage separately](setup.md#stage-a-separate-installation) to avoid workspace changes. |
| `release --place lobby --path PATH` | Release a hold without sending. Local changes are reconciled/preserved. |
| `resume --place lobby --path PATH` | Clear an investigated autosync block; normal identity/base checks still apply. |
| `pause-outbound [--place lobby] [--reason TEXT]` | Block outbound delivery; inbound observations continue. |
| `unpause-outbound [--place lobby] [--send]` | Remove the outbound pause. [Files saved meanwhile](#prepare-files-during-a-pause) leave only with `--send`. |
| `history --place lobby --path PATH` | List archived observed/edited versions for a script. |
| `export-version HASH --output /new/file.luau` | Export an archived version to a new file; refuses overwrite. |
| `checkpoint --place lobby` | Save the current observed inventory to a private local Git checkpoint. |
| `payload-diff --place DEST --from SOURCE` | Compare complete observed script inventories by path, source and selected metadata. |
| `studio-publish --place DEST [--from SOURCE] [--only PATH ...] [--confirm]` | Preview or explicitly publish the entire saved cloud version. Cross-place confirmation requires the expected script paths. |
| `publish-history [--place DEST] [--limit N] [--offset N]` | Read workspace publication receipts and the last cloud version observed by this workspace. |
| `studio-open`, `studio-save`, `studio-saved`, `studio-close` | [Studio control and save status](studio.md#open-save-and-close). `studio-save` requests a version in an eligible Edit session. `studio-saved --version N --path PATH` [compares saved script bytes](#verify-a-saved-script). |
| `servers-restart --place lobby [--confirm]` | Dry run by default; `--confirm` restarts the live servers. |
| `studio-fonts` | On [Linux](setup.md#linux), download the fonts and the default sky of Roblox Studio from Roblox, so pictures show interface text and the sky. A dry run without `--confirm`. |
| `key-check` | Check the Open Cloud key: scopes and access to every configured place. |
| `claude-plugin [--install] [--config-dir DIR ...]` | Generate, and with `--install` install, the Claude Code plugin. |
| `uninstall` | Remove owned plugin/startup and preserve workspace data. |
| `projects add NAME WORKSPACE` | Register an initialized game workspace in the collection selected by `--root`. |
| `projects list [--limit 50] [--offset 0]` | Page through the catalog without opening game indexes; maximum limit is 500. |
| `projects status NAME...` | Compact observed status of selected projects; `--all` explicitly selects the whole catalog. |
| `projects run NAME...` | Supervise selected independent game bridges together; Ctrl+C stops this group's supervisors. |
| `projects stop NAME...` | Request shutdown for selected supervisors; other group members keep running. |
| `projects remove NAME` | Remove a catalog entry only; do not uninstall or stop its workspace. |
| `packages --place lobby` | List packages that contain scripts, with the last revision published through StudioWorkflow. |
| `package-publish --place lobby --package NAME [--confirm]` | Dry run by default; `--confirm` exports from Studio and uploads a new package version. |
| `package-refresh --place lobby --package NAME\|all` | With Studio open, cache the published version of a package as the offline edit base. |
| `package-create --file FILE --name NAME --group ID\|--user ID [--confirm]` | Dry run by default; `--confirm` uploads a `.rbxm` as a new package. |

Use `--wait-ready [SECONDS]` on `apply`, `rebase`, `changes`, `checkpoint`, `studio-save` or `studio-publish` to wait for a fresh Edit inventory before doing the work. A bare flag waits up to 120 seconds. It has no effect on the [autosave fallback](studio.md#interpret-the-windows-autosave-fallback). For publication the flag selects the source observer. Omitting it preserves headless cloud operations and offline inspection. An unavailable observer reports its state, reason, heartbeat age and a recovery command.

Open, save, close, batch apply and wait-ready stream progress events to interactive stderr. Pass `--progress` to receive these events through a pipe. Stdout contains the final JSON result.

`finish` with a save request rechecks the selected files and owner before submission. A concurrent change can invalidate the earlier comparison. Review the files and any previous receipt before deciding on another operation.

A confirmed apply returns `confirmed_sha256`. A timeout returns the operation ID and exits nonzero, including when Studio acknowledged the write but observation is pending. Inspect `operation ID` (MCP `history` with `operation`). Do not resend under uncertainty. `unchanged` means the local file already equals the observed source. An existing operation is identified by `operation_id` in the error.

The bridge hands out one queued operation per heartbeat. After each one the plugin asks for the next at once, so several queued script edits can be applied back to back. With nothing queued it sends one heartbeat per second. The Team Create observer does the same. While its queue is empty the bridge calls it through `.studio-workflow/tc-PLACE.call`, a file whose time changes with every queued edit, so that the first one does not wait for that second either. `checkout` takes a file out of the queue while no heartbeat has handed it out. An edit that was stored while no editor was ready waits too, until `release` or a later `apply`. The hold starts again with each `checkout`, and only an `apply` made after it ends it. With automatic sync, an edit that was undone, deleted or saved again while it waited does not leave either: the next scan sends what the file holds by then, or nothing. This exchange covers script delivery only.

Batch apply pins one source and each known destination's initial observed hash. It waits for each target (120 seconds by default) and applies the delivery timeout separately. If the first place cannot confirm the pinned source, the remaining places are skipped. Later destination failures are reported independently. Open sessions stay available for reuse.

For cross-place publication, inspect `payload_diff.paths` in the dry run. Declare the expected differences with `--only`; confirmation refuses unexpected script paths or incomplete evidence. A completed inventory retained after disconnect can serve as a historical comparison. Same-place publication has no independent observed baseline for a script comparison. Publication always sends the entire saved cloud version. The timestamp on an offline history record tells you when the workspace last checked the cloud version. A new dry run checks it again.

`init --place` adds mappings to an existing workspace; omitted aliases remain. An existing alias cannot change Place ID, and one ID cannot have multiple aliases. The same checks for other installed plugins apply to additions. Setup preserves installation identity, key, source state and settings, and reports all configured aliases, `place_ids` and `port` in its JSON result. Existing bridge processes do not reload configuration; restart the affected bridge and reopen Studio after adding a place.

For `projects` commands, `--root` identifies the collection directory containing `studio-workflows.json`, not an individual game's source tree. `status`, `run` and `stop` require project names or `--all`, never both. A status failure for one project is reported alongside successful observations of the others and returns nonzero; an offline but valid project is still a successful observation. Group startup validates all selections before launching anything and rejects duplicate roots, installation identities, ports and Place IDs. Reassigned installations must be removed and registered again. Catalog mutation is serialized; adding or removing an entry never starts or stops a bridge.

Use per-workspace login startup or group execution for a given workspace. `projects stop` has the same limitation as `stop`: login startup starts the supervisor again at the next login, and an independently launched `serve` has no supervisor to stop. Project status is based on the local index and heartbeat freshness; run `doctor` against the actual workspace when a live connection check is needed. Collection paths reveal local directory names, so review the catalog before sharing it.

Every command that takes `--place` for one script or for Studio may leave it out when the workspace has one place. Publishing and server restarts always name it.

An option with JSON (`--json`, `--batch`, `--steps`, `--targets` and the others of `play-test`) takes the text, `-` for standard input or `@FILE`. UTF-8 with or without a mark, the UTF-16 of PowerShell and both line endings are read. Text in another code page, as `echo` in `cmd.exe` sends it, is refused and nothing runs: its letters could only be guessed. Prefer `-` or `@FILE` where a shell drops quotes, as Windows PowerShell does.

## Read several scripts

Paths start under `studio/<place>/Files/`. A full path such as `studio/lobby/Files/ReplicatedStorage/Config.luau` works too, in every tool that takes a script file: `place` may then be left out, and one that names another place is refused. Only use `paths` when the loaded `read` or `read_script` schema supports it. Otherwise use `read_script` with one `path`, `start` and `lines` per range. A batch can look like this.

```json
{"place":"lobby","paths":["ReplicatedStorage/Config.luau",{"path":"ServerScriptService/Main.server.luau","start":12,"lines":20}]}
```

For CLI `read --place lobby --batch -`, pipe just the array in `paths`. Use 1–16 entries, one-based `start` (default 1) and 1–200 `lines` (default 80). Each file must be a regular, unlinked file up to 4 MiB. The text budget per range is the smaller of 16,000 characters and its equal share of 32,000. Check each range for truncation and `inventory_state`. These are local files and can include unsent edits.

Call MCP `place_diff` with `{"place":"lobby"}` to get the current `cursor`. On the next read, supply that integer as `since` for the same place. Pass each new cursor back while `more` is true. The default `limit` is 40 (1–100). Expect observed script events (`added`, `changed`, `removed`) with paths and timestamps. Check `inventory` for freshness. Use `changes` for local differences and `history` for source versions.

## Edit with Studio closed

Most edits need only the [shortest way](#shortest-way-per-task). The steps here are for an edit that has to be reviewed or proven operation by operation.

The [Team Create observer](mcp.md#team-create-observer) already exchanges edits with collaborators while Studio is closed. It uses the signed-in Studio account. The 1.6.1 [save through Team Create](studio.md#save-through-team-create) uses that connection too. Only the separate [saved-version read](#verify-a-saved-script) in this flow needs Open Cloud access.

1. Inspect `status` for the intended place. Reuse the connected observer even if Studio is running on another place. On a [change of owner](studio.md#work-alongside-the-owner), preserve pending work and revalidate the session before writing. A live process can still have stale sync or a read-only session. Check collaborators, holds, pending operations, outbound pauses and conflicts. Never join or take over a session to save.
2. Require fresh, complete Edit inventory and a writable session. For a manual edit use `hold(action="checkout", place="lobby", path=PATH)` or CLI `checkout --place lobby --path PATH` before reading the source. Record the base, original file hash, session, epoch and script identity. Stop on unexpected changes.
3. Use `read_script` for the needed range, edit the held file under `studio/lobby/Files/` and check the exact diff. Record the intended SHA-256 before delivery. Use `check_syntax` or CLI `syntax --place lobby --path PATH` and complete any required tests before delivery. Leave `Source/` alone.
4. Apply the reviewed edit once with `apply(place="lobby", path=PATH)` or CLI `apply --place lobby --path PATH`. Check the [observed operation](#what-the-evidence-proves), including identity and hashes. For automatic sync, use `wait_synced` with the intended paths. If uncertain, preserve the operation ID and inspect it before any further write.
5. **Save request (1.6.1).** After checks and delivery, verify the updated host and observer and the same unambiguous Edit owner, session and epoch. With save permission, use `studioworkflow studio-save --place lobby` or `studio(action="save", place="lobby")` once if no request is pending or already made. Leave Studio closed and omit notes. Inspect [the result](studio.md#save-through-team-create). On refusal or uncertainty, preserve the session and diagnose without resending.
6. **Content.** With read permission, [verify the receipt's exact version](#verify-a-saved-script) against the intended hashes and any [supported instance fields](#verify-saved-properties-and-attributes). A server echo, reread of the observer document or local export cannot prove that the edit was saved. If no version or access is available, report what was delivered and what remains unverified. Never create artificial edits or publish to obtain proof.

## Change scripts

Use `change` only with approval for the edits and their delivery. Start with clean, writable, unheld scripts in a fresh Edit inventory. For work that needs a hold, a review before delivery or a test before sending, use [checkout and apply](../README.md#daily-use) instead. This example **writes and syncs** in a workspace with automatic sync enabled. Pass the object to MCP `change` or pipe it to `studioworkflow change --json -`.

```json
{"place":"lobby","edits":[{"path":"ReplicatedStorage/Config.luau","old":"Rounds = 3","new":"Rounds = 4"}]}
```

- Supply 1–16 distinct `.luau` paths, one replacement per file. Nonempty `old` must match exactly once. `new` must differ, can be empty and cannot contain NUL. Each `old` and `new` pair together can contain up to 1,048,576 characters. Add `sha256` per edit to pin the expected source. Each input file and the combined updated UTF-8 text must fit in 1 MiB. Links, pending operations, paused delivery, blocked packages and uncertain identity can prevent the edit.
- `check` defaults to `"syntax"`, the only option. Staging uses `luau_check` before writing. A missing or incomplete check blocks the write. No Play runs, even if the report classifies a config-only change. Per-file locks and fresh checks protect the base, session, epoch and script identity.
- `sync` defaults to `true` and must match workspace `auto_sync`. With manual sync set `"sync":false` for a local write. `timeout` is the delivery wait in seconds (default 30, range 0–120). A zero wait still allows delivery.
- `save` defaults to `false`. With automatic sync, save authorization and permission to read saved content, add `"save":true,"confirm":true` to the final batch only. Check the loaded host and [active Edit owner](studio.md#save-once-in-edit). If Studio owns Edit, wait for its owner to end Play. Publishing requires separate approval and a separate operation.

**Team Create batch result (1.6.1).** The batch stays bound to the scripts, session, epoch and original Edit inventory. `delivery: "observed"` covers the edit. For the receipt require `save: "saved"`, `save_via: "team-create"`, `receipt_confirmed: true` and a positive integer `save_version`. The [direct save](studio.md#save-through-team-create) has different field names. For a verified batch require `ok: true` and `saved_content: true`. All intended script hashes must match that exact version and local checks must still hold. `saved_content: false` means a proven mismatch and `null` means the comparison is inconclusive.

If the Edit inventory changes, preserve any local edits and inspect history without replaying the batch. A change after possible dispatch but before receipt confirmation leaves the save [unconfirmed](studio.md#save-through-team-create). If only the content check fails, including an inventory change during that check, the confirmed receipt still stands. With `receipt_confirmed: true` and `saved_content: null`, report the save as confirmed and content as unverified even when `ok: false` (`saved_content_unverified`). Never repeat the save.

Read `phase`, `delivery`, `sync`, `save` and any `rollback`. Local writing, delivery, the save request and content verification have separate outcomes. `local_only` leaves the files for later review. `observed` can survive a failed save. A failed write can restore earlier local writes. After a sync failure, restoration requires evidence that dispatch has not occurred and the original base and identity still match. Look for `no_dispatch_observed` and `restored` on every affected path. A concurrent edit can produce `preserved_conflict`.

A partial rollback leaves the batch on hold. Compare all its files before releasing any of them. On `unknown`, `write_unconfirmed`, a missing reply or a partial rollback, preserve the files and inspect [operation history](#investigate-an-uncertain-write), `changes`, named-path `wait_synced` and [saved hashes](#verify-a-saved-script). Never replay the batch on a timeout. There is no remote rollback.

### Create scripts from new files

Saving a file never creates a script. After the user asked for the new scripts in the place, one call creates them from the files:

```text
apply(place="lobby", create=true, paths=["ReplicatedStorage/Shop.luau", "ReplicatedStorage/Shop/Items.luau", "ServerScriptService/Main.server.luau"])
```

Creation reserves the instance name across script classes. If another client is creating that name, wait for its observation and check identity and source before making a new request.

From a terminal, `call apply --json '{"place":"lobby","create":true,"paths":["ReplicatedStorage/Shop.luau"]}'` does the same (`--json -` reads the object from the standard input).

- The ending gives the class: `.luau` a ModuleScript, `.local.luau` a LocalScript, `.legacy.luau`, `.server.luau`, `.client.luau` and `.plugin.luau` a Script with that RunContext. A script with children is `Shop.luau` beside the folder `Shop/`. There is no `init.luau`: a file with that name becomes a script named `init`.
- A call takes 1 to 100 files. Missing folders are created, a script goes before the ones under it, and a module goes before the scripts that require it. Each instance leaves once, through the editor that has the place (the observer or the open Studio).
- `wait` is the time of the whole call, 45 seconds by default. When it ends, the files that did not leave come back as `refused`. Call again with the same paths: what is already there stays as it is.

| `state` | Meaning |
| --- | --- |
| `created` | `confirmed: true` when the bridge observed the script with the exact text of the file. The file has its base from then on, so later saves are sent like any other. `confirmed: false` says why in `reason`. With `delivery: "partial"` the editor kept a part of it from Team Create, `warnings` say what it knows and the rest of the call stopped. |
| `already_exists` | The place has this script. Nothing was sent. `same_source` compares the text. |
| `refused` | Nothing was sent for this file, and `reason` says why: a sibling with the same name, a hold, a parent or required module that is missing, a file that cannot be read, or a call that stopped before it. |
| `unknown` | It left and no valid answer came back, and the place was not seen holding it. The rest of the call stopped. Look for it with `get_instance`. It is never sent again by itself. |

`ok` is true only when every file is in the place with its own text. `folders` lists the folders that were created. A pause refuses the whole call. Nothing is kept for later: with no editor, in Play or during a handoff nothing is sent. Creating never replaces, renames or deletes a script, and a file that is gone deletes nothing. An edit of an existing script that requires a new one waits for it, so call `wait_synced` with every saved path afterwards. Whether a [saved version](#verify-a-saved-script) holds the scripts is a separate question.

## Diagnose the installation

`doctor` returns `checks` with `name`, `ok` and `detail`. A failing check adds a suggested `fix` with platform quoting. `next` is the first suggestion. Review its target and effects before proceeding. Repeat `doctor` after an authorized repair.

The service check tells apart:

| Detail | Fix |
| --- | --- |
| No bridge is listening | `run` (an MCP client also starts it). |
| `/health` timed out | The bridge may be activating a large snapshot: retry, then read `serve.log` and run `update`. |
| The program on the port closed the connection | If it is this workspace's bridge, read `serve.log` and run `update`; otherwise free the port or `init --port PORT`. |
| HTTP error such as 401, or an invalid answer | Verify the intended workspace, bridge identity and authentication. Preserve other processes. Coordinate any port or configuration change with the owner during maintenance. |

In `serve.log` each error of the bridge is one line of fixed fields, with nothing from its message, which can hold a path or a source:

```json
{"failure": {"at": "2026-01-02T03:04:05Z", "phase": "maintenance", "file": "bridge.py", "line": 3490, "type": "OperationalError", "code": "SQLITE_BUSY"}}
```

`at` is UTC. `phase` is `serve` (the bridge did not start, or ended), `maintenance` (the scan that sends saves), `checkpoint` or `request`. `file` and `line` are the last place inside StudioWorkflow, in the version that ran. `code` tells apart errors of one type, such as `SQLITE_BUSY` (another process holds the index) and `SQLITE_IOERR` (the disk), and is a system error number for the others. A `TimeoutExpired` in `checkpoint` is a Git command that took too long. Any other output of the bridge that this log does not recognize appears as `[diagnostic omitted]`. In a terminal, `serve` also prints the message.

`latency` holds `health_round_trip_ms` and each place's `heartbeat_age_seconds`; a reachable service check also has `round_trip_ms`. `warnings` lists slowness that does not fail a check: a `/health` reply over 1 second, or a ready place whose last plugin heartbeat is more than 15 seconds old. Shorter silences are normal while the plugin rescans or backs off; a place goes offline after `heartbeat_timeout_seconds`. On Windows, doctor reads the TCP listener table, so a stopped bridge is reported at once instead of after a connection timeout.

## Recover without interrupting other sessions

Use the launcher's own environment and the project's workspace. Replace `demo` with the configured alias. These commands inspect different parts of the system.

```sh
studioworkflow --version
studioworkflow --root "WORKSPACE" doctor
studioworkflow --root "WORKSPACE" status --place demo
studioworkflow --root "WORKSPACE" changes --place demo
studioworkflow --root "WORKSPACE" verify --place demo --limit 20
```

| Symptom | What to inspect |
| --- | --- |
| A healthy bridge with offline sync | MCP `bridge_running` concerns the listener. For the selected alias inspect `places[alias].observer` and `places[alias].sync` separately. CLI `status` reports heartbeat age when known. A missing sync report, an active process or a cached Studio record cannot establish Edit readiness. Follow [heartbeat recovery](#recover-an-expired-heartbeat). |
| A window vanished, changed ID or shows `responsive: false` | Preserve the old identity for investigation. Wait for responsiveness, then repeat only the [StudioWorkflow list and state reads](mcp.md#target-a-running-studio). Match the configured place, responsive window, ID, mode and available targets again. A busy window can lack identity information. If the choice remains ambiguous, leave the action pending. |
| MCP session expired | Preserve pending paths, holds, operation IDs, exact Play IDs and existing reports privately. A connector failure says nothing about the outcome of a submitted write. Use the CLI reads above if available. Ask the session owner to restore that connection when safe. Recheck versions, workspace and inventory. A new server may no longer recognize old job IDs. Never restart a shared server, connect a second proxy or resend a mutation to test recovery. |
| Local index busy | CLI `index_busy` / `database_locked` suggests `retry_after_seconds` (2 seconds). The MCP server has a 3-second retry budget for selected reads, including `status` and `changes`. Let the writer finish. Check `history` and any returned operation ID before deciding what remains. A write may have reached the queue before the reply failed. Never delete SQLite files or retry a write blindly. |
| A capture rejects the player or source | Omit `players` entirely, even for one player. Use an optional simulated `user` and an explicit local `file`, authorized `source: "saved"` or, with `connect`, `source: "live"`. Split multiplayer behavior checks from [single-player recording](recording.md#pick-the-input-and-the-player). Never switch the source silently. |

Keep the observer, bridge and Studio session intact. A suggested `connect`, `update` or `studio` action `open` can affect other users or deliver pending work. A CLI version identifies only that launcher. Check the loaded connector's tool list and schemas separately. When in doubt, continue on a disposable file outside the mirror.

## What the evidence proves

Use one record per intended path or property. Include the place, session and observation time in the private record. Recheck after a disconnect or edit.

| Evidence | What it establishes | What to check next |
| --- | --- | --- |
| Local file in `Files/` | Bytes on disk. A new file may have no observed instance or base. | Inspect `changes` and `verify_sync` together. Check `local_only`, `missing_local`, `differing`, ambiguity and their counts. A bounded list can omit the requested path. Treat a stale `Source/` or `studio_changed` value as unknown. |
| `queued` or `delivered` | The bridge accepted work or handed it to the observer. | Use `history` with `operation` or CLI `operation ID`. Resolve [uncertain writes](#investigate-an-uncertain-write) before further action. |
| `applied` operation | The bridge recorded an application result. A direct MCP `apply` can return `confirmed: false` while observation is missing. | Read the operation by ID. Leave it unconfirmed until the intended source is observed. Never apply again to check. |
| Observed operation | Require `observed`, `current_identity_matches` and `source_matches_requested`. Compare both `requested_sha256` and `confirmed_sha256` with the intended bytes. | `historical_confirmed_sha256` can outlive a later change. Recheck the current session, epoch, instance and dependencies. |
| Current sync | [`wait_synced`](mcp.md#waiting-for-a-save) with explicit `paths` compares stable local text with the observed `Source/` copy for `in_sync`. Check each `sha256` and `inventory_age_seconds` against a fresh, complete Edit inventory. | `applied` refers to an operation. `local_matches_place` reflects the difference list. Verify each expected file still exists. Even equal text cannot establish which write produced it. |
| Live instance operation | `local_ok` describes the observer's copy. An edit can be `sent` or `partial` with `server_confirmed: false` and `save_confirmed: false`. | Inspect `delivery.status`, warnings and `not_replicated`. Verify each property independently against authorized remote and saved observations. Do not replay the batch. |
| Save request | A confirmed Team Create receipt (1.6.1) identifies a positive version number. A direct `save_place` receipt describes Studio's response. | Check [the original outcome](studio.md#save-once-in-edit). An accepted task or newer timestamp cannot replace a receipt. Avoid another write even if the reply is lost. |
| Saved version | Plain `studio-saved` reports `script_edits` and `latest_version`. `safe_to_close` can be true even without an applied operation. | [Interpret the timing evidence](studio.md#interpret-the-windows-autosave-fallback), [verify script content](#verify-a-saved-script) and inspect intended instance properties independently in the same version. Publication is a separate action. |

MCP `changes` gives up to 50 files with their hashes. A longer list has `total`, `by_state` and 200 files per page without hashes; `next_offset` is the `offset` of the next page.

For CLI `changes` and `verify` or MCP `changes` and `verify_sync` check `inventory.state` and `inventory.age_seconds`. Only `current` represents active observation. `stale`, `absent` or missing inventory data needs a fresh inventory. Age refers to contact or the last snapshot. In a change entry, `studio_changed: "unknown"` cannot settle a conflict.

| Change state | What to do |
| --- | --- |
| `unknown` | Wait for the first complete inventory. |
| `local_only` | Check the exact path. A save never creates a script, so [create it from the file](#create-scripts-from-new-files) when it belongs in the place. |
| `unbased` | Compare the local and observed versions. Review identity, then [rebase](#resolve-a-conflict) before any delivery. |
| `modified` | Check the local change, base and any Studio change before delivery. |
| `place_ahead` or `deleted_in_studio` | Resolve the remote change or deletion deliberately. Preserve local files and history. |

`line_endings_only: true` in an entry means that the file and the place differ only in CRLF against LF. The count of those entries has the same name in CLI `changes`. The files of a place keep the exact text of its scripts. A file without a base that holds the same code as its script with other line endings takes the text of the place, unless a checkout holds it, so later saves of it are sent. One that another program holds open waits for the next inventory and stays `unbased` until then. This is what happens to a CRLF file whose script was just created from a long string of Luau, which always holds LF. The replaced text stays in history. For a file that has a base, line endings alone are no edit: nothing is sent, neither side is rewritten, and the next edit of the code is sent exactly as saved, with its line endings. An explicit `apply` still sends the text of the file.

### Prepare files during a pause

`pause-outbound` (MCP `pause_sync` with `paused: true`) keeps every saved file of a place here, also while the place is offline and after a new session. Preparing files, `changes`, `verify_sync`, `check_syntax`, `search` and reads go on. `changes` and `verify_sync` answer `outbound_paused: true` and compare the files with the place as it is observed now, when `inventory.state` is `current`. `search` says in `search_tree` which copy it read: `Files`, or `Source`, the last text seen in the place, with `observed`. `read` reads `Files`.

Ending the pause sends the saved files, so it is a release. While there are any, `unpause-outbound` and `pause_sync` with `paused: false` name them and leave the pause as it is. With `--send` (MCP `confirm: true`) they leave. [Hold](#resolve-a-conflict) a file first to keep it here: a hold outlives the pause. With `auto_sync` off nothing leaves by itself, and the pause ends at once.

The files leave one by one, each with its own check against the place. A set that must go in or stay out together belongs in one [`change`](#change-scripts), up to 16 files: when another editor touches one of them before the files are written, the refusal names it and no file is changed. If the process dies between two files, all of them stay on hold and nothing is sent. `changes` lists the ones already written: `apply` sends one, and `hold` with `action: "rebase"`, `keep: "studio"` and then `action: "release"` takes the text of the place back.

### Deliver linked edits

Hold the affected files **before editing**. By default, automatic sync can keep a consumer `waiting` or `blocked` when it recognizes a static `require` of a module with outstanding local edits. Manual `apply` can also refuse the consumer, even with `force`. A `required_module_pending` or `required_module_blocked` refusal queues nothing for that attempt and does not submit the dependency.

1. Inspect the reported `module` in `changes`, `verify_sync` and history. For a pending operation, wait for confirmation. For a held local edit, keep the hold until review and authorization. Never follow an `apply` hint blindly.
2. Resolve a missing instance, changed identity, missing base or conflict separately. A new local file alone cannot create the required module: [create it](#create-scripts-from-new-files) first. Review any [rebase](#resolve-a-conflict) before delivery.
3. Check the module's identity and observed source in a current Edit inventory. Recheck the consumer and its history before considering a manual delivery. Automatic sync may already have resumed.

The scan recognizes simple paths and some local names. Dynamic references, entirely absent modules, unreadable sources and scripts over 2,000,000 characters can escape detection. Traversal is bounded and one path can go first in a cycle. Each write stands alone. Verify all intended paths even after a successful delivery.

### Verify a saved script

Use the receipt's version when known. If it exceeds the reader's limit of 2^53 − 1, retain the exact number and report content as unverified. Never round it or substitute the latest version. If the version is unknown, an authorized `studio-saved --place demo` can identify a candidate. Compare that exact version with the intended bytes. A match proves only the selected scripts in that version. It cannot identify the writer, supply a missing receipt or establish an earlier version's contents. Reuse completed comparisons for the same place, version, paths and hashes. Avoid repeated downloads while the version stays unchanged.

The following CLI example assumes [read access](setup.md#open-cloud-key) to version 42 and a configured `demo` alias. With an Open Cloud key it also takes a matching `rbx_query`. Without a key, the Studio account signed in on this computer reads the version and answers the hash of each script. `targets` always need the key. Replace the version, alias and path with the ones you verified.

```sh
studioworkflow --root "WORKSPACE" studio-saved --place demo --version 42 --path ReplicatedStorage/Inventory.luau
```

For the same read through MCP `studio` in that workspace, use the following arguments.

```json
{"action":"saved","place":"demo","version":42,"paths":["ReplicatedStorage/Inventory.luau"]}
```

Both read a separate copy of that Open Cloud version and compare complete UTF-8 `Source` bytes against a snapshot of local scripts from `studio/demo/Files/`. Repeat `--path` or list up to 32 canonical script paths in `paths`, with at most 256 path segments in total. For a single path, `--sha256` (MCP `sha256`) accepts the full 64-digit hexadecimal digest of the intended bytes in place of a local snapshot. Preserve line endings. Omitting `--version` (MCP `version`) selects the latest save at lookup time. A version requires at least one path or supported target. The digest requires exactly one script.

The saved file can be up to 512 MiB. The reader allows up to 4,000,000 characters per script and shares a budget of 1,024 queries and 120 seconds across the inspection. For a large selection, compare smaller batches against the same version and keep the expected bytes unchanged.

Require `ok: true`, the intended `version` and `contained: true` for every requested entry in `scripts`. With `newer_version`, a later save is known that this read did not compare. Check `expected_sha` and `saved_sha`. A `false` result means different bytes. A `null` result means unverified. Inspect `reason`. If the reader times out or loses its reply, pending paths can stay null while earlier comparisons remain available. Missing or ambiguous paths, unsupported pages, exceeded limits and failures before a report also leave affected content unverified. Resolve the cause and repeat a read against the **same version**. Never send a write as a diagnostic.

Script hashes cover only the selected bodies. For saved Play, compare `place_source.version` and omit overlays. A cached filename, clipped property, successful Play or autosave timestamp cannot establish persistence.

### Verify saved properties and attributes

**1.6.1.** With authorized saved-version read access and a matching `rbx_query`, inspect the loaded `studio` schema for `targets`. Use those alone or combine them with `paths` in one read of the same version. `change` only checks scripts. This example uses synthetic data.

```json
{
  "action": "saved",
  "place": "demo",
  "version": 17,
  "paths": ["Workspace/Logic.luau"],
  "targets": [
    {"path": ["Workspace", "Door"], "class": "Part", "property": "Anchored", "type": "Bool", "expected": true},
    {"path": ["Workspace", "Door"], "class": "Part", "attribute": "Label", "type": "String", "expected": "A"}
  ]
}
```

For CLI use `studioworkflow studio-saved --place demo --version 17 --path Workspace/Logic.luau --targets -`. Send only the JSON array of targets on stdin. Keep values out of shell history, logs and shared reports. Without a version, the read selects the latest version once for the entire request. Omit paths, targets, version and digest together for a timing check.

- Each target needs the exact sequence of names from the root, the class, type, expected value and exactly one property or attribute. Avoid duplicate fields and conflicting classes. Use up to 32 targets in 64 KiB, 256 name segments overall for targets, 32 per path and 128 UTF-8 bytes per segment. No dots, slashes, surrounding whitespace or disambiguation suffixes.
- Only stored `Bool` properties qualify. Attributes support `Bool`, `String` (up to 1024 UTF-8 bytes), `Int32` and `Float64` with an exact integer expectation of magnitude below 2^53. Decoded UTF-8 text cannot establish the original binary representation.
- Check the place, version, each zero-based target `index` and its `contained` result. True confirms equality in that copy, false reports an observed type or value mismatch, and null leaves the field unverified. Inspect `reason` when present. Missing values, ambiguous paths or incomplete decoding cannot establish defaults. Only a complete match gives `ok: true`. The CLI exits with 1 on a mismatch, an inconclusive comparison or an error. Target results omit the expected and observed values.
- This read neither saves nor identifies the author. A matching path and class cannot exclude recreation of an instance. Keep missing receipts unresolved. A comparison never authorizes closing Studio or publishing.

## Review duplicate names

Use `verify_sync` or CLI `verify` with a current inventory. Compare `ambiguous_groups` and `ambiguous_scripts` with the bounded `ambiguous` examples. Over MCP `ambiguous` holds the groups in active code: send `full: true` for the others. `ambiguous_by_category` breaks the counts down by `active_code`, `storage` and `other`. Location helps prioritize review. A script in ServerStorage can be a live dependency.

The 1.6.0 Studio plugin and Team Create observer can identify a duplicate outside packages using a unique saved `ScriptGuid`. Check `guid_identified_scripts` and the current returned path. Keep the generated suffix intact. The plugin must negotiate GUID support with the bridge and read a valid, nonzero GUID unique among observed scripts. Old plugins, inaccessible or repeated IDs and package members can remain ambiguous. After an upgrade reload the plugin when safe and wait for a fresh inventory. Never address a duplicate by ordinal, guess its identity across sessions, or rename mirror files. For unresolved siblings, review references with the owner before an authorized rename in Studio. Refresh the inventory and verify again.

## Recover an expired heartbeat

The observer process and the sync inventory have separate health checks. An observer can still be `live` while the bridge reports `offline`. A prior `studio-open` record can also outlive the window. Neither state proves that a write reached Studio.

Inspect optional `last_error`, `last_end` ([why the session ended](mcp.md#session-ends-and-a-settled-copy)) and `exit_reason` in MCP observer status and the local `tc-ALIAS.json`. Check timestamps in the local observer log. A process can disappear before recording a reason: the next `status` or `connect` then records `exit_reason` `unrecorded`, once nobody holds the observer lock and that exact process is gone, also while the bridge is stopped. One explicit `connect` starts the bridge and joins again. An unexplained exit establishes neither its cause nor the outcome of an outstanding write. Preserve the logs privately and reconcile pending operations without replaying uncertain writes.

Read `reason` alongside `heartbeat_age_seconds`. The bridge distinguishes no session, disconnection and an expired heartbeat. For expiry it can identify the Studio plugin or Team Create observer, last mode and age. If the observer is calling in but the index is busy, let the current write finish. Once contact resumes, `refreshing` still means the bridge needs a fresh inventory. Keep independent file-based recordings separate from recovery.

During a [1.6.1 handoff](studio.md#after-a-manual-close), distinguish two bridge responses.

- `Another observer session is already active` can reflect a temporary overlap or unverified exit. Leave the current owner in place. Let the plugin handle any brief wait and inspect ownership if the conflict persists.
- `Observer session ended` means that protocol 3 session ID is permanently retired for this place. A higher epoch or bridge restart cannot restore it. Preserve the queue, leases and history. Resume only with a distinct verified session and its own complete Edit inventory.

A save made while no editor has the place open waits. `status` counts it in `waiting_edits` and names it in `waiting_edit_paths`, `apply` answers `waiting_for_editor` with `deferred: true`, and the bridge sends it when an editor opens the place, or after the `release` of a file put on hold before it left. A script that changed there meanwhile becomes a conflict instead. An edit already in the queue also survives Play and Stop: it goes when Edit is back, if the script did not change. Files saved together go in one batch, a module before the scripts that require it.

1. Record the workspace and alias. Inspect MCP `status` for the bridge, observer, sync state and reason. A stopped bridge can yield a top-level `next` suggestion. For an offline place with a reachable bridge, look for `places[alias].next`. Review suggestions before acting. Run `studioworkflow --root "WORKSPACE" doctor` in the matching environment. Check the listener, heartbeat age, version warnings and whether the intended session is in Edit. Do not infer that Studio closed from a missed heartbeat.
2. If Studio rejects a private or reserved address, check the installed plugin's permission for the configured local bridge and its exact host and port. A healthy local CLI or a different plugin's connection does not establish this plugin's access. Keep the listener local. Do not disable Studio protections, expose a port, share the bridge key or change accounts.
3. Preserve pending files and holds. For a brief gap with a running bridge, [`offline_wait`](mcp.md#waiting-for-a-save) can keep an existing sync check open. An offline checkout cannot establish a fresh base. A file saved without a hold can be sent when contact resumes. Do not force an apply, retry a possibly delivered write or assume a hold succeeded. Continue independent [local Play](play-test.md#which-place-it-plays) on an immutable file with overlays off.
4. Coordinate recovery with the existing session's owner. Check whether the bridge is reachable and which observer, if any, owns that place. Reuse a healthy observer. On `waiting_for_edit`, keep work outside the mirror. If Studio closes before the bridge observes the new complete Edit inventory, [automatic recovery](studio.md#after-a-manual-close) stops for this handoff. Avoid takeover, forced disconnect, restarting shared processes or opening Studio as a repair. Never remove lock, database, lease or status files to clear an error.
5. After authorized recovery, use `studioworkflow --root "WORKSPACE" wait-ready --place demo --timeout 60` with the correct alias. Require a fresh, complete Edit inventory. Recheck `changes`, holds, conflicts and [uncertain operations](#investigate-an-uncertain-write) before resuming. Use `verify_sync` to compare the observed inventory with local files. Check [saved content separately](#what-the-evidence-proves). If the heartbeat expires again, report the state and timing without sensitive logs.

## Recover an incomplete inventory

A snapshot can show the expected script count while a record is still arriving in chunks. `Incomplete snapshot: record transfer still in progress` means activation was refused. Keep the last observed tree and pending edits intact. Do not apply, publish from that evidence, clear the database or combine chunks from different sessions.

1. Check `status --place ALIAS` and `doctor`. Wait once with `wait-ready --place ALIAS --timeout 120` for a fresh, complete Edit inventory. The observer must finish or submit a fresh snapshot. A previous session or epoch cannot supply the missing piece.
2. If the problem repeats, inspect the relevant bridge or observer diagnostic for transport, encoding and size errors. Coordinate a fresh connection only when safe. Preserve history and local changes across the reconnect.
3. For a file collision, compare the original instance names and ancestors. Different spellings can resolve to the same path after Unicode normalization or case folding. Even replacing the spelling of one observed name can block activation. Preserve both sources. Have the owner choose a clearly distinct instance name in Studio, then request a fresh inventory. Do not rename mirror files or normalize their paths by hand.
4. After `ready`, run `verify --place ALIAS` and inspect `changes` and any prior operations before resuming. Check [unresolved sibling names](#review-duplicate-names). Review the rename suggestion with the owner.

## Reduce an oversized local edit

Before queuing a write, the bridge checks that the complete script record fits in **16,000,000 bytes of UTF-8 JSON**. It combines the edited source with the last observed `path`, `instance_path`, `metadata`, `sync_status` and `native_path`. JSON escapes and field names count. Leave room for metadata changes before the next observation.

`Reduce the local edit` means that attempt created no operation and sent nothing for this file. Keep the checkout and preserve the original edit. Check `status --place ALIAS` for a blocked path in `sync_issues` and inspect the file's `history` for earlier operations. If delivery is [uncertain](#investigate-an-uncertain-write), stop there.

With a fresh, complete Edit inventory, hold the file before shortening the source in `Files/`. Automatic sync can try again on the next save. Review `changes`, the base and the instance identity before an authorized `apply`. Use `resume --place ALIAS --path PATH` only to clear an investigated autosync block. It preserves the checkout and normal conflict checks. For a size error in the observer's inventory, see [Team Create observer transport](#team-create-observer-transport).

## Resolve a conflict

When a diagnostic says “run rebase”, the StudioWorkflow MCP tool is `hold`. Both forms below can change local files and the base. Choose one only after authorization, a fresh Edit inventory and a review of the affected file. Replace the sample path with the exact relative path you verified.

```json
{"action":"rebase","place":"demo","path":"ReplicatedStorage/Inventory.luau"}
```

```sh
studioworkflow --root "WORKSPACE" rebase --place demo --path ReplicatedStorage/Inventory.luau
```

Start without `keep`. If a replacement instance has the same text, verify its identity and ownership independently. Never rebind based on a matching hash alone. For a reviewed choice of one whole version, MCP accepts `"keep":"local"` or `"keep":"studio"`. The corresponding CLI switch is `--keep local` or `--keep studio`.

**Studio left without saving the place.** When a place opens again with the text from before an edit that Studio had taken, the file keeps the edit. After a crash the edit is sent again by itself. When Studio was closed normally, or the place uses the Team Create observer, the file is reported in `sync_issues` and waits: `apply` sends the edit again and `rebase` with `keep=studio` takes the older text of the place. A text that the place never had before counts as a change made in Studio, and the file follows it.

1. Read `changes --place lobby` and inspect the affected local file plus observed `Source/`. A failed write leaves local work intact.
2. Run `rebase --place lobby --path PATH` while the observer is ready. A clean merge updates `Files/`, advances the base and holds the file. Inspect the result, then `apply`.
3. If `rebase` returns `conflict`, open its private conflict JSON. It contains base/local/Studio versions and may contain a proposal with markers. Resolve the source deliberately. Never send conflict markers as an automatic retry.

Status compares base, local and Studio hashes to identify which side advanced. When only identity changed, inspect the replacement. Only an explicitly authorized overwrite should use `apply --force` (MCP `force: true` requires `confirm: true`). It uses the latest observed source and identity as the compare-and-swap base. A concurrent change, ambiguity, outbound pause, package restriction or outstanding operation can still block delivery.

For overlapping edits, write your reviewed resolution into `Files/PATH` (or keep the local file as is when it should win) and run `rebase --keep local`: it records the current Studio version as the base, binds the current instance identity and holds the file; then `apply`. To drop the local edit instead, `rebase --keep studio` writes the Studio version into `Files/PATH`. Both archive the discarded version in history. The normal checks still reject another concurrent change.

## Investigate an uncertain write

For a plugin instance edit, use `operation ID` with the `instance_request_id` or `history --instances --place ALIAS --limit 10`. Follow [recovery by receipt](backends.md#recover-a-lost-reply). The following file checks concern script operations.

On removal, the bridge checks the file it actually moved out of `Files/`. If an editor has already saved another version or a crash interrupted the move, look for `.workflow-remove-*/saved` beside the script. Keep both versions until you have compared them to the current mirror and history. That temporary file has no script extension. The bridge cannot detect every write through a descriptor kept open after the final check.

A multi-place `apply` pins the source and checks each target separately. Preserve the operation ID on timeout, an owner change or a missing reply. `applied` with `observed: 0` still needs a matching observation. A rename cannot make that pending delivery disappear. Review the old and new path, current identity and local history before editing. For a partial rollback, keep the holds protecting unresolved files and inspect their current contents. A new local edit can have superseded the attempted change.

`delivered` means the bridge handed out an operation. A timeout or inventory reset can leave it `uncertain`. Inspect `operation ID`, the observed source and the current session. Never resend an uncertain write, force it or resume delivery under uncertainty. Preserve history and database rows.

- **Same session.** The bridge can accept a result for that operation from the active session at its current epoch. A fresh observation can also confirm `applied` when the place, path, unambiguous instance ID and requested source all match.
- **Later epoch in the same session (protocol 2+).** A complete snapshot showing the exact original base for that same unambiguous instance and path can expire the operation as `epoch_fenced`. Seeing the base in the original epoch leaves the outcome uncertain.
- **New session (protocol 2+).** Instance IDs are local to a session. A complete snapshot can mark the old uncertain operation `superseded` if the unambiguous script at the same place and path exactly matches the current local file. This confirms present agreement only. The previous delivery remains unproven. If the files differ, the operation stays uncertain.

## Team Create observer transport

The observer sends its bridge requests directly to `127.0.0.1`. It bypasses system proxy settings to keep the bridge key on the local connection.

The Studio plugin and the [Team Create observer](mcp.md#team-create-observer) send the same requests to the bridge, protocol version 3, and the bridge checks both alike. The rules in this section are the observer's own. The plugin is named where it differs.

- **Record size.** A script record may be at most 16,000,000 bytes of UTF-8 JSON, as it arrives and again as the bridge stores it after normalizing it. The stored form is the longer one. The observer measures every record of a snapshot or of a flush before its first request. A record over the limit sends no inventory request: no removal, no batch and no snapshot start.
- **Large removals.** A request body is limited to 768 KiB. When the removed paths of one flush do not fit one request, as after a large folder is deleted or renamed, the observer sends no removal. It sends a full snapshot in the same session, and the bridge keeps every path until that snapshot is complete. The plugin sends its removals in one request.
- **Confirmation.** The observer counts inventory as sent only when the answer has `ok` as the boolean `true`. That covers `/snapshot/start`, `/snapshot/batch`, `/record/chunk`, `/snapshot/finish` and `/changes`. Any other answer is a failure.

During a `bridge_error`, [limited local reads](mcp.md#read-the-observer-during-a-bridge-error) require a verified live observer with `offline_reads: true`. Its Team Create session can survive loss of the bridge session. The local view and undo labels cannot confirm sync, operation history or a save. Writes and exports stay blocked.

The observer's `bridge_error` describes its last failed exchange with the bridge. Check `places[ALIAS].observer.bridge_error` in MCP `status` while the observer is live, or `observer.bridge_error` in an MCP `connect` response that includes the observer. Plain CLI `status` omits this field. Use `status --mode health` for observer diagnostics. The next successful exchange clears it. After a failure the observer gives up the bridge session, waits and sends a complete snapshot in a new bridge session. The place is not ready until that snapshot is complete. Read the message to tell two cases apart:

- It names a script and the 16 MB limit. The refusal came before the first request, so the bridge received nothing of that snapshot or flush. `Files/` and `Source/` keep the last complete inventory. It repeats until that script is split or shortened in Studio.
- Anything else can fall between requests the bridge had already accepted. Those stay applied, and the next complete snapshot reconciles the inventory. Do not expect files written by an accepted request to be put back.

Starting a fresh snapshot, including one that replaces a large removal request, expires queued writes as `not_delivered`. A delivered write awaiting a result becomes `uncertain`. [Reconciliation depends on the session and epoch](#investigate-an-uncertain-write). Until the snapshot is complete the bridge hands out no write and removes no path.

After `not_delivered` or `epoch_fenced`, automatic sync may queue a new operation once the normal delivery checks pass. Wait for `wait-ready --place ALIAS` to report a fresh, complete Edit inventory. Inspect `operation ID`, the file's `history`, `changes` and `status` before any manual action. If a newer operation exists, inspect it instead of applying again. Treat a `rejected` write as a [conflict](#resolve-a-conflict). Never replay an `uncertain` operation or change a live game to diagnose delivery.

## Restore an older version

```sh
studioworkflow history --place lobby --path ReplicatedStorage/Inventory.luau
studioworkflow export-version HASH --output /tmp/Inventory-recovered.luau
studioworkflow checkout --place lobby --path ReplicatedStorage/Inventory.luau
```

Compare the exported version with the current file. Copy the intended source into `Files/`, then apply it through the same base/identity checks. Export alone does not change Studio.

The service periodically archives local changes and checkpoints ready observed inventories. History is recovery material, not a complete game backup, and is not automatically pruned.

## Limits

- This is a source bridge. It is not a complete DataModel exporter, a game backup or a Rojo project generator.
- The active observer or plugin must receive a Team Create change before the bridge can observe it. A reconnect refreshes the complete inventory. Private Drafts stay under Roblox's own workflow.
- Scripts with [unresolved duplicate names](#review-duplicate-names) cannot be written through the bridge. Case or Unicode collisions can stop activation. See [inventory recovery](#recover-an-incomplete-inventory). Reserved Windows names and trailing spaces are percent-encoded.
- A script record allows 16,000,000 bytes of UTF-8 JSON in at most 100 inbound chunks. Outbound operations allow at most 1,000 chunks of 32,000 characters. See [local size refusals](#reduce-an-oversized-local-edit) and [observer inventory errors](#team-create-observer-transport).
- Readiness and Studio observations describe one point in time. A save alone is not proof of delivery, so use the operation result when confirmation matters.
- What the observer reports (heartbeats, snapshots, operation results, console lines) is committed without a disk sync. A power loss can drop the latest reports, and the observer's next full snapshot rebuilds them. Copies into `Files/`, handing out a queued operation and user actions keep the full sync.
- Automatic sync is for trusted local files. Treat a coding agent's save as a possible Studio edit. Use `checkout`, or turn automatic sync off, when you review intermediate work.
- The tests cover runtime behaviour with HTTP integration tests and a mocked Luau plugin. Real Studio permissions, Windows login startup and Team Create still need a try on the machine that will use them.

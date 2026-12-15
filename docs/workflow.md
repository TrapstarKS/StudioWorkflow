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

Relative script paths come from `search` or the mirrored tree. They are file paths such as `ReplicatedStorage/Inventory.luau`, not dot-separated instance paths. Script kinds have different suffixes: `.luau`, `.local.luau`, `.legacy.luau` or a RunContext suffix. Unsafe name characters are percent-encoded; use the returned path unchanged.

`search` matches word prefixes across the path and source, with all query terms required. It searches registered current files in path order, capped at 50 results and 500 characters per excerpt. `--observed` uses the ranked Studio source index. Neither search mutates sync state. `--full` adds diagnostic information; use it when the compact state is insufficient.

`read` defaults to 60 lines and 16,000 source characters; maximums are 200 lines and 64,000 characters. `next_line` identifies remaining text. `partial_line` means the last line was cut by the character cap; increase the cap or read that line with local tools. The observed hash refers to Studio's indexed version, not the current local file.

## Command reference

| Command | Purpose |
| --- | --- |
| `init --place lobby=123 --agent both --startup` | Configure plugin/workspace and explicitly enable agent integration/login startup. |
| `init --place trade-hub=456` | Add a place while preserving existing mappings; restart the game's bridge and Studio afterward. |
| `run` | Supervise the bridge in the foreground; one supervisor per workspace. |
| `serve` | Run only the HTTP bridge, useful with your own process manager. |
| `stop` | Request supervisor shutdown; a login service may restart it. |
| `doctor` | Read-only configuration, index, plugin and authenticated service diagnostics, with a `fix` for each failing check. |
| `status [--place lobby]` | Full observed freshness, pending work and blocked-file details. |
| `wait-ready --place lobby [--timeout 120] [--progress]` | Wait for a complete, fresh Edit-mode inventory. During transfer, counts show received and expected scripts. |
| `search "term" [--place lobby] [--limit 5] [--observed]` | Search current Files or indexed Source. |
| `read --place lobby --path PATH [--start 1] [--lines 60]` | Read current Files with bounded output. |
| `changes --place lobby` | Compare editable files to observed Studio versions. |
| `verify [--place lobby] [--limit 20]` | Compare every local file with the last observed place source, and list ambiguous scripts. Read-only. |
| `console [--place lobby] [--since SEQ] [--level error] [--source edit\|server\|client] [--contains TEXT]` | Studio Output lines the plugin forwarded, from Edit and Play. `--since` takes the previous answer's `next`. |
| `syntax [--place lobby] [--path PATH ...]` | Compile every local script like `loadstring` and list syntax errors. Needs `luau_check` from `tools/`. |
| `rbxl --file FILE [--action tree\|find\|get\|export]` | Inspect a `.rbxl`, `.rbxm`, `.rbxlx` or `.rbxmx` file offline. Needs `rbx_query` from `tools/`. |
| `checkout --place lobby --path PATH` | Hold the base before reading and editing. |
| `apply --place lobby --path PATH [--wait [SECONDS]]` | Queue one compare-and-swap update and wait for matching source observation. The default is 20 seconds, a bare flag gives 60 seconds and zero returns immediately. |
| `apply --places lobby,arena --path PATH` | Deliver the first alias's local source to each listed place. Open offline places as needed and report each confirmed hash or failure. |
| `operation ID` | Inspect the actual delivery outcome. |
| `rebase --place lobby --path PATH` | Prepare a three-way merge; a clean result stays held for review. |
| `rebase --place lobby --path PATH --keep local\|studio` | Settle a reviewed conflict with one whole version (also binds a changed Studio identity); `local` then needs `apply`. |
| `update` | Reinstall this game's Studio plugin and skill copy from the current code and restart its bridge. |
| `release --place lobby --path PATH` | Release a hold without sending. Local changes are reconciled/preserved. |
| `resume --place lobby --path PATH` | Clear an investigated autosync block; normal identity/base checks still apply. |
| `pause-outbound [--place lobby] [--reason TEXT]` | Block outbound delivery; inbound observations continue. |
| `unpause-outbound [--place lobby]` | Remove the outbound pause. |
| `history --place lobby --path PATH` | List archived observed/edited versions for a script. |
| `export-version HASH --output /new/file.luau` | Export an archived version to a new file; refuses overwrite. |
| `checkpoint --place lobby` | Save the current observed inventory to a private local Git checkpoint. |
| `payload-diff --place DEST --from SOURCE` | Compare complete observed script inventories by path, source and selected metadata. |
| `studio-publish --place DEST [--from SOURCE] [--only PATH ...] [--confirm]` | Preview or explicitly publish the entire saved cloud version. Cross-place confirmation requires the expected script paths. |
| `publish-history [--place DEST] [--limit N] [--offset N]` | Read workspace publication receipts and the last cloud version observed by this workspace. |
| `studio-open`, `studio-save`, `studio-saved`, `studio-close` | Open, save and close a place's Studio. See [Studio control](studio.md#open-save-and-close). |
| `servers-restart --place lobby [--confirm]` | Dry run by default; `--confirm` restarts the live servers. |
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

Use `--wait-ready [SECONDS]` on `apply`, `rebase`, `changes`, `checkpoint`, `studio-save` or `studio-publish` to wait before doing the work. A bare flag waits up to 120 seconds. For publication the flag selects the source observer. Omitting it preserves headless cloud operations and offline inspection. An unavailable observer reports its state, reason, heartbeat age and a recovery command.

Open, save, close, batch apply and wait-ready stream progress events to interactive stderr. Pass `--progress` to receive these events through a pipe. Stdout contains the final JSON result.

A confirmed apply returns `confirmed_sha256`. A timeout returns the operation ID and exits nonzero, including when Studio acknowledged the write but the observer is still catching up. Inspect `operation ID` before retrying. `unchanged` means the local file already equals the observed source. An existing operation is identified by `operation_id` in the error.

The bridge hands out one queued operation per heartbeat. After each one the plugin asks for the next at once, so several queued saves are applied back to back; with nothing queued it sends one heartbeat per second.

Batch apply pins one source and each known destination's initial observed hash. It waits for each target (120 seconds by default) and applies the delivery timeout separately. If the first place cannot confirm the pinned source, the remaining places are skipped. Later destination failures are reported independently. Open sessions stay available for reuse.

For cross-place publication, inspect `payload_diff.paths` in the dry run. Declare the expected differences with `--only`; confirmation refuses unexpected script paths or incomplete evidence. A completed inventory retained after disconnect can serve as a historical comparison. Same-place publication has no independent observed baseline for a script comparison. Publication always sends the entire saved cloud version. The timestamp on an offline history record tells you when the workspace last checked the cloud version. A new dry run checks it again.

`init --place` adds mappings to an existing workspace; omitted aliases remain. An existing alias cannot change Place ID, and one ID cannot have multiple aliases. The same checks for other installed plugins apply to additions. Setup preserves installation identity, key, source state and settings, and reports all configured aliases, `place_ids` and `port` in its JSON result. Existing bridge processes do not reload configuration; restart the affected bridge and reopen Studio after adding a place.

For `projects` commands, `--root` identifies the collection directory containing `studio-workflows.json`, not an individual game's source tree. `status`, `run` and `stop` require project names or `--all`, never both. A status failure for one project is reported alongside successful observations of the others and returns nonzero; an offline but valid project is still a successful observation. Group startup validates all selections before launching anything and rejects duplicate roots, installation identities, ports and Place IDs. Reassigned installations must be removed and registered again. Catalog mutation is serialized; adding or removing an entry never starts or stops a bridge.

Use per-workspace login startup or group execution for a given workspace. `projects stop` has the same limitation as `stop`: a login service can restart the supervisor, and an independently launched `serve` has no supervisor to stop. Project status is based on the local index and heartbeat freshness; run `doctor` against the actual workspace when a live connection check is needed. Collection paths reveal local directory names, so review the catalog before sharing it.

## Diagnose the installation

`doctor` returns `checks`, each with `name`, `ok` and `detail`. A failing check adds a `fix`: a command to copy, with `--root` and quoting for the platform (on Windows the path uses forward slashes, so it pastes into cmd, PowerShell and Git Bash). `next` is the first failing check's fix; apply it and run `doctor` again.

The service check tells apart:

| Detail | Fix |
| --- | --- |
| No bridge is listening | `run` (an MCP client also starts it). |
| `/health` timed out | The bridge may be activating a large snapshot: retry, then read `serve.log` and run `update`. |
| The program on the port closed the connection | If it is this workspace's bridge, read `serve.log` and run `update`; otherwise free the port or `init --port PORT`. |
| HTTP error such as 401, or an invalid answer | Another program or another workspace's bridge uses the port, or the key changed: stop it or `init --port PORT`, then reopen Studio. |

`latency` holds `health_round_trip_ms` and each place's `heartbeat_age_seconds`; a reachable service check also has `round_trip_ms`. `warnings` lists slowness that does not fail a check: a `/health` reply over 1 second, or a ready place whose last plugin heartbeat is more than 15 seconds old. Shorter silences are normal while the plugin rescans or backs off; a place goes offline after `heartbeat_timeout_seconds`. On Windows, doctor reads the TCP listener table, so a stopped bridge is reported at once instead of after a connection timeout.

## Resolve a conflict

1. Read `changes --place lobby` and inspect the affected local file plus observed `Source/`. A failed write leaves local work intact.
2. Run `rebase --place lobby --path PATH` while the observer is ready. A clean merge updates `Files/`, advances the base and holds the file. Inspect the result, then `apply`.
3. If `rebase` returns `conflict`, open its private conflict JSON. It contains base/local/Studio versions and may contain a proposal with markers. Resolve the source deliberately. Never send conflict markers as an automatic retry.

Status compares base, local and Studio hashes to identify which side advanced. When only identity changed, inspect the replacement. An explicit `apply --force` uses the latest observed source and identity as the compare-and-swap base. A concurrent change, ambiguity, outbound pause, package restriction or outstanding operation can still block delivery.

For overlapping edits, write your reviewed resolution into `Files/PATH` (or keep the local file as is when it should win) and run `rebase --keep local`: it records the current Studio version as the base, binds the current instance identity and holds the file; then `apply`. To drop the local edit instead, `rebase --keep studio` writes the Studio version into `Files/PATH`. Both archive the discarded version in history. The normal checks still reject another concurrent change.

## Investigate an uncertain write

`delivered` means the observer received an operation; `applied` means an acknowledgment or matching source/identity confirmed it. A timeout after delivery can become `uncertain`. Look at `operation ID`, the observed source and the current session.

Do not clear database rows or retry the same intent blindly. Reconnect inventories can verify whether the intended source arrived or fence a previous epoch. Once the actual outcome is established, `rebase` or `resume` may be appropriate. Instance identity changes require inspection even if the path stayed the same.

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
- The Studio session has to receive a Team Create change before the bridge can observe it. A reconnect refreshes the complete inventory. Private Drafts stay under Roblox's own workflow.
- Scripts that share a name under one parent are marked ambiguous and cannot be written through the bridge. File names that collide when case is ignored stop activation. Reserved Windows names and trailing spaces are percent-encoded.
- A script record is limited to 16 MB of UTF-8 JSON, in at most 100 inbound chunks. Outbound operations allow at most 1,000 chunks of 32,000 characters. Escaping and metadata count toward the record size. An oversized record stops the inventory with a diagnostic: split that script, or edit it in Studio.
- Readiness and Studio observations describe one point in time. A save alone is not proof of delivery, so use the operation result when confirmation matters.
- What the observer reports (heartbeats, snapshots, operation results, console lines) is committed without a disk sync. A power loss can drop the latest reports, and the observer's next full snapshot rebuilds them. Copies into `Files/`, handing out a queued operation and user actions keep the full sync.
- Automatic sync is for trusted local files. Treat a coding agent's save as a possible Studio edit. Use `checkout`, or turn automatic sync off, when you review intermediate work.
- The tests cover runtime behaviour with HTTP integration tests and a mocked Luau plugin. Real Studio permissions, Windows login startup and Team Create still need a try on the machine that will use them.

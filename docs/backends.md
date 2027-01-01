# One place, several ways to work

Start with `studioworkflow status --mode health --place lobby` or `status(mode="health", place="lobby")`. In a catalog, use `project/alias`. Verify `place_id`. Read `places[alias].routes`, then choose the smallest operation that proves the result you need. See the [before and after matrix](compatibility.md), [MCP reference](mcp.md#instances-in-any-state) and [kiustudio contract](kiustudio-integration.md).

## Picking an editor

A Studio window, a Team Create connection and an inventory are different kinds of evidence. A window can offer Server without Edit. An observer can be live while its connection to the bridge has failed. A file can contain a new edit that no editor has seen.

1. `edit_owner.read` checks the workspace index, session, epoch, inventory generation, heartbeat, mode, observer record and process lock as applicable. `routes.authority` identifies the sync owner. A blank authority can still allow Studio MCP inspection. The legacy `instance_api` flag describes only the observer API.
2. `capabilities.plan` selects candidate routes for an instance operation. `capabilities.describe` also summarizes script delivery, live export, save, scratch execution and undo. Status does not open Studio, join Team Create or retrieve a saved place to test availability. `check_session` and `check_copy` require a fresh check on use.
3. `connect`, when approved, can reuse a plugin, a verified Studio MCP window or an observer. A new Team Create join still needs a free session and the observer's checks. Look at `connection`, `studio.targets`, `edit_state` and `edit_refusal`. In Play or while refreshing, `connected` may only mean access to the existing session. `studio-mcp` alone supplies no file inventory.
4. `mcp_route` checks the requested target and pins a write to one editor. `backend` selects a transport. `expect` can pin the Edit session. The opaque `edit_session` covers session and epoch. Each in-flight plugin request additionally checks the inventory. Reread values when the owner changes.
5. `mcp_batch` checks paths and dependencies, bounds replies and reports each item separately. A successful prefix of a batch may remain even if another item fails. Check `results`, `not_read`, `path_changed`, `unverified_properties` and `delivery` as applicable.

| Need | Route | Proof to keep |
| --- | --- | --- |
| Edit tree, search or selected properties | Current observer or negotiated plugin, eligible Studio MCP, then a saved copy on transport failure | `source`, `age_seconds`, returned paths and values |
| Inspect Play | Studio MCP with a unique target and verified window | `target`, `temporary` and pinned `studio_id`. A runtime read cannot fall back to a file |
| Change an instance | One writable observer, plugin or verified Studio MCP Edit | Check the specific fields in the same editor. In Studio check `undo_step`. A live result cannot prove a save |
| Copy a subtree | `routes.operations.clone` in Edit. Studio can copy verified scripts. The observer accepts trees without scripts | Inspect `path`, `cloned_from`, descendants and any script observations. Check the separate undo evidence |
| Execute code | Observer scratch with `read_only: true`, or separately confirmed live code via observer or Studio MCP | Verify scratch isolation or inspect actual effects. Code can fail after an earlier change |
| Deliver scripts | Bridge and a complete Edit inventory | Compare file hash, identity, operation and observation. Check conflicts before resuming |
| Run an independent test | Headless `play_test` with a disposable `file` or authorized `source: "saved"`. Live export requires the observer | Keep the exact `run_id`, source, overlay paths, errors and assertions |
| Work offline | Local files, index, snapshots, `check_syntax` or `rbxl_query` with available binaries | Record the file and age. A saved copy may predate every unsaved change |
| Check a saved version | Explicitly authorized `studio` action `saved` with an exact version and selected hashes or typed targets | Version and individual comparisons. Open Cloud access is separate from editor access |

A denial by an editor ends the request. No automatic route publishes, forces a disconnect, stops a Play or asks another editor to repeat an uncertain write. An active or joining observer can prevent `execute_luau` even during `waiting_studio`. A window listing can still be available. Check `routes` before relying on it. A paused bridge blocks plugin edits and observer delivery. Direct Studio tools have separate permission checks. Never switch tools to evade a pause.

## A short editing session

In an authorized disposable workspace, use one alias per request. Replace the example paths with current ones. The following CLI calls use the same handlers as the MCP tools. The short MCP tool `instances` uses actions `tree`, `find`, `get`, `set`, `create`, `clone` and `delete` for these operations.

```sh
studioworkflow call find_instances '{"place":"lobby","under":"Workspace.Map","class":"BasePart","name":"Door","properties":["Anchored"],"limit":6}'
studioworkflow call get_instance '{"place":"lobby","backend":"plugin","path":"Workspace.Map.Door","properties":["Anchored","Name","Tags"]}'
```

For a permitted change to that exact Studio instance, use the value just read. Add `expect` with the current `edit_session` when available. Omitting `backend` lets the host choose a compatible editor. An explicit selection never falls back.

```sh
studioworkflow call set_properties '{"place":"lobby","backend":"plugin","path":"Workspace.Map.Door","if_properties":{"Anchored":false},"properties":{"Anchored":true}}'
studioworkflow call get_instance '{"place":"lobby","backend":"plugin","path":"Workspace.Map.Door","properties":["Anchored"]}'
```

`if_properties` compares the representation returned by the Studio executor, including values rounded to three decimals. A difference, an unreadable property or an incompatible backend refuses the change. It does not protect against a replacement with identical values. Use one `set_properties` per conditional edit. For independent edits, `edits` accepts up to 100. `Name` renames, `Parent` moves, `Tags` sets the list, and `Attributes` applies named changes. Check instance references by their current paths. Resolve ambiguous siblings before editing. Use [script creation from files](workflow.md#create-scripts-from-new-files) to keep source and identity checks.

### Copy a subtree

Read the original and its intended parent. Check the active Edit session and obtain approval for this exact copy. For example, in a disposable place where the plugin advertises both `instances` and `instance_clone`, use this request for one approved copy.

```sh
studioworkflow call clone_instance '{"place":"lobby","backend":"plugin","path":"Workspace.Map.Door","parent":"Workspace.Map","name":"SideDoor","confirm":true}'
```

The short tool is `instances` with `action: "clone"`. Without `parent` or `name` the copy keeps the corresponding original value. Use `expect` to pin the editor or session. The call accepts a single source, with no property overrides. Leave `backend` at `auto` or choose `plugin`, `studio` or `observer`. No route can clone into Play or another place.

The whole tree must be archivable. Select a destination outside that tree. Both Studio routes compare script source with editor text and require valid, unique `ScriptGuid` values. The executor refuses a copy if Studio reuses a GUID. The [observer](kiustudio-integration.md#cloning-in-edit) refuses trees containing scripts. Check [the returned paths](mcp.md#clone-an-instance) in the same editor. A new sibling with the same name can change the original path too. Inspect both trees and verify references separately.

## Plugin transport

The installer includes the static `studio_instances.luau` executor inside the Studio plugin. The generated plugin and Studio MCP use the same Luau implementation. The plugin accepts only a fixed set of structured operations. It never evaluates submitted Luau. Clone and delete each require confirmation. A Studio recording must start before a plugin edit. A failed commit cannot confirm a change. Studio MCP can operate without a distinct recording. Check `undo_step` before relying on Studio Undo. Remote `undo` is specific to the observer's shared history.

```mermaid
sequenceDiagram
    participant C as CLI or MCP
    participant B as Authenticated bridge
    participant P as Studio plugin
    P->>B: Protocol 3 inventory offering instances
    B-->>P: Negotiated capabilities
    C->>B: POST /instance/request once
    B-->>C: ID and queue state
    P->>B: Edit heartbeat with session and epoch
    B-->>P: One request with ID and deadline
    P->>P: Validate, execute and check results
    P->>B: POST /instance/result
    C->>B: POST /instance/status with same ID
    B-->>C: Result or delivery state
```

- Both the listener and the inventory must offer `instances`. Cloning also needs the session capability `instance_clone`. Old plugins keep their script protocol. The optional Rust listener also needs the matching [helper contract](../core/README.md). A listener change waits for in-flight instance writes.
- The queue is stored in SQLite, limited to 16 pending requests per place and one handed out at a time. Workers return promptly. A long poll can wake the plugin. Only a matching Edit heartbeat can take the request. The handout is committed durably and excluded from cached heartbeat replies. Repeated heartbeats cannot replay a write.
- The client sends a request once and polls its ID. Budgets are 10 seconds for reads and 20 for edits, with a protocol ceiling of 30. Cancelling can retire queued work. Once dispatched, an interrupted wait cannot establish rollback. Refresh, epoch change or disconnect invalidates the previous inventory's work.
- A result delayed beyond the dispatch deadline can still settle a timed-out write for 120 seconds after expiry. The original place, session, epoch, inventory and ID must still match. An expired or replaced owner cannot confirm it. A late reply never reopens refused requests. A new ID cannot override an unknown result for an identical edit in the same inventory.
- A per-place file lock coordinates Studio MCP Edit calls with queue admission and dispatch across clients. The bridge checks the lock again before handout. A direct Studio edit, save or close cannot overtake a pending or uncertain plugin edit in that inventory. No database transaction spans the Studio call. This does not lock a user's manual edits.
- Queue payloads can contain script source. Keep the workspace state private. Compaction removes expired reply bodies after a grace period of 120 seconds, in bounded batches. A compact write record keeps the ID, request fingerprint, operation, state and outcome to prevent re-enqueue. The public history omits request bodies, raw replies, fingerprints and session identifiers.

## Recover a lost reply

When a plugin edit is pending or uncertain in the current inventory, status shows `instance_unsettled`. A direct Studio Edit call, save or managed close must wait. Reads and script sync have their own checks.

1. Keep the original `instance_request_id` from the response or error. Use `studioworkflow operation ID` or `history(operation=ID)`. If the response was lost, use `studioworkflow history --instances --place lobby --limit 10`. Pass `--before ID` from `next_before` for older records. CLI and MCP read the same index. The instance page contains plugin writes only.
2. A queued request can still run. `delivered` means handed out. `completed` means a response arrived. Inspect `outcome` separately. A recorded refusal before delivery gives `not_sent`. A restored edit can give `refused`. `partial`, `unknown` and `uncertain` require inspection. A missing ID or an expired body proves no failure.
3. Do not repeat the request. Read the same instance and properties from the intended editor. Check changes and Studio history with the owner. Unknown delivery blocks queued writes and automatic handoff for that inventory. A new complete inventory allows new decisions. It cannot prove what happened to the old edit.
4. Keep separate evidence for local text, queue admission, dispatch, application, observation in Edit, replication and persistence. A plugin receipt never establishes replication or saving. For script operations check [what the evidence proves](workflow.md#what-the-evidence-proves). For a missing save receipt keep the editor open and follow [save recovery](studio.md#save-once-in-edit).

## Native validation after review

Use a disposable authorized test place and a second distinct place. Keep production data, publishing, account changes and paid services outside the test.

1. [Update](setup.md#update) the host, plugin and skill. Verify the installed copies with `doctor`. Check a complete inventory and the place ID. Exercise plugin reads with Studio MCP unavailable. Try an old plugin separately and verify `sync_only`.
2. In Edit, create a disposable folder and part with `create_instance`. Read properties, attributes and tags, then change one value manually. Check that a stale `if_properties` refuses and that a fresh one applies. With specific approval, clone the folder and compare both returned paths and descendant counts. Check the Studio recording and the owner's Undo. For an approved script copy, verify that a distinct GUID was assigned and both files appear in the inventory. Record a refusal if the editor reuses an ID. With permission, verify a move, rename, reference and confirmed deletion on the fixture.
3. Open a script in the Studio editor, make overlapping edits on both sides and inspect the conflict. Check a local file delivery with `finish` and compare the editor text. Create a new script under a verified parent with `apply(create=true)`. Confirm the observed hash and RunContext.
4. Use two MCP clients and two windows. Verify that a pinned call reaches only its Place ID. A busy or ambiguous window must refuse a mutation. Lose a reply in an isolated test harness and check the receipt and number of executions. Keep the other client's session alive.
5. With approval start Play. List windows and DataModels. Read a known runtime-only object with `target` and `studio_id`, inspect Output and verify the same object is absent in Edit. Do not interrupt the test. After the owner ends it, wait for a fresh Edit inventory before new delivery.
6. After an authorized manual close, observe `auto_reconnect`. With a compatible observer, check its session, lease count, inventory and saved state separately. Reopen only after coordinating release of the observer. Repeat with the optional Rust service if deployed. Record platform, versions, source and discrepancies without secrets.

## Local bridge measurements

[The measurement script](../tests/measure_bridge.py) builds a disposable protocol 3 inventory with 3,000 scripts spread over 64 folders. It checks each query result. Warm search looks for one match, the wait asks for one path and a count of other differences, and verify compares the whole inventory. Single change sends one updated source via `/changes`. The script waits out the normal file safety interval before warm measurements.

Run each checkout separately using the same interpreter. From the new checkout use `python tests/turn.py -- python tests/measure_bridge.py --scripts 3000 --rounds 20 --checkout BASE_FOLDER` for the base and omit `--checkout BASE_FOLDER` for the working tree.

Linux x86-64, Python 3.12.14, SQLite 3.53.1, folder watch disabled. Three runs per revision in the order base, new, new, base, base, new. The third pair used the final bridge. Each cell shows the range of the three run medians for 20 warm samples, in milliseconds. Each full inventory was timed once per run.

| Local operation | 1.8.7 (`393ee52`) | During integration |
| --- | ---: | ---: |
| Search | 27.72–38.98 | 10.62–11.31 |
| Wait with other changes | 37.31–61.55 | 12.88–13.53 |
| Verify | 33.75–36.62 | 10.53–11.40 |
| Idle scan | 15.34–17.35 | 10.26–10.89 |
| Single change | 4.44–6.00 | 2.10–2.56 |
| First inventory | 4,495–5,626 | 4,664–5,705 |
| Repeated inventory | 1,797–1,980 | 1,742–1,972 |

Median CPU time for a single change fell from 3.65–4.53 ms to 1.67–2.17 ms. Verify used 33.76–36.63 ms before and 10.53–11.40 ms during integration. Both inventory ranges overlap. In the last pair the first inventory was slower (5,705 ms versus 4,495 ms) and the repeat took 1,776 ms versus 1,829 ms. No consistent speedup was measured for full inventories. These are local development measurements, sensitive to machine load and storage. They do not measure Studio, network, a private engine, rendering or hundreds of thousands of instances. The [scale tests](../tests/test_bridge_scale.py) also check cache invalidation, path collisions and work per edit.

### Initial inventory after the follow-up audit

The plugin filters scripts one service at a time and reuses each encoded row for sizing and transmission. The bridge takes a shorter path only for a new place with absent `Files` and `Source` trees, empty script, base, identity, operation and lease tables for that place, validated paths and an open transaction. It checks those tables once, groups disk work by directory, syncs editable files and preserves history and the search index. A returning inventory reads in bounded groups. Existing files and held paths retain the normal conflict checks.

The first import must never replace a file created concurrently. On Windows the initial rename fails if the file exists. On POSIX the bridge uses hard links or an exclusive rename on supported volumes. If neither is available, or if the folder changes mid-write, inspect local files and the failed inventory before continuing. A failed transaction can leave complete files on disk. The next inventory compares them before any update.

A separate set of six runs compared the tree immediately before this audit (including the earlier integration above) with the audited implementation, in the same order and environment as above. These are medians of three runs per side. The repeated queries use the median of 20 calls in each run. The bridge receives synthetic records directly, so these measurements exclude plugin work, HTTP and Studio.

| Local operation, ms | Before audit | After audit | Change |
| --- | ---: | ---: | ---: |
| First inventory, elapsed | 4,703 | 2,967 | −36.9% |
| First inventory, CPU | 8,403 | 6,132 | −27.0% |
| Repeated inventory, elapsed | 1,704 | 1,387 | −18.6% |
| Repeated inventory, CPU | 2,013 | 1,775 | −11.8% |
| First scan | 374.28 | 349.73 | −6.6% |
| Search | 11.31 | 10.70 | −5.3% |
| Wait with other changes | 13.63 | 12.86 | −5.6% |
| Verify | 11.24 | 10.74 | −4.4% |
| Idle scan | 10.49 | 10.88 | +3.7% |
| Single change | 2.59 | 2.77 | +7.1% |

The initial inventory took 4,691–4,771 ms before and 2,862–2,974 ms after. Idle scans and single updates took slightly longer in these samples. CPU time for one update was similar at 2.016 and 2.007 ms. Small differences can vary with filesystem and host load.

## Large tree check

Run `python tests/turn.py -- python tests/measure_instances.py` with Lune on PATH. [The fixture](../tests/measure_instances.py) creates 400 folders with 500 children each and checks the last child's exact path, the scan count and absence of truncation. With Lune 0.10.5 the executor scanned 200,400 descendants and returned one result (167 characters in the JSON reply). The Lune process took 5,762 ms in the follow-up audit. This includes building and dumping the entire simulated tree, outside the reply. Studio frame times and real network latency remain unmeasured.

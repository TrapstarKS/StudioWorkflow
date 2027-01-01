# The kiustudio integration

Use this map when changing the Team Create observer or headless Play. It describes the calls in this checkout.
The Python host owns routing, files and the local index. The Rust adapter in [tc](../tc/) owns the live connection
and the Play processes. Studio's plugin and Studio MCP are separate routes.

## Compatibility

[Cargo.toml](../tc/Cargo.toml) and [Cargo.lock](../tc/Cargo.lock) pin `studioworkflow-tc` 1.8.7 to kiustudio
`8d46eeb098cc8533dbb758200d6da14d9d3bbcfb`. This is the only revision targeted here. Keep the following together
when testing a replacement.

| Dependency | What to exercise |
| --- | --- |
| `kiu-net`, `kiu-core` | Guarded join, polling, drafts, save acknowledgements, place I/O, reflection, DOM and undo |
| `kiu-engine` | Luau Edit, Play, stepping, input, gaps and profiling |
| `kiu-render` with `scene`, `kiu-gui2d`, `kiu-mesh`, `kiu-texture`, `kiu-csg`, `kiu-audio` | Scene and UI capture, assets, geometry and audio |
| `kiu-avatar` | Development tests |
| Patched `rustls`, `rbx_dom_weak`, `luau0-src`, `rbx_binary` | Team Create transport, instance identity, Luau and file round trips |

Building these two binaries requires access to the private repository. The public tools and optional Rust bridge
build independently. For installed packages see [native tools](setup.md#native-tools).

## One observer per place

1. [main.rs](../tc/src/main.rs) checks the bridge and `kiu_net::guard` evidence for the open place.
   `LiveSession::connect_guarded` takes the universe, place, mode and a last check before joining.
   `Client::with_session` attaches a `DraftStore`. Poll through `State::Joining` and `JoinStage` until
   `take_ready_dom` supplies the place. A takeover applies only to the first attempt.
2. The main loop owns the `kiu_core::Doc` with `record_bridge` enabled. `Session::pump` sends local
   `DomEvent` values through `Client::push_local` and polls for remote updates. `Observer::send_changes`
   uses the document version to avoid unchanged scans. [Layout](../tc/src/paths.rs) can reuse tree structure
   for the same document serial and tree version. Source, script identity, RunContext and metadata can still change.
3. [edit_owner.py](../studioworkflow/edit_owner.py) reconciles the alias, place, mode, process identity and
   lifetime lock with the bridge's session, epoch and inventory. The status file is
   `.studio-workflow/tc-ALIAS.json`. The observer holds `tc-ALIAS.observer.lock`. MCP clients track their own use
   under `tc-ALIAS.users/`. Disconnecting one user must preserve a shared observer while others remain.
   `edit_session` names the route and a digest of the session and epoch. A new epoch invalidates a pinned write.

### Script synchronization

[Bridge](../tc/src/protocol.rs) talks to the workspace bridge over authenticated loopback. A protocol 3 envelope
carries `place_id`, `session`, `epoch`, `mode`, `protocol_version` and `request_id`. Snapshots add `snapshot_id`.
Send `/snapshot/start` with a count, `/snapshot/batch` with scripts and `/snapshot/finish` before incremental
`/changes`. Each `Record` has `path`, `instance_path`, `source`, `sync_status` and `metadata`. The adapter checks
the encoded record and its stored representation against 16,000,000 bytes. It uses `/record/chunk` for large records
and keeps inventory requests within 768 KiB. Deletions must fit one change set or be reconciled by a snapshot.
A transport retry of a bridge receipt keeps the serialized request and its ID.

`/heartbeat` carries work for the observer. For an existing script, `Observer::apply` checks the target and baseline,
uses `commit_draft` and checks `server_text` for the expected source. Large operations use `/operation/chunk` and
the observer reports through `/operation/result`. An echo for one script proves nothing about other instance changes.

### Local operations and saving

[Api](../tc/src/api.rs) listens on its own port. It accepts authenticated JSON POSTs up to 8 MiB and queues eight
requests. On a live observer advertising `offline_reads`, `tree`, `get`, `find`, `history` and `run` with
`read_only: true` can use the observer's copy during a bridge outage. Read-only Luau uses
[scratch_copy](../tc/src/engine.rs). Writes require a current bridge heartbeat and a writable owner. The host
checks both global and per-place outbound pauses again immediately before posting an edit.
An interrupted Edit run can leave changes.

| Reply to a mutation | Host action |
| --- | --- |
| Recognized 503 queue refusal, or an explicit pre-operation refusal from dispatch | A bounded retry may be possible after rechecking ownership. Generic error text cannot authorize it. |
| Valid [delivery](../tc/src/delivery.rs) | Inspect local success, warnings and outgoing counts. `sent` means the edit left the observer. Server persistence remains unconfirmed. |
| 504, lost reply, invalid write result or ambiguous server error | Record possible edits, stop the list, inspect the target and avoid replay. |

`dispatch` rejects work accepted before the join or aged at least 1.5 seconds. `submit` allows 1.8 seconds for
the start signal, then waits up to 41 seconds total for the answer. These limits distinguish a queue timeout from
losing the result after dispatch. [New script creation](../studioworkflow/new_scripts.py) checks the parent and
missing child on the selected editor and waits for the bridge to observe the source. With the plugin's
`instances` capability the same plugin handles inspection and creation under one inventory. The Studio executor
sets and checks `Source` before parenting a new script. Existing scripts use the plugin's
`ScriptEditorService:UpdateSourceAsync` guard. If the editor cannot verify properties during creation, later
creates stop. An exact source hash observed by the bridge can resolve `Source`. A file can have `confirmed: true`
for its text while `RunContext` remains in `unverified_properties` and the call returns `ok: false`.

[Saving](../tc/src/save.rs) has a separate ticket with place, session, epoch and request ID.
`Client::request_save` needs a matching `SaveState::Pending` send stamp and a newer `Done` version for
`SaveKind::Save`. A missing acknowledgement within the 35-second window leaves the outcome uncertain.
Follow [save recovery](studio.md#save-through-team-create) before another write.

### Cloning in Edit

After explicit confirmation, the [host](../studioworkflow/observer_clone.py) submits one mutating `run` to
the observer's Edit document for [`clone_instance`](mcp.md#clone-an-instance). The host supplies the static
Luau program. Callers supply only the selected path, optional parent and name as data. The observer needs
no new Rust operation. The same writable session, heartbeat, outbound pause and lifecycle checks apply as
for other live edits.

The observer accepts one archivable subtree without scripts. It refuses a service as the source and a parent
inside the source tree. For a script-bearing subtree, a separately selected Studio route needs editor text and
script identity checks. Never change routes to repeat an uncertain request.

Check `delivery`, `local_ok`, `changed_instances` and any warnings. The host checks a per-call token and both
path segment lists. Read `cloned_from` and `path` again in the same editor because duplicate siblings can
change the ordinals. Verify the name, class, direct children and descendant count.
The copy uses the Edit run's shared undo history. Check the current step and coordinate with other users.
A local copy, an undo label and an empty outgoing queue cannot establish replication or a saved version.

## Independent Play

[play_main](../tc/src/lib.rs) loads a place and starts a fresh engine per simulation. [Scripted Play](../tc/src/play.rs)
uses `Engine::play_with` and `PlayOptions` with a paused simulated clock. Steps advance frames and collect gaps,
logs and requested captures. [Isolated replication](../tc/src/replication/) creates a server and one to eight client
worlds with simulated transport. It runs outside the worker pool.

For a local, trusted fixture, request a fresh render-free check with
`{"file":"sample.rbxl","mode":"check","seconds":3,"force":true,"report":"verdict"}`.
Use `validate_only` in the Python host to inspect an ordinary request without executing scripts.

[play_pool.py](../studioworkflow/play_pool.py) reserves workers independently. [play_serve.rs](../tc/src/play_serve.rs)
exchanges one JSON value per line. Guest workers announce `{"serve":1}`. Studio asset workers announce
`{"serve":2,"asset_auth":"studio"}`, then send `{"seq":1,"prepared":true}` before the host sends `{"start":1}`.
Only the exact reply `{"seq":1,"retire":true,"retry_fresh":true}` from an unused start callback can request a
fresh process. A malformed preparation reply fails the job without starting a second process. A timeout or a
closed pipe before start can still allow a fresh process after the old worker exits and the host verifies the
retry conditions. Losing a guest reply or a Studio reply after start ends that worker without repeating the job.

For ordinary Play, [dedicated processes](../studioworkflow/playtest.py) and pooled workers reject duplicate
JSON keys at any depth, non-finite numbers and a report that combines `ok: true` with `error`. A worker's
final frame must carry the matching integer sequence number, a boolean `retire` and a valid `result` object.
Control fields such as `prepared`, `retry_fresh`, `serve` or `start` invalidate a final frame. The
[worker tests](../tests/test_play_worker_reply.py) cover ambiguous JSON, contradictory reports and concurrent
jobs. [Isolated replication](../studioworkflow/replication.py) uses its own decoder.

Measure `time.phases_ms` separately from host queue and export time. `place_cache_hit` means a parsed place matched.
`reused` means a previous clean check supplied the answer. Use `force` to bypass verdict reuse and
`worker: "dedicated"` to isolate a process. See [worker limits](play-test.md#guest-workers-and-fresh-runs).

## Verification and open work

Run focused host contracts without private dependencies.

```sh
python tests/run.py test_shared_observer test_write_guards.SessionTests test_observer_reply test_new_scripts
python tests/run.py test_observer_clone test_clone_integration
python tests/run.py test_play_worker_reply test_sw160_play_pool.PoolContracts test_cpu30_cpupool.Exchanges
```

These exercise simulated peers, including lost replies, concurrent jobs and session changes. The
[observer clone fixture](../tests/test_observer_clone.py) exercised the static Luau program under Lune 0.10.5.
With a compatible `play_test` binary, [the native fixture](../tests/test_clone_native.py) runs the same Luau on
a disposable local model with HTTP off and in-memory data stores. Cloning, undo and replication still need
verification with a connected Team Create observer.

With private access, run `python tests/edit_cycle.py tc --rust-tests` for both binaries. Use `observer` or `play` to narrow the cycle.
Follow the [local build instructions](../CONTRIBUTING.md#local-edit-cycle) for an external engine checkout and
[release checks](../CONTRIBUTING.md#tests) for a committed revision. Record architecture, revision, profile and
skips. Host tests cannot verify live replication, GPU output or engine compatibility.

| Proposed change | Evidence needed |
| --- | --- |
| Expose stable undo step IDs and an atomic check of the current step in the engine. Wire them through `api.rs` and [undo_steps.py](../studioworkflow/undo_steps.py). Current Rust history exposes labels. | Two edits with identical labels, then a concurrent change before undo. Reject a stale ID without popping another step. |
| Add structured refusal codes and session-bound mutation receipts to the observer API. | Lose the HTTP response after dispatch and reconcile by ID without issuing a second mutation. Reject IDs from a prior epoch. |
| Where supported by Team Create, expose per-edit confirmation or explicit rejection in the engine. Keep unsupported cases uncertain. | Distinguish an outgoing queue drain from an observed server value across reconnects and concurrent writes. |

### Proposed optional contracts for a later revision

The following interfaces are proposals for the engine and `tc/` adapter. The pinned revision does not advertise them. The host in this checkout never sends these fields or infers support from a version number. Add per-feature negotiation to the observer's local status before enabling requests. Do not add these operations to the plugin protocol.

| Proposed capability | Adapter interface | Guarantee needed from the engine |
| --- | --- | --- |
| `conditional_set_v1` | `op: "set"` with an additional `if_properties` object matching the [Studio contract](mcp.md#instances-in-any-state) | Resolve the target, compare and mutate in one turn on the session thread. On a mismatch or unreadable field, return `code: "precondition_failed"` with `started: false`. Emit no change, outgoing message or undo step. Never drop an unsupported guard. |
| `undo_step_ids_v1` | `op: "history"` additionally returns `undo_id` and `redo_id`, opaque strings or null. `undo` and `redo` accept `expected_id` | The document compares the current top ID and consumes the step atomically. IDs remain unique across identical labels, redo and reconnect. Return `step_changed` before any mutation if the top differs. |
| `mutation_receipts_v1` | A mutation includes `request_id`. A read-only `op: "receipt"` accepts `request_id`, `session` and `epoch` | Register the ID and a canonical argument digest before running. Never execute the same ID twice. A digest mismatch or a different session must fail. Return `unknown` if recovery cannot prove the result. A missing or expired record cannot authorize replay. |
| `replication_evidence_v1` | A receipt can include `replication` entries with `index`, `state` and an optional safe `reason` | Use `observed` only for an authoritative matching server observation bound to that instance, field and operation. Use `rejected` for an explicit remote refusal. Otherwise report `unknown`. Preserve local delivery counts separately. |

Example of a **proposed** receipt after local dispatch with no server evidence.

```json
{
  "request_id": "0123456789abcdef0123456789abcdef",
  "session": "fixture-session",
  "epoch": 3,
  "state": "completed",
  "started": true,
  "delivery": {"status": "sent", "retry_safe": false},
  "replication": [{"index": 0, "state": "unknown"}],
  "server_confirmed": false,
  "save_confirmed": false
}
```

For receipts use `queued`, `running`, `refused`, `completed` or `unknown`. Reserve `started: false` for a proven pre-dispatch refusal. On uncertainty omit `started`, keep `retry_safe: false` and preserve the original ID for inspection. Do not return source, credentials, raw errors or payloads in a receipt. Bound retention and return `unknown` after eviction. Use an actual saved-version comparison for persistence.

Run compatibility tests in both directions with older hosts and observers. Exercise a concurrent rename between compare and apply, a duplicate ID with changed arguments, a dropped response after mutation, an observer restart, receipts crossing epochs and a late echo after a different user changed the same field. Verify the number of actual mutations and the undo stack as well as the returned JSON. Enable each capability only after recording the first compatible engine commit and adapter commit.

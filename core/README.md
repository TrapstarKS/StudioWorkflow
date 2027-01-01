# StudioWorkflow core

Experimental loopback bridge. Python remains the default. This crate uses only public dependencies.
The bridge reads an initialized workspace, uses its key and port, and holds the same exclusive
`.studio-workflow/bridge.lock` as the Python server. Never start two owners for the same workspace.

For development, build `sw_core` from this directory and run the protocol suite from the repository root.
Set `SW_CORE_TEST_BINARY` to the absolute executable path to select a particular build.
The tests allocate temporary workspaces and start the server with recovery disabled.

```text
sw_core bridge --root ABSOLUTE_WORKSPACE --python ABSOLUTE_PYTHON --package ABSOLUTE_PACKAGE_PARENT --no-recovery --stop-on-eof
```

The package parent contains the trusted `studioworkflow` package. The workspace cannot select the
interpreter or package. With `--stop-on-eof`, close stdin to shut down the listener and the helper.
When switching back, stop the bridge first and start the existing Python server on the same workspace.
Leave the index, key, receipts, leases and mirrors in place.

To try the installed daemon on a disposable workspace, set `"core": "rust"` in
`studio-workflow.json` and use the normal `run` command. Each workspace keeps its own listener.
The supervisor defers switching to Rust while a write, lease or confirmation is outstanding.
To revert, stop only that workspace and set `"core": "python"` before running again.
The daemon has up to 20 seconds to start before the four-second registration window.
Three failed registrations or crashes in ten minutes, three helper transport failures
without a successful reply, or repeated helper server errors spanning a minute trigger
recovery. After three missed lightweight health checks the supervisor asks only the
affected listener to drain. If the daemon is frozen, the supervisor keeps waiting for
the locks. It selects Python when safe and records `rust_fallback` in
`.studio-workflow/core-runtime.json`. A new release resets this budget.
To retry sooner, run once in Python mode before opting in again.

The supervisor reserves the registration time under the workspace lock before sending the request.
The daemon checks the reservation while it owns the transport. A delayed reply can leave the watcher
attached to the same listener. The stop heartbeat identifies the registration across clock changes.

After a call times out, the helper rejects further work for that workspace until the response arrives.
It can still finish a close. If a request remains outstanding for another 120 seconds, the daemon
recycles the helper at the next 15-second check. If the daemon exits first, the helper has up to
150 seconds after input closes to drain its work. Other callers can lose their replies during recovery.
Never infer that a write failed from a timeout. Look up the original operation and receipt.

The per-user daemon starts the shared compatibility process on demand. It checks for 60 seconds of
inactivity before retiring the process, keeping it for active editors, writes or reconnects.
The daemon exits after two idle minutes without any listeners. The local control channel
authenticates both peers and their messages independently of the per-workspace HTTP credentials.

Rust owns HTTP/1.1, request queues, native file notifications, status counters, change notifications
and console ingestion. On current indexes the shared Python helper runs inventory, heartbeat,
delivery and receipt transactions using the installed workspace implementation. It also handles
file reconciliation, recovery and autosync. Each request uses one implementation.
A native transaction that defers to Python rolls back before handing over. Worker failure ends the
request without attempting a second delivery. When the observer retries a protocol 3 packet after
a lost reply, it must keep the original request ID.

`core_counts` and `core_flags` are additive SQLite tables. Triggers maintain counters and wake generations
for external writers as well. A missed filesystem event is covered by a full scan every 30 seconds.
The lightweight authenticated probe is `GET /health?status=0`. The complete `/health` response remains
available. Changes to a plugin's protocol are gated by the capabilities negotiated at snapshot start.

For structured instance requests, check for `instances` in both the bridge's `/health?status=0` routes
and the current Edit session's capabilities. Cloning also requires `instance_clone` in that session.
The listener and installed Python helper must both support the routes. A request wakes that place's poll.
Only the first heartbeat that delivers it includes the payload. After a lost answer, check the original
ID through `/instance/status` and never repeat the edit.

## Default rollout

Keep `DEFAULT_CORE` in `studioworkflow/supervisor.py` at `"python"` until the protocol and supervisor
suites pass against the packaged binary. Compare both settings on identical disposable workspaces,
including two simultaneous games. Record idle and active CPU, total private memory for all processes,
startup time and median and p95 save-to-observer latency during `wait_synced`. Require lower idle cost,
median delivery within one second and zero duplicate, missing or cross-workspace operations after
lost replies, concurrent stalls, sleep, package replacement, file locks and disk exhaustion.
Then switch the constant to `"rust"` for the next release, update the documented default and check both
explicit choices and omitted settings again. Reverting the constant leaves explicit settings intact.

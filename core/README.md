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
The supervisor refuses to switch while a write, lease or confirmation is outstanding.
Stop only that workspace and set `"core": "python"` or remove the field before running again to revert.
After three failed registrations or early crashes, the supervisor selects Python when safe and
records `rust_fallback` in `.studio-workflow/core-runtime.json`. Run once in Python mode to
clear that choice before opting in again.

The per-user daemon starts the shared compatibility process on demand. It checks for 60 seconds of
inactivity before retiring the process, keeping it for active editors, writes or reconnects.
The daemon exits after two idle minutes without any listeners. The local control channel
authenticates both peers and their messages independently of the per-workspace HTTP credentials.

Rust owns HTTP/1.1, the write queue, native file notifications, status counters, change notifications,
console ingestion, ordinary protocol 3 staging and heartbeat transactions. A private Python worker uses
the installed workspace implementation for file reconciliation, recovery, autosync, replays, protocol
extensions, exceptional transitions and older observers. Each request uses one implementation.
A native transaction that defers to Python rolls back before handing over. Worker failure ends the
request without attempting a second delivery. A lost response must be retried with the original identity.

`core_counts` and `core_flags` are additive SQLite tables. Triggers maintain counters and wake generations
for external writers as well. A missed filesystem event is covered by a full scan every 30 seconds.
The lightweight authenticated probe is `GET /health?status=0`. The complete `/health` response remains
available. Changes to a plugin's protocol are gated by the capabilities negotiated at snapshot start.

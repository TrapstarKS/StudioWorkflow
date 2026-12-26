# StudioWorkflow 1.8.6 for Windows, Linux and Mac

This release puts a shared limit on simultaneous Play runs, catches invalid steps before startup and lets several read-only queries share one open place file.

## Control Play across sessions

Use `studioworkflow play-control` to inspect active and waiting jobs. CLI and MCP sessions under one user share five slots by default. Configure one to sixteen slots, pause new admissions or resume with confirmation. Existing workspace limits still apply. A slot limits concurrency, so a single busy game can still use several CPU cores.

Use `validate_only` to check a scenario without starting a game or spending a task attempt. Objects created during Play can only be checked at runtime. Set `queue_wait` to wait for a slot and `wait` to control how long the MCP call waits for the reply.

## Inspect a run

Use `sheet` for an HTML contact sheet and `play-sheet` to review existing captures. Check `steps_ok` and `render_incomplete` separately. With `save_report`, compare a later run against a `baseline` to see new and recurring errors. Known errors still count toward the verdict. See the [Play guide](play-test.md).

## Read a place file

`rbxl-batch` accepts up to 64 queries against one local file. Combine `tree`, `find`, `get`, `scan` and read-only Luau `run` calls. Each script gets a fresh state. If a query fails, the response identifies it and retains earlier results. Keep the file unchanged during a batch.

## Connect and save

- `doctor` reports the interpreter and native tools in use. `update --binaries` previews changes before confirmation.
- `recover-observer` previews recovery of a stopped legacy session. Confirm only after reviewing the target and the checks for an active process, locks and pending work.
- `studio-saved --all-scripts` compares script paths and content with a specific saved version. A busy publish reports the failure without disconnecting or retrying automatically.
- Set `STUDIOWORKFLOW_EXPECT_PLACE_ID` to guard against accidentally targeting a different place.

## Updating

Finish active jobs and review pending edits. Install the 1.8.6 package and matching native tools. Run `studioworkflow update` in each workspace. Reopen Studio to load the plugin, restart the MCP connector and check `status`. See [setup](setup.md) and the [experimental Apple Silicon instructions](mac.md).

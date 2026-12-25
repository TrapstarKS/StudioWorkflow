# StudioWorkflow 1.8.5 for Windows, Linux and Mac

Large place files open in a fraction of a second, your own Luau can run over them, a Play stays warm for the next one, and the bridge and the observer outlive the session that started them. An edit that names no instance is refused. Everything in [1.8.3](release-1.8.3.md) still applies, including its known limits. Use [1.8.5](release-1.8.5.md) now.

## An edit must name its instance

Until now `set_properties` without `path` reached the place itself, and answered that the edit was sent. A field with a wrong name, such as `paths`, led there. `set_properties`, `create_instance` and `delete_instance` now refuse an edit without its target. The tools that change something, or that ask for `confirm`, refuse a field that they do not know. Nothing is sent in either case.

## A change through Open Cloud is sent once

After a 5xx answer every request was repeated once. That included changes, such as `datastore` with `action: "increment"`, although the first one may have been made. Now only a read is repeated. When the result of a change is unknown, the answer says so and to read it back before you repeat the call.

`datastore` refuses `set` without `value` and `increment` without `amount`. Before, a wrong field name could write an empty value or add 1.

## Large place files

`rbxl_query` keeps a `.rbxl` or `.rbxm` compressed and decodes only what a question needs. The first answer about a place of 460,000 instances (22.8 MB) takes about 0.2 seconds and 60 MB of memory. Before, the whole file was decoded first. An `.rbxlx`, an `.rbxmx` and a binary file with instances outside its tree are still decoded whole. See [large files](mcp.md#large-files).

## Your own Luau over a file

`rbxl_query` with `action: "run"`, or `studioworkflow rbxl --run SCRIPT`, runs a script over the open file and answers with what it printed and returned. It reads and never writes. A script written for Lune that calls `deserializePlace(fs.readFile(process.args[1]))` receives the open file. It stops after 20 seconds, or up to 50 with `timeout`, and at 256 MB of its own memory. See [run a script over a file](mcp.md#run-a-script-over-a-file).

## Headless Play

- The next Play of a live place uses the warm process of the last one.
- A default report over 1,200 characters is shortened. `omitted` names what was left out, and `play_test` with that `run_id` and `report: "full"` returns it whole without another Play. A failure and its reason are always told. See [the report](play-test.md#the-report).

## The bridge and the observer

- They run outside the process tree of the program that asked for them, so ending a session or a terminal leaves them running. So does a Studio window that `studio` opened on Windows.
- The MCP server starts a bridge that died. It stays stopped when someone stopped it on purpose, during an update, or when an edit was sent and its result is unknown.
- One `connect` recovers a place whose bridge and observer died together.

See [login and bridge recovery](setup.md#login-and-bridge-recovery).

## Tests

The suite lost the tests that could not fail or that repeated another one, and no longer waits for an Apple Silicon machine on every change.

## Native tools

They were built again because the tools must match the version of the package. The place file reader and the headless Play have the changes above.

macOS is still experimental. [Install on a Mac](mac.md) lists what still needs a person to check.

## Updating

1. Finish active jobs and review pending edits. Install the 1.8.4 package and its matching tools. The 1.8.3 tools are rejected.
2. Run `studioworkflow update` in each workspace. When it is safe to interrupt your session, close and reopen Studio to load the updated plugin.
3. Restart the MCP connector and check `status`.

Coming from 1.6.1, read [updating to 1.7.0](release-1.7.0.md#updating-from-161) first.

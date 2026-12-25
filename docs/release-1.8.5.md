# StudioWorkflow 1.8.5 for Windows, Linux and Mac

One call finishes a script task, one call edits up to 100 instances, and files saved together reach Team Create back to back. Cloud changes that acted at once now ask for confirmation. Everything in [1.8.4](release-1.8.4.md) still applies, including its known limits.

## These calls now need `confirm: true`

`cloud_luau`, `game_passes`, `developer_products` and `badges` changed the live experience at once. Each of them now refuses without `confirm: true`, before anything is sent, on the MCP tools and on the command line. **A script or an agent that calls them has to add it.** Reading and listing stay as they were.

## Finish a task in one call

`finish` takes every changed file of a script task. It compiles them, delivers them, proves that the place holds the same text and, with `save: true` and `confirm: true`, saves once. It says `in_place` or `saved` only with that proof, and otherwise names the file and the next step. A file that changes in between is not saved. See [finish a task in one call](mcp.md#finish-a-task-in-one-call).

## Several instances in one call

`set_properties` and `create_instance` take a list in `edits`, `delete_instance` and `get_instance` a list in `paths`, up to 100 each. Every instance has its own status. The list stops at the first edit whose result is unknown, and nothing goes to another session. See [several instances in one call](mcp.md#several-instances-in-one-call).

## Delivery

- Files that were saved together go out one after the other without a pause: 20 files took 20 seconds and now take about 5.
- `wait_synced` says in `place_in_sync` whether the rest of the place is in sync. A write that is still on its way counts as not.
- A blocked file comes with the call that settles it.

## Undo

The undo history belongs to the observer, so it holds the edits of every agent on that place. The answer of an edit now has an `undo_id`, and `undo` with that `id` takes back the steps of that call and stops at one that another call made. Without `id` it takes back the last edit of this connection, and is refused when another step is on top. Several `steps` need the `id`.

## Corrected

- A publish, a server restart or a package publish without a clear answer is told as unknown, and no longer as failed.
- A call that was cancelled before its write left sends nothing.
- `cloud_luau` answers within 50 seconds with the task, which goes on.
- A file on hold is not sent, also when an edit of it waited since the place was closed. A save that a hold stops names the file.
- Text that is not UTF-8 is refused on the command line and no longer guessed.

## Known limits of edits

These are as in 1.8.4 and wait for another version:

- `Lighting.ClockTime` set through the observer is not sent, although the answer says so. Set `TimeOfDay`.
- Setting a colour that is already in an attribute makes it a `Vector3`. Set it with `live_luau`.
- A property that the first answer named in `not_replicated` is told as sent when the same value is set again.
- An `undo` right after a refused `create_instance` can take back nothing. Read the instance back.
- When Studio itself loses the answer of a save, another save is still accepted. The worst case is one more version.

## Shorter texts

The tool list is a third shorter, and `help` with `topic` has the whole text of a tool. The skill has one short sequence for each common task. Only opening, connecting, saving and starting a Play keep their permission for a task. Everything that deletes, publishes, bans, sends or spends asks each time.

## Native tools

They were built again because the tools must match the version of the package. The observer takes queued files one after the other and refuses an edit of the whole place. The place file reader and the headless Play do the same as in 1.8.4.

macOS is still experimental. [Install on a Mac](mac.md) lists what still needs a person to check.

## Updating

1. Finish active jobs and review pending edits. Install the 1.8.5 package and its matching tools. The 1.8.4 tools are rejected.
2. Run `studioworkflow update` in each workspace. When it is safe to interrupt your session, close and reopen Studio to load the updated plugin.
3. Restart the MCP connector and check `status`.

Coming from 1.6.1, read [updating to 1.7.0](release-1.7.0.md#updating-from-161) first.

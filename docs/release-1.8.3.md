# StudioWorkflow 1.8.3 for Windows, Linux and Mac

A save whose receipt was lost can be settled without Studio, a place whose observer died without a goodbye can be joined again, new script files can become scripts in one call, and a refusal says what is missing and what to do next. Everything in [1.8.2](release-1.8.2.md) still applies, including its known limits. Use [1.8.4](release-1.8.4.md) now: in this version an edit without its instance can change the place itself.

## A save without a receipt

A Team Create save could answer `unconfirmed` although Roblox saved the version a second later. The observer wanted a heartbeat less than a second old, and a computer or a bridge that was busy could not give one in time. From then on every save of that place answered `previous_save_unconfirmed`, and only Studio could end it.

- A late heartbeat, or the short answer of a busy bridge, now delays a save and never ends one that was sent.
- `studio` with `action: "resolve_save"`, or `studioworkflow studio-resolve-save`, settles a save that lost its receipt. It reads the versions that Roblox really has, needs neither Studio nor an Open Cloud key, and saves nothing.
- `saved` needs a version from after the request that holds every script. `not_saved` needs the newest version to be from before it. Anything else stays blocked, with the reason and the next step.
- A place can be joined while such a save waits, since joining saves nothing.

Known limits: only scripts are compared, never instance edits. A receipt can still be lost when a file is saved in the same moment, and `resolve_save` settles that too. A place with several scripts of one name in one folder may stay blocked. See [save through Team Create](studio.md#save-through-team-create).

## A place whose observer died

When the observer was killed together with the program that started it, its record still said that it was running. `connect` then refused that place for good, although nobody was in it.

The bridge now checks the same session, a free lock, the end of that exact process, and that no operation, export or change of owner is waiting for an answer. With all of that, the place is free and an explicit `connect` can join. Without any one of them it still refuses. See [Studio control](studio.md).

## New scripts from files

Saving a new file never created a script. `apply` with `create: true` now makes in the place the scripts that exist only as files, up to 100 in one call, with parents and required modules first. Each one leaves once, and counts as confirmed only when the editor was seen holding its text. See [create scripts from new files](workflow.md#create-scripts-from-new-files).

## Refusals and long calls

- Every refusal names the proof that is missing, a code in brackets and one next step. Only a place in Play speaks of Play. What is refused did not change.
- Opening and closing Studio, `connect` and `wait_synced` answer within 50 seconds. An open or close that needs longer goes on, and its `job_id` tells how it ended.
- No instance edit reaches a Studio window that is closing.
- `status` says when copies of different versions are in use. An older server no longer starts the bridge of a game that a newer one set up.
- In a folder that is no game, the answer lists the games of this computer and the command that links one.

## Play

- A failed test keeps its process, so the next Play of the same place starts warm. `worker_retired` says why one ended.
- When Roblox does not tell which version is the latest, the newest saved copy plays and the report says so.
- A picture of the live place can come from the copy that the observer exports.
- A failure without an asset ID says its address, instance and reason.

## Old captures are deleted

**Copy out what you want to keep before you update.** There is no undo.

- A day after a finished video, the next Play deletes its frames between the first and the last one. The MP4, the report, both frames and every ordinary picture stay. The next report says so in `captures_removed`. Ordinary pictures expire only with [`play_test.capture_days`](setup.md#configuration), which is off by default. See [what stays on disk](recording.md#what-stays-on-disk).
- Captures and `seed_assets` with `source: "saved"` keep only the newest saved copy of a place. An older one stays while a run plays it, and for an hour after its last use.

## Assets of test places

The local files of one workspace share downloaded assets under the same account, so a new variant of a test place downloads only what it adds. Before, each path started with an empty cache. A permission still belongs to one file, and every run asks for its own. Each workspace downloads its assets once more after the update.

## Idle chats

A chat that never calls a tool holds about 12 MB instead of 39 MB on Windows. The price is one Python start, about 0.3 seconds, when its first call comes after two idle minutes. Run `studioworkflow claude-plugin --install` again to get all of it.

## Place files

`rbxl_query` has `action: "scan"`, which answers about every instance of a file in one pass. A pattern alone finds an asset ID in every stored text, font and ID number, and `not_read` lists what it leaves out. See [place files](mcp.md).

## Bridge

- `git` answers inside the MCP server. A `hold` or a checkpoint could wait there until its limit.
- An error leaves one line in `serve.log`, with its time, its line of code and its kind.
- A file that differs from its script only in line endings is told apart, and no longer stops an inventory.

## Native tools

They were built again because the tools must match the version of the package. The headless Play and the place file queries have the changes above.

macOS is still experimental. [Install on a Mac](mac.md) lists what still needs a person to check.

## Updating

1. Finish active jobs and review pending edits. Install the 1.8.3 package and its matching tools. The 1.8.2 tools are rejected.
2. Run `studioworkflow update` in each workspace. When it is safe to interrupt your session, close and reopen Studio to load the updated plugin.
3. Restart the MCP connector and check `status`.

Coming from 1.6.1, read [updating to 1.7.0](release-1.7.0.md#updating-from-161) first.

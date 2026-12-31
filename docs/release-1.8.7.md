# StudioWorkflow 1.8.7 for Windows, Linux and Mac

An open Studio no longer stops `connect`. Edits, saves and waits say what really happened, and what is not known is said too.

## Connect with Studio open

- `connect` joins while Studio is on its start page, in a local file or in another place, also one of the same experience. A place that Studio had and closed no longer counts.
- When a Studio may still have the place, `connect` answers `waiting` with its PID and the reason. The observer stays and joins by itself once that Studio closes or leaves the place. See [what each Studio means for connect](studio.md#after-a-manual-close).
- During Play or a refresh `connect` answers through the plugin, and only the writes wait.
- `status` and refusals list what works now, what is blocked and the next step. A second `connect` joins the one that runs. `expect` makes an instance edit fail before it is sent when another editor has the place.

## Edits in a Team Create session

- Attributes are checked as a set and sent one per frame. Adding two at once could keep only one of them on the server.
- `disconnect` sends the edits that still wait and hears that the server has them before it leaves.
- The answer of an edit tells what ran, was queued, left and did not leave, with the first error and its target. A session that ends keeps the reason in `last_end`.

## Scripts and saves

- `wait_synced` takes up to 20,000 paths, keeps one inventory revision and always answers `place_in_sync`. While scripts still arrive, `status`, `changes` and `verify_sync` say `updating` instead of complete.
- `studio action=resolve_save` settles a save without a receipt on both routes, also without an Open Cloud key. It never saves again. Until then new saves, closes and edits of that place wait.
- `pause_sync` with `paused: false` names the files that were saved during the pause, and sends them only with `confirm: true`.
- `recover-observer` settles a damaged observer record, such as one full of zeros after a power cut, and only with every proof.

## Place files and Play

- `rbxl_query` `run` can use up to 1,024 MB with `memory`. It names what stopped a script, in which phase, and every missing file at once.
- A Play report tells a stop by memory from one by time, and lists each failed asset once.

## Updating

Finish active jobs and review pending edits. Install the 1.8.7 package and matching native tools. Run `studioworkflow update` in each workspace. Reopen Studio to load the plugin, restart the MCP connector and check `status`. An MCP edit or save is refused before it is sent while the connector and the bridge of that game run different versions, and the answer has the command that settles it. See [setup](setup.md) and the [experimental Apple Silicon instructions](mac.md).

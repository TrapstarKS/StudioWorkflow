# StudioWorkflow 1.7.0 for Windows x64

Keep your 1.6.1 workspace and existing tool names. Python remains the default bridge. The experimental shared Rust bridge is off by default, and this package does not include it. Test results and measurements against 1.6.1 are in the [GitHub release](https://github.com/TrapstarKS/StudioWorkflow/releases/tag/v1.7.0).

## Saving scripts

- With automatic sync enabled, the bridge notifies the plugin when an edit is ready. If another program temporarily locks a file, the bridge tries to read it again without requiring another save.
- With no editor available, a script edit stays on disk as `waiting_for_editor`. After Play, queued changes are checked against the current script and local file. Resolve any conflict before continuing.
- Use `wait_synced` with the script paths to check delivery. A delivery receipt does not confirm a cloud save.

## Working across games

- Independent MCP calls can run together. If you need to read back a change, wait for the write to finish first. Check `source` and `age_seconds` to tell whether a read came from a saved copy.
- Instance edits need an active editor outside Play. If the edit went directly to Studio, use Studio’s own Undo. If you see `delivery_unknown`, inspect the target and history before retrying. The edit may already be there.
- If the observer reports `studio_unidentified`, check which project Studio has open. You can keep working locally or use `play_test` with a saved copy. Retry `connect` when Studio has closed or is clearly editing a different game.

## Reading a Play capture

Eligible Play runs can reuse a process. Each starts with fresh game state. A capture waits for visible assets within a time limit. Pending items outside the camera view appear in `missing.outside_view` and do not fail the picture. Use `capture.wait_assets` to give visible assets more time.

Check `missing_ui` for missing thumbnails, substituted fonts and unsupported video. Each entry explains what was missing and why. These warnings alone do not fail the capture. For video, the list describes the first frame.

## Updating from 1.6.1

1. Finish active jobs and review pending edits. Install the 1.7.0 package and matching Windows x64 tools.
2. Run `studioworkflow update` in each workspace. When it is safe to interrupt your session, close and reopen Studio to load the updated plugin.
3. Restart the MCP connector and check `status`. The usual 43 tool names remain available. Before opting into the 13-tool list with `--tools short`, update permission rules and hooks. Rules tied to old names can stop matching.

See [setup](setup.md#update), the [two tool lists](mcp.md#the-short-list) and [what a capture waits for](play-test.md).

## Known limits

- This page covers Windows x64. A macOS installation needs its own qualification.
- A process kept ready between Plays with an account uses memory. It ends after 60 idle seconds, or when the account changes or signs out.
- Without an observer, `set_properties` and `create_instance` act on the open Studio window and ask for no confirmation. `delete_instance` and `live_luau` still ask.
- An instance edit sent during Play or with the place closed is refused. It is not kept for later, unlike a script file.
- `live_luau` with `read_only: true` needs the observer.
- The observer does not join while Studio may have any place of the same game open. An old Studio log can cause this too. Leave Studio open and use a saved copy for reads.
- On macOS, with two Studio windows open, saving through the menu and closing can be refused where 1.6.1 accepted them. Close the other window by hand.

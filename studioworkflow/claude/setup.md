---
description: Configure a StudioWorkflow game folder and Studio plugin, then report available local and connected tools
argument-hint: "[place id or alias=id,...] [game folder]"
---

Set up StudioWorkflow for a Roblox game with the `studioworkflow` MCP tools. Arguments: $ARGUMENTS

1. Call `status`. Verify the intended folder, place aliases and existing configuration. If all requested mappings are already configured, skip to step 4. For an isolated trial stop before calling `setup`. It installs a real Studio plugin and has no temporary plugin directory option. Use CLI `init` with a fresh workspace and temporary `--plugins-dir` for trials.
2. Obtain only missing information for the requested installation.
   - Use the Place ID from `roblox.com/games/<id>/...` or `print(game.PlaceId)` in Studio. Supply several places as `places` with `alias=PLACE_ID,alias2=PLACE_ID`.
   - Verify the game folder. A catalog requires an explicit folder and can also take a project name.
   - Only for requested Open Cloud access, ask for a private file path (`key_file`). Never ask for a key in chat. Setup checks any configured key against Roblox.
3. Call `setup` with the approved folder and mappings. Pass `startup: true` only for explicitly requested login startup. Report the returned `place_ids` and `port`. This tool does not install native binaries or project skills. The Claude plugin includes the skill. To add a Codex project copy on request, use `init --agent codex` with the same workspace root.
4. Check `status` for the intended place. Use `{"mode":"health"}` only when advertised. Where available compare `versions.loaded`, `versions.installed` and `versions.restart_required` on this connector. A stopped bridge or offline place can be expected. On `bridge_bind_failed` review the port with the owner. On `cloud_unreachable` verify connectivity before treating a key as rejected. Use full `status` for effective tools. `team_create_observer: "ready"` only indicates discovery. For 1.6.1 require verified matching Windows x64 tools. macOS is deferred. Check `asset_auth`, `mode: "check"` and `report: "verdict"` in the loaded `play_test` schema. Verify native tool paths and hashes separately. Leave running sessions intact. Drain outstanding jobs before an approved MCP reload. Native repair needs separate approval and can replace a workspace Play copy.
5. For recording, confirm `seed_assets`, `asset_account`, explicit script lists and capture options before relying on them. Only MP4 needs a separate trusted FFmpeg with libx264, outside the workspace on the host's local PATH. For 60 fps verify the host and binary both support `capture.duration` and simulation sampling. Leave accounts, caches and encoder installations alone during setup.
6. Report the workspace and `studio/<alias>/Files/` location, available tools and remaining steps. For Studio sync the user can run the bridge, restart Studio safely, open the configured place in Edit and allow localhost and script editing. File-based headless Play requires no Studio session. Do not start a test, join Team Create, take over a session, open or save a game, or change cloud data during setup.

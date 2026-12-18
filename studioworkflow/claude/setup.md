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
4. Check `status`. A stopped bridge or offline place can be expected. `team_create_observer: "ready"` only indicates discovery. Verify the setup venv, server overrides and any workspace Play copy. Use a matching qualified package for Windows x64 or macOS arm64. Intel is experimental. Private engine access is only needed for a source build of the observer or Play. For 1.3.0 confirm `asset_auth` in the loaded `play_test` schema and verify the native binary separately. Drain outstanding jobs before reloading MCP.
5. For recording, confirm `seed_assets`, `asset_account`, explicit script lists and capture options before relying on them. Only MP4 needs a separate trusted FFmpeg with libx264, outside the workspace on the host's local PATH. For 60 fps verify the host and binary both support `capture.duration` and simulation sampling. Leave accounts, caches and encoder installations alone during setup.
6. Report the workspace and `studio/<alias>/Files/` location, available tools and remaining steps. For Studio sync the user can run the bridge, restart Studio safely, open the configured place in Edit and allow localhost and script editing. File-based headless Play requires no Studio session. Do not start a test, join Team Create, take over a session, open or save a game, or change cloud data during setup.

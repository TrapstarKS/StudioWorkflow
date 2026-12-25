---
description: Configure a StudioWorkflow game folder and Studio plugin, then report available local and connected tools
argument-hint: "[place id or alias=id,...] [game folder]"
---

Set up StudioWorkflow for a Roblox game with the `studioworkflow` MCP tools. With the short tool list, `setup` is `admin` with `action: "setup"`, and `help` translates any other name. Arguments: $ARGUMENTS

1. Call `status`. If the folder, the aliases and the place IDs that were asked for are already there, go to step 4. For a trial do not call `setup`, because it installs a real Studio plugin: use the CLI `init` with a new folder and a temporary `--plugins-dir`.
2. Ask in one message for what is missing, and only for that:
   - The Place ID, from `roblox.com/games/<id>/...` or `print(game.PlaceId)` in Studio. Several places go in `places` as `alias=PLACE_ID,alias2=PLACE_ID`.
   - The game folder. In a projects catalog it has to be given, and a project name can go with it.
   - For Open Cloud, if asked for, the path of a private file with the key (`key_file`). Never a key in chat. Setup checks it with Roblox, and `cloud_unreachable` is a network problem, not a refused key.
3. Call `setup` once with the approved folder and places. `startup: true` only if the user asked for a start at login. The plugin brings this skill. For a Codex copy, if asked for, use `init --agent codex` with the same folder.
4. Call `status` once for the place. A stopped bridge or an offline place is normal here. `versions.restart_required` means that this connector still runs the older version: finish the running jobs before an approved reload. Full `status` lists under `binaries` the native tools that work here, and `encoder` tells if there is FFmpeg for MP4. A repair or an installation needs approval. `asset_auth` for private assets stays off until the user asks for it.
5. Report the folder, `studio/<alias>/Files/`, `place_ids`, `port`, the tools that work and what the user still has to do: for Studio sync, restart Studio when it is safe, open the place in Edit and allow localhost and script editing. `play_test` with a file needs no Studio.

Do not start a test, join Team Create, take over a session, open or save a game, change cloud data, accounts or caches during setup.

---
description: Set up a Roblox game for StudioWorkflow (scripts as local files, Team Create without Studio)
argument-hint: "[place id or alias=id,...] [game folder]"
---

Set up StudioWorkflow for a Roblox game with the `studioworkflow` MCP tools. Arguments: $ARGUMENTS

1. Call `status`. If it already lists the place, skip to step 4.
2. Work out what `setup` needs, asking the user only for what is missing:
   - the Place ID: the number in `roblox.com/games/<id>/...`, or `print(game.PlaceId)` in Studio (not the Universe ID). Several places go in `places` as `alias=PLACE_ID,alias2=PLACE_ID`;
   - the game folder: default is the folder this session was opened in. In a projects catalog, ask for the folder (and optionally the project name);
   - optionally an Open Cloud API key file (`key_file`) for game passes, products, data stores, Luau execution and publishing. Never ask the user to paste a key into the chat; ask for a file path.
3. Call `setup`. Report what it wrote. If `team_create_observer` is not `ready`, the observer is not built: it needs an engine that is not public, so most installations do not have it. Say that `connect`, the live DataModel tools and `play_test` are unavailable and that file sync works through Roblox Studio with the plugin. Do not try to build it unless the user says they have access.
4. Call `status` again. When the observer is `ready`, offer `connect` (joins Team Create without Studio; it refuses while Studio has the place open, and `take_over` disconnects Studio, so only pass it if the user agrees). Otherwise ask the user to open the place in Roblox Studio.
5. Finish with a short summary: where the scripts are (`studio/<alias>/Files`), that Roblox Studio needs one restart to load the StudioWorkflow plugin if it is running, and which tools they can ask for next.

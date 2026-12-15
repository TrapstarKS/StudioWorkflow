# Studio control, packages and publishing

These commands work on macOS and Windows, for one configured place. Those that reach Roblox need the [Open Cloud key](setup.md#open-cloud-key).

Publishing and restarting servers affect live players. An agent runs them only when you ask for that action and name the place.

## Open, save and close

- `studioworkflow studio-open --place lobby` opens the place in Edit mode in the background. On Windows it starts Studio minimized. For up to 150 s while the place loads, it minimizes any new Studio window that takes the foreground by itself (not the ones you click or type into), so focus returns to the app you were using. `focus_guard` reports how many times it did.
- `studioworkflow studio-save --place lobby [--notes "title"]` saves and never publishes. On Windows it calls `save_place` on Studio's own MCP server (`%LOCALAPPDATA%\Roblox\mcp.bat`), the same as Ctrl+S, without bringing Studio to the front. The states are `saved` (with `version`), `nothing_new`, `needs_user_action`, `busy`, `failed` and `not_open`. Without StudioMCP it waits for the Team Create autosave. On macOS it runs **File > Save to Roblox**.
- `studioworkflow studio-saved --place lobby` reports `safe_to_close`.
- `studioworkflow studio-close --place lobby` saves if needed, refuses when the save cannot be confirmed, and quits only that place's Studio process, like closing its window. While the place is open the process is never forced. On macOS Studio answers a quit by closing the place and staying on its start page, so that leftover process is ended once the place window is gone or its plugin stopped sending heartbeats. Window detection on macOS needs the Accessibility permission for the terminal, the same one `studio-save` uses.

Close every place once there is nothing left to do in it.

## Compare and publish

- `studioworkflow payload-diff --place lobby --from lobby-test` compares the last observed script sources and metadata of two places, additions and removals included. The result identifies the snapshot used on each side.
- `studioworkflow studio-publish --place lobby --from lobby-test` previews the script comparison, the last local publication and the current published version.
- `studioworkflow publish-history --place lobby` reads the local publication receipts and the last cloud version this workspace saw, with its timestamp, offline.

To confirm a publication across places, pass `--only PATH ... --confirm` with each script path you expect to differ, or an empty `--only` if you expect none. Confirmation refuses unexpected paths.

Open Cloud publishes the entire saved source place. The observer covers scripts and selected metadata, while the saved asset can include other edits, instances and terrain. The key needs `universe-places:write` and `legacy-asset:manage`.

## Restart servers

```sh
studioworkflow servers-restart --place lobby [--place arena] [--bleed-minutes N] [--all-versions]
```

This is a dry run. Add `--confirm` to call Open Cloud `restartServers`. The key needs `universe:write`.

## Shared packages

When several places share code through Roblox packages (`PackageLink`), pick one place where the packaged scripts are edited and give StudioWorkflow an Open Cloud key to publish package versions:

```sh
studioworkflow --root GAME_FOLDER init --package-owner lobby --package-key-file ~/.config/roblox/api_key.txt
```

The key belongs to the package owner (your user or the group) and needs the Assets API with `asset:read` and `asset:write`.

- Scripts inside a package carry its root and ID in their metadata. Outside the owner place they are read-only: `apply` and automatic sync refuse them, and a search across all places skips those duplicate copies. Scripts outside packages stay editable in every place.
- `studioworkflow packages --place lobby` lists the packages that contain scripts.
- `studioworkflow package-publish --place lobby --package Shared` is a dry run. It lists the scripts changed, added or removed since the last publish through StudioWorkflow, and refuses while local edits have not reached Studio.
- With `--confirm` it exports the package from the open Studio session (`SerializationService`), skips the upload when the bytes match the last publish, and otherwise uploads a new asset version (`PATCH /assets/v1/assets/{id}`). The exported `.rbxm` is kept under `.studio-workflow/packages/`.
- `studioworkflow package-refresh --place lobby --package Shared` (or `--package all`) caches the published version of a package as the base for editing it offline. It needs the place open in Studio, which downloads it.
- `studioworkflow package-create --file Thing.rbxm --name Thing --group GROUP_ID` is a dry run too. With `--confirm` it uploads the file as a new package (`POST /assets/v1/assets`, asset type Model) and caches it as the offline base. Insert the new package into each place from Studio to get its `PackageLink`, then enable AutoUpdate on the copies.

Publishing a package version does not change live servers. Copies with **AutoUpdate** enabled pick it up when they are open in Studio, and players see it only after each place is published. Nested packages and packages without scripts are published from Studio as usual.

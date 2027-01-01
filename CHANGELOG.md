# Changelog

## 1.8.8

See [what 1.8.8 changes](docs/release-1.8.8.md).

- Reuse an open Edit session for instance operations and clone a subtree with confirmation.
- Batch initial script inventory work and track writes across lost replies.
- Play uses the updated KiuStudio scheduler and releases cancelled task arguments earlier.

## 1.8.7 · Windows x64, Linux x64 and experimental macOS arm64

See [what 1.8.7 changes](docs/release-1.8.7.md).

- An open Studio no longer stops `connect`: it joins, uses the plugin, or waits and joins by itself.
- Attributes reach the server one per frame, and `disconnect` waits for the last edits.
- `wait_synced` takes up to 20,000 paths and never calls a list of scripts complete while it grows.
- A save without a receipt is settled on both routes, and a damaged observer record can be recovered.
- `rbxl_query` `run` can use more memory, and a stopped script or Play names the real reason.

## 1.8.6 · Windows x64, Linux x64 and experimental macOS arm64

See [what 1.8.6 changes](docs/release-1.8.6.md).

- Play sessions share a configurable queue. Check scenarios before startup and track attempts per task.
- Compare Play reports, distinguish step failures from incomplete renders and review captures on a contact sheet.
- Run up to 64 read-only place queries in one batch. Reuse the reader across queries and limit memory used by property lookups.
- Inspect selected binaries, recover stopped legacy observer records and compare scripts with a saved version.
- Guard the target place by ID and report a busy publish without automatically sending it again.

## 1.8.5 · Windows x64 and Linux x64

See [what 1.8.5 changes](docs/release-1.8.5.md).

- **`cloud_luau`, `game_passes`, `developer_products` and `badges` need `confirm: true` to change something.**
- `finish` compiles, delivers and proves the scripts of a task in one call, and saves once when asked.
- `edits` and `paths` read, change, create or delete up to 100 instances in one call.
- `undo` takes the `id` of a call and leaves the edits of other agents alone.
- A publish without a clear answer is told as unknown, and a cancelled write is not sent.

## 1.8.4 · Windows x64 and Linux x64

See [what 1.8.4 changes](docs/release-1.8.4.md).

- An edit without its instance, or with a field that the tool does not know, is refused. It could change the place itself.
- A change through Open Cloud is never sent twice, and `datastore` needs its `value` or `amount`.
- `rbxl_query` opens a place of hundreds of thousands of instances in a fraction of a second, and `action: "run"` runs your Luau over a file.
- The next Play of a live place starts warm, and its default report is short.
- The bridge and the observer outlive the session that started them.

## 1.8.3 · Windows x64 and Linux x64

See [what 1.8.3 changes](docs/release-1.8.3.md).

- A Team Create save no longer loses its receipt on a busy computer, and one that did is settled by the version that Roblox has, without Studio.
- A place whose observer died without a goodbye can be joined again.
- `apply` with `create: true` makes in the place the scripts that exist only as files.
- A refusal names the proof that is missing and one next step.
- Opening and closing Studio, `connect` and `wait_synced` answer before the client gives up.
- A failed Play keeps its process, and a failure without an asset ID says where it happened.
- `rbxl_query` can scan a whole place file in one pass.
- `git` no longer stalls a `hold` or a checkpoint inside the MCP server.
- Frames of a finished video go after a day, and captures keep only the newest saved copy of a place. This deletes files.
- Local files of one workspace share downloaded assets.
- A chat that never calls a tool holds a third of the memory.
- Apple Silicon keeps its experimental package.

## 1.8.2 · Windows x64 and Linux x64

See [what 1.8.2 corrects](docs/release-1.8.2.md).

- A place whose Studio was closed by hand can be joined again. `connect` no longer refuses it for good.
- Apple Silicon keeps its experimental package.

## 1.8.1 · Windows x64 and Linux x64

See [what 1.8.1 changes](docs/release-1.8.1.md).

- The headless Play, syntax checks and place file queries run on Linux x64.
- Apple Silicon has an experimental package, checked without running it on a Mac.
- On a Mac the bridge reads only the files that were saved.
- `studio-fonts` also brings the sun and the moon, without which the default sky was not drawn.
- A script renamed only in case is one file.
- A picture on a busy computer no longer fails because the GPU took long to open.

## 1.8.0 · Windows x64

See [what 1.8.0 changes](docs/release-1.8.0.md).

- A saved script reaches Studio in about half the time in a large game, and an idle bridge uses a fraction of the CPU.
- A warm Play reuses textures, fitted clothing and terrain, and a waiting process gives its memory back.
- An edit that Studio received and never saved with the place no longer disappears from its file.
- A picture waits for the images that already arrived, and the corners of meshes are no longer shaded round.
- A setup or an update that was cut off halfway can be run again.
- The setup and the bridge run on Linux x64. The native tools for Linux and Apple Silicon came in 1.8.1.

## 1.7.2 · Windows x64

See [what 1.7.2 corrects](docs/release-1.7.2.md).

- The first Play of a heavy game no longer fails because game time ran ahead of its downloads.
- A capture keeps waiting while its assets arrive or clothes are being fitted, up to a clear limit, and still lists what it lacks.
- `steps_ok` in the report tells a failed step from an incomplete picture.
- A report is no longer lost when the process of a Play takes long to end.
- Two games playing at once share one limit of downloads, and a temporary error of the asset servers is asked again before an asset counts as missing.

## 1.7.1 · Windows x64

See [what 1.7.1 corrects](docs/release-1.7.1.md).

- A Play with `asset_auth: "studio"` no longer reports a missing asset because of the default avatar's hair or mood.
- A Play without an account no longer fails its capture because Roblox refuses material textures to guests. The report lists them in `missing.plain_materials`.
- A capture waits for its images from the moment the GPU is open and the avatar is dressed, so a cold start no longer uses up the wait.
- Classic hats and hair with a saved thumbnail camera, older animations stored as XML and mood animations load.

## 1.7.0 · Windows x64

See [what changes and how to update](docs/release-1.7.0.md).

- Saved scripts reach Studio sooner: the bridge tells the plugin that an edit is ready, and a file locked by another program is read again without a new save.
- Independent MCP calls run together, and `wait_synced` waits inside the bridge. A bridge that stopped by accident is started once.
- Instance reads and edits use the same call with the place in the observer, in Studio or closed.
- Each Studio window is tied to its own place, so two games no longer hold each other. A window that cannot be identified is left alone.
- A Play picture waits only for what the camera sees, shows the player's avatar and lists what the interface is missing. Play processes can be reused between runs.
- The agent skill is a short page that names the longer ones. A list of 13 tools is optional, and every older name stays.
- Setup checks the new tools before it replaces the working version.

## 1.6.1 · Windows x64

See [editing, delivery and saved versions](docs/release-1.6.1.md).

- The save action requests a version on the active writable Team Create connection without publishing. It keeps the existing Studio path when Studio owns Edit. The observer route has mock coverage. Live behavior remains unverified.
- Updated the agent skill with scoped searches, grouped reads, base protection before edits and repeatable performance comparisons.
- Documented how to follow the verified Edit session when Studio opens or closes and how to preserve in-flight work during recovery.
- Separated save receipts from exact-version comparisons of script bytes, stored Bool properties and supported attributes.
- Windows x64 native setup requires a matching pin or verified local package. It rejects the 1.6.0 ZIP and its executables.
- Added alternatives for connectors with fewer tools or fields. The guide now checks the loaded schema before using batch reads, event cursors or background jobs.

## 1.6.0 · Windows x64

See [upgrade steps and limitations](docs/release-1.6.0.md).

- Added compact health diagnostics, loaded-versus-installed version checks, batched script reads, observed event cursors and guarded `change` requests. A local worker failure allows selected reads to retry once.
- Added background Studio open and close jobs, per-place operation tracking, plugin heartbeat detection and dialog reporting. A lost save reply can trigger read-only timing checks. Use saved hashes to verify scripts.
- Added render-free Play checks, compact verdicts, pooled guest processes and selective reuse of recent clean checks. Authorized asset jobs share HTTP limits and keep grants within each run.
- Extended capture to simple `AlwaysOnTop` world previews. Unsupported layouts can still produce skipped-frame diagnostics.
- Changed Windows port selection and supervisor failure reporting. Added guarded observer recovery after manual closure, plugin identity checks for eligible duplicate scripts and confirmed repair of idle workspace Play copies.
- Separated unreadable Studio state from mutation checks, current sync health from old transport errors and cloud connectivity problems from key rejection.

## Earlier releases

[1.5.0](docs/release-1.5.0.md) · [1.4.0](docs/release-1.4.0.md) · [1.3.0](docs/release-1.3.0.md)

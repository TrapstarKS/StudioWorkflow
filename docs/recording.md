# Record a local Play

Use a matching Python host and native Play from this revision. Check the [CLI help and MCP tool list](mcp.md#cli-and-mcp-coverage) and the [effective binary](mcp.md#binaries). The [1.8.6 release notes](release-1.8.6.md) cover that release only.

## Pick the input and the player

1. Start with a small trusted `.rbxl` or `.rbxlx` on local disk. Substitute the actual name for `sample.rbxl` in these MCP requests. Keep the same path and content throughout the run. A configured `"source":"saved","place":"demo"` can replace `"file":"sample.rbxl"` if retrieving that version via Open Cloud is authorized. Check `place_source.version` and [verify the content](workflow.md#what-the-evidence-proves) if a specific change matters. While the connected observer has the place, `"source":"live","place":"demo"` pictures it as it is now, and every run exports a new copy. Captures reject implicit live access and `last`. Stop and choose a source explicitly.
2. For an ordinary guest, omit both account fields, `user` and `profile`. If access to private content is needed and authorized, choose `"asset_auth":"studio"`. Only **asset preparation** uses existing Studio access. The player remains a guest. `"user":"-2"` selects a different simulated local ID. A positive ID or name can trigger a public lookup. Leave game HTTP off and omit seeds, profiles and additional players for capture.
3. Run a small startup check before requesting a GPU capture. For example, call `play_test` with the following arguments when Studio asset access is authorized.

```json
{"file":"sample.rbxl","asset_auth":"studio","seconds":3}
```

Inspect `player`, `asset_access` and any loading errors. To inspect a runtime object, choose `mode: "play"`. For a camera aimed at an object already present in the file, see [Edit captures](play-test.md#viewport-captures). Neither path records the desktop or an existing Studio session.

If the error mentions one simulated player, **omit `players` entirely**, even `players: 1`. For a specific identity use `user`. Setting `as` on a step cannot select a multiplayer camera. Keep multiplayer checks in another run. Five independent recording requests would also compete for GPU and disk. Start with a single recording.

## Prepare assets without Play

Require an advertised `seed_assets` tool or the corresponding `seed-assets` CLI subcommand and a verified matching `play_test`. Stop if support is absent. Never substitute a normal Play when scripts must stay off.

With explicit permission to use the Studio account, send this to **`seed_assets`**. Use a single spelling for the asset option. `asset_account: "studio"` is an alias for `asset_auth: "studio"`. Conflicting values must fail.

```json
{"file":"sample.rbxl","asset_auth":"studio"}
```

If MCP returns `running: true`, poll **`seed_assets`** with `{"run_id":"RUN_ID","wait":0}` using the exact returned ID and the same workspace route. Add `"cancel":true` to cancel your own job. Omit file and account options on polls. Preparing assets shares the [active job limit](mcp.md#independent-plays) with Play.

The CLI accepts `seed-assets` and the spelling `seed_assets`. Choose **one** source. The second example also requires permission to retrieve the saved place.

```sh
studioworkflow --root "WORKSPACE" seed-assets --file sample.rbxl --asset-auth studio
studioworkflow --root "WORKSPACE" seed_assets --source saved --place demo --asset-account studio
```

This operation prepares supported static references without starting the simulation, executing game scripts, invoking the GPU or importing saves. It is separate from `seed_from_real`. Do not supply player, overlay, script or arbitrary asset ID inputs. The Python host probes the native `--seed-assets --asset-auth studio` route without sending the file first. An old binary can ignore unknown flags. If the probe fails, check the selected executable. Never bypass the probe by feeding the file directly to an older tool.

Both hosts require a local seed file to be inside the selected workspace. Use a trusted copy directly beside the existing `.studio-workflow` directory or in a [supported workspace subdirectory](play-test.md#asset-scope-and-diagnostics). With `source: "saved"`, compare `place_source.version` on preparation and recording. A newer save may have appeared between them.

Keep using `asset_auth: "studio"` on the actual recording. An unauthenticated run cannot inherit private access from preparation. A cache hit still requires a new access check. Local files reuse authorized content within the same workspace and account. For trusted saved downloads, the same workspace, account and place can reuse it across versions. Check the version to confirm the input. A successful seed cannot warm a GPU or guarantee a complete frame.

## Retry a subset

For an authorized `seed_assets` request, select a trusted saved source and specify `asset_auth: "studio"` again. Use `asset_cache: "use"` or `"refresh"`. Choose one filter.

- `from_run` takes the exact `asset_failure_run` returned in this workspace. For example, replace the placeholder in `{"file":"sample.rbxl","asset_auth":"studio","from_run":"ASSET_FAILURE_RUN"}`. The polling `run_id` serves a different purpose. The host verifies the private record's integrity against the workspace and run. The host rejects missing logs, logs copied from another workspace and records with missing or invalid integrity tags. Keep the records and key private.
- `ids` takes a nonempty list of positive integer IDs within `asset_limit`. Use it for a separately chosen, authorized subset. Never use it to bypass a refusal.

`asset_failure_count` counts recorded rows. `asset_retry_count` counts distinct IDs eligible for `from_run`. Eligible reasons are `byte_limit`, `time_limit`, `timeout`, `pending`, `network`, `cache_busy`, `request_failed` and HTTP 408, 429, 500, 502, 503 or 504. Wait after 429. A single nonrecoverable reason for an ID excludes it, even alongside a transient failure. HTTP 401/403, cached refusals, `forbidden`, `outside` and `not_selected` all exclude the ID. An empty selection or one exceeding `asset_limit` is rejected.

Only the selected IDs carry over. Specify the intended [paths and scope](play-test.md#select-assets-for-one-screen) on the new request. The current saved document, selection and permissions determine eligibility. An intact log conveys no access.

Check `asset_failures_truncated` when present. A bounded failure list may miss items. Keep the per-ID reasons in the private run log. With permission, `reset_failed_assets: true` on public Play clears only identifiable cached HTTP 401/403 failures. `asset_failures_reset` counts removed entries. Studio Play and seed reauthorize each request and report zero removals. Compare `asset_scope.asked` with `asset_scope.static` and check `time_limit` and `byte_limit` before treating coverage as complete.

## Investigate missing content

For a [targeted screen](play-test.md#select-assets-for-one-screen), compare `asset_report.by_tier` with each capture's `missing_visible` entries (`id`, `where`, `reason`). The renderer checks up to 4,096 distinct image IDs on visible HUD `ImageLabel` and `ImageButton` objects intersecting the crop. It reports up to 32 missing IDs with one location each. `missing_visible_omitted` counts additional detected rows left out. Compact samples can show only three rows. Read the full private log before diagnosing an icon. An empty sample cannot establish coverage of the whole image.

- `outside` or `not_selected` calls for checking the saved scope, instance names and module paths. A permission denial still applies.
- For `byte_limit`, match the ID in `asset_access.reasons.byte_limit.samples`. A sample with `stage: "budget"` means the run exhausted its download budget. With `stage: "scope"`, the remaining bytes were reserved for selected paths and UI assets when this request was refused. Both count toward `byte_limit`. Keep these separate from `outside`, `not_selected` and HTTP responses.
- If the ID has no matching sample, the cause of the byte cutoff is unknown. Private retry rows, capture entries and older binaries may omit `stage`. Check `time_limit` separately from individual `timeout` and `network` errors or a `pending` image at capture time.
- For a blank [3D preview](play-test.md#3d-previews), check the HUD frame's `CurrentCamera` and compare `viewport_frames` (drawn) with `viewport_frames_not_rendered` (skipped). Simple `AlwaysOnTop` previews can draw in `BillboardGui` and `SurfaceGui`. Check the skipped count for unsupported layouts and inspect the actual frame. In `engine_gaps.not_rendered`, `visible` is the highest skipped count in any one capture. Compare known skinned mesh poses across frames. Capture updates poses each frame, but Studio parity remains untested.

| Signal | Action |
| --- | --- |
| 401 on an asset | An individual response cannot distinguish a denied item from an expired session. Check whether preparation could reverify Studio access. If verification failed or the account changed, stop. Do not switch accounts. |
| 403 | The requesting identity may lack access. Check the affected IDs privately with the asset owner. Retrying with another simulated `user` cannot grant access. |
| 404, empty or invalid data | Check availability and the supported type separately. |
| 429 or a deadline | Stop repeated requests, reduce the fixture and respect rate limits. |
| Gaps after preparation | Compare the [saved ID scope](play-test.md#asset-scope-and-diagnostics) with runtime references. Inspect missing and pending counters for each frame. A log line alone cannot identify which part of the image is affected. |

To prioritize a missing icon, include its saved screen and defining module in `asset_paths` on a new authorized request. The engine may remember an earlier refusal, so waiting in the same Play cannot guarantee another attempt. An eligible text reference identified as a texture or decal at request time can use the UI reserve. `asset_report.by_tier.visible` tracks priority. It neither proves that the image appeared on screen nor grants access.

Read `asset_access.total`, `authorized`, `failed` and `complete`. A mix of accessible and inaccessible assets means **partial coverage**. If `asset_note` warns of unavailable content, inspect `asset_access.reasons.http_403.count` and `samples` when present. A sample can identify the ID, stage, kind and related ID. Each reason retains at most eight samples. `truncated` means the list is incomplete. [Compare the stored reference](mcp.md#inspect-an-asset-reference) in the same file. Keep these details local.

The native preparation report includes `seed_assets: true` and `ok: false` for incomplete coverage. A session verification failure or exhausted budget can stop the operation before a coverage report exists. Missing counts and zero recognized IDs provide no evidence that dynamic assets work. Ordinary gameplay can still succeed with missing assets. A capture with partial authorization coverage fails with `render_incomplete` even if a file was written.

An anonymous capture can encounter an existing `.fail` marker. If present, `visual.negative_cache` summarizes earlier guest markers for a bounded sample of missing meshes and textures. Check `source`, `checked`, `reasons` and `truncated`. Historical markers cannot establish a current denial. The authorized preparation path checks permissions separately. It can try a previously denied item without waiting for the guest marker to expire. Do not delete markers in bulk, copy private bytes into the anonymous cache or rely on a fixed expiration interval. After a context change, check the new preparation report. Treat logs, samples, cache files, frames and movies as private.

The private asset cache trims older entries toward 4 GiB per workspace after writes. Busy entries can keep it above that target. A busy slot can prevent a seed from caching an item. Inspect the reported reason before retrying.

## Overlay selected scripts

Omit `local_scripts` to use scripts from the copy. `true` overlays the entire editable mirror, including other people's changes. When the host supports a list, pass the exact paths relative to `studio/<alias>/Files/`. Use the configured alias and preserve filename suffixes. Always use a JSON array for a selection, even for one file. Avoid quoted booleans and bare strings. The following `play_test` request uses only one local replacement.

```json
{"file":"sample.rbxl","place":"demo","local_scripts":["ServerScriptService/Main.server.luau"],"seconds":3}
```

The CLI accepts a repeatable `--script` argument. Keep it separate from `--local-scripts`, which selects the full mirror. A host that only checks whether the list is nonempty can silently select **every** script. Before using a shared mirror, verify the end-to-end selection on a disposable fixture with one selected file and one unrelated edit. CLI parsing alone cannot verify the result.

```sh
studioworkflow --root "WORKSPACE" play-test --file sample.rbxl --place demo --script ServerScriptService/Main.server.luau --seconds 3
```

Use 1–256 existing `.luau` files under a service in the selected place. The host accepts the service-relative example above, `Files/ServerScriptService/Main.server.luau` or `studio/demo/Files/ServerScriptService/Main.server.luau`. Use each path once. Absolute paths, `..`, links, missing files, cross-place paths and ambiguous duplicates are rejected. Omitted scripts keep the saved version. Include changed dependencies explicitly.

Inspect the overlay report for actual changes and skips. Keep the selected files stable while the snapshot is taken. If a client accepts only a boolean, **omit the overlay** or use a disposable fixture. Never substitute `true` for a list. An overlay cannot grant access to new assets, acquire a hold or suspend background sync.

## Choose PNG or MP4

For a short PNG sequence call `play_test` with an explicitly authorized capture. Here the native tool checks Studio access on demand for eligible saved references. The player stays a guest.

```json
{"file":"sample.rbxl","mode":"play","asset_auth":"studio","steps":[{"capture":{"region":[0,0,320,180]},"times":4,"every":0.25}]}
```

Check `status.encoder.source` (`mode: "full"`) under the recording launcher. [Discovery](setup.md#optional-recording-tools) checks `STUDIOWORKFLOW_FFMPEG` first, then `video.ffmpeg` in the workspace configuration, then PATH. A bad environment override stops discovery. An unusable configured path can fall through to PATH with `video_ffmpeg: "ignored"`. Verify the chosen executable before recording.

For a movie, use a matching Python host and native Play binary, a supported GPU and a [trusted FFmpeg with libx264](setup.md#optional-recording-tools). Ordinary Play and PNG capture work without an encoder. Each recording below uses one device, a guest and a disposable local file. For restricted content add `"asset_auth":"studio"` at the top level or `--asset-auth studio` on the CLI only when authorized. Keep the simulated player separate.

## Preview and first frame

Before rendering, add [`"validate_only":true`](play-test.md#validate-before-running) to the request. Check `captures` against the expected number of PNGs, including video frames. This checks the schedule and viewport offline without opening the GPU or testing the encoder. Remove `validate_only` to record.

For a one-second preview, use `{"file":"sample.rbxl","mode":"play","steps":[{"capture":{"video":true,"preview":true,"duration":1,"wait_assets":5}}]}`. Preview defaults to 15 fps and scale 0.5. Explicit cadence and scale take precedence. For a production clip set the desired options directly. Check MCP `status.encoder` with `mode: "full"` or the [setup diagnostic](setup.md#optional-recording-tools) first. Discovery alone cannot establish codec support.

The initial asset wait defaults to 1.8 seconds. Set `capture.wait_assets` to a positive number of seconds up to 30 or `true` for 30 seconds. This applies to the first frame of each capture step. Only that frame reports `waited_ms` and `wait_timed_out` for an explicit wait. A refused image can remain missing even with `wait_timed_out: false`. Check `missing.assets` for IDs by kind and reason and `missing_visible` for visible HUD gaps.

- **Video** allows up to 250 ms for assets on later frames in the same step. This drops to 32 ms if the preceding frame still had pending assets, UI images or fonts. These waits leave the simulation sampling rate unchanged.
- **Still images** can wait longer while assets arrive or clothing is fitted. The extra wait ends after 10 seconds without progress, or 30 while downloaded files are still opening. It shares the run's [extra time](play-test.md#plain-and-scripted-runs) with GPU setup and downloads, reserving up to 15 seconds to draw. Set `wait_assets: false` to keep the default initial wait and skip this extension. An explicit `real_seconds` leaves no extra time.

An incomplete picture can still produce a PNG. Check `ok`, `render_incomplete` and the frame's `missing` details. With `steps_ok: true` the steps passed even if the picture lacks assets. With `steps_ok: false` the scenario itself failed.

`visual.first_frame_complete` measures tracked asset readiness for the first video frame when recording, otherwise the first capture. It can be true with undrawn 3D previews. Check [capture quality](play-test.md#review-frames-side-by-side) and [missing content](#investigate-missing-content) separately. The renderer does not reproduce the Roblox client's texture streaming delays.

For clips at the same resolution and frame rate, compare `init`, `scene`, `draw_read` and `png` totals in `visual.video_cost_ms`. Use `mean_after_first` for average frame costs after startup. Compare `scene_reused_frames` and `items_reused` on matched stationary and moving scenes. A zero count alone cannot explain invalidation. Treat missing counters as unknown. Verify animated meshes and UI independently.

## Record at 60 fps

Start with a one-second sample. Confirm that the loaded versions support `capture.duration` and schedule frames in Play. A host that changes only the encoder rate cannot make this recording. Stop if duration is rejected, the sample count is off or the game timestamps are missing. See the [historical 1.3.0 Windows recording results](release-1.3.0.md#release-evidence).

For one simulated second at 1280×720 send this to `play_test`. One step requests 60 renders, starting at the current simulation time.

```json
{"file":"sample.rbxl","mode":"play","device":"1280x720","steps":[{"capture":{"video":true,"fps":60,"duration":1}}]}
```

The CLI takes the same steps as a single JSON array argument. This example uses POSIX quoting. On Windows use a shell that preserves embedded double quotes for native programs. If quoting is uncertain, use the MCP object above.

```sh
studioworkflow --root "WORKSPACE" play-test --file sample.rbxl --mode play --device 1280x720 --steps '[{"capture":{"video":true,"fps":60,"duration":1}}]'
```

If you know the frame count, use `{"capture":{"video":true,"fps":60},"times":60}` as the step. Choose **either** `capture.duration` in simulated seconds **or** integer `times` on the step. Duration multiplied by fps must give a whole frame count. Leave `every` out when using `fps`.

To keep a slower source cadence, omit `fps` and specify `every` on the step. For example `{"capture":{"video":true},"times":10,"every":0.12}` requests ten samples over 1.2 seconds, about 8.33 fps. Play selects the nearest 60 Hz simulation tick for each requested instant. Individual gaps can span seven or eight ticks here. A conflicting `fps: 60` must be rejected. Remove `every` and record again at 60 fps for smooth motion.

### Longer recording

After the short sample succeeds, check capacity before requesting 21.6 simulated seconds at 720p. The example allows up to 600 wall seconds for the Play run. On a shared MCP connection, add `"wait":0` at the top level and use the returned `run_id` to poll or cancel that job.

```json
{"file":"sample.rbxl","mode":"play","device":"1280x720","real_seconds":600,"steps":[{"capture":{"video":true,"fps":60,"duration":21.6}}]}
```

| Requested clip | Frames | Last sample relative to start | End of last frame |
| --- | ---: | ---: | ---: |
| 1 second | 60 | 59/60 s | 1 s |
| 21.6 seconds | 1,296 | 1,295/60 s | 21.6 s |

Frame `i`, counted from zero, represents `t0 + i/60`. The final frame covers the last 1/60 second. Sampling again exactly at the end would add an extra frame. An existing 180-frame sequence spaced 0.12 seconds apart covers 21.6 seconds. Simply playing those frames at 60 fps shortens it to three seconds. Duplicating or interpolating frames supplies no further observed game states. Preserve the original and make a fresh capture.

### Cost and limits

At 1280×720, the 1,296 frames contain 1,194,393,600 pixels. That amounts to about 4.45 GiB of uncompressed RGBA across the whole clip. Measure peak memory, stored PNGs, temporary files and final MP4 size separately. Reserve local disk space and monitor memory, GPU use and elapsed time. Rendering offline can take much longer than playback. The first rendered frame can include [GPU setup](play-test.md#timing-and-permissions).

Use Play mode and prefer a single required video step. Multiple video steps must be adjacent, at one size and cadence. Only marked steps go into the silent H.264 file. If an action or ordinary capture must intervene, record separate clips. Run pixel comparisons separately. The candidate host, renderer and encoder apply these limits.

| Resource | Limit |
| --- | --- |
| Sampling | 0.1–60 fps. Explicit `every` must be 1/60 to 10 seconds. If both are absent the default is 30 fps. All video steps use the same rate. |
| Length | Up to 30 seconds of movie and 1,800 total captures, including up to 100 ordinary PNGs. PNG-only runs retain their 100-frame cap. |
| Resolution | 4,194,304 pixels per frame and 1,500,000,000 per run, counted on the scaled viewport **before** cropping. Lower `device` dimensions or `scale` to reduce this cost. |
| PNG storage | 20 MiB per PNG and 6 GiB total in a video run. Account separately for scratch space, the final MP4 and logs. |
| Play time | `real_seconds` defaults to 600 for video, also the maximum. A smaller explicit value shortens the wall budget. Keep `seconds` large enough for the requested simulation including earlier actions and the final interval. |
| Encoding | 90–300 additional wall seconds depending on the input pixel count. The MP4 must be smaller than 64 MiB. Odd dimensions are padded to even sizes. |
| MP4 verification | Up to 30 additional wall seconds, with at most 2 MiB of packet metadata. An incomplete inspection fails the video request. |

If the host or binary rejects the request, reports a budget limit or times out, keep the diagnostic and mark the recording incomplete. Try a shorter clip at the same cadence or reduce resolution. Do not disable safeguards or change the output rate to compensate.

### What stays on disk

A 720p frame takes about 1 MB, so a long clip leaves a gigabyte of PNGs beside an MP4 of a few megabytes. A day after a finished video, the next Play in the workspace deletes the frames between its first and its last one. This happens at most once an hour, whatever the number of agents, and the next report says so in `captures_removed`. Copy a frame out of the run's folder if you still need it.

| Kept | Until |
| --- | --- |
| MP4, `report.json`, first and last frame of a finished video | You delete them |
| The other frames of a finished video | 24 hours after the newest date of the run's folder, MP4 and report |
| Ordinary PNGs, also in the same run, and the frames of a video that failed | You delete them, or [`play_test.capture_days`](setup.md#configuration) days if you set it |

A finished video has `video.ok: true`, its MP4 and as many frames as requested. A run whose report lists no pictures, because it crashed, timed out or lost its report, keeps them all, also with `capture_days`: delete it by hand. A link, a file with another name and a frame changed after the MP4 was made stay too. `capture.compare` renews the date of the run it names. Against an ordinary picture that is gone it is `inconclusive` with `reference_unavailable`. A run with a video was never a baseline (`reference_metadata`).

### Check the result

1. **Game time.** Open the complete report at `log`. Require `visual.sampling_complete: true` and matching `video_requested`, `video_frames` and `video_intervals` inside `visual`. In `visual.captures` check `video_index` from 1 through the requested count. For these single-step examples `simulation_tick` should increase by one and `game_time` by 1/60 second throughout, within timestamp precision. Check for late gaps or repeats even when the first and last frames look right.
2. **File time.** Inspect the decoded video's frame count, presentation timestamps (PTS) and end time [independently](release-1.3.0.md#qualify-60-fps-recording). A nominal 60 fps label or a successful encode alone is insufficient. Confirm that known motion progresses between frames. A still scene can legitimately give identical images.
3. **Wall time.** Compare the elapsed time of the whole job with `video.render_wall_seconds`, `video.encode_wall_seconds` and `video.verification_wall_seconds` when present. Admission can add [queue time](play-test.md#queue-and-task-budgets) before Play starts. Frames rendered per wall second describe machine throughput. They do not determine the sampling rate or the movie duration.

Check both the overall verdict and `video.ok`. Compare `video.requested_frames` and `video.captured_frames` with `video.frames`. `video.simulation_seconds` and `video.simulation_fps` describe game time. When present, `video.render_fps` covers measured frame work only. For the movie at `video.path`, check `video.fps`, `video.duration_seconds` and `video.verification.source`. The host inspects compressed packets using `ffprobe` or `ffmpeg_framecrc`. This checks cadence and duration. Decode the movie separately to verify visible motion.

On failure inspect `video.error` if available, encoder discovery in the **host's** environment, execute permission and codec support. Keep any completed PNGs and the local log. Never download an encoder as a side effect of a request. A missing frame, invalid timestamp or incomplete report leaves 60 fps unverified.

## Keep other sessions independent

For five separate simulations on one server, use [one request per caller](mcp.md#independent-plays) with `wait: 0`, the exact returned `run_id` and the same route throughout. Avoid using a shared profile or overlaying the whole mirror. A shared GPU, disk and network can still limit throughput. Use one small recording at a time when measuring performance.

During an MCP recording, `video.png_files` can count filenames while work continues. Treat it as progress only. In a run that also takes ordinary PNGs it counts those too, against `video.requested_png_files`. There `video.video_png_files` counts the movie's own frames against `video.requested_frames`. If the separate movie count is unavailable in a mixed run, leave movie progress unknown. A file can exist before its final interval or encoding completes. Poll the exact ID for the verdict. If you request cancellation, `cancelling: true` still means work is in progress. Leave other jobs running and check again with the same ID.

If saved-version lookup reports `database is locked` after its bounded retries, leave the database, bridge and other jobs intact. Wait for the current sync to finish or choose a stable authorized local file with overlays off. Do not start another Play until you know whether a job was created.

Keep the default short response for large recordings. Inspect the verdict, any failed step, missing content, elapsed times and `log`. A large `visual.captures` list can show just the first and last frames. Check `visual.captures_omitted`, `missing` and `comparison_counts` for problems between them. The local `report.json` at `log` holds the detailed capture evidence. For a full response from the start request `report: "full"` or `--report full`. If paginated, [retrieve all pages](mcp.md#reading-or-cancelling-play). Pages reconstruct the requested response. A new Play would sample a different run.

If the host recovers a partial report, check `failure_kind`. Only `timeout` confirms the host deadline expired. A `missing_report` can have no known exit code. Preserve the exit code if present, elapsed time, last complete evidence and the run directory locally. A residual PNG cannot establish completion. Avoid guessing the cause or rerunning a live action. If only the connector failed, [recover the session first](workflow.md#recover-without-interrupting-other-sessions).

When available, `report.jsonl` in the verified capture directory records partial **steps**. Read only complete, consecutive newline-terminated records from the same `run`, starting at `i: 1`. Stop at the first gap or malformed record. A record can say `step_ok: true` and `partial: true` together. Check `value_omitted` and, in a final report, `visual.journal.steps_written` and `write_failed`. A single video step can contain many frames. Its journal entry cannot replace the per-frame timeline or the final `report.json`. Keep the journal private.

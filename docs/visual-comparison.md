# Compare two local captures

Use a [play_test](play-test.md) capture step in a disposable place. Without a capture there is no GPU setup, image processing or baseline lookup. Comparison reuses the candidate's RGBA crop after the PNG is saved. It adds no render, extra simulation step, video, subprocess or replay.

Start with a small stable region, one device and the same inputs in both runs. Keep the fixture, input sequence, engine build and device settings with your reproduction. Use the same simulated player and [asset access](play-test.md#asset-access-and-player-identity) on both sides. Leave profiles, seeds and in-game HTTP off. If permissions or content changed, record a fresh reference.

```json
{
  "file": "fixture.rbxlx",
  "mode": "play",
  "device": "640x480",
  "steps": [
    {"capture": {"region": [0, 0, 300, 200]}}
  ]
}
```

Inspect the first PNG and the asset counters. Copy **`visual.captures[0].run` and `frame`** from the baseline. The MCP polling token `run_id` identifies a different resource. Keep the same steps, replacing only that capture step with the following example using your own run ID.

```json
{
  "capture": {
    "region": [0, 0, 300, 200],
    "compare": {"run": "run-abc12345", "frame": 1, "tolerance": 2, "max_changed_ratio": 0.001}
  }
}
```

For an element use the same selector, for example `{"capture":{"element":"Hud.Button","compare":{"run":"run-abc12345","frame":1}}}`. A moved or resized element makes that comparison inconclusive. To detect movement as a pixel regression, capture a fixed region around the element in both runs. For Edit, use `mode: "edit"` with an explicit camera such as `{"capture":{"from":[0,0,10],"at":[0,0,0],"hud":false}}` in a static fixture.

## Request and result

| Field in `capture.compare` | Contract |
| --- | --- |
| `run` | Required sibling capture ID matching `run-[a-z0-9_]{8}`. |
| `frame` | Required integer from 1 to 100. One-based PNG number within the baseline. |
| `tolerance` | Integer from 0 to 255, default 0. A pixel changes when **any** absolute RGBA channel delta exceeds this value. |
| `max_changed_ratio` | Number from 0 to 1, default 0. A ratio equal to the limit passes. |

Omit `compare` to record only. Unknown keys, paths and non-object comparisons are invalid requests. A comparison cannot use `optional: true`. The step's `times` must be a positive integer when supplied. Both modes reject an out-of-range sequence before rendering.

For example, this Play step compares three crops against frames 1, 2 and 3 of the same run. Record the baseline with the same step, removing only `compare`. Play requires matching frame numbers and capture times. Edit can start at any baseline frame as long as the whole sequence fits within 1–100.

```json
{
  "capture": {"region": [0, 0, 300, 200], "compare": {"run": "run-abc12345", "frame": 1}},
  "times": 3,
  "every": 0.1
}
```

Read `visual.captures[].comparison`. Its `reference` echoes the two identifiers and both effective thresholds. The measured statuses `pass` and `fail` include `changed_pixels`, `total_pixels`, `changed_ratio`, `max_delta_rgba` and `bounds`. The four maximum absolute deltas include tolerated pixels. The bounding box covers changed pixels in physical viewport coordinates as `[left, top, width, height]`, or `null` for zero changes. Subtract the PNG's `origin` to locate the box inside the crop. The ratio uses the entire cropped area. A pass can have visible differences under a loose threshold. Keep exact defaults until repeat captures justify a tolerance.

An `inconclusive` result includes a short `reason` and no invented measurements. Check these groups first.

| Reasons | What to review |
| --- | --- |
| `candidate_assets`, `reference_assets` | Missing meshes or textures, loading, sky, pending assets, GUI images, fonts or logged asset failures. |
| `view_mismatch`, `crop_mismatch` | View version, logical viewport, insets, scale, HUD, target, effective camera position, forward, up and vertical FOV, then actual crop origin and size. |
| `mode_or_time`, `capture_schedule` | Edit versus Play, game time or earlier capture instants. |
| `reference_unavailable`, `reference_metadata`, `reference_frame`, `candidate_metadata` | Missing or unsafe entry, missing data, wrong frame, invalid report or a capture from an older binary. A run with a video cannot be a baseline. With `play_test.capture_days` set, [old pictures](recording.md#what-stays-on-disk) are gone. Record a fresh baseline without video. |
| `reference_failed` | The baseline failed, lost log evidence, logged errors, skipped work, had an incomplete probe or lacked a passing result for every requested comparison. |
| `incomplete_log` | The current Play run lost log evidence. Reduce noisy output and repeat the affected run. |
| `candidate_size`, `pixel_limit`, `file_size`, `invalid_png`, `deadline` | Size, PNG format, truncation or time budget. Reduce the region or shorten the run. |

Both `fail` and `inconclusive` return a capture error. Play and Edit retain the saved candidate's `path`, comparison, one-based `step` and `ms.compare`, set `ok` false and identify the failed step. Errors before saving may leave no frame. The JSON contains no image bytes.

Compare `visual.comparisons_requested` with the number of results. If a successful run lacks a requested result, update the binary and rerun. A usable baseline needs `ok: true`, a complete frame sequence, no recorded step failures (including optional failures), and successful comparisons throughout.

For both Play and Edit, the presence of `log_incomplete` in the baseline's `report.json` invalidates it even if `ok` is true and the marker is null or malformed. After checking the frame sequence, the reader returns `reference_failed` before opening the baseline PNG. Record a fresh baseline. On either side, `output_dropped` alone indicates omitted prints and does not invalidate a comparison.

Play checks the candidate log again after the final engine output. A late failure can affect every frame. Measured comparisons become `inconclusive` and lose their pixel metrics. The reason is `candidate_assets` if assets failed or `incomplete_log` if only log evidence was lost. Previously inconclusive frames keep their specific reasons. An earlier step failure remains the primary failure.

## Scope and limits

- The host supplies the workspace and creates `.studio-workflow/captures/run-XXXXXXXX`. Only a different sibling's `report.json` and derived `frame-NNN.png` are read. Report paths are ignored. Links, Windows reparse points, multiply linked files and special files are refused. Protect the workspace from other writers. The report and PNG have no cryptographic binding.
- A full baseline report may occupy up to 1 MiB. Only a static noninterlaced RGBA8 PNG with the encoder's IHDR, at most 4,096 IDAT chunks and IEND is eligible, up to 20 MiB. The crop can have at most 4,194,304 pixels with each dimension at most 4,096. Decoding uses one extra RGBA frame up to 16 MiB plus decoder and I/O storage. Element selectors over 256 UTF-8 bytes omit comparable view data.
- Each comparison has at most two seconds within the original wall-clock deadline. The reader checks its budget on bounded reads and the comparison checks each row. A blocked filesystem call or a decoder operation already in progress can return late. Late results are discarded.
- Play requires the same frame number and prior capture times. Effects advance by at most **0.1 seconds per capture**, even after a longer wait. Matching schedules can compare these sampled renderer outputs only. They cannot verify every particle, intermediate animation frame or continuous effect trajectory. Edit uses explicit null game time.
- Known asset signals are conservative. The renderer cannot establish that every fallback or remote asset failure was reported. A pixel match cannot establish Studio parity, correct input handling or matching behavior on another machine. Use separate references per platform, GPU, driver, font set and build. Check layout assertions, asset logs and the [API diagnostics](api-diagnostics.md) separately.


# StudioWorkflow 1.4.0

Use the 1.4.0 Python host with the matching Windows x64 tools. The installer pins the ZIP and all four executables. macOS requires separate native qualification and has no 1.4.0 package pin. The [1.3.0 Windows results](release-1.3.0.md) apply only to that version.

## Changes

1. Authorized asset preparation handles supported multi-segment Roblox CDN paths. Keep signed delivery addresses out of reports.
2. [Static asset preparation](play-test.md#asset-scope-and-diagnostics) accepts an integer `asset_limit` from 1 to 16,384, default 16,384. Trusted saved downloads can reuse content across versions within the workspace, Studio account and place. Loose files remain isolated by path. Each request requires authorization. `asset_scope` separates time and byte limits. Cache hits count toward the 256 MiB budget. Pause on HTTP 429.
3. [Targeted retries](recording.md#retry-a-subset) use `seed_assets` with the document, explicit Studio authorization and one of `ids` or `from_run`. Use the returned `asset_failure_run` for the latter. The bounded failure list stays private. `reset_failed_assets: true` targets identifiable public 401/403 failures on public Play only. Studio reauthorizes without deleting entries.
4. [Binary diagnostics](mcp.md#binary-diagnostics-and-repair) inspect Play and the observer separately. MCP `update` with `binaries: true` and `confirm: true` requests a verified package or a serial source rebuild. Check effective paths again after repair.
5. [Encoder discovery](setup.md#optional-recording-tools) reports availability in setup and MCP status. Use `STUDIOWORKFLOW_FFMPEG` for a trusted absolute local executable. FFmpeg is optional and separate from native tools.
6. [First-frame checks](recording.md#preview-and-first-frame) add `capture.wait_assets` and `visual.first_frame_complete`. Waiting up to 30 seconds cannot guarantee content availability or Roblox client fidelity.
7. Video `capture.preview` defaults to 15 fps and scale 0.5 while respecting explicit options. Review `visual.video_cost_ms` before drawing performance conclusions.
8. [Duplicate script review](workflow.md#review-duplicate-names) separates unresolved groups by location. The Team Create observer can use unique saved script GUIDs outside packages. Unresolved ordinal paths remain blocked.
9. [Observer recovery](workflow.md#recover-an-expired-heartbeat) includes optional `last_error` and `exit_reason`. Preserve uncertain writes. An abrupt exit may leave no cause.

## Upgrade and qualification

[Stage a separate installation](setup.md#stage-a-separate-installation). Keep the prior launcher and approved package for rollback. A missing release pin skips the download. Never substitute another version or change a hash to match an archive.

Before deployment, verify the wheel, ZIP and each executable on the target architecture. Use a disposable workspace and temporary plugin destination. Exercise missing and stale tools, explicit overrides, a shared Cargo target, blocked integrity checks and recovery. Check the MCP schema and both effective paths. Use mock authorization responses for access and retry limits. Compare first-frame evidence and a short preview with an explicit cadence on the same disposable scene. Verify duplicate handling and observer loss without joining a real game. Keep all private logs local.

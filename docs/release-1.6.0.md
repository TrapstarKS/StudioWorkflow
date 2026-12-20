# StudioWorkflow 1.6.0 for Windows x64

Use Python 3.11+ and matching Windows x64 tools. This page describes the 1.6.0 source and its qualification steps. It does not certify an artifact or a speedup. macOS is outside this release.

## Start with a disposable workspace

1. [Stage a separate installation](setup.md#stage-a-separate-installation). Keep [1.5.0](release-1.5.0.md) intact. Verify the wheel, source archive, manifest and `StudioWorkflow-windows-x64.zip` against independently approved hashes. Check all four executables. Use a [reviewed local manifest](prebuilt.md#qualify-a-local-archive) for an unpublished candidate.
2. Use an [isolated setup](setup.md#isolated-setup) with a temporary plugin folder. Check `studioworkflow --version`, the actual MCP launch command and full `status.binaries`. Verify paths and hashes even if the connector lists the new tools.
3. Call `status` with `{"mode":"health"}` in the intended connector. On `versions.restart_required`, collect reports and restart that connector. A stopped bridge is expected for an isolated local Play.
4. Try [a small check](play-test.md#check-a-local-file) on a trusted local fixture. For a fresh run ask for `force: true`. Keep the exact `run_id` if the job is still running. Retrieve its report before closing the session.

## Changes for shared workspaces

| Task | What to use | Limit |
| --- | --- | --- |
| Inspect a workspace | [Health and recovery](mcp.md#health-and-recovery), [batch reads](workflow.md#read-several-scripts) and `place_diff` | A cached session summary cannot authorize a write. The event cursor covers observed scripts only. |
| Edit several scripts | [`change`](workflow.md#change-scripts) checks staged replacements, can wait for delivery and can verify an approved save | Clean Edit session, up to 16 files. Local recovery cannot undo a remote write. |
| Open or close Studio | [Background jobs](mcp.md#monitor-an-approved-studio-operation) and per-place operation state | Opening displaces the observer. Closing may save. Obtain approvals first. `dialog_open` needs the owner's attention. |
| Verify a save | [One save request](studio.md#save-once-in-edit) and bounded reads after a lost reply | A later version establishes timing only. Verify [hashes in that version](workflow.md#verify-a-saved-script). |
| Run headless tests | [Guest workers](play-test.md#guest-workers-and-fresh-runs), render-free `check` and compact `verdict` | Only eligible clean checks reuse results. Account access stays outside the pool. |
| Capture private content | [Per-run grants and shared HTTP limits](play-test.md#asset-scope-and-diagnostics) | A warm cache still needs authorization. [World previews](play-test.md#3d-previews) support simple `AlwaysOnTop` layers only. |

## Upgrade and recovery

- Coordinate a maintenance window before [activation](setup.md#activate-and-roll-back). A full update refreshes the plugin and owned skills. Reload the plugin when safe. Recheck [duplicate paths](workflow.md#review-duplicate-names) against the fresh inventory. Missing, invalid or repeated GUIDs can still block edits.
- New Windows installations avoid the dynamic port range. Existing workspaces keep their port. On `bridge_bind_failed`, follow [bridge recovery](setup.md#login-and-bridge-recovery). A stale supervisor heartbeat warrants inspection. A past transport error alone cannot establish a current outage. On `cloud_unreachable`, check connectivity before changing a key.
- [Native repair](mcp.md#binary-diagnostics-and-repair) requires explicit confirmation and can replace an idle workspace Play copy with a verified package. Preserve the old environment and the reported backup.
- [Unreadable Studio state](mcp.md#target-a-running-studio) can still yield diagnostic rows. Never infer permission to mutate. After [manual closure](studio.md#after-a-manual-close), Windows can restore a verified observer handoff by default. Set `auto_reconnect` to `false` to opt out. If identity or exit remains unclear, leave the session alone.

## Qualification and follow-up

Compare the same disposable scenarios against 1.5.0. Record median fresh Play time, cold and warm cache conditions, open and close durations and calls per save. Count reads separately from writes. The 13× workflow target is unmeasured here. See the [release checks](../CONTRIBUTING.md#release-checks).

For 1.7.0 review depth-tested or complex world previews, reuse beyond a parsed guest place and recovery of job results across connector restarts. Those cases remain outside the 1.6.0 guarantees.

# StudioWorkflow 1.6.1 · Windows x64

An authorized caller can request a saved version through the same Team Create observer that delivered the edits. This needs no Studio launch, second connection, local upload or publication. The tests use mocks. Live Team Create behavior remains unverified.

## Save on the current Edit connection

[Follow the Edit owner](studio.md#work-alongside-the-owner) for the selected place. A window on another place can coexist with the observer. If Studio joins this place manually, verify any handoff and require a fresh complete Edit snapshot. If the owner closes Studio, leave a valid observer alone or check recovery status. An unload can trigger [reassessment](studio.md#after-a-manual-close). Automatic recovery requires proof of process exit after a verified handoff. After recovery or Play, require a new complete Edit inventory. Preserve other windows, leases, holds, queued work and Play sessions. Native recovery timing is unverified.

1. Inspect the [loaded MCP schema](mcp.md#cli-and-mcp-coverage). Start with `status` for the place and add `mode: "health"` only where advertised. Neither a tool count nor the version installed on disk identifies the active contract.
2. [Protect the base](workflow.md#edit-with-studio-closed) before editing. Scope searches to the relevant files. Group reads where supported or use `read_script` for individual ranges. For held files, review the diff and check syntax before applying once. For a clean unheld batch, a supported `change` can combine delivery and an authorized save with `"save":true,"confirm":true`. Check eligibility and read access before submitting it.
3. Check each [delivery result](workflow.md#what-the-evidence-proves). Verify the place, session, epoch, script identity and intended hashes. Require a compatible host and observer, an active writable Edit session with a single owner, and completed sync.
4. With save permission and no prior or pending request, use `studioworkflow studio-save --place lobby` or `studio(action="save", place="lobby")` once. If `change` already requested the save, inspect its result and skip this step. Omit notes for Team Create.
5. For a direct save request through the observer, inspect the [Team Create result](studio.md#save-through-team-create). Require `via: "team-create"`, `state: "saved"`, `receipt_confirmed: true` and a positive integer `version`. With read access, [compare the intended script bytes](workflow.md#verify-a-saved-script) against that version. For [a batch](workflow.md#change-scripts), use its `save_version` receipt and reuse the comparison when `ok` and `saved_content` are both true. On hosts advertising [typed targets](workflow.md#verify-saved-properties-and-attributes), check selected Bool properties and supported attributes separately from the script result. Report unavailable evidence separately.

If the observer is outdated, ownership is unclear or sync is blocked, preserve the connection and diagnose. Never repeat an uncertain save or switch write methods. A local export, echoed edit or newer timestamp cannot prove the request succeeded.

When Studio already owns Edit, the [existing Studio path](studio.md#save-once-in-edit) remains available with Play stopped. Honor existing save permission within its scope. Publishing always needs separate authorization.

## Using the updated skill

- The skill covers bounded reads, held edits, guarded replacements where available and [performance comparisons](performance.md) with the same scenario and inputs.
- For a missing tool or field, follow the [documented alternatives](mcp.md#cli-and-mcp-coverage). Coordinate maintenance separately. Preserve pending jobs and unread reports.
- [Stage the installation](setup.md#stage-a-separate-installation) alongside 1.6.0. Verify the wheel, matching Windows x64 ZIP and all four native tools against reviewed digests. Native setup requires a qualified pin or trusted local package. The 1.6.0 ZIP and its binaries are rejected. The plugin version changes its file hash. Refresh owned copies only during an approved update. Keep custom edits and rollback files.
- A macOS installation requires separate native qualification. This guide makes no claim of a verified macOS release.

# Changelog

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

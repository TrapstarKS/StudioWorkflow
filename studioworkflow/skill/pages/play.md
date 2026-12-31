# Independent Play

## One run, every question

`play_test` leaves Studio alone. For low CPU, load once, put all checks and angles in `steps` and run one device at a time. Repeat only after a change or failed check.

| Origin | Use |
|---|---|
| `file: "sample.rbxl"` | Fastest with a small local `.rbxl` or `.rbxlx` |
| `source: "saved"` | Latest Roblox save via Open Cloud key. Report an older copy on `place_source.not_latest` |
| `source: "last"` | The last export of the live place |
| none | The live place. Needs the observer |

- `validate_only: true` (`play-test --validate-only`) checks inputs offline without export or Play. `play-plan plan.json` groups named `cases` with optional `defaults`. Use `--run` only for approved local `file` cases with explicit `mode: "check"`.
- Overlay only your `local_scripts: [paths]` (1–256, with `place`). `true` includes others' edits. Alternatively use `script_root`, a directory inside the workspace without links. With either, `create_folders: true` adds missing parents in the Play copy only.
- Without pictures use `mode: "check"`, `report: "verdict"` and a `device` list. Pictures take one device per run. `players: 2` and `"as": 2` address a second player in one world.
- Give each step one action (`click`, `prompt`, `fire` with `args`, `key`, `action`, `text` with `into`, numeric or conditional `wait`, `run`, `capture`, `layout`). Use `expect` to prove effects. Luau sees `player`, `gui` and `character`. For immediate reads use `every: 0`.
- A failed required step stops Play. For guesses set `optional: true`, a short `timeout` and a later `run` to find real names. Read `why` and `similar`.
- `seconds` caps game time. Omit `real_seconds` (per device) on a heavy game's first run. Plain `seconds` or `probe` alone use real time. Steps, `device`, `watch`, `until`, `report` or `perf` select 60 Hz.
- Keep HTTP, `profile`, `seed_from_real` and real users off unless needed. `reset_profile` destroys the local save. Simulated players lack login, saves and asset rights.

## Before launch

- `studioworkflow play-control` shows capacity. Preview `--action configure --limit 1` across projects or `--action configure --task ui --budget 2` for this project's `task: "ui"`. Use `--confirm` only with approval. Respect pauses and budgets.
- Set `queue_wait` (0–600 s, default 0) for a slot. Keep `worker: "auto"` unless diagnosing with `"dedicated"`. A warm worker starts a fresh game. A clean identical check may return `reused: true` for 30 s.

## Wait and read

- `wait` (default 45 s, max 600) waits for results. Poll by exact `run_id` without launch options. Use `cancel: true` only on your job. Unread reports last 30 min.
- Inspect `queue_ms`, `queue_reason`, `prepare_ms`, `time.phases_ms`, `worker_mode`, `worker_fallback` and `worker_retired` for delays.
- With `truncated`, ask for `report_offset: 0` and follow `next_offset` to null, then join `report_json`.
- Read `ok`, `stopped`, `errors`, `failed_step`, `problems` and `not_covered`. Treat `partial` or `log_incomplete` as failure. Inspect `stop_reason` (`game_time`, `real_time`, `memory`, `process_died`...), `failure_kind`, `last_step` and `os_diagnostic` before any further action. Never retry automatically.
- `save_report: true` keeps a summary. Read its `report_id` with `play-report --id ID` or supply it as `baseline` for the same scenario. `comparison_errors` compares console and asset failures without changing `ok`.
- `assets_failed` counts tries, `asset_failure_count` assets. In `quality.assets` only `visible` rows are missing from a picture.
- Inspect `quality` and the PNGs. Use `sheet: true` with capture steps or `play-sheet a.png b.png --output pair.html` on existing images.
- `strict_apis: true` needs `api_diagnostics` `pass` and `complete: true` on every run. It covers recorded gaps only.

## Isolated replication

Use only `file`, `replication` and `steps`. Expect `-2` and three worlds from `{"file":"sample.rbxl","replication":{"mode":"isolated","clients":2,"latency_frames":12},"steps":[{"on":"client","as":2,"run":"return game:GetService('Players').LocalPlayer.UserId"}]}`. Never substitute shared Play.

- 1–8 clients, 0–120 frames of delay each way, only `run` and numeric `wait`, `on` the server (default) or a client with `as`. No controls, streaming, ownership or packet loss.
- Check the receiver. `pending` awaits delivery, `dropped` lacked a target, `undelivered` lacks confirmation. With `not_stopped` the end is unconfirmed.
- `errors_unsampled` counts omissions per `world`. Load and Play share 90 s. See `docs/play-test.md`.

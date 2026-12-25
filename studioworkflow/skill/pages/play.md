# Independent Play

## One run, every question

`play_test` needs no Studio and does not touch one. List what the run must prove and put all of it in `steps`: set the scene once, then one `run` per check and every camera angle that you may need. A step costs little, while a new run loads the place and sets the scene again. Run again only after the game changed or a check failed, never for a nicer picture, number or video.

| Origin | Use |
|---|---|
| `file: "sample.rbxl"` | A copy on disk, `.rbxl` or `.rbxlx`. The fastest, best for a new screen with only what it reads |
| `source: "saved"` | The last version saved to Roblox, with an Open Cloud key. With `place_source.not_latest` an older local copy was played: say so |
| `source: "last"` | The last export of the live place |
| none | The live place. Needs the observer |

- `local_scripts: [paths]` (1–256, with `place`) plays your changed files over that copy, in memory. Objects and properties stay as in the copy. `true` takes every file, also unfinished ones of others: use the list.
- Without pictures use `mode: "check"` with `report: "verdict"`. `"short"` is the default and `"full"` has all the detail.
- **Steps.** One action each: `click`, `prompt`, `fire` with `args`, `key`, `action`, `text` with `into`, `wait` (a number or a condition), `run`, `capture`, `layout`. Any of them takes `timeout`, `optional`, `as` and `expect`, a Luau condition that must become true. Luau sees `player`, `gui` and `character`. A click that worked proves nothing by itself, so give it an `expect`.
- On a screen that you have not seen, mark guesses `"optional": true` with a short `timeout` and add a `run` that returns the real names: a required step that fails ends the run and loses every answer after it. `why` and `similar` say what was there.
- `device` takes a list for checks. With pictures it is one per run. `players: 2` and `"as": 2` give a second player in the same world.
- `seconds` limits game time and `real_seconds` the real time per device. Leave `real_seconds` out on the first Play of a heavy game. Plain `seconds` or `probe` alone run in real time. Steps, `device`, `watch`, `until`, `report` or `perf` select the scripted clock of 60 Hz.
- Keep HTTP, `profile`, `seed_from_real` and real users off, unless the task is about them. `reset_profile` destroys the local save. A simulated player has no login, saves or rights to assets.
- A clean equal check can answer `reused: true` for 30 seconds: `force: true` runs it again.

## Wait and read

- Leave `wait` out (45 s) or give up to 50: most runs end inside one call. `running` gives a `run_id`: call the same tool with it. Use `wait: 0` only with other work to do meanwhile, never `"last"` when others use the session.
- Five runs go together per workspace by default. An unread report lasts 30 minutes. `cancel: true` takes your own `run_id` only.
- With `truncated`, ask for `report_offset: 0` and follow `next_offset` to null, then join `report_json`.
- Read `ok`, `stopped`, `errors`, `failed_step`, `problems` and `not_covered`. `log_incomplete`, a time cap with steps left or a missing required step fail the run. Cut lists (`errors_more`, `output_dropped`) do not.
- `worker_retired` says why a kept process ended. The next Play opens the place again.
- `strict_apis: true` passes only with `api_diagnostics` `pass` and `complete: true` on every run. It covers recorded gaps, not streaming, sound, gamepad, rendering or real services.

## Isolated replication

Separate server and clients, for what must cross the network: `{"file":"sample.rbxl","replication":{"mode":"isolated","clients":2,"latency_frames":12},"steps":[{"on":"client","as":2,"run":"return game:GetService('Players').LocalPlayer.UserId"}]}`. Expect `-2` and three worlds in `replication`. If it is refused, do not use the shared Play in its place.

- 1–8 clients, 0–120 frames of delay each way, only `run` and numeric `wait`, `on` the server (default) or a client with `as`. No controls, streaming, ownership or packet loss.
- Check the state at the receiver. `pending` was not delivered yet, `dropped` had no target, `undelivered` left without confirmation. `not_stopped` in the full report means that the end was not confirmed.
- `errors_unsampled` counts what the list left out, per `world`. Load and Play share 90 seconds: split a long test. See `docs/play-test.md`.

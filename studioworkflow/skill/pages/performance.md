# Lag and memory growth

## Diagnose lag or growth

- **Plan one run.** Exercise the changed code and prove its effect in the same `steps`. Repeat an action and its cleanup, with idle time at the end and no capture. Ask for the memory and cleanup probes in the first run. For a cost per action, divide the total by the completed actions and say how many.
- `perf: true` measures scripts, memory and physics from the warm-up to the last probe. `top` is 1–50 and `samples` 4–32. It is off by default and is not the save `profile`.
- **Compare.** Send the same request with `perf.baseline` set to its `perf_id`. Steps, probe, watches, source, scripts, devices, players, saves, host and binary must be equal. Take a new baseline only for another scenario or a lost one (seven days, 32 kept).
- **Read.** `perf`, `frames`, `metrics` and `not_measured` come per run. The first site of a script bears its whole resume, API times overlap, and remotes count estimated bytes. A missing row is unknown. With `scripts_unavailable` the other numbers are good, but the comparison is inconclusive.
- **Growth.** `trends.series` has heap, instances, tasks and connections. `trends.suspects` marks tasks and connections that grow over four or more samples. Caches, spawning and a late GC also grow, so growth alone is no leak and a short flat run is no proof against one.
- **Verdict.** Repeat a `possible_regression` once. Other frames, assets, APIs or sites can make it `inconclusive`: restore the conditions before you call it equal or worse. See `docs/performance.md`.

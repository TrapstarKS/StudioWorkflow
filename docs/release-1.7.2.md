# StudioWorkflow 1.7.2 for Windows x64

This release corrects the first Play of a heavy game, when its assets are not in the cache yet, and two games playing at the same time. Everything in [1.7.1](release-1.7.1.md) still applies. Use [1.8.3](release-1.8.3.md).

## What was wrong in 1.7.1

- Game time ran free while assets were downloading. A `wait` of 30 seconds could end in less than one real second, before the place was up, and the run failed without an error in the game.
- A picture stopped waiting at its limit even with its assets still arriving, or with a character's clothes still being fitted on a busy computer.
- On a busy computer the report of an incomplete picture could be lost with "play_test did not finish cleanup", because its process took more than two seconds to end.
- Roblox's asset servers answer with a temporary error when asked for too much at once. The asset was given up too soon. Two games in different folders doubled the load on them.

## What is true now

- While a script waits for a file, game time almost stops. While other assets are on their way, a step that waits for a condition runs at most at real time. A download that stops advancing holds nothing.
- A picture keeps waiting while its assets arrive or clothes are being fitted, and stops 10 seconds after the last sign of progress. A run without its own `real_seconds` may add up to 90 seconds for this. At the limit the picture is delivered with the list of what it lacks.
- `steps_ok` tells a failed step from an incomplete picture. An incomplete picture still makes `ok` false.
- A report that has arrived is always delivered. A process that ends slowly is closed in the background.
- Every Play of your user on the computer shares the same 16 downloads at a time, and a temporary error is asked again for about 16 seconds. The lock files are in `~/.studioworkflow/network`.

## Known limits

- Without an account, a step that waits for a condition follows its images, meshes and sounds, but not a file that only a script waits for.
- A run with `perf` does not hold game time, so its measurements stay comparable.

## Updating

1. Finish active jobs and review pending edits. Install the 1.7.2 package and matching Windows x64 tools. The 1.7.1 tools are rejected.
2. Run `studioworkflow update` in each workspace. When it is safe to interrupt your session, close and reopen Studio to load the updated plugin.
3. Restart the MCP connector and check `status`.

Coming from 1.6.1, read [updating to 1.7.0](release-1.7.0.md#updating-from-161) first. A macOS installation needs its own qualification.

# Play queue and task budgets

Use `studioworkflow play-control` to see which [headless Plays](play-test.md) are active, limit concurrent jobs or give a named task a fixed number of attempts. Run it from the game workspace or pass `--root GAME` before the command. CLI and MCP sessions that share the same OS user and home directory share the queue.

## Keep CPU use down

Start with status and note the current `limit`. To run one Play at a time across projects, preview the change and then apply it. This limits concurrent jobs. A single Play can still use multiple CPU cores.

```sh
studioworkflow play-control
studioworkflow play-control --action configure --limit 1
studioworkflow play-control --action configure --limit 1 --confirm
```

For a trusted local file, validate the request first. The first command checks the request offline without taking a slot or consuming a task budget. The second runs game code and allows up to 30 seconds for admission.

```sh
studioworkflow play-test --file sample.rbxl --mode check --seconds 3 --report verdict --queue-wait 30 --validate-only
studioworkflow play-test --file sample.rbxl --mode check --seconds 3 --report verdict --queue-wait 30
```

Restore the previous limit with `--action configure --limit N --confirm` when finished. The default is 5. Changes persist across restarts.

## Command reference

All changes preview the proposed policy with `dry_run: true` unless you add `--confirm`. Status shows the current policy. Live job counts always describe the moment of the call.

| `play-control` options | Effect |
| --- | --- |
| `--action status [--task ID]` | Show queue state and this project's budgets. This is the default action. A task filter narrows the budgets only. |
| `--action pause` | Stop new admissions across projects. Active jobs continue and waiting deadlines keep running. |
| `--action resume` | Allow admissions again, subject to limits and budgets. |
| `--action configure --limit N` | Set the shared concurrency limit to an integer from 1 to 16. Reducing it lets active jobs finish. |
| `--action configure --task ID --budget N` | Set a total of 0 to 1,000,000 admissions for this task in this project. Keep the existing usage count. You can also supply `--limit` in this command. |
| `--action reset --task ID` | Remove one task's budget and usage count. The task is then unlimited. |
| `--action reset` | Remove **all** task budgets and counts for this project. Leave the shared limit and pause state unchanged. |

Projects with the same configured set of place IDs share task counts and active slots, even in different workspace copies. Without `places`, the resolved workspace path identifies the project. The project limit comes from `play_test.max_project_plays` in `studio-workflow.json` (default 5, range 1 to 16). When copies disagree, the queue respects the stricter limit among the incoming and active jobs. Both the shared limit and the project limit must allow a new job.

## Give a task three attempts

Use a case-sensitive ID of 1 to 64 ASCII characters. Start with a letter or digit. The remaining characters can also include dots, hyphens and underscores. Choose a non-sensitive label because other sessions can see it.

```sh
studioworkflow play-control --action configure --task shop --budget 3 --confirm
studioworkflow play-test --file sample.rbxl --mode check --seconds 3 --task shop --queue-wait 30
studioworkflow play-control --task shop
```

For the same launch through MCP, send this to `play_test`.

```json
{"file":"sample.rbxl","mode":"check","seconds":3,"task":"shop","queue_wait":30,"wait":0}
```

Only requests carrying the exact configured label consume the budget. Unlabeled jobs and other labels still obey the concurrency limits and pause. Each admission costs one attempt before preparation, even if preparation fails, a worker reuses a result, or the job subsequently fails, crashes or gets cancelled. Waiting, rejection, cancellation before admission and polling cost nothing.

If `used` is 2, setting `--budget 5` leaves three attempts. Setting it to 0 blocks that label. To start a fresh count, reset the task and configure a new total. Between those commands the label is unlimited. If other sessions may submit work, coordinate a pause before the reset and resume only if the queue was previously open.

```sh
studioworkflow play-control --action reset --task shop --confirm
studioworkflow play-control --action configure --task shop --budget 3 --confirm
studioworkflow play-control --task shop
```

## Diagnose a delayed launch

Check `studioworkflow play-control --action status` before submitting another job.

| Status fields | How to read them |
| --- | --- |
| `paused`, `active`, `limit`, `waiting` | Shared pause state, occupied slots, concurrency limit and number waiting. |
| `project`, `project_active`, `max_project_plays` | Project identifier, occupied slots for this project and the selected workspace's limit. |
| `owners`, `queue` | Each entry has the host `pid`, project, task and `queue_ms`. Owners also have `elapsed_ms` since admission. Waiters have a one-based `position`. |
| `queue.reason`, `queue_reason` | In the answer of a waiting job and in its report: `paused`, `computer limit of N`, `project limit of N` or `earlier requests`. The last reason stays in the report. |
| `tasks`, `remaining` | Each configured task shows `budget`, `used` and `remaining`. Top-level `remaining` is `null` when no configured task is selected. Zero means exhausted. |

`queue_ms` measures time spent waiting for admission in milliseconds. It stops increasing when the job gets a slot. Compare it with the [simulation timings](play-test.md#where-play-spends-time) to see whether a delay occurred before the game started. `prepare_ms` in the report is the time between the slot and the start of the game process, when it took one second or more.

With `queue_wait` omitted or zero, a busy or paused queue refuses the request. A positive value up to 600 seconds lets the job sleep between checks. Earlier eligible requests get priority. A full project can be skipped so another project can start. An exhausted task fails even with time left. The queue never resubmits a failed Play. A process exit releases its slot automatically.

MCP `wait` controls how long the call waits for a reply. If it returns a `run_id`, poll with that exact ID in the same session or add `"cancel":true` to cancel your own job. Supply `task` and `queue_wait` only on a new ordinary Play. Polling, cancellation and isolated replication reject these options. The [MCP server's own limits](mcp.md#independent-plays) can reject a launch before it reaches the queue.

The queue covers workspace Play jobs during preparation and execution, including live export, saved file download and requested player data reads. A saved version lookup and local path checks can happen before admission. Asset seeding, direct native invocations and other OS users are outside its scope. The policy lives under `.studio-workflow-core/play-queue` in the user's home directory. Invalid policy data can block admission across projects. Use `play-control` for changes and leave live lock files in place.

# Contributing

Fixes and small improvements are welcome as pull requests. For something bigger, open an issue first so we agree on the shape before you write it.

StudioWorkflow is a standalone tool. A change must not bring in anything from one game: no Place IDs, no credentials, no generated mirrors, no game-specific code or skills.

## Set up

```sh
git clone https://github.com/TrapstarKS/StudioWorkflow.git
cd StudioWorkflow
```

Use Git and Python 3.11 or newer. Rust is needed only for `tools/`, `core/` and `tc/`, and [Lune](https://github.com/lune-org/lune) for the Luau plugin tests. One heavy command runs at a time on a computer, a build, the whole suite or a measurement, because each of them already uses six cores. `run.py`, `edit_cycle.py` and `local_ci.py` [take turns](#local-edit-cycle) by themselves. Start any other heavy command, also `measure_play.py`, as `python tests/turn.py -- COMMAND`.

On macOS use a native Python interpreter.

```sh
export CARGO_BUILD_JOBS=6 RAYON_NUM_THREADS=1 RUST_TEST_THREADS=1
python3 -m venv .venv
.venv/bin/python -m pip install .
```

On Windows x64 use PowerShell.

```powershell
$env:CARGO_BUILD_JOBS = "6"
$env:RAYON_NUM_THREADS = "1"
$env:RUST_TEST_THREADS = "1"
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
```

Use the venv interpreter for `python` below. Use half of the processor threads for `CARGO_BUILD_JOBS`. Reuse trusted build caches. Monitor CPU, RAM, disk and GPU, pause under pressure and leave GPU tests disabled unless explicitly requested.

## Layout

| Path | What it is |
| --- | --- |
| `studioworkflow/bridge.py` | SQLite state, search over the current files, the observed index, history, conflict checks and the authenticated HTTP protocol |
| `studioworkflow/observer.luau` | The Studio plugin: observes scripts and writes them with editor-aware compare-and-swap. Setup injects the configuration into a local XML plugin |
| `studioworkflow/mcp.py`, `studio_session.py` | The stdio MCP server and the Studio proxy's session, Play state and DataModel checks |
| `studioworkflow/mcp_transport.py`, `mcp_health.py`, `mcp_jobs.py`, `studio_lifecycle.py` | Worker recovery, diagnostics, process-local job handles and per-place operation locks |
| `studioworkflow/turns.py` | Windows priority of the bridge and of the MCP processes, and of the threads nobody waits for |
| `studioworkflow/mcp_lanes.py` | Which tool calls run side by side. A new tool that only reads goes in its lists. Any other tool keeps the order of its project |
| `studioworkflow/mcp_tools.py` | The short tool list. A new tool or action in `mcp.TOOLS` also needs an action here, and a test says so. Calls are turned into the longer names before anything else looks at them |
| `studioworkflow/capabilities.py`, `edit_owner.py` | [Per-place routes](docs/backends.md), session evidence and capability diagnostics. Discovery must not grant a write |
| `studioworkflow/mcp_plugin.py`, `bridge_instances.py`, `instance_guards.py` | One-shot plugin requests, durable handout, shared checks and compact receipts. Exercise the real HTTP and MCP boundaries with `tests/test_instance_integration.py` |
| `studioworkflow/mcp_route.py`, `studio_instances.luau` | One instance call for any state of the place. A read may fall to the next source. A write picks its editor before it leaves and never changes it. The installer embeds the same Luau executor in the plugin that Studio MCP uses. It answers in the observer's shape, so a change to `tc/src/api.rs` needs the same change there |
| `studioworkflow/mcp_batch.py` | Several instances in one call. The observer gets one request for each edit and Studio one structured batch. It decides what an error proves about an edit and which paths change their meaning in a list. `tests/test_mcp_batch.py` runs the real Studio script with Lune |
| `studioworkflow/mcp_bridge.py` | The MCP server's own requests to the bridge: its routes, `/wait` and the start of a bridge that stopped. Always keep the path for a bridge without the route |
| `studioworkflow/studio_reply.py`, `instance_paths.py` | What a refusal tells the caller: Studio's own reason without its frames or a credential, and the names that are there in place of one that is not |
| `studioworkflow/cloud_http.py` | The connection limit of a read of Roblox's APIs. Only a GET is ever sent again without a clear answer |
| `studioworkflow/bridge_live.py` | How a save reaches Studio without a timer: the plugin's `/poll`, `/wait`, `/wake`, the folder watch and the quiet time of each save. `tests/test_folder_watch.py` compares the watch with the disk and plays macOS on any system |
| `studioworkflow/studio_registry.py` | Which place each local Studio process has open |
| `studioworkflow/bridge_files.py` | Which files under `Files/` the index already knows word for word, and the search that opens only the others |
| `studioworkflow/change.py`, `mcp_reads.py` | Staged script edits, bounded reads and event cursors |
| `studioworkflow/undo_steps.py` | Whose the undo steps of the shared observer are. The observer keeps the id of a call beside each step and refuses another one. Without an id `undo` reads the step on top and takes back only the last edit of this server or a named label |
| `studioworkflow/new_scripts.py` | `apply` with `create=true`: the order of new files, one create per script and what an error proves about it. An answer that proves nothing stays `unknown` and ends the call |
| `studioworkflow/finish.py` | The verdict of `finish`, made of the answers of the tools it stands in for. It asks for a save at most once and never turns a lost answer into a refusal |
| `studioworkflow/bridge_ports.py`, `bridge_recovery.py`, `bridge_repair.py` | Bind diagnostics, observer recovery and workspace Play replacement |
| `studioworkflow/mac_process.py`, `mac_windows.py`, `mac_events.py` | macOS facts through ctypes, with no program started: processes and sockets, Studio windows, file events. `tests/test_mac_port.py` plays the system on any host, `tests/test_mac_native.py` and `tests/mac_check.py` need a Mac |
| `studioworkflow/play_guard.py` | Ends the Play groups of a server that died, on macOS and Linux |
| `tc/mac/build.py` | Builds, signs and checks the macOS executables, on a Mac or from another system |
| `studioworkflow/installation.py` | Workspace configuration, the plugin and agent files this tool owns, opt-in login startup, the Claude Code plugin |
| `studioworkflow/detached.py` | The only start of a bridge or an observer. Never start one with `Popen`: a client ends a session by killing everything below it, found by parent ID, detached or not |
| `studioworkflow/supervisor.py`, `projects.py` | Process lifecycle and logs for one game, and the catalog that runs several |
| `studioworkflow/tool_texts.py`, `mcp_brief.py` | The long text of each tool, which `help` answers while `mcp.TOOLS` lists a short one, and the short form of the answers |
| `studioworkflow/studio.py`, `publication.py`, `packages.py`, `opencloud.py` | Studio control, publishing, packages and the Open Cloud tools |
| `studioworkflow/play_copy.py`, `play_brief.py` | The one file of every live export and who may replace it, and what the default MCP report leaves out |
| `studioworkflow/play_pool.py`, `play_pool_scripts.py`, `tc/src/play_serve.rs` | Bounded guest processes, script snapshots, parsed places and selective check reuse |
| `tc/src/asset_auth.rs`, `asset_broker.rs`, `asset_cache.rs` | Per-run authorization, HTTP limits, the CDN transfers all games share and private byte cache |
| `studioworkflow/playtest.py`, `performance.py` | Play subprocess, cancellation, capture checks, workspace performance references and comparisons |
| `studioworkflow/play_retention.py` | Which old capture pictures are deleted, and when. It only deletes names that the run's own report lists |
| `studioworkflow/rbxl.py`, `syntax.py`, `binaries.py`, `prebuilt.py` | Offline tools, binary selection and verified installation |
| `tc/src/play.rs`, `perf.rs`, `api_diagnostics.rs`, `visual_compare.rs` | Scripted Play, optional collection, gap evidence and image comparisons |
| `tc/src/play_pace.rs`, `visual_ready.rs` | The game clock and the picture while downloads are on their way |
| `studioworkflow/__main__.py`, `cli_input.py`, `config.py`, `diagnostics.py` | CLI, its JSON input and wrong arguments, configuration validation and `doctor` |
| `tools/` | Rust crate with `luau_check` and `rbx_query`. Builds from crates.io. `src/tree.rs` is what every reader of a place file offers, `place.rs` reads a binary one and `dom.rs` lends a decoded `WeakDom` |
| `studioworkflow/skill/SKILL.md`, `skill/pages/`, `claude/setup.md` | What an agent reads in a game folder. The core stays under 7,000 characters, has the whole way of each common task and names the pages for the rest. A rule is written in one place only. `tests/test_skill_text.py` checks sizes, names and the safety rules, and `tests/test_safety_text.py` asks the tools whether each promise is true. A new page also goes in `pyproject.toml`. They ship inside the package |
| `tc/` | Rust crate with the Team Create observer and `play_test`. Needs the private engine |
| `tests/` | `unittest` suites, plus two Luau fixtures for the plugin |

The core uses only the Python standard library. Build tools are packaging dependencies, not runtime ones.

A few things that are easy to break:

- `serve()` calls `Workspace.pool_connections()` to reuse idle SQLite connections. A pooled workspace keeps the index and its WAL open, so call `close()` before deleting it, and fetch rows inside the `connect()` block.
- The client waits for two Python starts before its first answer. `mcp.py` without `--worker` only relays, and leaves before the other imports. Import what a single tool uses inside that tool. `tests/test_mcp_start.py` lists the modules that must stay out.
- A program started from the package gets an input of its own, `stdin=subprocess.DEVNULL` or a pipe. The MCP server always has a read pending on its input. On Windows a console program inherits it, even with no stream redirected, and hangs until the client writes. A `timeout` does not free the call when that program started another, as the `git.exe` on the usual PATH does. `tests/test_child_input.py` lists the ones that forget.
- The relay ends a worker that received no `tools/call` within `REST_SECONDS`, and starts another when one arrives. A worker must hold nothing worth keeping before its first tool call.
- `tools/src/place.rs` decodes one property of one class at a time, when a question needs it. Its values must be the ones that `rbx_binary` gives (but for the objects of a `Content` property, which `rbx_binary` 3.0.1 hands out in reverse), so a change there runs `cargo test --release --manifest-path tools/Cargo.toml -- --ignored` with `STUDIOWORKFLOW_PLACES` naming real files, separated by `;`. A value that cannot be decoded is None and leaves its reason in `fault()`: check it before answering.
- A save waits for the maintenance thread. Its scan looks only at files that changed and at places with a live session, and the bridge never creates a thread for one request: with every core busy that alone can take a second.
- That thread also runs once a second with nothing to do. Any query in it needs an index (each `operations` row holds two whole sources, and `events` is never pruned) and any comparison of the file lists must end at identity.
- The first inventory of a session can show a text older than the last edit Studio took: it left without saving the place. `_edit_never_saved` tells that from a change made in Studio, and only then does the file keep its text.
- `connect(durable=False)` is only for what the observer reports. Handing out an operation or a package export, copies into `Files/` and user actions keep the full disk sync.
- The plugin's 15-second inventory only compares scripts with what the bridge acknowledged, and yields after `INVENTORY_SLICE_SECONDS` of work. A lookup shared within one pass must not outlive it.
- Use bounded waits and backoff for MCP. Preserve process birth and executable checks, including `mac_process.py`. A failed inspection cannot prove exit. A lost save response cannot justify another save or reconnect.
- For [1.6.0](docs/release-1.6.0.md), compare like-for-like disposable Windows scenarios. Record cold and warm runs separately. Force fresh checks and exclude `reused: true` from execution timings. Report median Play time, open and close times and calls per save. Count direct writes and read-only checks separately. Report unmeasured cases explicitly.
- Studio can expose the Edit DataModel while Play is running. Keep [Studio MCP edits](docs/studio.md#edit-during-a-studio-playtest) separate from bridge delivery. Never infer that saving or closing is safe from Edit availability alone.
- Snapshot staging counts alone cannot prove chunk completion. Preserve session and epoch checks, Unicode collision rejection and rollback. Refresh cached file state only after a successful commit.
- The authentication key stays outside the configuration file, and diagnostics never print the embedded plugin source.

## The private engine

`tc/` depends on kiustudio (kiu-net, kiu-core, kiu-engine), which is a private repository. Unless you have access to it, `cargo` cannot fetch the dependencies and `tc/` does not build. That is expected:

- Do not stub or vendor the engine to make it build, and do not move `tools/` onto it.
- The Python tests that need a `tc/` binary skip when it is not built. The ones for `tools/` do the same.
- A change to `tc/` has to be tested by someone who can build it. Say in the pull request that you could not.

If you can build it, some notes on `tc/`:

- `paths::Layout` caches the script facts that come from the tree, keyed on `(Doc::serial, Doc::tree_version)`. Flushes still read each script's properties and source fresh.
- `play::FIELDS` or enabled `perf` selects scripted execution. Play starts paused, then steps at 60 Hz with simulated clocks. The harness must preserve caller line numbers. Collection ends before the final probe and automatic layout audit.
- Keep plain runs on their real-time path. `strict_apis` alone must retain that clock. Keep `profile` save state independent of performance references. Require per-device evidence, reject missing contracts and distinguish unavailable script metrics from zero cost. Check final log and asset failures before accepting a comparison.
- `tc/src/tests.rs` (`mod play`) plays a game built in memory.
- `tc/src/protocol.rs` is the observer's side of the plugin's protocol 3, with three rules of its own. Keep them together with the bridge's limits in `bridge.py`:
  - `refuse_oversized` measures every record as the bridge stores it, 16,000,000 bytes at most, before the first request of a snapshot or of a flush, removals included.
  - Removals go in one `/changes` request, measured to the byte with its envelope. Over the 768 KiB body limit `flush` sends none and a snapshot of the same session stands for them. Do not split removals across requests: the bridge checks and applies each request on its own.
  - An inventory request counts only on `"ok": true`. `/heartbeat` and the `/operation/` requests keep the plugin's rule, since `/operation/chunk` is answered without `ok`.
- The observer's `sent`, `scanned_version` and `initialized` advance only after the bridge took the whole set. A failure leaves them behind, and `run` recovers with `/disconnect`, a new session and a snapshot.
- `tc/src/tests.rs` (`mod observer`) uses a mock bridge that has no operation queue. The order the observer relies on, a replacement snapshot around a delivered write and a queued one, is in `tests/test_transport_recovery.py` against the real `Workspace`.

## Local edit cycle

Test each part as soon as it is written, with the smallest of these that covers it.

| After | Run |
| --- | --- |
| A change to Python, Luau or a page | `python tests/run.py --changed` |
| A change to one test file | `python tests/run.py test_bridge_live` (a module, class, test or part of a name) |
| A change to `tools/`, `core/` or `tc/` | `python tests/edit_cycle.py tools --rust-tests` (or `core`, `play`, `observer`, `tc`) |
| A larger piece | `python tests/run.py` |

`run.py`, `edit_cycle.py` and `local_ci.py` run below normal priority (`nice` 10 on macOS and Linux) with all that
they start, so whoever uses the computer goes first. A priority you chose stays, and GitHub keeps its own. With
sccache, `rustc` is a child of the sccache server and has the priority that server was started with.

They also take turns, in every checkout of this user: a whole `run.py`, the Cargo build with the Rust tests of
`edit_cycle.py`, and each step of `local_ci.py`, so another run can enter between two steps. The one
that waits says who has the turn, and gives up after 30 minutes. `--now` neither waits nor makes others wait. Named
tests, `--changed` and `--list` never wait, and GitHub takes no turns. A turn ends with its process, also a killed
one. A direct `cargo` command and other repositories take part only as `python tests/turn.py -- COMMAND`, which
lowers the priority too, so compare only measurements that were started the same way.

`tests/run.py` runs Python tests in up to six processes by default. Each has its own temporary folder, and settings of
this machine (`STUDIOWORKFLOW_*`) stay out. It commits test databases without waiting for the disk, which no
test can tell apart. On Python 3.12 or newer it also records in `build/` which functions each test entered and
which files it opened. `--changed` checks file contents before parsing unchanged Python files again.
It compares the recorded dependencies with the checkout and runs only the tests whose code or files
differ, the ones that failed and the new ones. The first run of a checkout is always a full one. An edit made
during a run counts as untested. `--changed --list` only shows what changed, and `--repeat 50 NAME` looks for a
test that fails now and then.

`tests/edit_cycle.py` builds the chosen executables with `--locked --profile edit -j 6` and runs the Python
suites that use them. `--rust-tests` adds the crate's own tests, in a few processes side by side, each with a
temporary folder of its own. Choose `syntax` or `query` for one public tool, `tools` for both, `core` for the
optional Rust bridge, `play` for headless Play, `observer` for Team Create, `tc` for both private executables and
`all` when unsure.
GPU tests stay off. Keep a trusted `CARGO_TARGET_DIR` for this checkout (relative paths start at its root), or
each crate's default `target`. Only the artifacts Cargo reports under `<target>/edit` reach Python, through
absolute overrides. A missing or unexpected artifact stops the cycle.

To build `tc/` with a local engine checkout, keep a Cargo configuration outside this repository with
`[patch]` paths and its own absolute `resolver.lockfile-path` (Cargo 1.97 or newer), and pass it as
`--engine-config FILE`. The committed manifest and lock stay untouched. A release never uses it.

**Every result here is partial**, including `all`. Never ship edit binaries or use them as performance references.

## Tests

`python tests/local_ci.py` tests one commit the way GitHub does, on this machine:

1. It copies the commit to `build/ci`, without the changes of the working tree, so you can keep editing.
2. It builds the wheel and the source archive, then `tools/` and `core/` in release mode, and runs their tests. `--engine` adds `tc/`, whose own tests use the `edit` profile.
3. It installs that wheel for Python 3.11 and 3.14, compares it with the checkout and runs the whole suite on each with the built executables. The suites of a public executable may not skip. On Windows it downloads the pinned official Python and Lune builds it does not find.
4. It writes `build/ci/results/<commit>.json` with the steps, counts, skips and the SHA-256 of every file it built.

A stopped or failed run continues where it was: run the command again. A suite that failed repeats only the tests that failed or skipped, if the wheel, the executables and the interpreter are the same, and `retried` in the result names the ones that failed. After a crash or a test without an outcome the whole suite runs. `--native` stops after the executables and `--python 3.11` runs one suite, so the parts can also run apart. A crate counts as tested in another commit too when its sources, the compiler and these scripts are the same and its executables still have the tested bytes. `--fresh` runs everything again.

A pull request runs Linux only on GitHub, and `main` adds Windows and an Intel Mac, so run this before you open one from Windows or macOS. Without access to the engine, say that `--engine` did not run. The standard runner works too: `python -m unittest discover -s tests -v`.

macOS runs on GitHub in two places: `test.yml` on Intel after each merge, in four parts side by side, and `mac-arm.yml` on Apple Silicon every night when `main` changed. GitHub often has no Apple Silicon machine free and cancels the job after 15 minutes, so run **Mac ARM** by hand before a release and name other machines if none comes. Both run one script, `python3 tests/mac_job.py`, that installs StudioWorkflow like a user, runs both suites and the Rust tests, never stops at the first failure and writes `build/mac-job/summary.md`. The run keeps that folder as an artifact, with the picture of the published package's Play. A test that needs something a Mac may lack (Accessibility, a login session, Metal, FFmpeg) skips with the reason written, and never fails because of the machine.

- The Python integration tests open a loopback server on a free port and simulate observers. Login startup tests use temporary folders and mocks.
- `tests.test_rbxl`, `tests.test_syntax`, `tests.test_core_protocol`, `tests.test_core_supervisor` and `tests.test_playtest` run the real binaries and skip when they are not built. Do not run them while cargo is writing to the same target folder.
- A new suite that skips without a public binary goes into `SUITES` of `tests/edit_cycle.py`. GitHub and `local_ci.py` refuse skips in those, and `tests.test_edit_cycle` checks the list.
- A test waits for an event with a high limit, never for a fixed time. The limit is for a slow machine and no passing test reaches it. `python tests/run.py --stall 3` makes the clocks jump 3 s at a random moment of each test, as on a machine that stops for a moment: what fails there can fail on a busy computer. A test server gets `serve_forever` with a 0.02 s poll, because the default holds every shutdown for half a second.
- The Luau fixtures need Lune (CI uses v0.10.5) and skip without it. In the lifecycle fixture, `readCost`, `onFrameYield` and `singleDelivery` drive the timing and queue scenarios.
- The optional observer benchmarks `scan_cost` and `apply_cost` use mock sessions. Run only the requested benchmark in isolation with single-job Cargo and serial test threads. Do not replace a binary used by a running observer.
- Never install a test plugin into a real Studio plugins folder, and never test against a real game. Use mocks, or a place made for the test.

The regression tests cover concurrent edits, lost acknowledgments, stale sessions, Play transitions, chunk transport, deleted and renamed scripts, portable paths, private history, bounded search and read output, installation rollback, ownership and supervisor restarts. A fix for a sync bug comes with a test that fails without it.

[tests/good_tests.md](tests/good_tests.md) lists the tests that already found a real mistake. Keep those. Do not write a test that no change to the product can fail, that checks a library or a test helper, that repeats the wording of a description, or that another test already covers.

## Rules for a change

- Keep the conflict checks, the session and epoch guards, the history and the Edit-mode write barrier. A change that makes a write easier by skipping one of them will not be merged.
- Before changing Luau, read the [plugin conventions](.agents/skills/luau-best-practices/SKILL.md). Keep the session and epoch fences around anything that yields, and the exact base and identity checks inside `UpdateSourceAsync`.
- Any change to `observer.luau` changes the bundled plugin hash. `doctor` and `status` then report the installed plugin as outdated in every game served by that copy, until `update` reinstalls it and Studio reloads it. Change it when there is a reason to.
- No new runtime dependency in the Python package.
- Actions that touch live players, spend Robux or publish stay behind `--confirm` or `confirm: true`, with a dry run as the default.
- Comments say what the code cannot: a Roblox or OS quirk, an invariant, a unit, a hazard. One line when possible.
- When behavior changes, update the README, affected pages under `docs/` and `studioworkflow/skill/SKILL.md` together. Most agents read only the server instructions in `mcp.py` and `mcp_tools.py` (up to 1,900 characters, Claude Code cuts them at 2 KB), so a rule that everybody needs goes there too. Review `studioworkflow/claude/setup.md` for setup changes.
- Commit subjects are `area: what is true now`, for example `bridge: a refused request has its body read before the 401`.

## Release checks

Build the files of a release from a tested commit. Nothing is uploaded.

```sh
python tests/local_ci.py --engine --native     # build and test the executables
python tests/package.py --legal TEXTS --pin    # write their checksums, then review and commit them
python tests/local_ci.py --engine              # test that commit; an unchanged crate is not built again
python tests/package.py --legal TEXTS          # build/release/<version>/public, with SHA256SUMS
```

`TEXTS` holds the reviewed `LICENSE` and `THIRD-PARTY-NOTICES.txt`. A release executable keeps the path of the folder it was built in: set `STUDIOWORKFLOW_CI_FOLDER` to one outside your home folder for every command above. `package.py` refuses an executable that names your home folder, a checkout with changes, a commit that `local_ci.py` did not pass with every step and both Pythons, executables that changed after their test and a package that differs from its pins. `local_ci.py --cross linux-x64` also builds another system's executables, which stay for a commit that changes neither a crate nor the build script of that system, such as the one with the checksums, and `package.py --untested linux-x64` includes them although nobody ran them here.

Keep one build folder, outside your home folder, for every version and worktree, and do not delete its `target` between releases: a new folder compiles about 1,600 crates from zero, and a warm one saves about 60% of that work. `git config studioworkflow.ciFolder D:/sw-ci` names it once for all worktrees of a clone, or for every clone with `--global`. `STUDIOWORKFLOW_CI_FOLDER` wins over it, and without either it is `build/ci` of the checkout. The folder takes 8 to 11 GB. One command at a time uses it: a second `local_ci.py` or `package.py` stops with a message.

Then run this sequence on **native Windows x64 and then native macOS arm64**, using ordinary user permissions. Intel Mac requires its own evidence. Record host architecture, Python, engine revision, build options, hashes, skips and failures. Mock results and the public CI matrix cannot verify native Studio automation, private engine behavior or rendering.

1. Build a wheel with `python -m pip wheel --no-deps --wheel-dir DIST .` into a fresh temporary destination. Install that exact wheel with `-m pip install --no-deps` in a second clean venv. From outside the checkout inspect the installed `observer.luau`, `package_apply.luau`, `skill/SKILL.md` and `claude/setup.md`. Verify the CLI version.
2. Use [isolated setup](docs/setup.md#isolated-setup) with an empty workspace and temporary plugins directory on each OS. Repeat CLI `init` separately from the wheel with its own temporary paths. Test spaces and Unicode, both owned project skills and preservation of existing instructions. Generate the Claude marketplace with `claude-plugin --output TEMP_DIR` without `--install`. Skip login startup, account access and cloud credentials. Never install test plugins into real Studio or client configurations.
3. [Qualify the archive](docs/prebuilt.md#qualify-a-local-archive) with independently approved pins. Check clean install, reuse, upgrade, corrupted bytes, permissions, repair and discovery by the installed CLI and MCP. Verify the exact four executable hashes and target. Smoke-test queries, syntax, disposable Play, timeouts, cancellation and cleanup. Use only mock transport for observer and session lifecycle tests. Record any unverified native behavior separately.
4. Check the [API fixtures](docs/api-diagnostics.md), [performance references](docs/performance.md) and [process measurements](docs/measure-play.md) separately. Compare identical workloads. Separate build differences from profiling overhead. When explicitly authorized, validate [visual comparisons](docs/visual-comparison.md) in a separate GPU pass with disposable fixtures, including late asset failures. Record observations per platform.
5. Keep public CI read-only. Coordinate any native validation outside that workflow. Record the wheel, archive and executable SHA-256 values after signing where applicable. Include notices. Exclude workspace files, generated plugins, private source, keys, mirrors, logs and captures. Hold publication on material failures or missing required platform evidence.

## Bugs and security

A useful bug report has the OS and Python versions, the command, what `doctor` printed and the steps to reproduce. Logs and `doctor` output contain local paths and script names, so read them before you paste. Leave out source and credentials unless you mean to share them.

For a security problem (the localhost protocol, the key, anything that lets one program write to another person's place), use **Report a vulnerability** under the repository's Security tab and do not open a public issue.

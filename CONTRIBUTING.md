# Contributing

Fixes and small improvements are welcome as pull requests. For something bigger, open an issue first so we agree on the shape before you write it.

StudioWorkflow is a standalone tool. A change must not bring in anything from one game: no Place IDs, no credentials, no generated mirrors, no game-specific code or skills.

## Set up

```sh
git clone https://github.com/TrapstarKS/StudioWorkflow.git
cd StudioWorkflow
python -m venv .venv
.venv/bin/python -m pip install .          # Windows: .venv\Scripts\python.exe
.venv/bin/python -m unittest discover -s tests
```

You need Python 3.11 or newer and Git. Rust is needed only for `tools/` and `tc/`, and [Lune](https://github.com/lune-org/lune) only for the Luau plugin tests.

## Layout

| Path | What it is |
| --- | --- |
| `studioworkflow/bridge.py` | SQLite state, search over the current files, the observed index, history, conflict checks and the authenticated HTTP protocol |
| `studioworkflow/observer.luau` | The Studio plugin: observes scripts and writes them with editor-aware compare-and-swap. Setup injects the configuration into a local XML plugin |
| `studioworkflow/mcp.py` | The stdio MCP server |
| `studioworkflow/installation.py` | Workspace configuration, the plugin and agent files this tool owns, opt-in login startup, the Claude Code plugin |
| `studioworkflow/supervisor.py`, `projects.py` | Process lifecycle and logs for one game, and the catalog that runs several |
| `studioworkflow/studio.py`, `publication.py`, `packages.py`, `opencloud.py` | Studio control, publishing, packages and the Open Cloud tools |
| `studioworkflow/playtest.py`, `rbxl.py`, `syntax.py`, `binaries.py` | The Python side of the Rust binaries, and how they are found |
| `studioworkflow/__main__.py`, `config.py`, `diagnostics.py` | CLI, configuration validation and `doctor` |
| `studioworkflow/skill/SKILL.md`, `claude/setup.md` | What an agent reads in a game folder. They ship inside the package |
| `tools/` | Rust crate with `luau_check` and `rbx_query`. Builds from crates.io |
| `tc/` | Rust crate with the Team Create observer and `play_test`. Needs the private engine |
| `tests/` | `unittest` suites, plus two Luau fixtures for the plugin |

The core uses only the Python standard library. Build tools are packaging dependencies, not runtime ones.

A few things that are easy to break:

- `serve()` calls `Workspace.pool_connections()` to reuse idle SQLite connections. A pooled workspace keeps the index and its WAL open, so call `close()` before deleting it, and fetch rows inside the `connect()` block.
- `connect(durable=False)` is only for what the observer reports. Handing out an operation or a package export, copies into `Files/` and user actions keep the full disk sync.
- The plugin's 15-second inventory only compares scripts with what the bridge acknowledged, and yields after `INVENTORY_SLICE_SECONDS` of work. A lookup shared within one pass must not outlive it.
- A new wait loop in `mcp.py` uses `backoff` and `pause`. `pid_alive` asks Windows through ctypes, not `tasklist`. `installation.port_listening` and `studio.windows_alive` are the fast checks for a port and a Studio process.
- The authentication key stays outside the configuration file, and diagnostics never print the embedded plugin source.

## The private engine

`tc/` depends on kiustudio (kiu-net, kiu-core, kiu-engine), which is a private repository. Unless you have access to it, `cargo` cannot fetch the dependencies and `tc/` does not build. That is expected:

- Do not stub or vendor the engine to make it build, and do not move `tools/` onto it.
- The Python tests that need a `tc/` binary skip when it is not built. The ones for `tools/` do the same.
- A change to `tc/` has to be tested by someone who can build it. Say in the pull request that you could not.

If you can build it, some notes on `tc/`:

- `paths::Layout` caches the script facts that come from the tree, keyed on `(Doc::serial, Doc::tree_version)`. Flushes still read each script's properties and source fresh.
- A `play_test` request with one of the scripted fields (`play::FIELDS`, such as `steps`) takes the scripted path in `play.rs`: the Play starts paused, Rust steps it at 60 Hz and the game's clocks follow (`PlayOptions::simulated_clock`). Steps act through real input (`UiInput`) and small Luau helpers sent with each call. A helper keeps no global state and must not shift the caller's line numbers.
- A request without those fields keeps the real-time path and its report, field for field.
- `tc/src/tests.rs` (`mod play`) plays a game built in memory.

## Tests

```sh
python -m unittest discover -s tests -v
cargo test --release --manifest-path tools/Cargo.toml
cargo test --release --manifest-path tc/Cargo.toml        # private engine only
```

- The Python integration tests open a loopback server on a free port and simulate observers. Login startup tests use temporary folders and mocks.
- `tests.test_rbxl`, `tests.test_syntax` and `tests.test_playtest` run the real binaries and skip when they are not built. Do not run them while cargo is writing to the same target folder.
- The Luau fixtures need Lune (CI uses v0.10.5) and skip without it. In the lifecycle fixture, `readCost`, `onFrameYield` and `singleDelivery` drive the timing and queue scenarios.
- The observer has ignored benchmarks: `cargo test --release -- --ignored --nocapture scan_cost` (sizes from `SW_SCRIPTS` and `SW_PARTS`) and `apply_cost`. They use the engine's mock session and a mock bridge on localhost, with no network and no real place. While an observer built in `tc/target/release` is running, build with another `--target-dir`.
- Never install a test plugin into a real Studio plugins folder, and never test against a real game. Use mocks, or a place made for the test.

The regression tests cover concurrent edits, lost acknowledgments, stale sessions, Play transitions, chunk transport, deleted and renamed scripts, portable paths, private history, bounded search and read output, installation rollback, ownership and supervisor restarts. A fix for a sync bug comes with a test that fails without it.

## Rules for a change

- Keep the conflict checks, the session and epoch guards, the history and the Edit-mode write barrier. A change that makes a write easier by skipping one of them will not be merged.
- Before changing Luau, read the [plugin conventions](.agents/skills/luau-best-practices/SKILL.md). Keep the session and epoch fences around anything that yields, and the exact base and identity checks inside `UpdateSourceAsync`.
- Any change to `observer.luau` changes the bundled plugin hash. `doctor` and `status` then report the installed plugin as outdated in every game served by that copy, until `update` reinstalls it and Studio reloads it. Change it when there is a reason to.
- No new runtime dependency in the Python package.
- Actions that touch live players, spend Robux or publish stay behind `--confirm` or `confirm: true`, with a dry run as the default.
- Comments say what the code cannot: a Roblox or OS quirk, an invariant, a unit, a hazard. One line when possible.
- When behaviour changes, update the README, the page under `docs/` and `skill/SKILL.md` in the same pull request. The skill is what agents actually read.
- Commit subjects are `area: what is true now`, for example `bridge: a refused request has its body read before the 401`.

## Release checks

- Build a wheel, install it into a fresh environment and check that the packaged plugin and skill are there.
- Run setup against an empty game folder and a temporary plugins folder.
- Run the suite on macOS and Windows.
- For a smoke test in real Studio, use a disposable place and write down what was actually tested. Mocked services say nothing about real permissions or Team Create.
- Share only clean source archives or wheels. Workspace keys, generated plugins, indexes, mirrors and logs never go into a release.

## Bugs and security

A useful bug report has the OS and Python versions, the command, what `doctor` printed and the steps to reproduce. Logs and `doctor` output contain local paths and script names, so read them before you paste. Leave out source and credentials unless you mean to share them.

For a security problem (the localhost protocol, the key, anything that lets one program write to another person's place), use **Report a vulnerability** under the repository's Security tab and do not open a public issue.

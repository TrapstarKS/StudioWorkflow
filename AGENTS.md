# StudioWorkflow development

This file is for agents changing StudioWorkflow itself. To install it for a game, follow "Install steps for agents" in `README.md`.

This repository is a standalone local Roblox Studio source bridge. Keep game-specific code, place IDs, credentials, generated mirrors and unrelated skills out of distribution.

## Layout

- `studioworkflow/`: the Python package. The bridge, the CLI, the MCP server, the Studio plugin (`observer.luau`) and the skill that ships to game folders (`skill/SKILL.md`).
- `tools/`: Rust crate with `luau_check` and `rbx_query`. It builds from crates.io.
- `tc/`: Rust crate with the Team Create observer and `play_test`. It depends on kiustudio, a private repository. If cargo cannot fetch it, you cannot build or test `tc/`: say so, and do not stub, vendor or replace the engine.
- `tests/`: `unittest` suites and two Luau fixtures.
- `docs/`: user documentation. `CONTRIBUTING.md` has the module map and the traps.

## Rules

- Use Python standard-library implementations for the core. No runtime dependency.
- Workspace data belongs to the configured workspace, not the installed package.
- Preserve conflict checks, session and epoch guards, history, and Edit-mode write barriers.
- Before changing any Luau, read `.agents/skills/luau-best-practices/SKILL.md`. This is the plugin's own convention; do not import a game's coding rules.
- A change to `observer.luau` changes the plugin hash and makes every installed copy report as outdated. Touch it only when the change needs it.
- Anything that publishes, restarts servers, spends Robux or changes live data stays a dry run until `--confirm` or `confirm: true`.
- Keep comments few and short: a quirk, an invariant, a unit or a hazard. Do not narrate the code or describe what a change did.
- When behaviour changes, update `README.md`, the page in `docs/` and `studioworkflow/skill/SKILL.md` in the same change.

## Testing

- While you work, run the smallest test that covers the edit: `python tests/run.py test_NAME`, or `python tests/run.py --changed` once this checkout has a full run recorded (the first one is always the whole suite).
- Run the whole suite, `python tests/run.py`, once, on the final tree. It uses six processes: pass `-j 2` while somebody is using the computer.
- For `tools/`, `core/` or `tc/`: `python tests/edit_cycle.py tools --rust-tests` (or `core`, `play`, `observer`, `tc`). Leave `--release`, which optimises the whole program again on every edit, to `python tests/local_ci.py`, before a pull request or a release. Pass `-j` to any `cargo` command you start yourself, since its default takes every thread.
- One heavy command at a time on a computer: a build, the whole suite or a measurement.
- `tests.test_rbxl`, `tests.test_syntax`, `tests.test_core_protocol`, `tests.test_core_supervisor` and `tests.test_playtest` use the built binaries and skip without them. Do not run them while cargo is building into the same target folder.
- Runtime validation must use mocks or a separate disposable place, never publish or alter an existing game to test this tool.
- Do not install a test plugin into a real Studio plugins folder.
- Report what you ran and what you could not run.

## Commits

Subjects are `area: what is true now`, such as `mcp: wait_synced answers offline when the bridge is not running`. Never commit a workspace (`studio-workflow.json`, `.studio-workflow/`, `studio/`), a key or a place file.

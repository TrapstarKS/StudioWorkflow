# Install on a Mac

Needs macOS 11 or newer, Git, Roblox Studio and Python 3.11 or newer for your processor (`python3 -c "import platform; print(platform.machine())"` prints `arm64` on Apple Silicon).

1. Clone the repository and run setup with your game folder and Place ID:

   ```sh
   ./setup.sh "$HOME/Roblox/MyGame" --place lobby=123456 --agent claude --startup
   ```

   `--startup` starts the bridge now and at every login. macOS shows a notice about a new background item.
2. Close and reopen Studio. Open the place in Edit mode and accept the plugin's permissions (localhost and script access).
3. Check it: `.venv/bin/python -m studioworkflow --root "$HOME/Roblox/MyGame" doctor`.

## Permissions

| Permission | Needed for | Without it |
| --- | --- | --- |
| **Accessibility** for the program that runs StudioWorkflow (Terminal, Claude, Codex) | Reading Studio window titles and dialogs, and the **File > Save to Roblox** fallback when Studio does not offer `save_place` | Open, save and close still work while the plugin is connected. Otherwise the reply is `accessibility_required`, and the fallback asks you to save |

It is in System Settings > Privacy & Security. StudioWorkflow never opens the prompt by itself and needs no Automation permission.

## Native tools

There is no published macOS package yet. Sync, instances, Studio control and the MCP server need none. `check_syntax` and `rbxl_query` need the tools of `tools/`, which build from public crates. A headless Play needs `tc/`, which also needs read access to a private repository.

One command builds, signs and checks them on a Mac with Rust and the Xcode command line tools:

```sh
python3 tc/mac/build.py "$HOME/Candidates/tools" --crate tools --crate core   # public crates only
python3 tc/mac/build.py "$HOME/Candidates/all" --notices "$HOME/Reviewed texts/THIRD-PARTY-NOTICES.txt"
```

The second form also writes the ZIP and its manifest in `package`. See [local qualification](prebuilt.md#qualify-a-local-archive) before installing it.

The same script runs on Windows and Linux with cargo-zigbuild and Zig, without Apple's SDK. There nothing can run the result and a missing system symbol only shows when the program starts, so treat those files as untested until [the check below](#check-this-mac) passes on a Mac.

For MP4, `brew install ffmpeg` is enough: the Homebrew and MacPorts folders are searched even when an app starts with a short PATH.

## Check this Mac

```sh
.venv/bin/python tests/mac_check.py
.venv/bin/python tests/mac_check.py --workspace "$HOME/Roblox/Test" --place test
```

It takes under five minutes and writes `build/mac-check.json` without personal paths. The first form uses a temporary workspace and needs no Studio. The second also opens and closes a **disposable** place, and closing can ask Studio to save it.

## If something fails

- `status` shows no `studio_process`: the bridge could not tie the plugin to a Studio process. Reopen the place and check that a single user runs both.
- The bridge does not start at login: read `.studio-workflow/launcher-error.log` and check System Settings > General > Login Items.
- `launch_failed`: open RobloxStudio.app by hand once, so macOS finishes its first-run checks.
- After a crash of the service, launchd starts a new one within about 10 seconds. The bridge of the old one ends by itself.
- `stop` ends the bridge until the next login. `uninstall` removes the login item and the plugin.

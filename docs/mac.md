# Install on a Mac

**Experimental.** The macOS code is tested with simulated system answers, and [an automated job](#what-was-tested-and-how) checks it on Macs without Studio. The [native tools](#native-tools) of 1.8.3 were checked without running them, and nobody has confirmed macOS yet with Roblox Studio open. Start with a disposable place, and see [what still needs a person with a Mac](#what-still-needs-a-person-with-a-mac).

You need:

- macOS 11 or newer, on Apple Silicon or Intel. Roblox recommends macOS 14 or newer for Studio.
- Roblox Studio, opened once by hand.
- Git. If `git --version` opens a window, accept it: macOS is offering its command line tools, which include Git.
- Python 3.11 or newer for your processor. `python3 -c "import platform; print(platform.machine())"` prints `arm64` on Apple Silicon and `x86_64` on Intel. The Python that comes with macOS is too old: use [python.org](https://www.python.org/downloads/macos/) or Homebrew.

1. Clone the repository and run setup with your game folder and Place ID:

   ```sh
   git clone https://github.com/TrapstarKS/StudioWorkflow.git
   cd StudioWorkflow
   sh setup.sh "$HOME/Roblox/MyGame" --place lobby=123456 --agent claude --startup
   ```

   `--startup` starts the bridge now and at every login. macOS shows a notice about a new background item.
2. Close and reopen Studio. Open the place in Edit mode and accept the plugin's permissions (localhost and script access).
3. Check it: `.venv/bin/python -m studioworkflow --root "$HOME/Roblox/MyGame" doctor`.

## What it does, and what each part needs

All of this is written for macOS. [How far each part was tested](#what-was-tested-and-how) is below.

| | Needs the [native tools](#native-tools) | Needs Accessibility |
| --- | --- | --- |
| Script and instance sync, history, conflict checks, MCP server | No | No |
| Open, save and close a place while the plugin is connected | No | No |
| Close or save when the plugin does not answer, and reading Studio dialogs | No | Yes |
| Bridge at login, restarted after a crash | No | No |
| `check_syntax` and `rbxl_query` | Yes | No |
| Headless `play_test`, pictures and video | Yes. Video also needs FFmpeg | No |
| Team Create observer (`connect`) | Yes | No |

**A saved script.** macOS tells the bridge which files were saved, so a save in a large game does not cost a look at all the others. The bridge looks at every file when macOS says that it lost notices, and otherwise every 10 seconds, because macOS reports a write only when the program closes the file. On a network disk, or when a place's `Files` folder is a link to somewhere else, it looks at every file after each save.

## Permissions

| Permission | Needed for | Without it |
| --- | --- | --- |
| **Accessibility** for the program that runs StudioWorkflow (Terminal, Claude, Codex) | Reading Studio window titles and dialogs, and the **File > Save to Roblox** fallback when Studio does not offer `save_place` | Save and close still work while the plugin is connected. Otherwise the reply is `accessibility_required`, and the fallback asks you to save. Opening or connecting a place gives the same reply while another open Studio does not show which place it has |
| **Login item**, with `--startup` | Starting the bridge at login | Turned off in System Settings > General > Login Items, the bridge starts only by hand |
| **Files and folders** for Documents, asked once for the terminal | Setup installs the plugin in Studio's folder, by default `~/Documents/Roblox/Plugins` | Setup stops with a permission error. Allow it and run setup again |
| **Files and folders** for the bridge, only when the game folder is in Documents, Desktop, Downloads or iCloud Drive | The bridge started at login reads and writes there | macOS can refuse in silence. Keep the game in another folder, such as `~/Roblox` |

Accessibility is in System Settings > Privacy & Security. StudioWorkflow never opens the prompt by itself. It needs no Automation, Screen Recording or Full Disk Access permission.

## Native tools

Setup downloads the tools when the version you install has a package for your processor, checks every SHA-256 and starts each tool once. There are three outcomes, and setup says which one you got:

- **Ready.** They are still called experimental, because they are built on another system.
- **No package for this Mac.** Setup finishes without them. The first four rows of the table above need none.
- **This Mac refuses to start them.** Setup finishes without them and prints the reason. Please [report it](https://github.com/TrapstarKS/StudioWorkflow/issues). A later setup tries again.

Version 1.8.3 has a package for Apple Silicon and none for Intel. It was built and signed on another system and, when this page was written, checked without running it. The first build of 1.8.1 did not start on a Mac: `studioworkflow-tc` asked for the Foundation framework in a folder that macOS does not have, and `play_test` had the same mistake. The corrected one started and ran a Play with a picture on a hosted Mac without Studio, and 1.8.3 is built the same way.

`tools/` and `core/` build from public crates. `tc/`, with the headless Play, also needs read access to a private repository. One command builds, signs and checks them on a Mac with Rust and the Xcode command line tools:

```sh
python3 tc/mac/build.py "$HOME/Candidates/tools" --crate tools --crate core   # public crates only
python3 tc/mac/build.py "$HOME/Candidates/all" --notices "$HOME/Reviewed texts/THIRD-PARTY-NOTICES.txt"
```

The second form also writes the ZIP and its manifest in `package`. See [local qualification](prebuilt.md#qualify-a-local-archive) before installing it.

The same script runs on Windows and Linux with cargo-zigbuild and Zig, without Apple's SDK. There nothing can run the result, and a missing system symbol only shows on a Mac, sometimes not before the function is called. So treat those files as untested until [the check below](#check-this-mac) passes on a Mac.

**Intel.** Sync, Studio control and the bridge are the same Python code on both processors. The native tools need their own build: add `--target macos-x64` when you build on another system. On Apple Silicon, use an arm64 Python: an Intel one runs translated and selects the Intel tools.

For MP4, `brew install ffmpeg` is enough: the Homebrew and MacPorts folders are searched even when an app starts with a short PATH.

## Check this Mac

```sh
.venv/bin/python tests/mac_check.py
.venv/bin/python tests/mac_check.py --workspace "$HOME/Roblox/Test" --place test
```

It takes under five minutes and writes `build/mac-check.json` without personal paths, and the picture of its headless Play beside it, in `build/mac-check.png`: a red brick block, a blue ball and a character on a gray floor with studs, under a sky and a line of text. A step that this Mac cannot run is skipped with the reason. The first form uses a temporary workspace and needs no Studio. The second also opens and closes a **disposable** place, and closing can ask Studio to save it.

## What was tested, and how

| How | What it covers |
| --- | --- |
| Simulated system answers, on every system | Which Studio process owns a place, open, save and close, dialogs, the login item, the Play helper, file events |
| Real Macs of GitHub, without Studio: Apple Silicon on macOS 15.8 and 26.7, Intel on macOS 26.7 | For 1.8.0: installation in one command, the login item and its new start after a crash, `tools/` built, signed and tested, `core/` built and its Rust tests |
| A real Mac of GitHub, without Studio: Apple Silicon on macOS 15.8 | For 1.8.1: which files macOS says were saved, compared with the disk, also after a rename, a replaced file and through another name of the folder |
| `tests/mac_job.py`, on GitHub's Apple Silicon and Intel Macs, without Studio | From 1.8.0 on: installation in one command, the login item, the suites above and the macOS calls against the real system |
| Files inspected without running them | Tools built on another system: header, linked libraries, the signature on Apple Silicon and, from 1.8.1 on, each system library and function they use against the lists in Apple's SDKs from macOS 11.3 to 26.5 |

The `tests/mac_job.py` row says what the job checks, not that it passed: the result is in the summary of the latest **Mac ARM** run on GitHub for Apple Silicon, and of the latest **Tests** run on `main` for Intel.

## What still needs a person with a Mac

No automatic machine has Roblox Studio with an account, or a person to answer macOS. Each item says what to look for:

1. **Plugin.** After setup, Studio shows the plugin and asks for its permissions, and `status` shows the place as `ready` with a `studio_process`.
2. **Open and close.** The second form of [the check](#check-this-mac) passes with a disposable place.
3. **Accessibility.** Granted to the terminal, a close with an open Studio dialog answers `dialog_open`. Refused, it answers `accessibility_required`, and so does opening a place while a Studio opened by hand is on its start page.
4. **Two Studio windows.** Closing one place leaves the other open.
5. **Login.** After a restart of the Mac, `doctor` finds the bridge without any command.
6. **Headless Play.** With the native tools installed, the check passes "Play with a picture", and the picture looks right.
7. **Game assets.** A Play with `asset_auth: "studio"` finds the account signed in to Studio and shows the images of a disposable place that has some.
8. **Downloaded tools.** macOS starts them with no warning about an unknown developer.

Send `build/mac-check.json` with the macOS version and the processor in an [issue](https://github.com/TrapstarKS/StudioWorkflow/issues), whether it passed or not.

## If something fails

- `status` shows no `studio_process`: the bridge could not tie the plugin to a Studio process. Reopen the place and check that a single user runs both.
- `Installation record belongs to another workspace`: write the path of the game folder with the same capital letters and accents as when you installed. macOS opens both, but StudioWorkflow compares them.
- The bridge does not start at login: read `.studio-workflow/launcher-error.log` and check System Settings > General > Login Items.
- `launch_failed`: open RobloxStudio.app by hand once, so macOS finishes its first-run checks.
- After a crash of the service, launchd starts a new one within about 10 seconds. The bridge of the old one ends by itself.
- `stop` ends the bridge until the next login. `uninstall` removes the login item and the plugin.

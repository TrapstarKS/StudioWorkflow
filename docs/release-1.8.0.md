# StudioWorkflow 1.8.0 for Windows x64 and Linux x64

Saved scripts reach Studio in about half the time in a large game, a warm Play repeats much less work, and the headless tools now have a Linux package. Everything in [1.7.2](release-1.7.2.md) still applies.

## What is better

**Editing.** Measured with a simulated game of 8 places and 9,000 scripts, two simulated Studio windows and a computer at 99% CPU. "Before" is the development version without this change:

| | Before | 1.8.0 |
| --- | --- | --- |
| One saved script reaches Studio, median | 838 ms | 400 ms |
| Slowest one | 3,043 ms | 525 ms |
| First `status` of a new connector, median | 165 to 215 ms | 57 to 63 ms |
| CPU of an idle bridge, in a typical second | 3.6% | 0.8% |

**Play.** A process keeps the textures, fitted clothing and terrain of its last run, so the next Play of the same game does not prepare them again. Downloads that a picture waits for go first. An idle process gives its memory back after 10 seconds. A cold Play still depends on your connection and on how busy the computer is.

## What was wrong in 1.7.2

- An edit could disappear from its file. When Studio received it and then closed without saving the place, the older text came back over the file at the next opening, and only the history kept the edit. Now the file stays. After a crash the edit is sent again. After a normal close it waits, and `status` says how to send or discard it.
- `rebase` could undo such an edit without a word.
- On a busy computer a picture could be taken while images that had already arrived were still being opened. Now it waits for them, up to a limit.
- In pictures, the corners of some meshes were shaded as if they were round, on hands, feet and folds of clothes for example. Now they are sharp.
- A file could be read while it was being replaced and before it had its permissions, on Linux.
- A setup or an update that a crash or a power loss cut off could refuse to run again. Now it recognizes the files it had already written.

## Linux

`setup.sh` installs on x64 systems with glibc 2.28 or newer, tried on Debian 12 and Ubuntu 24.04. The bridge service, syncing with a simulated Studio, syntax checks and place queries were tried there. The headless Play draws pictures there without a graphics card. On a small virtual machine an earlier build took 13 to 40 seconds for each, and 3 of 7 ran out of time. This version waits longer, which is not confirmed yet. Interface text and the default sky need files of Roblox Studio: `studioworkflow studio-fonts` tells what it downloads from Roblox and does it with `--confirm`. Without them the report of a picture says that it is incomplete. Roblox Studio does not exist for Linux: the bridge runs as a user service and a Studio on another computer reaches it through an SSH tunnel. See [Linux](setup.md#linux).

## macOS is experimental

Nobody has confirmed this version yet on a Mac with Studio open. The Apple Silicon tools were built and signed on another system. Setup starts each one once and goes on without them if macOS refuses. There is no package for Intel. [Install on a Mac](mac.md) lists what still needs a person to check. Please report what you see.

## Known limits

- The editing measurements used a simulated Studio.
- If Studio crashes and, before it opens again, someone in Team Create returns a script to exactly an older text, your pending edit is sent over it. Their text stays in the history.
- An asset that never arrives can still hold a warm Play for up to 10 seconds.

## Updating

1. Finish active jobs and review pending edits. Install the 1.8.0 package and its matching tools. The 1.7.2 tools are rejected.
2. Run `studioworkflow update` in each workspace. When it is safe to interrupt your session, close and reopen Studio to load the updated plugin.
3. Restart the MCP connector and check `status`.

Coming from 1.6.1, read [updating to 1.7.0](release-1.7.0.md#updating-from-161) first.

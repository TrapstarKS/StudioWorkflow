# StudioWorkflow 1.8.1 for Windows, Linux and Mac

The headless Play, syntax checks and place file queries now have a package for Linux x64 and one for Apple Silicon, beside the one for Windows x64. Everything in [1.8.0](release-1.8.0.md) still applies. Use [1.8.4](release-1.8.4.md), which can join a place whose Studio was closed by hand.

## Linux

`setup.sh` installs on x64 systems with glibc 2.28 or newer. It was tried on Debian 12, Ubuntu 24.04 and Ubuntu 26.04, together with the bridge service and syncing with a simulated Studio.

The headless Play draws pictures there without a graphics card. On a virtual machine with two processors and Debian 12, on a busy computer, six of seven Plays ended with a complete picture. The first Play of a new installation took almost two minutes, and the others 18 to 37 seconds. The one that failed was a first Play: its report said that a file was still pending, and the next run was complete.

Interface text and the default sky need files of Roblox Studio. `studioworkflow studio-fonts` tells what it downloads from Roblox and does it with `--confirm`. It now brings the sun and the moon too, without which the sky was not drawn, and the face of the default character. Without these files the report of a picture says that it is incomplete.

Roblox Studio does not exist for Linux. The bridge runs as a user service, and a Studio on another computer reaches it through an SSH tunnel. See [Linux](setup.md#linux).

## macOS is experimental

The Apple Silicon tools were built and signed on another system. When this page was written, the ones in this package had been checked without running them. An earlier build did not start on a Mac: `studioworkflow-tc` asked for the Foundation framework in a folder that macOS does not have, and `play_test` had the same mistake. Both now have the right path. Nobody has confirmed this version with Studio open either.

Setup starts each tool once and goes on without them if macOS refuses. There is no package for Intel. [Install on a Mac](mac.md) lists what still needs a person to check. Please report what you see.

On a Mac the bridge now reads only the files that macOS says were saved. Before, each save cost a look at every file of the place.

## What was wrong in 1.8.0

- On a computer whose processor was full, opening the GPU could use up the 45 seconds of a Play. The picture came out whole and its step still failed. That time now comes out of the 90 seconds a run may add. A run with its own `real_seconds` keeps that limit.
- A script renamed only in case, such as `Main.luau` to `main.luau`, stayed in the bridge's list under both names. Now it is one file. The same goes for a name with accents that a Mac writes in two ways.
- The experimental shared Rust service took five seconds to notice a stop. No package includes it.

## Known limits

- The limits of [1.8.0](release-1.8.0.md#known-limits) still apply.

## Updating

1. Finish active jobs and review pending edits. Install the 1.8.1 package and its matching tools. The 1.8.0 tools are rejected.
2. Run `studioworkflow update` in each workspace. When it is safe to interrupt your session, close and reopen Studio to load the updated plugin.
3. Restart the MCP connector and check `status`.

Coming from 1.6.1, read [updating to 1.7.0](release-1.7.0.md#updating-from-161) first.

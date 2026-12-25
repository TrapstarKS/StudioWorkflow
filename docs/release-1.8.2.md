# StudioWorkflow 1.8.2 for Windows, Linux and Mac

This release corrects one thing: a place whose Studio was closed by hand can be joined again. Everything in [1.8.1](release-1.8.1.md) still applies, including its known limits. Use [1.8.3](release-1.8.3.md), which can also join a place whose observer died.

## What was wrong in 1.8.1

`connect` refused a place for good when three things were true at once: the plugin had disconnected, no observer had ever joined that place, and Studio had been closed by hand instead of with `studio`. The bridge kept waiting for a confirmation that could no longer arrive, and the only way out was to open Studio again. `close` refused for the same reason.

## What happens now

The bridge checks the exact process that ran that Studio, by its number and the time it started. Once that process has exited, the place is free: `close` answers `not_open` and an explicit `connect` can join.

It still refuses, as before, when the place might be open or hold work that was not saved:

- the plugin only reloaded and Studio is still running;
- the process cannot be checked;
- an observer is in the place, or another Studio has it open;
- an edit or a save was never confirmed.

See [Studio control](studio.md).

## Native tools

The headless Play, syntax checks and place file queries do the same as in 1.8.1. They were built again because the tools must match the version of the package.

The Linux x64 package was installed on a new Debian 12 virtual machine. The syntax check, a place file query and two Plays with a picture ran there. That computer had no files of Roblox Studio, so its pictures had no interface text and no default sky, as [Linux](setup.md#linux) describes.

macOS is still experimental. The Apple Silicon tools were built and signed on another system and, when this page was written, checked without running them. Those of 1.8.1, built the same way, ran a Play with a picture on a hosted Mac without Studio. [Install on a Mac](mac.md) lists what still needs a person to check.

## Updating

1. Finish active jobs and review pending edits. Install the 1.8.2 package and its matching tools. The 1.8.1 tools are rejected.
2. Run `studioworkflow update` in each workspace. When it is safe to interrupt your session, close and reopen Studio to load the updated plugin.
3. Restart the MCP connector and check `status`.

Coming from 1.6.1, read [updating to 1.7.0](release-1.7.0.md#updating-from-161) first.

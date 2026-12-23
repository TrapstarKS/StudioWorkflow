# StudioWorkflow 1.7.1 for Windows x64

This release corrects the result of a Play. Everything in [1.7.0](release-1.7.0.md) still applies, including its known limits. Use [1.8.1](release-1.8.1.md). [1.7.2](release-1.7.2.md) corrects the first Play of a heavy game.

## What was wrong in 1.7.0

A run with a capture could end in `ok: false` and `capture incomplete: assets missing or pending`, even in an empty place. The steps were right. There were three causes:

- Without an account, Roblox refuses the textures of its own materials, such as Plastic or Wood. 1.7.0 failed the capture for them.
- The first capture of a process opens the GPU and downloads the avatar. That time counted as time spent waiting for images, so the wait could be over before it began.
- With `asset_auth: "studio"`, the default avatar's hair and mood animation were refused as `invalid`.

## What a guest Play reports now

Parts show the plain color of their material, `missing.plain_materials` lists the textures that did not load and `asset_note` explains it. The run does not fail for them. Use `asset_auth: "studio"` to see the textures. Any other missing image or mesh in view still fails the capture.

## What loads now

- Classic hats and hair that keep the catalogue's thumbnail camera inside the file. Characters no longer appear without them.
- Older animations delivered as XML instead of the binary format.
- The avatar's mood animation.

Accessories that contain scripts are still refused. An asset your account cannot read still appears in `asset_access` and in `missing`.

## Updating

1. Finish active jobs and review pending edits. Install the 1.7.1 package and matching Windows x64 tools. The 1.7.0 tools are rejected.
2. Run `studioworkflow update` in each workspace. When it is safe to interrupt your session, close and reopen Studio to load the updated plugin.
3. Restart the MCP connector and check `status`.

Coming from 1.6.1, read [updating to 1.7.0](release-1.7.0.md#updating-from-161) first. A macOS installation needs its own qualification.

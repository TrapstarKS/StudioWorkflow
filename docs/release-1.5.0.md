# StudioWorkflow 1.5.0 for Windows x64

Use Python 3.11 or later with the matching 1.5.0 Windows x64 tools. The installer checks the archive and all four executable hashes. macOS is deferred. Keep the [1.4.0 environment](release-1.4.0.md) available for rollback. Use a [separate installation](setup.md#stage-a-separate-installation) and a disposable workspace.

## Capture one screen

Start with [path selection](play-test.md#select-assets-for-one-screen) on a small trusted file. Use the same explicit account permission and selection for preparation and capture. Keep the simulated player independent. Compare cold and warm download bytes, cached hits and failures by tier. Inspect the [first frame](recording.md#investigate-missing-content) for missing icons, pending downloads and unrendered nested viewports. A successful run alone cannot verify UI fidelity.

Play can draw [HUD ViewportFrames](play-test.md#3d-previews) with a valid `CurrentCamera` within rendering limits. Nested 3D previews in `BillboardGui` and `SurfaceGui` remain undrawn. Check `viewport_frames_not_rendered` even when `visual.first_frame_complete` reports ready assets. Capture updates skinned mesh poses per frame. Studio parity remains untested.

## Update and shared sessions

- [Login recovery](setup.md#login-and-bridge-recovery) covers the Windows Startup folder, ownership checks, rollback and direct restart. The generated plugin uses localhost. Legacy endpoints still participate in conflict checks.
- [Shared Studio practice](studio.md#work-alongside-the-owner) covers owner sessions, ambiguous Studio state, saved input, lost observer connections and delivery checks. Preserve the owner's session throughout an independent Play.

## Assets and recording

- Prioritize visible content with `asset_paths` and bound cold downloads with `asset_bytes` and `asset_timeout`. A cached asset still requires authorization. A path or module reference grants no access by itself.
- Inspect visible gaps, reasons for refusal and first-frame wait results. A preceding PNG does not contribute to video cost or decide whether the first video frame is complete.
- [Choose an external encoder](setup.md#optional-recording-tools) and start with a short preview. FFmpeg is installed separately. [Verify motion and cadence](recording.md#record-at-60-fps) before recording a full clip.

## Install and verify

Check the wheel, source archive, manifest and ZIP against `SHA256SUMS`. For [offline installation](prebuilt.md#install-or-repair), use `python -I -m studioworkflow.prebuilt PATH_TO_ZIP` in the new environment. The Windows ZIP includes the license and third-party notices. Private engine sources are excluded.

`StudioWorkflow-windows-x64.zip` SHA-256 is `3879222c942f4317bab775503115af83d0458d81ae5a99036152b7fb85d41bab`.

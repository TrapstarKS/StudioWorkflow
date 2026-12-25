# Offline files, assets and captures

## Read a place or model file

- `scan` answers about the whole file in one call. Where an asset is used: `pattern: "123456789"`. Which IDs and how often: `pattern: "rbxassetid://(\\d+)", group_by: "match"`. How a property is set: `class: "BasePart", properties: ["Material"], group_by: "value"`. What is heavy: `under: "ServerStorage", group_by: "parent"`.
- Read `total`, `truncated`, `missing`, `not_read` and `note` before a conclusion. Before you call an asset unused, scan again with `properties: ["Source","Attributes"]`.
- `get` gives one instance. Ask for the `properties` that you need, `"Source"` with `offset: 0, max_chars: 2000`. For attributes set `decode_attributes: true`. Follow `next_offset` to null and join the parts in order.
- `action: "run"` with `code` or `script` answers what a scan cannot. The script sees the file as `place` and `game`, `place:Query{class=, under=}` lists instances without a loop, and it cannot write. The file stays open between calls, while a Lune script opens it again. Send independent queries in one message.

## Private assets

- Play as guest by default. `asset_auth: "studio"` uses the access of the local Studio to load assets, only on a trusted copy and with permission. It gives no login, saves or HTTP. Never ask for credentials, sign in or change account to fix a picture.
- `asset_scope: "saved_static"` (default) takes the IDs saved in the file. `asset_paths` (1–128) loads first what the picture shows. `asset_rest: "skip"` leaves the rest out.
- Limits: `asset_limit`, `asset_bytes` (256 MB by default) and `asset_timeout`. `asset_access` tells what loaded, failed and why. `byte_limit`, `time_limit` and `not_selected` are your limits. HTTP 401 or 403 is a refusal: respect it. On 429 stop for a while.
- `seed_assets` loads them before a Play, without running scripts: same `file`, `asset_auth`, scope and paths. Wait by its ID. `ok: false` means incomplete. To try again only what failed for a passing reason, give `from_run` with its `asset_failure_run`.
- Keep signed addresses, private logs and both `private-play-assets-*` folders private. Never copy from them to the guest cache or delete a failure mark.

## Pictures

- For the layout alone no picture is needed: `device: "phone"` or a `{"layout":true}` step.
- A capture takes one input (`file`, `source: "saved"` or `"live"`), one device and one player, without HTTP or profile. `{"capture":{"focus":"Workspace.Map.Sign","padding":1.2}}` shows Edit. For the running game use `mode: "play"`. Prefer a small `region` or `element`, and open the PNG of `visual.captures[].path`.
- `steps_ok: true` with `render_incomplete: true` is not a failure of the game, and not a complete picture. `missing` and `missing_ui` say what lacks, on which screen. `outside_view` and `plain_materials` do not matter: a guest sees Roblox materials without texture.
- A picture waits by itself while its assets arrive, up to 90 seconds more. `wait_assets` (true or up to 30) waits before it and tells `waited_ms`. Do not run again only to wait longer.
- `compare: {"run":"run-abc12345","frame":1}` inside `capture` needs the same camera, device, times and environment. `fail` and `inconclusive` both stop an approval.
- An empty ViewportFrame: read `CurrentCamera`, `viewport_frames_not_rendered` and `engine_gaps.not_rendered`. BillboardGui and SurfaceGui show only simple layers.

## Video

- `{"capture":{"video":true,"fps":60,"duration":1}}` in `mode: "play"`, in adjacent steps, up to 30 simulated seconds. Get the camera and the timing right with PNG first and record in full size once, for the clip that was asked for. What only you will watch is a short `preview: true` (15 fps, half size).
- It needs FFmpeg with libx264, outside the workspace (`status` with `mode: "full"`, `encoder`). Never install it unasked.
- It is good with `ok: true`, `visual.sampling_complete`, `video.ok`, and `video.png_files` equal to `requested_png_files`. Look at the motion too. Never speed up or repeat frames to fill a gap. A day later only the MP4, the report and the first and last frame are left: copy out a frame that you still need. See `docs/recording.md`.

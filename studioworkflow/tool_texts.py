"""The whole text of the tools and fields that mcp.TOOLS describes in short. A client keeps those entries in context
for a whole conversation, and reads these when it calls help topic=NAME. A rule that keeps a place safe belongs in
both."""

from __future__ import annotations

from . import replication


TEXTS = {
    "update": (
        "After a version warning, an authorized update reinstalls this game's Studio plugin and skill copy and "
        "restarts the sync bridge. A changed plugin loads on the next place open. Leave active Play running. Omit "
        "binaries and confirm for a regular update. For a read-only native diagnosis, binaries=true without "
        "confirmation returns a confirmation_required error. Omit restart. After explicit approval use binaries=true "
        "and confirm=true. This can download or build executables and leaves the plugin, skills and bridge alone."),
    "status": (
        "Start here. place is an alias of studio-workflow.json, or project/alias in a catalog. "
        "routes shows available operations, checks still needed and safe read alternatives. "
        "Per place: connection "
        "(Team Create observer / Studio plugin / none), sync state, collaborators with the script and line each is "
        "editing, last write, sync issues. connection requires a matching Edit inventory. observer reports the "
        "process, which can be live while the sync is offline: next then says which of the two it is and what to "
        "call, and sync.heartbeat_age_seconds how long ago anything called in. next also says why a connected sync "
        "sends nothing (Play, inventory still arriving, paused, blocked files); edit_refusal says why no edit goes, "
        "what works and what is blocked meanwhile, and which open Studio stopped the last join; sync_issues end with the call that "
        "settles each file; held lists the files that a hold keeps, and any of them refuses a Team Create save; version is "
        "this server's. With bridge_error, observer.offline_reads=true permits local "
        "reads only. Check connection and edit_state before editing. A process or missing heartbeat alone does not "
        "identify the Edit owner. Without mode the answer leaves out what is as it should be, and more names it. A "
        "stale binary, a version that differs, a stopped supervisor, a missing encoder and an old login launcher are "
        "always shown. mode=full adds versions, supervisor, binaries (stale executables), encoder (local FFmpeg "
        "discovery) and startup (login launcher). mode=health provides one compact, read-only diagnostic."),
    "connect": (
        "Reuse the current editor. A compatible Studio plugin handles script sync and structured instances. "
        "A verified Studio MCP window alone supports its advertised tools without a file inventory. Team Create "
        "observer works without Studio. Restores a stopped bridge without replacing a live observer "
        "(bridge_started). Uses the account signed in to Studio. Never use take_over. Leave active Play running. For "
        'separate work without connect use play_test source="saved" or rbxl_query on a file. Waits up to timeout s '
        "for the join, which goes on by itself afterwards: studio action=wait with the job_id of the answer, or status, "
        "tells how it ended. A connect while another one runs, also one of another session, waits for that one and "
        "answers with its state. waiting names the Studio (PID) that may have the place: the observer joins by itself once "
        "it leaves, so do not repeat the call. An observer binary older than its source is rebuilt first, in the background: "
        "rebuilding=true in the answer means call connect again in about a minute."),
    "studio": (
        "Keep Play running during edits and checks. Use studio_call with an explicit target. Get separate user "
        "approval for each action. Open reuses a verified plugin and never stops an observer. The save action never "
        "publishes. Use saved to check the latest saved version. The close action can save before quitting, so get "
        "approval for both save and close. Never force a quit. Never save or close during Play. Set reconnect=true "
        "only if the user also asked to reconnect the Team Create observer. saved with paths proves by SHA-256 that "
        "a saved version holds those script files (per file local_sha, saved_sha, contained and the version read). "
        "Optional targets check properties and attributes in the same version. ok requires all selections to match. "
        "This read cannot trigger a save or identify the writer. Without paths or targets it compares save and edit "
        "times of script edits sent from here: script_edits is saved, pending, unsettled (one is still queued or "
        "unconfirmed) or none (nothing on record, so nothing was compared), and safe_to_close proves no saved place "
        "when it is unsettled or none. With a live Team Create Edit observer, save requests one version on that "
        "connection without Studio or notes. via=team-create, state=saved and receipt_confirmed=true identify the "
        "version. Inspect content separately using saved with version. Never retry a lost reply or switch routes: "
        "resolve_save settles it by reading the saved versions (saves nothing, no Open Cloud key). "
        "When Studio owns Edit, save asks Studio's own save tool (save_place) once in a verified Edit session and "
        "never waits for the autosave: via=studio-mcp, state saved or nothing_new. With receipt_confirmed=false and "
        "proof=cloud_version_after_script_edit, saved means only that a newer cloud version followed a script edit. "
        "The Studio receipt, writer, notes, instance edits and script contents are unverified. Use saved with paths "
        "and version for SHA-256 proof of scripts only. An unconfirmed answer may have saved: do not ask again, "
        "check with saved. Without that tool macOS uses File > Save (via=file_menu, never a receipt) and Windows "
        "only reads the saved version once (via=autosave, read_only=true), which writes nothing, never waits and "
        "takes over no session: "
        "saved then means a version already follows the last script edit sent from here, unverified that no such "
        "edit is on record (not a success), waiting_for_autosave that one is newer or unsettled. A version that "
        "follows a script edit shows neither an instance edit nor the content of a file: "
        "instance_edits_from_this_server names an instance edit that no saved version is shown to hold, and paths "
        "prove script files. close saves the same way first when it has to. Without a save tool it does not close a "
        "place with no script edit on record, and on Windows it can wait up to 300 s for the autosave of a pending "
        "one. An open, resolve_save or close, and on macOS a save, that takes more than 50 s goes on and answers state=running with a job_id; "
        "background=true answers so at once. Poll action=wait with that job_id and the same place. After a restart of "
        "this server the record of the place still answers for its last operation (recorded=true). wait is 0 to 50 "
        "seconds."),
    "change": (
        "Replace unique text in clean Edit-mode scripts after staged syntax checks. sync must match auto_sync. save "
        "requires separate approval and confirm=true. Never publishes. saved_content confirms only the script hashes "
        "at version. receipt_confirmed separately reports a Studio or Team Create receipt. Team Create requires that "
        "exact version for proof. An explicit refusal fails the request even if a saved copy already exists. After "
        "any failure inspect delivery, rollback and saved content before retrying."),
    "changes": (
        "Files not known to equal the place, each with its state: modified, place_ahead, deleted_in_studio, unbased "
        "(differs and never sent), local_only (a new file: not in the place) or unknown. inventory says whether the "
        "place is observed now (state current) and how old the last observation is; when it is not current, "
        "studio_changed is unknown and nothing is proven in sync. An empty list proves no file either: wait_synced "
        "with paths compares each one. More than 50 files come with total and by_state, 200 at a time: pass "
        "next_offset as offset for the rest."),
    "apply": (
        "Send one held or pending script file now and wait for confirmation (auto-sync normally does this). force "
        "overwrites a place-side change and needs confirm. confirmed=false means the place was not seen holding the "
        "source yet; state=busy with retry_after means the index was locked after queueing: read the operation named "
        "in next and do not apply again. create=true makes the scripts that are only files yet, up to 100 in paths, "
        "when the user wants them in the place: class from the ending of the file, missing folders and parents "
        "first, each sent once. files answers each one: created (confirmed=true when the place was seen holding the "
        "text), already_exists, refused (nothing was sent for it) or unknown (read it back, never repeat). wait is "
        "then the time of the whole call (default 45)."),
    "hold": (
        "checkout holds a script (no auto-send) for long edits; release drops the hold; rebase merges place changes "
        "into the local file (keep=local|studio settles a conflict with one whole version; the other stays in "
        "history; after keep=local call apply); resume retries a blocked file. checkout and resume need the place "
        "connected and ready: while the sync is offline they are refused and nothing is held (pause_sync works "
        "offline)."),
    "wait_synced": (
        "After saving script files: wait until the edits are applied to the live place or rejected for a conflict. "
        "Saved several files? Pass them all in paths, up to 20,000 (one call waits for every file at once; do not call "
        "it once per file or in parallel). Past 200 the answer has count, by_state and only the files that need "
        "attention. details=true gives class, parent path, hashes, syntax and inventory revision of each file, by pages "
        "(next_offset as offset); with neither path nor paths it takes every file that changes lists, and when that "
        "lists none it answers nothing_pending=true with all_synced=false, since no file was compared. During Play "
        "it returns at once with blocked_by=play (edits are sent after Play). check_syntax=true also compiles the "
        "files like loadstring and reports syntax errors (use it after larger edits). While the sync is offline it "
        "answers state=offline at once, whatever the timeout: the file is not in the place. offline_wait keeps the "
        "call waiting that many seconds for a sync that only dropped for a moment (status shows the observer live); "
        "it never reconnects or takes over anything. Only in_sync and applied mean the place has the file: in_sync "
        "when the bridge's copy of the observed place holds the same text (with its sha256 and the age of the "
        "inventory), applied when the place was seen holding the source that was sent. Neither says a saved version "
        "of the place holds it: studio action=saved does. What a save never sends is answered without waiting: "
        "local_only (a new file, never created by a save), unbased, deleted_in_studio, place_ahead and unknown (no "
        "inventory yet). Under an inventory that is not current these are what the bridge last saw, and the note "
        "says so. not_found, unverified (the place is not observed now, or the path was not seen in it), blocked "
        "(with the call that settles it in next; also an equal text whose script was replaced in the place), busy "
        "(the local index was locked and nothing was read: call again after retry_after), pending and offline do not "
        "mean the place has the file either, and all_synced is false with any of them. place_in_sync tells about the "
        "whole place: true, false, or null with the reason in place_unknown. inventory "
        "(state, age_seconds) comes with every dated answer. In state updating the list of scripts is still arriving: "
        "updating counts what came, of how many when that is known, and since when, and nothing is complete until it "
        "ends."),
    "verify_sync": (
        "Check that the local files match the place: compares every file in studio/<place>/Files with the last "
        "observed place source and lists differing files (with their sync state), local-only files, scripts without "
        "a local file, and ambiguous scripts (siblings with the same name, which never sync; ambiguous_groups names, "
        "ambiguous_scripts scripts in them) with a rename suggestion. Read-only; use it instead of comparing by "
        "hand. A list that is empty comes as its count alone. ambiguous names the groups in active code, and "
        "ambiguous_by_category counts the rest: full=true lists the groups with their scripts, as many as limit, and "
        "says how to read each list. An ordinal path (~2) cannot receive edits."),
    "clone_instance": (
        "Clone one archivable subtree in Edit after approval (confirm=true). Give path, optionally parent and name. "
        "Omit both to duplicate beside the original. Use a distinct name to avoid changing sibling ordinals. "
        "The observer runs a fixed clone operation and refuses scripts. Studio checks script identity and source. "
        "Use the returned path to inspect the copy. Check delivery, undo_step in Studio and instance_request_id "
        "for the plugin. Never retry after an uncertain reply. A local copy does not prove a save."),
    "set_properties": (
        "Choose backend=auto to follow the editor, plugin for the negotiated Studio plugin or studio for Studio MCP. "
        "For one set, if_properties checks a nonempty map of expected get_instance values in Studio. No nulls or "
        "observer fallback. Pin expect to the edit_session from status. "
        "Change live instance properties, replicated to collaborators. It goes to the editor that has the place, the "
        "observer or an open Studio (source), once: an answer that does not come back is reported as unknown and "
        'never repeated. Values: numbers, strings, booleans, [x,y,z], [r,g,b] or "#rrggbb", UDim2 [xs,xo,ys,yo], '
        "enum item names, instance paths for refs; Name, Parent (path), Attributes {k: v|null}, Tags [..]. Edit "
        "script source through its file. The observer's answer tells its copy (local_ok) from the server: after a "
        "change ok is false and server_confirmed false, because Team Create acknowledges no instance change. "
        "delivery.status is the result: sent (all of it left), partial, failed or session_ended. Read the instance "
        "back and do not repeat the call (delivery.retry_safe false); warnings and not_replicated name what was not "
        "sent. Several: edits [{path, properties}], up to 100, made in that order, in place of path. properties beside "
        "edits is the default of each. results give each its status: sent (applied_in_studio in Studio), partial, "
        "refused (nothing changed, the others still go), unknown or not_sent (nothing leaves after an unknown one)."),
    "live_luau": (
        "Run Luau like Studio's command bar (Edit) on the live Team Create DataModel, in the observer or, when "
        "Studio has the place, there (source studio, no undo here): returns output, error with line, and the return "
        "value. Changes replicate to collaborators (confirm; undo reverts); read_only=true runs on the observer's "
        "scratch copy. timeout s (default 10, max 15). A run that changed the place answers like set_properties (ok "
        "false, delivery, warnings): it is not split into batches and must not be repeated before reading the place "
        "back. scratch_confirmed=false means the observer did not confirm the scratch copy."),
    "play_test": (
        "Headless Play without Studio. Players share one DataModel by default. For separate server and client worlds "
        'use file (a disposable local fixture), replication ({"mode":"isolated","clients":2}) and steps (run or '
        'numeric wait only). Only in a projects catalog, add place="project/alias" to route the launch and polls to '
        "the same workspace. Requires a compatible binary. No fallback to shared Play. Check replication counters, "
        'steps, errors and not_covered. Shared Play uses the live place (needs connect), source="saved" (no connect: '
        'works while Roblox Studio has the place open), source="last" or a local place file. local_scripts=true with '
        'source="saved" tests script edits Roblox has not saved yet (only scripts: instances and properties stay as '
        "that version has them; local_scripts in the report lists what changed). A list of paths instead of true "
        "leaves out other unsent edits. PLAIN RUN: plays seconds of game time at real speed, not counting the time "
        "the place takes to start (stopped says when a slow place used up the real time). probe (Luau returning a "
        "value) starts with the run and its return ENDS the run: to look at the game later, wait inside it "
        "(task.wait). Returns grouped problems, output, engine gaps (APIs not emulated) and the probe result. "
        "Isolated per run: local DataStores only, HTTP off unless allow_http (public internet only), never saves or "
        "publishes. profile keeps one player's local saves between runs (reset_profile wipes it; another user needs "
        'another profile). asset_auth="studio" checks saved assets with the local Studio account; without it private '
        "ones are refused, and asset_note, asset_access and hints say what was missing and what to do. Use "
        "asset_paths to prioritize a screen. Inspect asset_report, missing_visible and engine_gaps for rendering "
        "limitations. seed_from_real (with profile + user) first copies that player's real save into the profile, "
        "read-only (Open Cloud get; never writes or locks the real data, the player's live session is untouched; the "
        "copy's ProfileStore/Lapis session lock is cleared); which entries: seed or play_test.seed in "
        'studio-workflow.json. VISUAL: use file, source="saved" or source="live" with {"capture":true} steps for '
        'viewport PNGs in visual.captures. {"capture":{"focus":"Workspace.Map.Sign"}} alone skips Play unless perf '
        'is enabled. Set mode="play" for runtime targets. Use click_3d with the player camera and expect before the '
        "next capture. No window. Without captures the GPU stays off. Captures take one player (user to simulate "
        'one) without allow_http, profile or seeds. VIDEO: {"capture":{"video":true,"fps":60,"duration":21.6}} '
        "records 21.6 s of game time at 60 frames per second of game time (1296 PNGs) and joins them into an MP4. "
        "fps (0.1 to 60, the simulation clock) schedules when Play takes each frame. It is not the render speed: a "
        "slow render takes longer in real time and the MP4 still plays at fps. duration is seconds of game time; or "
        "give the frame count as the step's times, never both. One run records up to 1800 video frames and 30 s, "
        "while PNG-only captures stay at 100 a run, with video or not, and count in the 1800. The frames of a run "
        "add up to at most 1.5 billion pixels (27 s of 1280x720 at 60 fps), counted on the scaled viewport before a "
        "region is cropped. Without fps the step's every sets the cadence (fps = 1/every, 30 by default or 15 in "
        "preview). An fps and an every that disagree are refused with the numbers: no frame is repeated, dropped or "
        "interpolated. Video steps are adjacent, share one fps and take one device, mode play and no compare (a "
        "comparison is its own run, against frame 1 to 100 of its reference). With a video step real_seconds "
        "defaults to its 600 s maximum; a PNG-only run keeps the 45 s default unless wait_assets adds a first-frame "
        "wait. steps_ok tells a failed step from an incomplete picture (render_incomplete). Check "
        "visual.first_frame_complete and visual.video_cost_ms. wait (45 s by default) is how long this call waits, "
        "not a limit of the run. A render can outlast wait: poll the run_id, whose video.png_files counts the frames "
        "written so far. In a run that also takes ordinary PNGs that count includes them (it goes with "
        "video.requested_png_files) and video.video_png_files counts the video's own out of video.requested_frames. "
        "In the report, video.path names the MP4, with frames, fps and duration_seconds measured from the file, "
        "requested_fps, requested_frames, captured_frames, simulation_fps and render_fps; video.error says why there "
        "is none (the PNGs stay), and hints say when samples or assets were missing. A day later only the first and last frame of a finished video are left as PNGs: copy one that is still needed. A capture run answers short "
        "however many frames it has (first and last capture, captures_omitted, the folder and file pattern); log is "
        "the path of its whole report.json. SCRIPTED RUN (also used with perf enabled): acts as the player, stepped "
        "at 60 Hz faster than real time (the game's clocks follow). steps = actions in order, one per object, "
        'stopping at the first that fails: {"click": button text/name/path} {"prompt": ActionText/name} {"fire": '
        'remote, "args": [..]} {"key": "E", "hold": s} {"action": bound action} {"text": "..", "into": TextBox} '
        '{"wait": s | Luau condition} {"run": Luau}; options: times, every (s), expect (Luau condition), timeout '
        "(s), on, optional. A step waits for its target or condition up to timeout (default 5 s of game time) before "
        "it fails, optional or not: give a short timeout to a target that may not exist. seconds = game-time cap. "
        "real_seconds = real-time cap (default 45 s, or 600 s when a step records video; max 600). watch = {name: "
        "Luau} says what changed. Luau sees player, gui, character; here probe runs after the steps. until = Luau "
        'stop condition; speed = "max" or game seconds per real second (time.speed_achieved says what a heavy place '
        "really reached). device = phone|tablet|pc|laptop|console|WxH [portrait] or a list (one run each), with a "
        'GUI audit outside visual runs: cut off screen, text that does not fit, overlaps ({"layout": true} audits at '
        'a step). players = how many or which users; "as": 2 in a step acts as the second, Luau sees p1..pN. LONG '
        "RUNS: after wait s the call answers running + run_id while the run goes on; call again with that run_id and "
        "the same catalog route if any, or with cancel=true to stop it. Up to 5 runs play at once in a workspace, "
        "each on its own, and other calls are answered while one waits. Keep every run_id: it is the only handle to "
        "that run. Short reply: ok (false when a step failed or the game kicked a player: kicked), summary, the steps "
        "that failed (why and similar names) or answered a value, watch from/to, errors (the game's own; "
        "assets_failed and http_off count assets that did not load and web calls refused), not_covered (what still "
        'needs Studio; each topic once per session); report="full" adds output and details. omitted names what a '
        'reply left out: its run_id with report="full" returns that without another Play. A report too large for one '
        "reply comes as truncated + run_id with the verdict, warnings and file paths, and report_offset pages the "
        "whole JSON."),
    "seed_assets": (
        "Prepare a place's assets for an authorized capture, without Play: no script runs, no player joins, no GPU, "
        "nothing is saved or published. It reads the assets the place file names with the access of the Studio "
        "account signed in on this computer and keeps them in this workspace's cache. Needs an explicit "
        'asset_auth="studio" and one source: file, a place file inside this workspace, or source="saved", the '
        "version last saved to Roblox (needs the Open Cloud key). Use asset_paths to prioritize a screen. "
        "asset_report shows budgets and failures. Use ids or from_run to select a subset. Each selected asset still "
        "requires scope membership and current permission. Takes no player, steps or scripts. Reply: ok (false when "
        "some assets stayed out), asset_access (total, authorized, failed, and per reason such as http_403 a count "
        "with up to 8 sample IDs; truncated when there are more), asset_scope (time_limit and byte_limit counts), "
        "asset_note and hints saying what to do. Then run play_test on the same file or source with "
        'asset_auth="studio": the preparation gives a guest run no access. Waits up to wait s, then answers running '
        "+ run_id: call again with that run_id (and the same place) for the report, or with cancel=true."),
    "studio_call": (
        "Call one advertised Studio tool. Check list_roblox_studios and get_studio_state. Pin arguments.studio_id "
        "during Play, for ambiguous sessions, local files and the start page (list_place/open_place). Keep Play "
        "running while editing or verifying. Explicitly choose arguments.datamodel_type on tools that support it. "
        "multi_edit uses Edit and survives Stop without guaranteed hot reload. execute_luau accepts available Edit "
        "(default outside Play), Server or Client (temporary). Verify effects with a separate read on the same "
        "studio_id and target. Use search_game_tree with that target only when advertised. "
        "freshRequire(moduleScript) bypasses that module's cache. Never save or close during Play. Opening, closing, "
        "saving, starting/stopping Play, plugin actions and permission changes each need separate user approval and "
        "confirm=true. Re-list sessions after transitions. Never replay an unconfirmed action."),
}
# The options of play_test and seed_assets alike.
ASSETS = {
    "asset_bytes": "Download budget in bytes.",
    "asset_timeout": "Seconds allowed for asset preparation.",
    "preload_ui": "Prioritize UI assets before capture.",
    "asset_paths": "Prioritize saved instance subtrees including script literals. Dot or slash paths, up to 512 "
                   "UTF-8 bytes each. All asset options require explicit Studio access.",
    "asset_rest": "Handle other assets on demand, skip (requires asset_paths), or include all.",
    "asset_scope": "place also considers saved script literals. Inclusion never grants permission.",
    "follow_requires": "Follow one level of saved module references.",
    "asset_limit": "Maximum assets for asset_auth=studio. Defaults to 16384.",
    "reset_failed_assets": "Clear identifiable cached public HTTP 401/403 failures only. Studio reauthorizes and "
                           "reports zero removals.",
}
FIELDS = {
    "play_test": {**ASSETS,
        "validate_only": "Check request structure and local paths offline. No Play, bridge, export or task charge.",
        "worker": "Use auto by default or dedicated for a separate process without requiring perf.",
        "task": "Label for a configured Play budget. Admission uses an attempt even if preparation fails.",
        "queue_wait": "Seconds to wait for a Play slot (default 0). The separate wait controls how long MCP waits.",
        "save_report": "Keep a compact summary in this workspace and return report_id for later comparison.",
        "baseline": "Compare errors with a report_id from the same scenario in this workspace. Failures still count.",
        "sheet": "Make an HTML contact sheet from capture steps.",
        "script_root": "Use a workspace script directory in place of local_scripts.",
        "create_folders": "Create missing parent folders in the Play copy for script_root or local_scripts.",
        "replication": "Start with file, replication and steps. Only a catalog accepts place for workspace routing. "
                       "Use a trusted disposable local .rbxl or .rbxlx without links or .. components. No source, "
                       "profile, perf, players, HTTP or top-level wait. latency_frames applies each way at 60 Hz. "
                       f"Use 1 to {replication.MAX_STEPS} steps. Each takes either wait (0 to "
                       f"{replication.MAX_SECONDS} seconds) or run (Luau text) with optional on (server by default "
                       "or client), as (client only, 1 through clients, default 1) and timeout (0.1 to "
                       f"{replication.MAX_SECONDS} simulated seconds). Poll with run_id in the same workspace, "
                       "repeating the catalog route. Check delivered and pending separately.",
        "place": "Use project/alias to select the workspace in a catalog. Required with multiple projects. Relative "
                 "files use that project's root. Only the local file supplies the world.",
        "perf": "Set true or {} on a new run to measure scripted Play with the probe at the end. Independent of save "
                "profiles. Set baseline to an earlier perf_id from the same scenario to get perf_comparison.",
        "strict_apis": "Require api_diagnostics in plain or scripted runs.",
        "source": "live (default, needs connect), saved (downloads the version last saved to Roblox; needs the Open "
                  "Cloud key), last (the last live export kept)",
        "local_scripts": "true plays the local script files over the place's own scripts. A list plays only those "
                         "files, as paths under studio/<place>/Files (file = needs place too)",
        "seconds": "Game seconds. Defaults to 10, or 300 with steps or until. Maximum 300 for plain runs and 3600 "
                   "for scripted runs.",
        "user": "Roblox username or UserId to simulate (a negative ID is a local test player). Nobody is signed in.",
        "asset_auth": "New run only. Checks eligible saved IDs with local Studio access. The player stays signed "
                      "out. Not with allow_http, seed or seed_from_real.",
        "asset_account": "Another name for asset_auth. Give one of them. Two values that differ are refused.",
        "mode": "check runs without rendering. Focus-only captures default to Edit.",
        "force": "Bypass reuse of an unchanged Play result.",
        "steps": "With replication, use only run or numeric wait as described there. Shared Play actions include "
                 "click (text, path or [x,y]), click_3d (Workspace path), capture: true or {focus, yaw, pitch, "
                 "padding, from, at, hud, region:[x,y,w,h], element, scale, compare, video, fps, duration, preview, "
                 "wait_assets}. Use file or source=saved or live. PNG-only steps take up to 100 frames a run. "
                 "wait_assets is boolean (true allows 30 seconds) or seconds in (0,30]. For video, preview=true "
                 "defaults to 15 fps and scale 0.5 while preserving explicit cadence and scale. capture.video=true "
                 "with fps (0.1–60 per second of game time) and duration (game seconds, up to 30) or step times "
                 "(frames, up to 1800) also writes an MP4; every must equal 1/fps or be left out. A run holds up to "
                 "1800 frames and 30 s of video in all, its PNG-only frames (still up to 100) included. Video steps "
                 "are adjacent and take no compare. capture.compare requires run (visual.captures[].run matching "
                 "run-[a-z0-9_]{8} in this workspace, distinct from polling run_id) and integer frame 1–100, in a "
                 "run that records no video. Optional tolerance (integer 0–255) and max_changed_ratio (0–1) default "
                 "to zero. Positive integer times advances the reference frame each time. No optional steps for "
                 "comparisons. Match frame and time in Play. Assert outcomes with expect before capture.",
        "until": "Luau condition that ends the run, e.g. workspace:GetAttribute('Wave') >= 5",
        "real_seconds": "scripted run: the most real time each run takes (default 45, also for PNG-only captures, or "
                        "600 when a step records video; max 600). Explicit wait_assets extends the PNG default up to "
                        "that cap. Without it a run may add up to 90 s while its downloads advance. Poll by run_id "
                        "if it outlasts wait.",
        "wait": "seconds this call waits for the report before answering run_id (default 45, for PNG and video runs "
                "alike; it does not limit the run, real_seconds does; MCP clients drop a call after about 60)",
        "run_id": 'Use the exact ID to read or cancel a specific run. "last" selects the only pending or unread run '
                  "in this workspace and session, shared or isolated, and is refused while several are pending. "
                  "Isolated runs require project/alias in a multi-project catalog either way.",
        "report_offset": "with run_id, fetch a large report from next_offset in characters",
        "players": "how many players (2) or their usernames/UserIds, the first included",
        "device": '"phone", "tablet", "pc", "laptop", "console", "800x600", "phone portrait", or a list',
        "cancel": "with run_id: stop that run",
        "seed": 'entries to copy, e.g. [{"store": "PlayerData", "key": "Player_{user_id}"}]',
        "watch": "values to follow: {\"trait\": \"player:GetAttribute('Trait')\"}",
    },
    "studio": {
        "background": "open/close in background, then action=wait with job_id",
        "paths": "saved: script files under studio/<place>/Files to compare with the saved version",
        "sha256": "saved with one path: expect this SHA-256 in place of the local file's",
        "version": "saved with paths or targets: version to read (default: latest)",
        "reconnect": "Only when separately requested with action=close. Rejoin Team Create after closed or verified "
                     "not_open. Check the close result and reconnected separately.",
        "targets": "saved only. Exact name segments from the root, class and one stored Bool property or typed "
                   "attribute per target. Float64 expects a safe integer. Rows use zero-based index. contained is "
                   "true, false or null (unverified).",
    },
    "seed_assets": {**ASSETS,
        "from_run": "Exact local asset_failure_run. Retry recoverable failures only. Omit ids. Rechecks the source, "
                    "selection and Studio access.",
        "run_id": "the ID a seed_assets call answered: read its report or cancel it",
        "cancel": "with run_id: stop that preparation",
        "file": "place file inside this workspace, relative to it or absolute",
        "source": "the version last saved to Roblox",
        "asset_auth": "Required: this or asset_account.",
    },
    "wait_synced": {
        "offline_wait": "seconds an offline sync may last before the call answers offline, within timeout (default "
                        "0: at once). Not used when the sync bridge is not running",
    },
}


def whole(name, description, fields):
    """The long text and fields of a tool, or the ones of its entry where nothing was cut."""
    said = FIELDS.get(name, {})
    return TEXTS.get(name, description), {
        field: {**schema, "description": said[field]} if field in said else schema for field, schema in fields.items()}

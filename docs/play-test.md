# Headless Play tests

The `play_test` MCP tool plays a place without Roblox Studio and can act as a player while it does: click buttons, hold prompts, fire remotes, type, wait for a condition. Minutes of play take seconds, because the run is stepped at 60 Hz as fast as the machine goes and the game's clocks follow the stepped time.

```json
{"steps": [{"click": "Reroll", "times": 10}], "watch": {"trait": "player:GetAttribute('Trait')"}}
```

Windows x64 [setup](setup.md#windows-tools) installs `play_test`. On other platforms, building from `tc/` requires access to the private kiustudio engine. After an update, refresh the Windows tools or rebuild with `cargo build --release --manifest-path tc/Cargo.toml`. An older binary that ignores a requested field is reported as such.

## Viewport captures

`capture` is an ordered step so the same process, document, simulated clock, assertions, timeout and cancellation cover the entire scenario. Each call owns a headless process. It creates no editor, window or control socket. It samples the current 3D viewport and paints PlayerGui into the same GPU composition before a single region readback. The simulation is paused through readback. A run without captures never creates a GPU device.

A game with a Shop button and a ShopPanel directly under PlayerGui can check the transition in one `play_test` call.

```json
{"source":"saved","steps":[{"capture":true},{"click":"Shop","on":"client","expect":"gui.ShopPanel.Visible"},{"capture":true}]}
```

For a Part or Model already in the file, this call frames it in Edit.

```json
{"file":"sample.rbxl","steps":[{"capture":{"focus":"Workspace.Map.Sign","padding":1.2}}]}
```

- Use `file` or `source: "saved"`. Both accept `local_scripts: true` in memory. Supply `place` for an overlay on a file. No `connect` is needed. Visual runs use one signed-out player and one device, local disposable stores and disabled in-game HTTP. Profiles and seeds are unavailable.
- A sequence consisting solely of focus or free-camera captures runs in Edit. `mode: "edit"` enforces that restriction. `mode: "play"` starts the game for runtime objects. A missing Edit target fails with the path. Use unique names under Workspace and slash separators for names containing dots.
- `{"capture":true}` uses the current player camera. The object form accepts `focus`, `yaw` and `pitch` in degrees, and `padding` (1 to 10, default 1.15). It fits all oriented part corners to the viewport. It leaves the scene intact, so choose another angle if something blocks the view. For a free view supply both `from` and `at` as [x,y,z]. These camera options affect only the image.
- The HUD is included during Play. Use `{"capture":{"hud":false}}`, `{"capture":{"region":[40,20,320,180]}}` or `{"capture":{"element":"ShopPanel.Buy"}}`. The element is a visible path suffix. The region gives left, top, width and height in viewport pixels before scaling. `device` sets the viewport (default 1280x720 for captures). `scale` multiplies output dimensions independently of desktop DPI (0.1 to 2, 16–4096 output pixels per axis). Use 0.5 for smaller review images.
- `{"click":[320,180]}` uses viewport coordinates. `{"click_3d":"Workspace.Map.Switch","expect":"workspace:GetAttribute('Enabled')"}` projects the center through the actual player camera, checks the first ray hit, sends pointer input and checks the hit again at input delivery. A hollow model may need a specific Part. Offscreen, blocked or UI-consumed clicks fail. Use `expect` on the action or a separate condition before taking a screenshot. A hit alone cannot prove the handler ran.
- The maximum is 100 captures. `visual.frames` counts rendered world frames, also reported after each Play step. `visual.captures` lists the PNG paths, dimensions, phase times in milliseconds and pending or missing assets. `failed_step` is one-based. Read the JSON at `log` for details including the selected binary, or use `report: "full"`. Images and reports stay under `.studio-workflow/captures/run-*`. The sibling asset cache is reused. Remove old run folders when done.
- Kiu renders the scene and game ScreenGuis. Roblox CoreGui, nested ViewportFrame worlds, audio and exact particle history are outside this check. Asset loading is bounded. Signed-out downloads can fail or still be pending, especially on a cold cache. Inspect `missing`, `ui_pending` and the log when fidelity matters.

## What a pass means

`ok: true` says the scenario you wrote went through: every step found its target and did its action, every `expect` and the `until` became true, the game kicked nobody and the run did not use up its real time. It does not say the game is right.

- A click that lands is a pass even when the button did nothing. Assert the result: `expect` on the step, `until` for the outcome of the run, `watch` for the values along the way.
- Errors the game logged do not fail a run. Read `errors` and `warnings`.
- A plain run, with only `seconds`, passes unless a player is kicked.
- What `not_covered` and `engine_gaps` name was not tested. Say so when you report a pass, and check those things in Studio.

## Which place it plays

| `source` | Place |
| --- | --- |
| `"live"` (default) | The live Team Create place. Needs `connect`. |
| `"saved"` | The version last saved to Roblox, downloaded with the Open Cloud key. No `connect`, and it works while Roblox Studio has the place open. |
| `"last"` | The copy the last live run exported. |

`file` plays a `.rbxl` instead, and does not go with `source`.

`local_scripts: true` plays the workspace's script files (`studio/<place>/Files`) over the scripts of that place, in memory. With `source: "saved"` this tests what you just edited before Roblox has saved it, and nobody's Studio session is touched. A file with no script in that version becomes a new script when its parent is there (class and run context come from the file name). Only scripts are covered: an instance or property changed since the save stays as that version has it. With `file`, give `place` too. The report's `local_scripts` has `changed`, `created`, `same`, `skipped` (with the reason) and `only_in_place` (scripts with no file, played as they are).

DataStores stay local in every case, HTTP is off unless `allow_http` is set, and the player's own settings are a new player's (Shift Lock off). `profile` names a local save that persists between runs, parallel runs are isolated, and `seed_from_real` copies a player's real save into a profile, read-only.

## Plain and scripted runs

With only `seconds` and an optional `probe`, the run plays that many seconds of game time at real speed and returns grouped errors, output and engine gaps. The time the place takes to start is not counted: `played_seconds` is the game time played and `real_seconds` what the run took. `stopped` appears when a place slow to start or to step used up the real time allowed (as long again as `seconds`, at least a minute) before playing them. In a plain run the `probe` starts with the run and its return ends it, so to look at the game later, wait inside the probe (`task.wait`).

Any of the fields below makes it a **scripted run**. The Play starts paused and is stepped at a fixed 60 Hz, and the game's clocks (`task.wait`, `task.delay`, `Heartbeat`, `time()`, `os.clock`, `os.time`, `tick`, `DateTime.now`, `Workspace:GetServerTimeNow`) follow the stepped time. The `probe` runs after the steps.

| Field | Meaning |
| --- | --- |
| `steps` | Actions in order, one per object. The run stops at the first that fails, unless that step is `optional`. |
| `watch` | `{"name": "Luau expression"}`, read along the run and reported as `from`, `to`, `changes` and, when it took a few values, `seen`. |
| `until` | Luau condition that ends the run after the steps. The run fails when it is not true within `seconds`. |
| `seconds` | Cap of game time: default 300 with `steps` or `until` (10 without), at most 3600. A plain run plays that much game time: default 10, at most 300. |
| `speed` | `"max"` (default) or game seconds per real second. `1` is real time. |
| `real_seconds` | Real-time budget of each run: default 45, at most 600. |
| `wait` | Seconds the call waits for the report: default 45, at most 600. A run that outlasts it goes on and the call answers `running` with a `run_id`. |
| `run_id`, `cancel` | `run_id` alone reads the report of a run started earlier in this session (`"last"` is the latest) and waits again. With `cancel: true` it stops that run. A call the client cancels ends its run. |
| `device` | The player's screen and input (below), or a list to play the scenario once per device. |
| `players` | How many players (`2`), or who they are with the first included (`["Builderman", 156, null]`). Each has its own client, character, PlayerGui and save. |
| `report` | `"short"` (default) or `"full"`. |
| `on` | Where Luau conditions and `run` execute: `"server"` (default) or `"client"`. |

## Steps

| Step | What it does |
| --- | --- |
| `{"click": "Reroll"}` | Presses a GUI object as the player does: the mouse (a finger on a touch device) goes down and up at its visible centre, and the engine's own hit test decides what it reaches. The target is a button's visible text, a name, or the end of a path (`ShopPanel.Buy`). It waits up to `timeout` for the target to be on screen and scrolls a ScrollingFrame to it. |
| `{"prompt": "Open"}` | Holds a ProximityPrompt (ActionText, ObjectText, its name, its parent's name or a path) until it triggers. The character is put within reach and the camera turned to it. A prompt that is disabled, out of reach, behind a wall or never shown fails with that reason. |
| `{"fire": "BuyItem", "args": [5, "sword"]}` | `FireServer` from the player's client, or `InvokeServer` for a RemoteFunction (the answer is the step's `value`). `args` is a JSON list or a Luau argument list (`"player, 5"`). |
| `{"key": "E", "hold": 0.5}` | A key by KeyCode name. `MouseButton1` to `MouseButton3` press at the middle of the screen. |
| `{"action": "Sprint", "hold": 1}` | A ContextActionService action (its first bound key is pressed) or a Bool InputAction (fired). When another action bound to the same key gets the press first, the step's `note` names it. |
| `{"text": "hello", "into": "NameBox"}` | Focuses the TextBox (name, path or placeholder), replaces its text and presses Enter. |
| `{"wait": 2}`, `{"wait": "<Luau>"}` | Game seconds, or until the condition is true (`timeout`, default 60 s). |
| `{"run": "<Luau>"}` | Runs code. What it returns is the step's `value`. |
| `{"layout": true}` | Audits the visible GUI now. `"layout": "ShopPanel"` audits one GUI. |

Step options: `times` and `every` (repeat, 0.5 s apart by default), `expect` (a Luau condition that must become true within `timeout`), `timeout` (5 s of game time by default), `on`, `optional`, and `wait` next to another action (what to wait for after it). A step waits for its target up to `timeout` before it fails, `optional` or not, so give a short `timeout` to a target that may not exist.

Luau in `wait`, `expect`, `watch`, `run` and `probe` sees `player`, `gui` (its PlayerGui) and `character`. With several players, `"as": 2` in a step makes the second one act, and Luau also sees `p1` to `pN`.

## Examples

A tower defence run to wave 5, on a persistent profile:

```json
{"profile": "td", "steps": [{"click": "Play"}, {"click": "Start Wave"}],
 "until": "workspace:GetAttribute('Wave') >= 5 or workspace:GetAttribute('GameOver')", "seconds": 1800,
 "watch": {"wave": "workspace:GetAttribute('Wave')", "hp": "workspace.Base.Health.Value"}}
```

The same scenario on two devices:

```json
{"device": ["phone", "pc"], "steps": [{"click": "Shop"}]}
```

A trade between two players:

```json
{"players": 2, "steps": [{"fire": "TradeRequest", "args": "p2"}, {"as": 2, "click": "Accept"},
 {"click": "Confirm"}, {"as": 2, "click": "Confirm"},
 {"wait": "p1.leaderstats.Gems.Value == 90 and p2.leaderstats.Gems.Value == 110", "timeout": 5}]}
```

Edits that are not saved yet, without touching anyone's Studio session:

```json
{"source": "saved", "local_scripts": true, "steps": [{"click": "Play", "expect": "player:GetAttribute('InMatch')"}]}
```

## The report

The short report has:

- `ok`, the scenario's verdict, and a one-line `summary`.
- Each step with `ok` and, when it failed, `why` and `similar`: the names that come close (the visible buttons, the remotes, the bound actions).
- What `watch` saw, and why the run `stopped`.
- `time`: `played` game seconds, `real` seconds and `speed_achieved`, the game seconds per real second the run really reached, loading included.
- The most frequent `errors` and `warnings` of the game, grouped, with script and line.
- The `engine_gaps` the game touched and `not_covered`.

`ok` is false when a step failed, `until` was not reached or the game kicked a player (`kicked` lists who and the message). Assets that did not load and web calls refused because HTTP is off are counted in `assets_failed` and `http_off` instead of among the errors. Text cut by the report says how many characters were left out. `report: "full"` adds the output, every problem group, the gaps table and the run's folders.

A request with a mistake (an unknown field, Luau that does not compile, a player that does not exist) is refused before anything plays, with the fix in the message.

## Devices and the layout audit

A device sets `Camera.ViewportSize`, the safe-area insets, `TouchEnabled`, `PreferredInput` and the screen orientation:

| `device` | Screen |
| --- | --- |
| `phone` | iPhone 14, landscape: 844x390, 750x390 between the notch insets, touch. `phone portrait` is 390x844 (390x763 inside the insets). `phone small` is 667x375 with no insets. |
| `tablet` | iPad: 1180x820, touch. |
| `pc`, `laptop` | 1920x1080 and 1366x768, mouse and keyboard. |
| `console` | 1920x1080, ten-foot interface, gamepad connected and preferred, no mouse or keyboard. |
| `1280x720` | Any size, with `portrait` or `touch` after it when needed. |

With a `device`, the run ends with a layout audit of what is on screen then (a `layout` step audits at that point instead). It lists GUI **cut** by the screen's edge, **text** that does not fit its object (`TextFits`), and buttons or texts that **overlap**, counting only what the player can see.

Text is measured with the fonts of the Roblox Studio installed on the machine. Without one the text checks are skipped and the report says so. Findings that repeat (the cells of a list) come once with a count, Roblox's own controls are left out, and images that run past the edge are only counted (`images_cut`). `layout_caution` names what the game read that the engine does not emulate, when a GUI sized from it may be laid out differently on Roblox.

## What a headless run does not cover

`not_covered` names what applies to a run, each topic once per MCP session (`report: "full"` repeats them):

- Without captures nothing is drawn. Sound and exact Roblox asset loading, animations and renderer behavior still need verification in Studio.
- Server and clients share one DataModel. What the client must not see or change, replication lag and network ownership are not checked.
- Roblox services stay local or absent: real DataStores, purchases, badges, teleports, chat filtering.
- Time is simulated in fixed 60 Hz frames. HTTP (with `allow_http`) still answers in real time, so use `speed: 1` for flows that wait on it. Code that spins on `os.clock()` for longer than one frame never finishes.
- A `prompt` step moves the character next to the prompt, so walking there is not tested. A `click` goes where the engine's hit test sends it, which follows Roblox's rules as far as they are known.
- The layout audit uses the engine's own layout and text measuring, not Roblox's renderer: confirm what it flags in Studio's device emulator. A console's gamepad buttons and GUI selection are not emulated, and clicks use the pointer.
- Extra players share the first player's camera, screen and device.
- APIs the engine does not implement are listed in `engine_gaps`. Code that depends on them may behave differently in Studio.

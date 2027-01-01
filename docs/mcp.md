# Agent tools

The skill describes how to work in a game folder. The MCP server exposes the file bridge, headless tests and a proxy to Roblox Studio's own MCP. For a playtest already running in Studio, [target that session](#target-a-running-studio).

## Claude Code plugin

```sh
studioworkflow claude-plugin --install
```

This writes a local marketplace (`~/.studio-workflow/claude-marketplace`) with the `studioworkflow` plugin: the skill, the `/studioworkflow:setup` command and an MCP server (`python -m studioworkflow.mcp`, standard library only). The server runs with this installation's Python and finds the game from the folder Claude Code was opened in, or from `STUDIOWORKFLOW_ROOT`. One installation serves every game on the computer.

- `--install` needs the `claude` command on PATH. Without the flag the command prints the two `claude plugin` commands to run yourself.
- `--config-dir DIR`, repeated, installs into several Claude Code configurations (`CLAUDE_CONFIG_DIR`).
- The plugin loads in place from the marketplace folder, and its version carries a digest of its contents. Run the command again after you update StudioWorkflow and every configuration is refreshed.
- On Windows, when StudioWorkflow is in a virtual environment, the generated `.mcp.json` names the Python that the environment was made from and sets `__PYVENV_LAUNCHER__`, so no launcher process stays beside the server. The packages are still those of the environment. Run the command again after you recreate the environment or remove that Python.
- Restart Claude Code afterwards. The tools and the skill load in any StudioWorkflow game folder.

To set up a game from Claude Code, open its folder and run `/studioworkflow:setup`. MCP `setup` calls `init --agent none`. It installs a Studio plugin, writes the workspace configuration and can add places. It does not install native tools, a project skill or an MCP client. Provide `startup: true` only for requested login startup. `team_create_observer: "ready"` indicates binary discovery only. For a trial with a temporary plugin destination, use [isolated setup](setup.md#isolated-setup) instead.

Opened in a [projects catalog](setup.md#several-games) folder, the server reaches every registered game. Use `project/alias` for `place`. Ordinary routing also accepts an unambiguous alias or project name. `pause_sync` takes a project name as all its places and refuses a blank alias. [Isolated Play](#route-isolated-play) has stricter rules. `status` without a place covers all projects. There `setup` registers a new game as a project. Outside a game folder or a catalog, the tools answer `workspace_missing` with the games found on this computer and [the command that links the folder](setup.md#work-from-another-folder) to one of them.

## Other MCP clients

Codex discovers the project skill in `.agents/skills/studioworkflow/SKILL.md`, with its `pages/` beside it, after `init --agent codex` or `--agent both`. Claude Code gets a local copy under `.claude` with `--agent claude` or `--agent both`. The skill supplies instructions. To enable tools, configure the MCP client once with the following stdio settings.

| Setting | Value |
| --- | --- |
| Command | Absolute path to the checkout's `.venv\Scripts\python.exe` on Windows or `.venv/bin/python` on macOS and Linux |
| Argument list | `["-m","studioworkflow.mcp"]`, or `["-m","studioworkflow.mcp","--tools","short"]` for [the short list](#the-short-list) |
| Environment | `STUDIOWORKFLOW_ROOT` set to the absolute game folder or projects catalog |

Pass paths as single values, including any spaces or Unicode. Include any approved binary overrides or local manifest settings in the server environment. Restart the client, inspect the tool list and call `status` with the intended `place`.

Clients prefix the tool names. The Claude Code plugin exposes `mcp__plugin_studioworkflow_studioworkflow__<tool>`, and a Synara connector `mcp__studioworkflow_connector__<tool>`. The server's instructions say so, so an agent calls the tools directly and does not register the server a second time.

## Tools

| Group | Tools |
| --- | --- |
| Session | `setup`, `update`, `status`, `studio` (open the right place, save, resolve_save, saved, close, wait) |
| Scripts | `search`, `read_script`, `read`, `place_diff`, `change`, `changes`, `apply`, `hold`, `wait_synced`, `finish`, `verify_sync`, `history`, `pause_sync`, `checkpoint` |
| Studio Output | `console`: Output from Edit and Play, only the new lines, repeats folded, a Play line once |
| Offline | `check_syntax` compiles every file like `loadstring`. `rbxl_query` runs tree, find, [scan](#scan-a-whole-file), get, export and [your own Luau](#run-a-script-over-a-file) inside a `.rbxl` or `.rbxm` file, with enums by name, and keeps the file decoded between calls. A place of hundreds of thousands of instances [opens in under a second](#large-files) |
| Roblox Studio's own MCP | `studio_tools` discovers the installed tools. `studio_call` invokes one by name. |
| Open Cloud | `cloud_luau`, `game_passes`, `developer_products`, `datastore`, `publish_message`, `badges`, `bans`, `experience`, `packages` |
| Instances, [whoever has the place](#instances-in-any-state) | `explorer`, `find_instances`, `get_instance`, `set_properties`, `create_instance`, `clone_instance`, `delete_instance`, `live_luau` |
| Team Create observer | `connect`, `disconnect`, `undo` |
| Headless Play and Edit captures | `play_test`, see [isolated replication](play-test.md#isolated-replication) and [viewport PNGs](play-test.md#viewport-captures) |
| Asset preparation | [`seed_assets`](recording.md#prepare-assets-without-play) checks supported references and prepares authorized content from a saved document without running scripts. Check the loaded versions for [script selection](recording.md#overlay-selected-scripts) and [MP4 recording](recording.md#record-at-60-fps) in `play_test`. |
| Texts of the tools | `help`: the [whole text](#short-texts-and-short-answers) and fields of a tool, or a page of the skill |

### Short texts and short answers

A client keeps every description, field and answer in context for the rest of the conversation, so both come short.

The list says what a tool does, its safety rules and what to send. `help` with `{"topic":"play_test"}` answers the whole text and the long description of each field, and `{"topic":"pages/save"}` a page of the skill. Without a topic it answers the index.

For a quick lookup send `{"topic":"play_test","compact":true}` or `{"topic":"play.run","compact":true}` to `help`. This lists the fields and choices, with a short example where available. A group topic lists actions. Omit `compact` to read the full field descriptions and usage limits.

These answers leave out what does not change the next call. `full: true` returns all of it, `mode: "full"` in `status`.

| Tool | Left out by default |
| --- | --- |
| `status` | `versions`, `supervisor`, `binaries`, `encoder` and `startup` while each is as it should be. `more` names the ones left out. A stale or missing binary, versions that differ, a required restart, a stopped supervisor, a missing encoder and an old launcher are always there. In a catalog, the same for each project |
| `verify_sync` | Empty lists (their counts stay), the notes when there is nothing to settle, and the groups of same-named siblings outside active code, which `ambiguous_by_category` counts |
| `explorer` | `children` when it is 0, and `path` when it is the parent's path plus `.name`. A path with an ordinal such as `Door~2` is always there |
| `studio_tools` | With `tool`: `title`, annotations that report nothing destructive, and enums of more than 40 names. Without it, each description after its first sentences |
| `developer_products`, `game_passes` | In `list`: description, universe, dates and flags that are off. `get`, `create` and `update` answer everything |

A program that reads these answers should send `full: true` or `mode: "full"` over MCP. The command line (`call`, `verify`) always prints everything.

### The short list

The table above names 46 tools, whose texts and fields fill a client's context before any work. Start the server with `--tools short`, or with `STUDIOWORKFLOW_TOOLS=short` in its environment, and it shows 13 instead: `status`, `read`, `edit`, `sync`, `instances`, `luau`, `play`, `studio`, `place_file`, `console`, `cloud`, `admin` and `help`. It is off by default, also in the Claude Code plugin, because [saved permission rules](#rules-to-redo-for-the-short-list) stop matching.

- Most take an `action`, and each action is one of the other 45 tools with the same fields, order and confirmations. `{"action":"wait","paths":[...]}` on `sync` is `wait_synced`. On `cloud` the action is the tool, a dot and its own action, as in `datastore.get`.
- The list shows the fields of every action together. One that the action called does not take, such as `save` on `wait`, is refused before anything runs, and the answer names the action that takes it.
- `help` without a topic lists every action with its longer name. `topic: "play.run"` or `topic: "play_test"` returns the full text and fields, and `topic: "pages/save"` a page of the skill.
- `tools/call` accepts both sets of names in either mode. A server started without the option lists the 46 names. All names from 1.8.7 still work. Both ask for the same confirmations.

#### Rules to redo for the short list

A client matches permission rules, "always allow" answers and hooks by tool name. A `deny` rule or a hook that names `delete_instance` does nothing once the client calls `instances`, and no message says so. Before you turn the list on, move each rule from the names on the right to the one on the left:

| Short tool | Rules saved for |
| --- | --- |
| `read` | `read`, `read_script`, `search`, `changes`, `place_diff`, `history`, `check_syntax` |
| `edit` | `change`, `hold`, `apply`, `pause_sync`, `checkpoint` |
| `sync` | `wait_synced`, `finish`, `verify_sync`, `connect`, `disconnect` |
| `instances` | `explorer`, `get_instance`, `find_instances`, `set_properties`, `create_instance`, `clone_instance`, `delete_instance`, `undo` |
| `luau` | `live_luau`, `cloud_luau` |
| `play` | `play_test`, `seed_assets` |
| `studio` | `studio`, `studio_tools`, `studio_call` |
| `place_file` | `rbxl_query` |
| `cloud` | `experience`, `datastore`, `game_passes`, `developer_products`, `badges`, `bans`, `packages`, `publish_message` |
| `admin` | `setup`, `update` |

`status` and `console` keep their names. A rule by name covers every action of a short tool. Allowing `instances` includes `clone` and `delete`. Allowing `cloud` includes its writes. To tell them apart, use a hook that reads `action` in the arguments, or keep the longer names. In Claude Code the plugin's names start with `mcp__plugin_studioworkflow_studioworkflow__`. Set `STUDIOWORKFLOW_TOOLS=short` in the environment it starts from to turn the list on.

The offline tools need binaries from `tools/`. The Team Create observer and headless `play_test` need binaries from `tc/`. [Selection and compatibility](#binaries) apply independently to each tool. The Studio proxy uses [Studio's launcher](studio.md#studiomcp-discovery).

Use JSON booleans. A string or number cannot authorize an action. Require explicit permission for the exact target and action even when a tool has no confirmation switch. For `experience` publishing or server restarts and `packages` publishing, omit `confirm` for a preview. Review the result before ever passing `confirm: true`. Every other Open Cloud write refuses without it, and the refusal shows what the call would send: `cloud_luau` with a script, `create` and `update` of `game_passes`, `developer_products` and `badges`, and the writes of `datastore`, `bans`, `publish_message` and `experience`. Nothing is sent by then. Treat `cloud_luau` as live execution. A tool that changes something refuses a field it does not take before it does anything: correct the name instead of dropping the field. `read_only: true` belongs to `live_luau`, so `cloud_luau` with it runs nothing.

A permission to open Studio, connect, save, start a Play or resume sync lasts for the task and the place that it was given for, also for the agents that share the task. Ask each time for the exact target before you clone, delete, overwrite with `force`, publish, restart servers, ban, message, change player data, prices, passes or badges, run cloud code, spend Robux, take over, close Studio or stop a Play. The approval of one deletion is not the approval of the next one.

## CLI and MCP coverage

Check `studioworkflow --version`, `studioworkflow --help` and the relevant subcommand's `--help` in the launcher's environment. Check MCP `tools/list` on the connection actually in use, including deferred tools. Tool counts and installed versions cannot establish field support. For Studio commands, check `studio_tools` and the selected window's state separately.

Use the contract the connector actually exposes. Keep jobs and sessions intact. A missing field never authorizes updating, restarting or changing connectors.

| Missing capability | Safe alternative |
| --- | --- |
| `status.mode` | Use `status` with the intended `place`. Treat missing version or lifecycle evidence as unknown. |
| `read` or batch `paths` | Inspect `read_script`. When it accepts only one file, use `path`, `start` and `lines` for each needed range. |
| `place_diff` | Review `changes`, `verify_sync` and per-path `history`. These cannot recover a missing event cursor. |
| `change` | [Hold the base, edit and check each file before delivery](workflow.md#edit-with-studio-closed). |
| `studio` background jobs or action `wait` | Only use separately authorized synchronous operations. Inspect status after interruption. Never replay a job to obtain its result. |

| Operation | CLI | StudioWorkflow MCP |
| --- | --- | --- |
| [Health](#health-and-recovery) | `status --mode health` | `status` with `{"mode":"health"}`. Default MCP mode is `full`. |
| [Batch reads and script events](workflow.md#read-several-scripts) | `read --batch -`, `place-diff [--since N]` | `read` or `read_script` with `paths`, `place_diff` with the previous `cursor` as `since`. |
| [Last call of a task](#finish-a-task-in-one-call) | `finish --path FILE [--save --confirm]` | `finish` with every changed file in `paths`. |
| [Guarded replacements](workflow.md#change-scripts) | `change --json -` | `change` with `edits`. Syntax is mandatory. Sync defaults on. Saving requires approval and `save: true, confirm: true`. |
| [Render-free Play](play-test.md#check-a-local-file) | `play-test --file sample.rbxl --mode check --report verdict` | `play_test` with explicit `file`, `mode: "check"` and optional `report: "verdict"`. |
| Separate headless Play | `play-test --file sample.rbxl`, `play-test --source saved --place demo` or `play-test --source live --place demo` | `play_test` with `file` or `source` and `place`. Supply the source explicitly to avoid default live access. |
| Offline Play preflight | `play-test --file sample.rbxl --validate-only` | Add `validate_only: true` to a [new Play request](#play-request-options) to check it without launching. |
| Prepare authorized assets only | `seed-assets --file sample.rbxl --asset-auth studio` (alias `seed_assets`) | `seed_assets` with `file` and `asset_auth: "studio"`, where advertised. Keep permission explicit. [Supported sources and scope](recording.md#prepare-assets-without-play). |
| Optional access and player | `--asset-auth studio` (alias `--asset-account studio`), `--user` for Play | `asset_auth` (alias `asset_account`), `user` for Play. Conflicting access options are rejected. |
| Script selection | `--place demo` and repeated `--script PATH` for Play | `place` with a `local_scripts` array. Check the applied paths. |
| Scripted recording | `--mode play --device 1280x720` with a JSON array for `--steps` | `mode`, `device`, `steps` including a [capture](recording.md#record-at-60-fps) on a compatible host and binary. |
| Budget and result | `--seconds`, `--real-seconds`, `--report short`, `--report verdict` or `--report full`. The CLI waits for completion. | `seconds`, `real_seconds`, `report`. Poll and cancel by [run ID](#reading-or-cancelling-play). |
| Scripted diagnostics | `play-test` with `--watch` (JSON object), `--probe`, `--probe-target`, `--perf` or `--strict-apis` | `play_test` with `watch`, `probe`, `probe_target`, `perf` or `strict_apis`. Check supported combinations. |
| Isolated replication | `play-test --file sample.rbxl` with `--replication` and `--steps` as separate JSON arguments | [Isolated request](play-test.md#isolated-replication) with `file`, `replication` and `steps`. Keep capture and asset access separate. |
| Live Luau | `live-luau` (alias `live_luau`) takes `--code` or `--stdin` and `--backend auto`, `observer` or `studio`. | `live_luau` uses the observer or Studio MCP. Only the observer supports a scratch copy with `read_only: true` or CLI `--read-only`. |
| DataModel | `call instances` with one JSON argument | [Structured reads and edits](#instances-in-any-state) with optional `backend`. |
| Plugin receipts | `operation ID` or `history --instances --place demo --limit 10` | `history` with `operation` or `instances: true` and optional `before` and `limit`. |
| Request a version | `studio-save --place demo` | `studio` action `save` on the eligible current Edit session. The [Team Create route](studio.md#save-through-team-create) requires a compatible observer and host, 1.6.1 or later. |
| Saved script content | [`studio-saved --path PATH --version N`](workflow.md#verify-a-saved-script) | `studio` action `saved` with `paths` and `version` compares hashes. Omit both for timing only. |
| Resolve a conflict | `rebase --place demo --path PATH` | `hold` with `action: "rebase"`. [Review both versions first](workflow.md#resolve-a-conflict). |

The Play CLI takes an explicit local file, saved version or live export. MCP also offers the last export. Keep `live-luau` separate from headless Play. A live mutation requires approval for the exact action and `--confirm` or literal `confirm: true`. Never open another connection to fill a gap. Use [recovery reads](workflow.md#recover-without-interrupting-other-sessions) when the session is uncertain.

### Inspect an asset reference

For a MeshPart in a trusted file, ask `rbxl_query` for `{"file":"sample.rbxl","action":"get","path":"Workspace.Marker","properties":["MeshId","TextureID"]}`. The equivalent CLI reads the file relative to the **current directory**. MCP uses the workspace root. Choose the same copy for both.

```sh
studioworkflow rbxl --file sample.rbxl --action get --path Workspace.Marker --property MeshId --property TextureID
```

A path that names nothing is answered with the close names under its last known parent, or with what is there. A file that does not exist is answered with the close or newest place files of its folder. `export` creates the folder of `out` inside the game folder.

`explorer`, `get_instance`, `find_instances` and `rbxl_query` also take the path of a script file, `ReplicatedStorage/Shared/Config.luau`. An instance edit refuses that form and answers with the instance path, because a folder beside the script can have the same name.

Check `ambiguous`, `missing`, `stored_as` and `truncated`. This reads saved properties only. An ID in a file cannot establish ownership, permission, live state or correct rendering. To check supported static references with permission, inspect the preparation report for that file. `seed_assets` requires a saved document. Use [`ids` or `from_run`](recording.md#retry-a-subset) to narrow the current authorized selection. `from_run` selects only eligible transient failures from an intact local record. Positive asset IDs are limited to 2⁶³ − 1. Check `asset_scope` for partial coverage and `asset_failures_reset` for the number of cleared public failures. Studio requests reauthorize and clear none.

### Read one file several times

The MCP server keeps its last reader open. To reuse a reader from the command line, put an array of queries in `plan.json` and run `studioworkflow rbxl-batch --file sample.rbxl plan.json`. Use `-` in place of the plan filename to read JSON from standard input.

```json
[
  {"action":"find","class":"MeshPart","limit":5},
  {"action":"scan","under":"Workspace","group_by":"class"},
  {"action":"run","code":"return #place:GetDescendants()"}
]
```

The plan takes 1 to 64 requests in order, up to 1 MiB of JSON. Each takes the fields of one `tree` (default), `find`, `scan`, `get` or `run` request. Only the command sets the input file. Export is unavailable. The batch limits `depth` and `limit` to 1 through 1,000. File and script paths resolve from the current directory. Use a trusted plan and a stable copy of the place. Each script runs in its own Luau state. Changes detected in the input file stop the batch, but the reader does not lock the file or make a snapshot. Older binaries without server support can open it again for each request.

Read `results` in input order. Invalid plan structure stops before the first read. A reader error or a combined result size over 8 MiB of compact ASCII JSON stops at the first failing request. The CLI exits with status 1 and returns `ok: false`, the one-based `failed` index, the error and the preceding results. A successful batch can still contain a truncated page. Check each result.

### Scan a whole file

`scan` reads every instance once and answers what `tree` and `find` cannot: which instances use an asset, what a property is set to across a map, which scripts mention a word, how many instances each folder holds. `rbxl_query` keeps the file open, so each question after the first costs only the pass.

```json
{"file":"sample.rbxl","action":"scan","pattern":"rbxassetid://(\\d+)","group_by":"match"}
{"file":"sample.rbxl","action":"scan","class":"BasePart","under":"Workspace.Map","properties":["Material"],"group_by":"value"}
{"file":"sample.rbxl","action":"scan","class":"LuaSourceContainer","properties":["Source"],"pattern":"(?i)datastore"}
{"file":"sample.rbxl","action":"scan","under":"ServerStorage","group_by":"parent"}
```

```sh
studioworkflow rbxl --file sample.rbxl --action scan --class Sound --property SoundId --property Volume
```

| Field | Meaning |
| --- | --- |
| `under`, `class`, `name` | Which instances to read: below this path, of this class or a subclass, with this text in the name in any case. For one exact class match `ClassName` with `^Script$` |
| `properties` | What to read. `Name`, `ClassName`, `Source`, `Tags`, `Attributes` (each as `Name=value`) and `Attributes.<name>` count as properties. Left out, a `pattern` is tried on every stored text, font family and 64-bit number (`HumanoidDescription.Shirt`), except the properties the answer lists in `not_read` |
| `pattern` | A regular expression on the value as text. Values that are not text are written as `get` shows them, such as `Enum.Material.Neon`, `true` or `[4.0,1.0,2.0]`. `(?i)` ignores case. Look-around and back-references are not supported |
| `group_by` | Counts in place of instances. `value` and `match` count values and hits, `match` by the first capture group. `class` and `parent` count instances, `parent` by the name of the child of `under` they are in, itself included. Children with the same name share a row |
| `limit`, `context` | Rows in the answer (50, up to 1,000) and characters around each hit in `Source` or a long text (60, up to 500) |

- Each class answers with the name it stores. `MeshId` reads `MeshContent` and `SoundId` reads `AudioContent`. `stored_as` lists these names, and `missing` the properties that no scanned instance stores.
- `total` and `total_groups` count the whole pass. `truncated` says that rows were left out, by `limit` or because rows stop at about 40,000 bytes. Narrow `under` or group instead of raising the limit.
- Before you call an asset unused, scan again with `"properties":["Source","Attributes"]`. A `pattern` alone does not read them.
- When nothing matches, `note` gives the reason: no such class, no such property or no such text.
- A text over 200 characters comes as `chars`, `hits` and up to five `excerpts` with their line. Read the rest with `get`.

A scan never writes. For geometry, comparisons between properties or anything else that needs a loop, [run a script](#run-a-script-over-a-file).

### Run a script over a file

`run` executes a Luau script on a place or model file and returns what it printed and what it returned. The file is the one that `rbxl_query` already holds open, so the second question does not open it again. The script only reads.

```json
{"file":"sample.rbxl","action":"run","code":"return #place:Query{class=\"MeshPart\", under=\"Workspace.Map\"}"}
{"file":"sample.rbxl","action":"run","script":"tools/doors.luau","args":["Door"],"timeout":40}
```

```sh
studioworkflow rbxl --file sample.rbxl --run doors.luau --arg Door
studioworkflow rbxl --file sample.rbxl --code 'for _, one in place:GetChildren() do print(one.Name) end'
```

`--run -` reads the script from standard input. `--with FILE` (`files` in the tool) names a module or text file that the script may use, and `--memory` raises its limit for one call.

| In the script | Meaning |
| --- | --- |
| `place`, `game`, `workspace` | The open file. In a model file `place:GetChildren()` has its top instances, whose `Parent` is `nil` |
| Instances | `GetChildren`, `GetDescendants`, `FindFirstChild` (also recursive) and the other `FindFirst…`, `IsA`, `IsDescendantOf`, `GetFullName`, `GetAttribute(s)`, `GetTags`, `HasTag`, `GetPivot`, `GetService`, `Name`, `ClassName`, `Parent` and every property the file stores, by its old or its new name (`MeshId`, `MeshContent`). `Position`, `Orientation` and `ClockTime` are worked out from what is stored. Two values for one instance are equal and work as a table key |
| `place:Query{class=, name=, tag=, under=}` | A list without a loop in Luau. `class` includes subclasses, `name` is part of the name in any case, `under` is a path or an instance. Any instance has it |
| `one:Read("Text")` | The property, or `nil` when the class has none by that name. Over a whole place it takes a sixth of the time of a `pcall` that fails |
| `one:StoredProperties()` | The names that the file stores for it |
| Data types | `Vector3`, `Vector2`, `CFrame`, `Color3`, `UDim2`, `NumberRange`, `Enum` and the rest, with their usual operations |
| `require` | `@lune/roblox`, `fs`, `process`, `serde` (JSON), `stdio` and `task`, so a script that calls `deserializePlace(fs.readFile(process.args[1]))` runs unchanged: it receives the open file. `args` are `process.args` from the second one on. A module or text file of your own works when `files` names it: `require("./doors")` takes the one next to the script, or else the only one in `files` that ends that way, and `fs.readFile("data.json")` gives its text |

| In the answer | Meaning |
| --- | --- |
| `output`, `output_chars`, `truncated`, `next_offset` | What the script printed, up to `max_chars` (16,000), and its whole size. For more, repeat with `offset` set to `next_offset`. The script runs again |
| `returned` | What it returned, as JSON. An instance becomes its path and an enum its name. Several values become a list. Over `max_chars` it comes as the start of that JSON, as text, with its whole size in `returned_chars`, and `offset` does not page it |
| `exit_code` | Only when the script called `process.exit` with a number other than 0 |
| `seconds`, `instances` | Time in the script, without opening the file, and the size of the file |
| `peak_mb` | The most memory that the script held, only when it passed half of its limit |
| `stopped` | Only with an error. `reason` is `memory`, `time`, `output` (too large as JSON) or `error` (in the script or a file). `phase` is `open` (the place), `load` (the script and its modules), `run` or `write` (the returned value). `seconds` has the time in each phase, and `peak_mb` stands beside `limit_mb` |
| `missing` | Files that the script asked for and `files` does not have, when the script caught that error itself |

- A script stops after `timeout` seconds (20, up to 50) or when it holds more than `memory` MB (256, up to 1024). What it no longer uses does not count. A higher limit is refused when the computer does not have that much free. A returned value stops at 256 MB as JSON whatever the limit. An error names its line, `script:3: …`, and is followed by what was printed before it.
- `files` takes up to 64 text files. All that cannot be opened are named together, before the script runs. A `require` or `readFile` of a file that is not there names everything else that the script and its modules ask for by a literal name and do not have, so one more call is enough.
- `Destroy`, `Parent =`, `SetAttribute`, `Instance.new`, `serializePlace` and `writeFile` are errors: use `lune run` to change a copy. So are the network, other processes and a second place or model file: run once per file, and pass what one call returned to the next in `args` or `files`.
- `TweenInfo`, `Random`, `RaycastParams`, `script`, `tick` and other globals of the engine are `nil`, and the error says so. Check that part of a module with [`play_test`](play-test.md).
- `GetDescendants` goes depth first, as in Roblox. Lune goes level by level, so the same list can come in another order.

### Read long text and attributes

Use `rbxl_query` with `action: "get"` on one unchanged copy. Relative files resolve from the MCP workspace. Request `Source` explicitly to read its text. A script can report `source_length` even when its source is omitted.

```json
{"file":"sample.rbxl","action":"get","path":"ReplicatedStorage.Inventory","properties":["Source"],"offset":0,"max_chars":2000}
```

Typed attribute decoding is optional. Select the attribute properties and set `decode_attributes` to `true`.

```json
{"file":"sample.rbxl","action":"get","path":"Workspace.Marker","properties":["Attributes","AttributesSerialize"],"offset":0,"decode_attributes":true}
```

For the equivalent CLI reads, run these commands from the folder containing the file.

```sh
studioworkflow rbxl --file sample.rbxl --action get --path ReplicatedStorage.Inventory --property Source --offset 0 --max-chars 2000
studioworkflow rbxl --file sample.rbxl --action get --path Workspace.Marker --property Attributes --property AttributesSerialize --decode-attributes --offset 0
```

- `offset` (`--offset`) starts at zero and accepts integers up to 2,147,483,647. `max_chars` (`--max-chars`) allows 1–16,000 per text value, default 2,000. Both count Unicode scalar values. A page of two characters from `A🧭é` returns `A🧭` at offset 0 and `é` at offset 2.
- Pass the **top-level** `next_offset` as `offset` until null, keeping the file, path, selection and decoding unchanged. This cursor covers both properties and attribute strings. Keep it separate from Play's `report_offset` and `read_script`'s `next_line`.
- Join each value separately. For `properties.Source` check `pages.Source.offset`, `returned_chars`, `total_chars` and `next_offset`. For strings in attributes check `attribute_pages` and `attribute_next_offset`. One set can finish first. A clipped prefix cannot establish equality.
- Inspect the returned property name, `attribute_status` and each decoded entry's `type`, `value` or `error`. `partial`, `limit_exceeded` and `invalid_or_unsupported` leave values unresolved. Distinguish `missing` from `not_selected`. Keep source and values private.

An explicit page request (even `offset: 0`) requires valid paging metadata. Decoding requires an attribute status. If the reader ignores either request, check the [effective binary](#binaries) and update it. MCP refuses an entire page over 60,000 JSON characters. Retry the read at the same offset with a smaller `max_chars`, or read fewer properties in separate sequences.

### Large files

A `.rbxl` or `.rbxm` stays compressed in memory. Opening it reads the tree and the names, and a question decodes only the properties that it needs. The first answer about a place of 460,000 instances (22.8 MB) takes about 0.2 seconds and 60 MB of memory, and a `pattern` alone over all of its text half a second and 80 MB.

- An `.rbxlx` or `.rbxmx` is decoded whole, and so is a binary file with instances outside its tree. Ask a large place in its binary form.
- A file that is cut short, or that claims sizes it cannot hold, answers `cannot decode binary place or model` and the reason. When only the bytes of one property are damaged, the questions that do not read it are answered.
- The limits are 1 GB for the file, 512 MB for one block of it, unpacked, and 512 MB for all the blocks of the tree and the names.

## Health and recovery

Where supported use `status` with `{"mode":"health","place":"demo"}` on the connector doing the work. A separate CLI process only knows its own loaded code and jobs. Look at `next` and these fields when present.

| Field | What to check |
| --- | --- |
| `workspace` | Check `root_name` and `root_id` to distinguish folders with the same name. With a Place ID pinned, check `expected_place_id`, `expected_alias` and `guard`. |
| `versions`, `warnings` | When this server, the bridge, the Studio plugin or the copy that set the game up differ, `warnings` names each version and the exact command that [brings them together](setup.md#one-version-everywhere). Compare `loaded`, `installed`, `bridge` and the loaded, disk and bridge fingerprints. On `restart_required: true`, collect reports and coordinate an approved restart of the intended connector. `status` without `mode` shows `versions` only when they differ or a restart is needed. Older connectors can lack this field. |
| `bridge`, `supervisor` | Check reachability, port, latency and the last supervisor heartbeat. A recent heartbeat alone cannot prove delivery. Use [bridge recovery](setup.md#login-and-bridge-recovery) if offline. |
| `places[alias]` | Check the [Edit owner for this place](studio.md#work-alongside-the-owner) even with Studio running. Read `sync`, `plugin`, `observer`, `lifecycle` and any `auto_reconnect` state. Check `lifecycle.code` before waiting. With `lifecycle_invalid` or `lifecycle_unavailable`, `active` and `pending` do not establish that an operation is running. Preserve the session and record. Inspect Studio and the saved version read-only. Do not retry, delete the record, close Studio or reconnect. A missing or cached `studio` summary cannot authorize a write. |
| `places[alias].edit_refusal` | Present while no editor can be used for this place. `code` and `reason` name the proof that is missing, such as `observer_process_running`, `pending_operation` or `play`. `next` is the one step that follows. `connect`, `change`, `studio` and the instance writes refuse with the same code and wording. With `observer_exited` the exit is proven, so `connect` goes on to its other checks. With `observer_record_damaged`, [recover the record](setup.md#recover-a-stopped-legacy-observer) first. `works` and `blocked` list what can go on meanwhile and what waits. It is also there while outbound sync is paused (`outbound_paused`). |
| `places[alias].routes` | Check `authority` and `operations` for this place. The short response keeps `read`, `write`, `clone`, `runtime_read` and `sync`. Use `mode: "health"` or `"full"` for `backends`, additional operations and verification steps. A `check_session` or `check_copy` candidate still needs evidence. `instance_api` retains its observer-only meaning. |
| `places[alias].edit_refusal.studio_check` | What the observer saw of the open Studios when a join was refused or waits. `by` is `plugin`, `processes` or `timeout`, and `seconds_ago` its age. Each entry of `studios` has the `pid`, its `age_seconds`, and what `matched`: `place`, `universe`, `nothing` (shown to be elsewhere, so it does not block) or `unknown`. `from` says where: `own_log`, `launch` or `possible_log`, a log that may belong to another Studio. `showing` is what its own log says it has now. `plugin` has the state, the version and the age of the last call of the Studio plugin. Titles, paths and other places are never named. An observer before 1.8.7 does not tell any of it. |
| `places[alias].edit_session` | The editor that has the place now, such as `studio-1a2b3c4d5e6f`. Pass it in `expect` of an [instance edit](#several-instances-in-one-call) that must not go anywhere else. |
| `places[alias].lifecycle.unconfirmed_receipt` | With a readable, valid record, true means a save receipt is missing. Preserve the session. This blocks `close` and `close_place` even with `script_edits: "saved"`. [Inspect the version](#save-or-inspect-a-cloud-version) by reading only. Edits of the place wait too. [`resolve_save`](studio.md#save-through-team-create) settles it, also for a save asked through Studio. An absent flag alone cannot authorize closure. |
| `studio_mcp`, `key` | Launcher discovery and key configuration only. Scopes can be absent or cached for up to five minutes. Check live permissions separately. |
| `play` | Check `running`, `preparing`, `limit` and available pool counts. Idle guest processes may still hold an executable open. |

To pin a connector to one place, set `STUDIOWORKFLOW_EXPECT_PLACE_ID` to its positive decimal Place ID in the server environment. Guarded calls such as `connect`, `change` and `studio` require a matching configured alias and unchanged configuration. Specify `place` when the workspace has several aliases. If `workspace.guard` differs from `matched`, check the route, configuration and launcher before proceeding. Health reads, `play_test` and `seed_assets` remain available across routes. Verify their targets separately.

Use full MCP `status` for binary paths, detailed sync issues and `held`, the files that a hold keeps here with its age. A hold on any file refuses a Team Create save, also when the file equals the place. After a connector upgrade verify the loaded schemas. A new wheel on disk does not update a running process.

The stdio proxy can replace a failed local worker and retry selected reads once, including status, batch reads and saved-version inspection. Writes, Play launches and Studio transitions are never replayed automatically. A lost worker can lose job handles and unread reports. This recovery requires the client connection to the proxy to remain open.

The proxy ends a worker that received no tool call in its first two minutes, so a chat that only listed the tools holds about 25 MB less. The next tool call or listing starts a worker again, with the code now on disk. If that is another release, `versions.restart_required` is `true`, because the client still has the tools of the old one. The price is one Python start: the first tool call after that rest waits about 0.3 seconds, and up to 2 seconds on a busy PC. After its first tool call a worker stays until the session ends.

An Open Cloud read without an answer is asked again inside the same time limit, with 6 seconds for each connection. A write is sent once and keeps the whole limit. After a lost connection, a redirect, a 408, an answer of 500 or more or one that is not JSON, the refusal has code `delivery_unknown` and says that the change may have been made: read it back before sending it again. This covers the publish of a place or a package and a server restart too. A package that Roblox took is named by its operation. Only a rate limit (429), which turns a request away before it does anything, is waited out.

On errors inspect `code`, `phase`, `message`, `action` and any `retryable` or `retry_safe` fields, including JSON-RPC error data. On `session_busy` reduce concurrent calls. On `session_lost` check health, history, current source and saved content before doing more work. A suggested action never grants permission to repeat a write.

### Calls that run together

Send independent calls at once. Replies carry the request ID and can arrive in any order.

| Calls | Order |
| --- | --- |
| Local reads (`status`, `read`, `search`, `changes`, `history`, `console` and others) | Wait only for `setup` or `update` |
| Edits to one place | One at a time, in the order sent. Other places and games do not wait |
| `studio_tools`, `studio_call` | One at a time per game, since each game has one StudioMCP connection. An instance read can wait up to 10 seconds for that connection. Only an automatic, unpinned Edit read can fall back to a saved copy |
| `studio` open, save and close, `finish` with `save`, `live_luau` that writes, `checkpoint` | Also after a `wait_synced` already running for that place |
| `setup`, `update` | Alone: `setup` in the whole server, `update` in its project. No later request is read until `setup` ends |

A read sent beside a write may answer first. To read the result of a write, wait for its reply. Cancelling a call that is still in line removes it and nothing is sent. A `studio_call` compares two window lists before acting: memory and other readings may differ, but another ID, place, process, name or Play state still refuses it with `Studio session changed`.

## Instances in any state

`explorer`, `get_instance` and `find_instances` take the same call whether the place is in the observer, open in Studio or closed. Each answer starts with `source` and `age_seconds`.

| `source` | Who answered | `age_seconds` |
| --- | --- | --- |
| `observer` | The Team Create observer of this place | 0 |
| `plugin` | A complete Edit inventory with instance access through the Studio plugin | 0 |
| `studio` | A verified Studio MCP window and the requested DataModel | 0 |
| `saved_version` | The newest version saved to Roblox, with its `version`. It is downloaded with the Open Cloud key when it is not here yet | Seconds since that version was saved |
| `last_export` | The last copy that a Play of the live place left in `.studio-workflow/play/` | Seconds since that copy was made |

The optional `backend` is `auto`, `plugin`, `observer`, `studio` (Studio MCP) or `saved`. An explicit selection disables switching. In Edit, `auto` prefers the active editor. The updated plugin can answer without Studio MCP. Only an unavailable transport can lead to another read source. Access denials and instance errors are final.

For a running Play, send `{"place":"demo","target":"Server","studio_id":"WINDOW","path":"Workspace.Door","properties":["Anchored"]}` to `get_instance`. Supply the ID from `list_roblox_studios`. The same fields `target` and `studio_id` work on `explorer` and `find_instances`. `Server` and `Client` require a unique advertised runtime target through Studio MCP. A pinned window or runtime read never switches to another editor or a saved version. Without `target` the request means Edit. A live or joining observer can block `execute_luau`, including during `waiting_studio`. Window discovery can still work when `routes.backends.studio` says `observer_in_use`. See [dispatch and verification](backends.md).

A transport failure can leave a read without an answer. An observer that is busy and says that it started nothing is asked again for up to 6 seconds first, and one that took a read gets 15 seconds. An answer such as "has no child named" is final. `live` says why no editor answered and `not_latest` why Roblox could not be asked for a newer version. A null `age_seconds` means that nothing on this computer says when that copy was saved.

A saved copy misses every later edit, and `note` says so when this server sent one after it: an old value there does not mean that the edit was lost. In it a class matches its exact name, except for common bases such as `BasePart`, `GuiObject` and `LuaSourceContainer`, and `Door~2` cannot be told from its same-named siblings, so that path is refused. Use [`rbxl_query`](#inspect-an-asset-reference) for a file you choose.

`set_properties`, `create_instance`, [`clone_instance`](#clone-an-instance) and `delete_instance` select one live editor before delivery. They accept `backend` except `saved`. For `live_luau` use `auto`, `observer` or `studio`. The plugin accepts only the built-in operations. `source` identifies the route.

- `set_properties` accepts `if_properties` for one Studio edit. Use a nonempty map of expected values as returned by `get_instance`. For example, `{"path":"Workspace.Door","if_properties":{"Anchored":false},"properties":{"Anchored":true}}`. A mismatch refuses the edit. Conditions reject nulls at any depth, numbers outside the open interval (−2⁵³, 2⁵³), script source and identity. Batches and the observer cannot compare conditions. This compares the displayed values, including numeric rounding. It cannot distinguish replaced instances with identical values.
- A plugin response can include `instance_request_id`. Check `history(operation=ID)` or `history(instances=true, place=ALIAS, limit=10)` with the previous page's `next_before` as `before`. Page size is 1–100, default 20. A compact receipt records the local outcome without the arguments or reply. On `instance_unsettled`, wait for the earlier request and inspect the live instance. Never switch transports to repeat an uncertain write.

- A write stays with the selected editor. For some operations a busy observer can explicitly confirm that no edit started. Only then can the host retry for up to 6 seconds. The observer clone request runs once.
- `expect` takes `observer`, `studio`, or the `edit_session` that `status` shows, which also pins the session. `expect: "studio"` includes either Studio transport. With another editor or session the call is refused with code `editor_differs` before anything is sent, and it never goes to the other route. If the editor changes while the call waits, the code is `edit_owner_changed`.
- With no answer the call fails with code `delivery_unknown`. All, part or none of the edit may be there. Read the instance back first.
- `delivery.status` is the result of an edit through the observer. `sent`: the whole edit left. `partial`: a part did not, and `warnings`, `not_replicated` or `unverified_properties` name it. `failed`: nothing changed. `session_ended`: the session ended during the edit, so what the place kept is unknown. `ok` stays false and `server_confirmed` false after any change, also with `sent`, because Team Create acknowledges no instance change. Read the instance back before relying on it.
- `unconfirmed` there means that the edit is in the observer's copy and was still leaving this computer when the call was answered. It goes on by itself: do not repeat it. An older observer does not tell this apart from `sent`.
- `delivery.batches[0]` tells the stages of an observer's edit apart:

| Field | Meaning |
|---|---|
| `queued`, `left` | Changes that entered the outgoing queue, and how many of them left it. `left` is not a receipt |
| `removed` | Deletions among them. One deletion takes the whole tree under it |
| `omitted`, `first_error` | How many changes never went, and the first one: `target`, `property` and `reason` |
| `not_left` | Up to 8 changes that were still here, for example the attributes that a cut left behind |
| `sources_confirmed`, `sources_unattempted` | Scripts whose text the server sent back, and those that were not tried |
| `run_ms`, `send_ms` | Time in the observer's copy, and time until the queue took it |

- `server_confirmed` and `save_confirmed` stay false: only another session shows what the server kept, and only a receipt shows a save. `delivery.end_reason` says [why the session ended](#session-ends-and-a-settled-copy) during the edit.
- The observer checks every attribute of an edit first and then sends each one that changed alone, removals included. An older observer sent the whole set in one message, and Team Create did not keep all of it on an instance that already existed. A session that ends between two attributes leaves the first ones made: read `not_left`.
- New script files need no `create_instance`: [`apply` with `create: true`](workflow.md#create-scripts-from-new-files) reads them itself.
- With the place in Play, in a handoff or closed, nothing is sent. The error names the reason in brackets, as in [`edit_refusal`](#health-and-recovery). An instance edit is not kept for later, unlike [a script file](#waiting-for-a-save).
- In Studio, check `delivery.status` for `applied_in_studio` or `partial`, and inspect `undo_step`. The plugin requires a recording. Studio MCP can return a change without a separate undo step. Only the observer supports the `undo` tool. A return from `live_luau` through Studio confirms the response alone. Check the actual effect before any further action.
- `live_luau` with `read_only: true` needs the observer's scratch copy, so Studio does not take it.

### Clone an instance

Use `clone_instance` to copy one archivable subtree in the same place in Edit. Read the source and destination first. Ask for approval for that copy. Send the source instance `path` and literal `confirm: true`. Omit `parent` to keep the same parent and `name` to keep the original name. Use a distinct name to make the copy easy to identify. This operation has no batch form or property overrides.

For example, for an approved copy of a door in a disposable place, send this to the short tool `instances`. For `clone_instance`, omit `action`.

```json
{"action":"clone","place":"demo","path":"Workspace.Map.Door","parent":"Workspace.Map","name":"SideDoor","confirm":true}
```

Use `backend: "auto"` or pin one of the following routes. Check `routes.operations.clone` in status and use `expect` to require a particular Edit session. If an older plugin offers `instances` alone, `auto` can select Studio MCP before dispatch. A pinned `plugin` request refuses. A copy cannot target a saved file, another place or a running Play.

| Backend | Requirements | Undo |
| --- | --- | --- |
| `plugin` | The plugin and bridge must negotiate both `instances` and `instance_clone` in a complete Edit inventory | Requires a Studio recording |
| `studio` | A verified Studio MCP Edit window offering `execute_luau` | Check `undo_step` before relying on a separate recording |
| `observer` | A writable Team Create observer. A fixed [Edit run](kiustudio-integration.md#cloning-in-edit) copies trees without scripts | Check the [shared observer history](#undo-in-the-observer) before undoing anything |

Choose an instance below a service. Keep the destination under a service and outside the source tree. Use nonempty UTF-8 names without NUL. Every member must be `Archivable`. Studio refuses plugins and their contents. For copies containing scripts, both Studio routes check that `Source` matches `ScriptEditorService:GetEditorSource()` and require valid, distinct `ScriptGuid` values. The detached copy must already have a new GUID for every script before Studio attaches it to its parent. A missing, reused or unreadable GUID blocks the copy. Resolve unsaved script changes or identity problems with the owner.

Read the copy at `path` and the original at `cloned_from` in the same editor. Siblings with the same name can change ordinals. For example, copying `Workspace.Door` beside itself can return `Workspace.Door~2` and `Workspace.Door~1`. Compare `path_segments` and `cloned_from_segments` for names containing a literal dot. Check `class`, `children`, `descendants` and the values or references you depend on. The descendant count excludes the copied root.

For same-named scripts, wait for the plugin inventory and look up both file paths again. They can acquire `~g` suffixes based on their GUIDs. If the answer is lost, inspect the source, destination children and any plugin receipt before further work. Never send the clone again to recover a reply.

### Several instances in one call

One call takes up to 100 instances and 200,000 characters. The calls with one instance stay as they are.

| Call | List | Example |
| --- | --- | --- |
| `get_instance` | `paths` in place of `path` | `{"paths":["Workspace.Map.Door~1","Workspace.Map.Door~2"],"properties":["Size","CFrame"]}` |
| `find_instances` | `properties` for each match | `{"class":"BasePart","under":"Workspace.Map","properties":["Size","Material"]}` |
| `set_properties` | `edits` with `path` and `properties` | `{"properties":{"AutoLocalize":false},"edits":[{"path":"StarterGui.A"},{"path":"StarterGui.B"}]}` |
| `create_instance` | `edits` with `parent`, `class`, `name`, `properties` and `source` | `{"class":"Part","parent":"Workspace.Kit","edits":[{"class":"Model","parent":"Workspace","name":"Kit"},{"name":"Leaf"}]}` |
| `delete_instance` | `paths` in place of `path`, with one `confirm` | `{"paths":["Workspace.Old","Workspace.Map.Spare"],"confirm":true}` |

What stands beside `edits` is the default of each edit: `properties` in `set_properties`, and `parent`, `class` and `properties` in `create_instance`.

A read gives `results` in the order asked, each with its instance or its `error`. When the answer is full (50,000 characters) or 20 seconds went by, `not_read` lists the paths that are left.

Edits are made in the order given, and `results` keeps it. Each one has its own `status`:

| `status` | Meaning | Next |
| --- | --- | --- |
| `sent`, `applied_in_studio` | It was made. The same as in a call with one edit | Read it back. Never send it again |
| `partial` | A part of it did not leave: see `warnings`, `not_replicated` | Read it back before correcting it |
| `refused` | It changed nothing, and `error` says why. The later ones still go | Correct it and send only that one, with the `parent` of its result if there is one |
| `unknown`, `session_ended` | It left and its result is not known. Nothing leaves after it. With `unknown` the call is an error with code `delivery_unknown` | Read it back before any other edit |
| `not_sent` | It never left. `stopped` says why | Send only those, each with the `parent` of its result if there is one |

- The observer takes the edits one by one, with every check of a single edit before each. It starts no edit after 20 seconds, so a long list can end with `not_sent`. Studio processes the list in one call. Check `undo_step` for a shared undo recording. When its answer is lost, the whole list is unknown.
- A child whose `parent` is created earlier in the same list goes under that new instance, even when the place already had one with the same path. When that parent was refused, so are its children. Put each child right after its parent, without a `~` number: a numbered parent beside a new one with its name could mean either, and the list is refused before anything is sent.
- That holds only inside the list. In the next call the old path can mean an older instance, so a `refused` or `not_sent` child comes with `parent`, the names to send it under. It comes with `parent_edit` when the parent itself was not made or its result is not known: send both in one list, or find the parent first.
- In `delete_instance` every path means what it meant before the call: `Door~1` and `Door~2` are the first and the second one, whatever goes first.
- A rename or a move changes what later paths mean, also those in `Parent`, `PrimaryPart` and the like. A `set_properties` list where that would happen is refused before anything is sent. Put renames and moves last, the highest `~` number first. They also change the paths of earlier results: Studio gives each `path` as it is after the whole list, and the observer marks those with `path_changed`. A `refused` edit or deletion is marked too when a later one changed what its paths mean. Find a marked instance again before the next call.
- An edit names one instance. The place itself (`game`), the path of a script file, a `Parent` that is empty, `null` or `game`, a `source` for a class that is no script, and an object for a `CFrame` without `position` or `rotation` are refused before anything is sent, here and in a call with one edit. A space at the end of a path is part of the last name: `Workspace.Map ` is not `Workspace.Map`.
- In `create_instance` a reference such as `PrimaryPart` or `Value` cannot name what the same list creates: create first, then set it with the path from the result.
- When the last edit of a list takes too long or the call is cancelled, that edit is still on its way. The same goes for a call with one edit through Studio. Until it ends, any other edit, `undo`, `disconnect`, `studio_call` or Studio action of that place is refused with code `studio_busy`, and `studio action=wait` with the `job_id` gives the results.

### Undo in the observer

The observer has one undo history for a place, and every agent and session that shares it writes there. Each edit and each edit of a list is one step. `undo` and `redo` read the step on top first and refuse one that was not meant:

| Call | What it takes back |
| --- | --- |
| `{}` | The last edit of this connection. Refused when another step is on top |
| `{"id":"3f2a91c0"}` | Every step of that call, the last one first, or its newest `steps`. The id is `undo_id` in the answer of an edit and `undo.id` in the answer of a list. It ends at a step of another call, and `stopped` says how many of this one lie under it |
| `{"label":"set Workspace.Door"}` | The step on top, if it has this label, whoever made it. `{"action":"history"}` shows the next labels |

Agents that share one connection, such as subagents, name the `id`: for the server they are one. Every `studioworkflow call` is a connection of its own, so name the `id` or the `label` there. A step that a collaborator changed since is left as it is and named in `skipped`. After the Team Create session changed, no step of the old one is left, and its `id` is refused.

An observer that started before an update keeps only the labels, so its answers have no `id`, and an `id` is refused. Undo goes one step at a time there. Two sessions that edited the same instance have the same label, and an undo of a step that a collaborator changed goes on to the one below it, which `stopped` then names. Disconnect and connect it when nobody else uses it.

## Login and connection diagnostics

Inspect `status.startup` for `configured`, `path`, `python_path`, `version`, `current` and any `warning`. Compare with the running bridge and MCP interpreter. A login launcher can be stale even while the bridge is healthy. See [recovery](setup.md#login-and-bridge-recovery). For a session opened by the owner, follow [shared Studio precautions](studio.md#work-alongside-the-owner).

### Read the observer during a bridge error

Before restoring a stopped bridge for a live observer, `connect` checks the shared session leases. An unreadable or inconsistent lease blocks recovery. Check the workspace and coordinate with the other sessions before retrying.

With `bridge_error`, check `places[ALIAS].observer` in MCP `status`. Only use this fallback when the observer is still `live`, its process identity and API port are verified, and `offline_reads` is the boolean `true`. If any check fails, stop. The observer needs an active Team Create session even while bridge sync is unavailable.

| MCP request | Observer operation | What it reads |
| --- | --- | --- |
| `explorer` | `tree` | Instance hierarchy |
| `get_instance` | `get` | Instance properties |
| `find_instances` | `find` | Matching instances. With `properties`, one more `get` for each, so keep `limit` near 50 |
| `undo` with `{"action":"history"}` | `history` | The next undo and redo label of the observer, whoever made the edit |
| `live_luau` with `"read_only":true` | `run` | A disposable copy of the observer's document |

Require a boolean `true` for the scratch run and verify `read_only: true` in the reply. Stop if the copy is unconfirmed. Never omit `action` on `undo`, which defaults to a mutation. Writes, undo, redo and exports remain blocked even with confirmation. Recheck status after an expired request or session change.

The observer's local view can lag behind collaborators. A successful read cannot confirm bridge recovery, delivery or persistence. When authorized and Studio is closed, `connect` without `take_over` can start a missing bridge even for an existing observer. Check `bridge_started` and refresh `status`. Before editing, require a fresh, complete Edit inventory and [reconcile operations](workflow.md#team-create-observer-transport). Preserve session, epoch, identity, conflict, history and confirmation checks. Never replay an uncertain write.

## Target a running Studio

Use StudioWorkflow's proxy and an authorized disposable session. Leave the playtest running. **Edit may be unavailable during Play.** Call `studio_tools` with `{"names_only":true}` to refresh the catalog. Then use `{"tool":"multi_edit"}` to read `tools[0].inputSchema`. Repeat for each tool you need. A schema describes possible inputs. The selected window's current state determines which targets exist.

The following are separate `studio_call` requests. Replace `demo` with the configured alias. In a projects catalog, pass `place: "project/alias"` to both `studio_tools` and `studio_call`. Keep Studio's arguments inside `arguments`. First list the windows.

```json
{"place":"demo","tool":"list_roblox_studios","arguments":{}}
```

Match the intended window in `studios` and its `placeId` to the configured place. For an ongoing test, pin the exact `id` as `arguments.studio_id` wherever shown as `WINDOW_ID`. Never select by order or display name alone. A missing ID or `responsive: false` means [pause and recheck the window](workflow.md#recover-without-interrupting-other-sessions). Never assume that a replacement ID belongs to the same session. See [Start Page and place changes](studio.md#start-page-and-place-changes) for windows without a place ID.

```json
{"place":"demo","tool":"get_studio_state","arguments":{"studio_id":"WINDOW_ID"}}
```

Check that the intended test is still running and that Studio offers the DataModel you need. The proxy rechecks state and session identity before `multi_edit` and `execute_luau`. During Play both require an explicit `datamodel_type`. Missing or conflicting evidence can block the call. An active Team Create observer on that place blocks both calls. Coordinate with its users and never disconnect it automatically.

For `get_studio_state` the proxy accepts structured content, JSON and a labelled text response with the Studio mode and available DataModels. Each field must appear once in text. Identity, mode and target checks still apply. If the installed proxy cannot interpret the reply, preserve the session and check the schema and selected window again. Never treat a parse error as evidence that Play stopped, guess the DataModel, route through another account or repeat an uncertain edit. Local Play on a trusted file remains available independently.

`list_roblox_studios` and `get_studio_state` can return `state_unparsed` and bounded or redacted `state_raw` for diagnosis. Keep that text private. Use the other rows only with their own verified identities. A parse warning cannot establish Edit, absence of Play or availability of a target. Re-read the selected session and stop any mutation if the evidence is incomplete. Conflicting identity can still fail the read.

A `studio_call` waits up to 6 seconds for a window with `responsive: false`, since heavy code or a load often holds it for a moment. Only the list is read meanwhile and nothing is sent. `open_place`, `close_place`, `save_place` and `start_stop_play` do not wait.

A window that cannot be identified, often one that is still opening or closing, stays in the list as `{"id", "unidentified": "why"}` and takes no edit. The other windows are listed beside it. While it has no place ID and no name, they keep working when the call names one in `arguments.studio_id`. Without that ID the call is refused, since that window could be a second one of the same place. A list with a repeated or malformed row refuses every edit. `open_place`, `close_place`, `save_place` and `start_stop_play` still need every window identified.

### Choose and verify one DataModel

Use `arguments.datamodel_type` on tools that advertise it. To find an object on the test client, select `"Client"` in both `search_game_tree` and the subsequent `execute_luau` call if both schemas and the session allow it. The observed schemas for `script_read` and `inspect_instance` omit this selector. A project read alone cannot verify a change in the simulation.

Suppose the disposable place has a single Part named `Marker` directly under Workspace. Choose **one** explicitly available target for the whole example. If the session offers only Server and Client, project edits must wait. If no target can be verified, send nothing.

| `datamodel_type` | Where to change and read back the marker |
| --- | --- |
| `"Edit"` | Project source or properties, only if explicitly listed. Verify after Play ends and check [saved content](workflow.md#what-the-evidence-proves) separately. |
| `"Server"` | The running server. Its temporary change can [replicate to clients](https://create.roblox.com/docs/projects/client-server). Verify any client effect with a separate Client read. |
| `"Client"` | The current test client. Its local preview ends with Play. It establishes nothing about other clients. |

For example, with permission to inspect the server, read the original value.

```json
{"place":"demo","tool":"execute_luau","arguments":{"studio_id":"WINDOW_ID","datamodel_type":"Server","code":"return workspace.Marker.Transparency"}}
```

If the marker is opaque (`0`) and the temporary experiment is authorized, send the same request once with `code` set to `workspace.Marker.Transparency = 0.5`. Repeat the **read** with the same window and target to check for `0.5`. Never copy a runtime change into Edit automatically or switch targets if one is unavailable.

### Correct a script in Edit

`multi_edit` requires Edit. If Edit is absent or the source cannot be identified, keep a proposal outside the synced tree. Wait for the owner to finish Play, then revalidate the window, source, permissions and conflicts. Never stop the test or queue a write as a workaround.

For an existing menu script with a misspelled title, first read the script in an authorized, verified Edit context.

```json
{"place":"demo","tool":"script_read","arguments":{"studio_id":"WINDOW_ID","target_file":"game.StarterPlayer.StarterPlayerScripts.Menu","should_read_entire_file":true}}
```

For the [authorized correction](studio.md#edit-during-a-studio-playtest), use `tool: "multi_edit"`. In `arguments`, supply the same `studio_id`, `datamodel_type: "Edit"`, the verified Studio `file_path` and one precise replacement in `edits` using the installed schema. For example, replace the single title spelling `Inventroy` with `Inventory`. Stop if the path or old text is uncertain. A missing path can create a script. Read the source again to verify the edit.

During an active test, only if Client is available and the read is authorized, a client with a `Menu.Title` text label can report its current value.

```json
{"place":"demo","tool":"execute_luau","arguments":{"studio_id":"WINDOW_ID","datamodel_type":"Client","code":"return game.Players.LocalPlayer.PlayerGui.Menu.Title.Text"}}
```

A correct label verifies only that client's display. Loaded scripts and cached modules can still run old code. Report the source edit and runtime observation separately. If a tool is missing, state is ambiguous or a response is lost, inspect Studio before proceeding. Never retry a possible write automatically.

### Other Studio calls

Keep StudioWorkflow options at the top level of `studio_call`. Send only Studio's advertised fields inside `arguments`. A call with a missing or unknown field is refused before anything is sent, and the refusal names the field. `screen_capture` gets a `capture_id` when the call has none.

A refusal repeats what Studio said, up to 700 characters. `The code failed in Studio` comes from the code of `execute_luau` itself: what it did before the error stays done. `Studio refused execute_luau` came from Studio, which usually did not run the code. A line that may hold a credential reads `[redacted]`, and saving or closing never quotes Studio.

| Option | When to use it |
| --- | --- |
| `confirm: true` | Only after approval for the exact action. Required for `open_place`, `close_place`, `save_place`, `start_stop_play`, `request_permission_change`, `open_plugin` and plugin action execution. It cannot override a missing permission or unsafe state. |
| `template: true` | Only for `open_place` using a template ID from the latest matching `list_place` page. |
| `local_file` | For an already open local file, supply its absolute workspace path and the explicit `arguments.studio_id`. The proxy must verify the exact path before editing. Use `arguments.file_path` instead to open a file. |

For [place and permission workflows](studio.md#start-page-and-place-changes), check the current catalog and session again after each transition. The proxy restricts actions even when Studio lists them. It does not provide a route to publish or install plugins.

### Monitor an approved Studio operation

Check for `background`, `job_id` and action `wait` before using background jobs. Use `studio` with `{"place":"demo","action":"open","background":true}` only after approval to open. It refuses to displace a shared observer. The same option works for `close` after separate save and close approval. Without `background` the call answers with the outcome when Studio takes less than 50 seconds. After that the work goes on and the answer is `state: "running"` with a `job_id`. Do not repeat the open or close: a second one is refused with `studio_busy` and the same `job_id`. So is an instance edit, or a `studio_call` edit, of a place that is closing: it could be lost with the window. The command line has no such limit and waits to the end. Keep the returned `job_id` and poll with the same workspace and place. `connect` gives one too when the join is still going at its `timeout`.

```json
{"place":"demo","action":"wait","job_id":"JOB_ID","wait":0}
```

`wait` defaults to 15 seconds (0–50). Read `phase` and `elapsed_s`. For `state: "finished"`, inspect `result` for the [actual Studio outcome](studio.md#open-save-and-close). One background operation per place and up to four across the process can run at once. Open Cloud writes are counted apart: one per place and up to 16. Finished handles can expire after 30 minutes or be evicted at 32 jobs. The record of the place keeps the ID of its last operation, so after that, after a restart, or from another session, `wait` still answers for it with `recorded: true` and the `state` and `code` of its end. For a `connect` it answers with the observer as it is now. An ID that nothing knows does not establish failure. Check [health](#health-and-recovery) before another request.

### Save or inspect a cloud version

Always specify `action` on `studio`. The default `open` can launch Studio. It will not evict an observer. Use the configured place alias. [Check delivery](workflow.md#what-the-evidence-proves), save once through the current Edit owner and verify the exact version separately.

Honor standing permission to save within its scope. Keep every required boolean confirmation, including `confirm: true` for `change` with `save: true` and `studio_call` with `save_place`. Managed `studio` uses its own schema. Publishing needs separate permission. After validation and delivery, check for any previous or pending save, including one from `change`. If eligible and still needed, call `studio` once with `{"action":"save","place":"demo"}`.

- **Team Create observer owns Edit (1.6.1 or later).** The [observer save](studio.md#save-through-team-create) requires a compatible host and observer, one active writable Edit owner and completed sync on the same session and epoch. `save` appears in older catalogs too. Omit `notes`. For `via: "team-create"` require `state: "saved"`, `receipt_confirmed: true` and a positive integer `version`. Inspect the code on `blocked`, `failed` or `unconfirmed`. Preserve the connection. Never retry automatically, open Studio or use another write route.
  - With `code: "sync_pending"`, read `action`, `sync.reason`, any `sync.count` and `pending`, which names the files. Even an empty `changes` list can coincide with pending bridge operations or a draft awaiting acknowledgement. For `blocked` with `sync.dispatch: "not_sent"`, no save was sent to Team Create. For `unconfirmed` with dispatch `sent` or `unknown`, leave the session open and inspect the receipt with [`resolve_save`](studio.md#save-through-team-create). Never infer dispatch from an absent field or resend an uncertain save.
- **Studio already owns Edit.** With Play stopped, StudioWorkflow prefers one `save_place` call in verified Edit with [bounded read-only checks after a lost reply](studio.md#save-once-in-edit). Inspect `via` and `state`. A standalone `state: "saved"` with `proof: "cloud_version_after_script_edit"`, `receipt_confirmed: false` and `safe_to_close: false` establishes only that the returned `version` followed the edit and request. A lost answer blocks the next save, edits and closing until [`resolve_save`](studio.md#save-through-team-create) settles it.
- **Studio fallback only.** The [Windows autosave fallback](studio.md#interpret-the-windows-autosave-fallback) returns `read_only: true` and `next` after one version check. If `instance_edits_from_this_server.pending_save` is true, check that edit separately even when the script state is `saved`. Look at `save_status.script_edits`. A newer save gives `saved`, a pending or unsettled operation gives `waiting_for_autosave` with `next`, and no recorded edit gives `unverified`. Only `saved` includes a top-level `version` on this route. On macOS, a verified session without a save tool can use the File menu, whose `saved` always has `receipt_confirmed: false`.
- **Read only.** With authorized read access, compare [script hashes](workflow.md#verify-a-saved-script) in the receipt's exact version using `{"action":"saved","place":"demo","version":42,"paths":["ReplicatedStorage/Inventory.luau"]}`. Where supported, include [typed targets](workflow.md#verify-saved-properties-and-attributes) with or without scripts. A synthetic check for a stored Bool property is `{"action":"saved","place":"demo","version":42,"targets":[{"path":["Workspace","Door"],"class":"Part","property":"Anchored","type":"Bool","expected":true}]}`. Check each target's `index`, `version` and `contained`. Keep unknown results unverified. Without an Open Cloud key, timing and `paths` are read with the Studio account of this computer. `targets` need the key. Plain `{"action":"saved","place":"demo"}` reads timing only. Neither timing nor `instance_edits_from_this_server.pending_save` proves field values.

Obtain separate approval to save and close before `action: "close"`. Only add `reconnect: true` with separate permission to rejoin. Check the [close result](studio.md#close-after-verification) and `reconnected` independently. With `reconnect: true`, the close result is under `studio`.

If a save reply is lost during close, the close result can show `state: "not_saved"`, `code: "save_unconfirmed"` and `save.state: "unconfirmed"`. Look for `save.observed_version` when available. For any unconfirmed receipt, keep the session open. With read permission, use `action: "saved"` with `paths` and the observed version number as `version`. Check instance changes separately. Matching script hashes cannot confirm the receipt or unblock closure. `action: "resolve_save"` can. Never repeat the save, clear state or force a close.

## Small local requests

Examples below are arguments to the named MCP tools. Substitute a configured alias and a trusted disposable file in the workspace. Start with `search` using `{"place":"demo","query":"Inventory","limit":5}`, then `read_script` with a returned `path` and `lines: 40`. For generic `truncated` replies narrow the read. For uncertain writes inspect the actual state before doing anything else.

For `play_test` choose the least expensive run that answers the question.

| Need | Arguments |
| --- | --- |
| Startup errors in real time | `{"file":"sample.rbxl","seconds":3}` |
| Authorized Studio asset access, guest player | `{"file":"sample.rbxl","asset_auth":"studio","seconds":3}` |
| Same asset access with a simulated local player | `{"file":"sample.rbxl","asset_auth":"studio","user":"-2","seconds":3}` |
| Test one held edit in memory | `{"file":"sample.rbxl","place":"demo","local_scripts":["ReplicatedStorage/Inventory.luau"],"steps":[{"wait":2}],"strict_apis":true}` |
| Profile a small scripted run | `{"file":"sample.rbxl","seconds":8,"perf":{"top":5,"samples":4}}` |
| Read the second isolated client's identity | `{"file":"sample.rbxl","replication":{"mode":"isolated","clients":2,"latency_frames":12},"steps":[{"run":"return game:GetService('Players').LocalPlayer.UserId","on":"client","as":2}]}` |

No `connect` is needed for these examples. Ordinary Play uses a shared DataModel and defaults to live Team Create without `file` or `source`. Read [Play](play-test.md) for clock selection, [API diagnostics](api-diagnostics.md) for partial coverage and [performance](performance.md) for how to interpret a comparison.

The isolated example checks identity only. Expect `-2` in the step's `value`. To exercise the delay, [send a remote](play-test.md#isolated-replication), inspect the receiving world and read `replication.delivered` and `replication.pending`. If the schema lacks `replication` or the binary cannot produce isolated evidence, stop and check [compatibility](#binaries). Never retry with `players`.

### Play request options

Use these fields only on a new `play_test` request without `replication`. Omit them when polling, paging or cancelling. To check a capture request offline, send the following arguments.

```json
{"file":"sample.rbxl","steps":[{"wait":1},{"capture":true}],"sheet":true,"validate_only":true}
```

| Field | What it does |
| --- | --- |
| `validate_only: true` | Checks request shape, limits and local paths without queuing, exporting or running Play. Review the counts and `limits`. Luau syntax, place contents and runtime behavior remain unverified. |
| `worker` | `"auto"` (default) allows worker reuse. `"dedicated"` requests a separate process. Use `force: true` for a fresh check when needed. |
| `queue_wait` | Set a time limit of 0–600 seconds for a [shared Play slot](#independent-plays). The default 0 refuses a busy or paused queue. `wait` limits the current MCP call. |
| `task` | Selects a configured project budget by label, e.g. `"inventory-ui"`. Use 1–64 ASCII letters, digits, dots, underscores or hyphens, starting with a letter or digit. Admission consumes one use of a configured budget. |
| `script_root` | Overlay a script tree from an existing directory inside the workspace, e.g. `"fixtures/scripts"`. Omit `local_scripts`. Links and `..` are refused. |
| `create_folders: true` | Create missing parent folders for `script_root` or `local_scripts` in the disposable Play copy only. |
| `sheet: true` | Requires a capture step. On success, open the HTML contact sheet at `sheet.path` and check `sheet.omitted` for sampling. A failed sheet sets `ok: false`. Read `sheet.error`. |
| `save_report: true` | Keeps a compact summary in this workspace. Use `studioworkflow play-report --id REPORT_ID` with the returned `report_id` even after MCP restarts. For the full report, request `report: "full"` at launch and [retrieve it promptly](#reading-or-cancelling-play). |
| `baseline` | Supply a saved `report_id` from this workspace for the same scenario and console format. When `comparison_errors.status` is `ok`, inspect `comparison_errors.errors` and `comparison_errors.assets` for new, worsened, recurring and resolved groups. `insufficient` or `incompatible` leaves the comparison inconclusive. The run keeps its own `ok` verdict. |

### Route isolated Play

In a catalog with multiple projects, supply `place` as `project/alias` on launch and repeat it on every poll, page or cancellation. The route is optional with one registered project. Omit it outside a catalog. Isolated Play rejects bare names, unregistered projects and unknown aliases even with `run_id: "last"`. An invalid isolated route fails without reading, cancelling or switching to another job.

For example, if `sandbox` has a configured `demo` alias, start `play_test` with the following arguments.

```json
{"place":"sandbox/demo","file":"sample.rbxl","replication":{"mode":"isolated","clients":2},"steps":[{"wait":1}]}
```

MCP uses `place` to select the workspace and removes it before sending the scenario to the binary. Only the disposable local `file` supplies the world. Here `sample.rbxl` is relative to the `sandbox` project root. This leaves Studio's Edit, Server and Client targets untouched.

If the reply includes a `run_id`, replace `RUN_ID` with that exact ID in the same MCP session. Leave `file`, `replication` and `steps` out of follow-up calls.

| Action | Arguments |
| --- | --- |
| Poll a running job | `{"place":"sandbox/demo","run_id":"RUN_ID"}` |
| First page after `truncated: true` | `{"place":"sandbox/demo","run_id":"RUN_ID","report_offset":0}` |
| Cancel | `{"place":"sandbox/demo","run_id":"RUN_ID","cancel":true}` |

### Independent Plays

One MCP server allows five active jobs per workspace by default and sixteen across the session. Configure `play_test.max_project_plays` (1–16) and `play_test.play_wait_seconds` (0–600) in the [workspace](setup.md#configuration). Starting jobs, isolated runs and `seed_assets` share those slots. A positive `queue_wait` lets a new job wait for project capacity. Waiting jobs count toward the session limit, which can refuse a launch before it reaches the queue. Unread results occupy separate storage.

Ordinary workspace Plays also share a [Play queue and task budgets](play-control.md) across MCP sessions and CLI processes using the same OS account and home directory. The default is five concurrent Plays across projects. Check `studioworkflow play-control --action status` for active and waiting jobs, pauses and limits. Cancel only your own job.

Use a trusted immutable local file or an authorized `source: "saved"`. Independent Play jobs run separate simulations. [A clean check](play-test.md#guest-workers-and-fresh-runs) can reuse an earlier result. `players: 5` means five players inside one simulation. Complete asset preparation first when all available slots are needed.

Each caller can send `{"file":"sample.rbxl","seconds":3,"wait":0}`. Supply [`asset_auth` and `user`](play-test.md#asset-access-and-player-identity) separately on each launch as needed. For a catalog add the project's `place` route. Keep profiles off, avoid editing shared inputs during runs and opt into capture only when needed. Prefer small scenarios because the children share CPU, RAM, disk and network capacity. Client-side queuing, asset downloads and service limits can still delay work.

Keep each returned report or record the exact `run_id` for each outstanding job. Poll with `{"run_id":"RUN_ID","wait":0}` and repeat the route. Avoid `"last"` during concurrent work. A caller can cancel its own job with `{"run_id":"RUN_ID","cancel":true}`. Keep each ID private. If several callers wait for the same result, only one can consume it. Leave the server and Studio sessions running if one Play fails.

### Reading or cancelling Play

- A reply with `running: true` can still be waiting for a slot. Check `queue.position`, `queue.reason`, `queue.paused` and `queue.queue_ms` when present. The finished report can include `queue_ms` for the total wait, `queue_reason` for its cause, `prepare_ms` for the time before the game process started, `worker_mode` (`pooled` or `dedicated`) and `worker_peak_bytes` for peak worker memory.
- For captures, check `quality.status`, `quality.frames` and `quality.assets` (visible, background or unknown). `no_issues_reported` describes the available renderer evidence. Inspect the pictures for visual correctness.
- A partial capture report keeps `ok: false`. Inspect `failure_kind`, `stop_reason`, `memory_mb`, `last_step`, `journal.steps_recovered` and the PNGs at `visual.directory`. Check `elapsed_ms` against `timeout_ms` for a timeout, or `exit_code`, `exit_code_hex` and any `os_diagnostic` for an abnormal exit. Recovery never replays actions.
- `wait` limits the current call (0–600 seconds, default 45). Omit `wait` when launching isolated replication. The configured default applies where available. `running: true` returns a `run_id`. Poll `play_test` in the same MCP session and workspace with the exact `run_id` and any catalog route used at launch.
- On each poll, page request or cancellation, `run_id: "last"` works only with a single pending job or unread report in the chosen workspace root and MCP session, shared or isolated. That job can belong to another caller. Use the exact returned ID to stay on the same run.
- To stop a job, use the launching tool (`play_test` or `seed_assets`), its exact `run_id` and `cancel: true`. Omit `report_offset`. The requested wait is capped at ten seconds. If `cancelling`, poll the ID again for the outcome. A reply with `discarded: true` means Play finished and its `perf_id` remains saved. Cancelling the initial MCP request through the client can abandon the job. Cancelling a later poll can leave the report available. Retry that ID before starting more work.
- For a large capture the default short reply can sample frames. Inspect `visual.captures_omitted`, `visual.missing` and `visual.comparison_counts`. Read the full capture report at `log` or ask for `report: "full"` when starting Play. Pagination retrieves the requested reply, including any sampling already applied.
- Ordinary PNG steps share a limit of 100 frames per run, even alongside video. Only `capture.video: true` steps enter the movie. A video run allows [up to 30 seconds of video and 1,800 frames total](recording.md#cost-and-limits), counting ordinary PNGs toward that total. Run `capture.compare` separately.
- For a [60 fps movie](recording.md#record-at-60-fps), inspect `video.ok` and compare each recorded `simulation_tick` in the full log with decoded presentation times. During a mixed run `video.png_files` counts ordinary PNGs too and can exceed `video.requested_frames`. Compare it with `video.requested_png_files`. For the movie's own frames compare `video.video_png_files` with `video.requested_frames`. If `video.video_png_files` is absent, derive no percentage for the movie. A filename count shows progress, never completion. A short `wait` allows polling while rendering continues. It does not extend `real_seconds` (default 45 seconds for PNG alone, 600 with video) or change simulated duration.
- A default reply with `omitted` and a `run_id` is [shortened](play-test.md#the-report). Read the rest with that ID and `report: "full"`. Polling the ID without it repeats the short reply, and `run_id: "last"` ignores a run already read.
- Play reports over 60,000 characters return `truncated`, `run_id` and `next_offset: 0`. Request `report_offset: 0` with the ID, then follow each character offset in `next_offset` until null. Save each `report_json` chunk in order, concatenate and parse once. Normal retrieval or reading the last chunk consumes the report.
- Retrieve results promptly. Unread results can expire after 30 minutes, on session exit or when a workspace exceeds ten retained reports, oldest first. Cancelling a finished job can discard its unread report. This cannot undo effects or erase a saved performance reference. Report consumption and [reuse of a clean check](play-test.md#guest-workers-and-fresh-runs) are separate. To require a fresh check, start a new request with `force: true`.
- For isolated Play, a `truncated` reply can preview valid `replication` counters (including `undelivered` and `changes_undelivered`), `failed_step`, `steps_skipped`, `log_incomplete`, `not_stopped`, `errors_more` and `errors_unsampled`. Its `errors` entries contain only `world` and `count` for up to 12 sampled groups. Read all pages for retained messages, step details and the [error total](play-test.md#read-the-evidence). The preview repeats part of the report, so never add its counts to the total.
- Pagination requires a complete report. The host stops the child if stdout exceeds 64 MiB or stderr exceeds 1 MiB. Reduce output or split the scenario after a pipe limit error. For a returned report, distinguish [lost evidence from display limits](play-test.md#the-report).
- Do not repeat run options when polling. For a **new** run of the same scenario use `perf.baseline` with the saved `perf_id`. For [visual comparison](visual-comparison.md), use `capture.compare` with a prior frame's `run` and `frame`. Neither reference uses the polling token.

## Finish a task in one call

After the last edit of a script task call `finish` once with every changed file in `paths`. It stands in for `check_syntax`, `wait_synced`, `verify_sync`, `studio` action `save` and `studio` action `saved`, uses the same checks and changes nothing in them. The files are compiled first, so a syntax error is answered without waiting.

```json
{"place":"lobby","paths":["ReplicatedStorage/Shop.luau","ServerScriptService/Main.server.luau"]}
```

`ok` is true only when the place, and the saved version if you asked for one, are proven to hold the files. `next` says what to do otherwise, and `files` lists only files that are left: 20 at most, those that need a decision first. `not_in_place`, `error_count` or `file_count` has the total.

| `verdict` | Meaning |
| --- | --- |
| `in_place` | The files compile and the place was seen holding their text. `syntax: "not_checked"` says that nothing compiled them and `syntax_note` why: with `save`, nothing is then saved. |
| `syntax_error` | `errors` has the file, line and message. The bridge sends what is saved, so the place can already hold that text. |
| `pending` | An edit is on its way, the place is in Play, the index was busy or a file changed during the check. Call it again, after Play in that case. |
| `offline` | No editor observes the place. |
| `not_in_place` | A file needs a decision, such as a conflict, a hold, a paused sync or a script that does not exist in the place yet. Its `next` is the call that settles it, when one does. |

Without `paths` it covers the whole place: every file is compiled and compared, as `verify_sync` does. That costs more, and with `save` only the files that still differed when the call began are compared with the saved version. With none, `saved_content` is `not_compared`. Name the files to prove them.

`save: true` needs a request from the user and `confirm: true`. Only after `in_place` it asks for one save, as `studio` action `save` does, and then compares every file with that version by SHA-256. Nothing is published. Whatever the save answers, it is never asked again. `save` says what became of the request: `saved` or `nothing_new` only with a receipt, `unconfirmed` without one, `not_asked` when none left.

| `verdict` with `save` | Meaning |
| --- | --- |
| `saved` | The save has a receipt and `version` holds the files. `saved_files` counts the ones compared. |
| `content_saved` | `version` holds the files, but nothing proves that this call saved it or that it has the latest instance edits. After a save without a receipt, `studio` action `resolve_save` still has to settle it: until then the next save is refused and edits wait. |
| `saved_differs`, `saved_not_compared` | There is a receipt, but a file differs in that version or could not be compared with it. `files` or `note` says which and why, and `not_proven` counts them. |
| `saved_newer_text` | A file changed during the save, so the version can hold a text that nobody compiled. Do what `next` says, then call `finish` again with the same paths, without `save`. |
| `not_saved` | This call saved nothing. `next` says why. |
| `save_unknown` | The answer was lost, now or in an earlier save that holds this one back, or another call is saving. Do not save again, and do what `next` says: `studio` action `saved` with the same `paths` compares the files, and `next` names `resolve_save` when a save has to be settled before the next one. |

A call answers within 50 seconds. A save that needs longer goes on and leaves a `job_id` for `studio` action `wait`. From a terminal, `finish --path FILE --path FILE [--save --confirm]` does the same, waits for the end and exits with 1 unless `ok` is true.

## Waiting for a save

`wait_synced` checks script delivery. It never forces a Team Create save. After authorized local edits, call it once per place with all expected `paths` relative to `Files/`, up to 20,000 in one call. Repeated paths count once. Inspect each row in `files`. A single `path` returns one row directly. With no `path`, omitting `paths` or passing `paths: []` selects only listed differences. A current inventory with none returns `nothing_pending: true`, `files: []` and `all_synced: false`. Name the files to check them.

| Result | Evidence to check |
| --- | --- |
| `in_sync` | In a workspace the bridge must report a current inventory and no difference for that path. The local file must stay stable and match the observed `Source/` copy exactly. Compare `sha256` with the intended UTF-8 text and inspect `inventory_age_seconds`. Equal text can predate a write. |
| `applied` | For a current protocol operation, the wait requires observation of the requested source. A raw `apply` reply can still say `applied` with `confirmed: false`. Inspect `history` with the operation ID, identity and hashes. An earlier operation can describe an older edit. |
| `not_found` or `unverified` | With no pending operation or listed change, a missing local file gives `not_found`. A missing mirror, incomplete reply or stale inventory can leave the comparison `unverified`. Check the path and observation before drawing conclusions about the remote instance. |
| `waiting_for_editor` | No editor has the place open. The file is safe on disk and the bridge sends it by itself when one opens, unless the script changed there first. This is not an error and not a delivery. Do not repeat the save. |
| `uncertain` | The edit was sent and Studio's answer is unknown. It is never sent again by itself. Compare the script in the place with the file. |
| `local_only` | A new file. A save never creates a script: [`apply` with `create: true`](workflow.md#create-scripts-from-new-files) does, when the user wants it in the place. |
| Other states | Inspect `unbased`, `deleted_in_studio`, `place_ahead` and `unknown` separately. Even matching text can be `blocked` if an instance was replaced. Check `next` when present. For `busy` retry only the read after `retry_after` seconds. Never replay a mutation with an uncertain outcome. |

For a nonempty batch `all_synced` requires every row to be `applied` or `in_sync`. Rows may resolve on different polls. A legacy caller without a workspace (`Files/` unavailable and no inventory date) can still receive bare `in_sync` or an empty success. Older operation replies can omit `observed`. Treat these as unverified. Check [each intended dependency](workflow.md#deliver-linked-edits) and [content in the exact cloud save](workflow.md#verify-a-saved-script) separately.

- A bridge that lists `wait` in its `routes` holds the call and answers as soon as every file settles. With an older bridge the call polls from 0.1 s up to once a second, never faster than a poll takes. Both answer in the same words. `waited_seconds` is there when it really waited, and the call honours its timeout.
- `place_in_sync` tells about the whole place in every answer. With `true`, `verify_sync`, `changes` and `status` have nothing to add. With `false`, a file of the call or another one is not in sync: when every file of the call is in the place, `others` counts the rest and names the first five with their state. `null` means that nobody proved it, never that all is well: `place_unknown` says why, such as an older bridge that does not tell, a list of scripts still arriving, or a file that could not be read. Line endings alone count as they do in `verify_sync`. A file can be `blocked` with equal text, when its script was replaced. `uncertain` is a write whose answer was lost. A file of someone else is not yours to settle.
- A list over 200 files is asked in parts, but gets one answer, which speaks of one moment of the place. A new session of the editor during the wait starts the comparison again, and an answer never joins two inventories. It has `count`, `by_state` and in `files` only the files that need attention, 50 at most, with `files_omitted` for the rest.
- `details: true` gives each file with its class, parent path, hashes and, with `check_syntax`, its syntax, and the inventory `revision` they belong to. A long list comes in pages: pass `next_offset` as `offset`.
- While the list of scripts of the place is still arriving, `inventory.state` is `updating`, and `updating` counts the scripts received (`scripts`), of how many when the editor told (`of`), how many there were (`before`) and for how many `seconds`. The same is said by `status`, `changes` and `verify_sync`. Nothing is called complete or in sync until the editor ends the round. `list_changed_seconds_ago` stays for a minute after the last script that came or left. The editor says when a round ends, not whether someone is about to add more: compare the number of scripts with the one you expect when a tool of yours is still building the place.
- `spent_ms` splits a wait into `queue` (before the edit left), `delivery` (until the place was seen with it) and `proof` (comparing the rest). `finish` and `verify_sync` have it too. It comes from a clock that never goes back, and only when there was something to wait for.
- One MCP call of `wait_synced` or `connect` waits at most 50 seconds, whatever the timeout, because clients drop a request after a minute. The sync and the join go on by themselves. `continues` says that a longer `timeout` was cut: call `wait_synced` again with the same paths. The command line keeps the timeout it gets.
- Offline or Play can return immediately. Treat missing paths, stale observations and results from earlier operations as unconfirmed. Inspect the [operation and evidence for each file](workflow.md#what-the-evidence-proves).
- For pending files and a brief interruption, use `{"place":"demo","paths":["ReplicatedStorage/Inventory.luau"],"timeout":20,"offline_wait":5}` if the schema advertises `offline_wait`. It allows 0–120 seconds per offline gap (default 0), bounded by the overall timeout. Play can still end the wait early. Waiting never reconnects the observer or establishes persistence.
- [Diagnose offline sync](workflow.md#recover-an-expired-heartbeat) before changing sessions. Read `next` at the top level of a workspace's `status` response for a stopped bridge, or `places[alias].next` for offline sync. These are suggestions. A `live` observer can have a stale heartbeat or a busy index. Allow the current transaction to finish and recheck status. A heartbeat gap alone never warrants a join. For a manual close, inspect [recovery](studio.md#after-a-manual-close) before any connection change.

`verify_sync` (CLI `verify --place ALIAS`) only reads. It opens the files that changed since the index last read them and compares the others by their recorded hash. On Windows it opens every file while the bridge does not watch the folder. Check [inventory freshness and change states](workflow.md#what-the-evidence-proves). Compare the requested paths to the last observed place source using these lists. An empty list comes as its count alone. `full: true` returns [every list and note](#short-texts-and-short-answers).

- Files that differ, with their sync state.
- `line_endings_only`: files that hold the code of the place and differ only in CRLF against LF. They are no change: `changes` and `wait_synced` take such a file as the script of the place and nothing is sent for it. They leave `in_sync` true, unless a later save of one would not be sent (its `sync` is `unbased`, `blocked` or `package`).
- `pending_writes`: writes that left their files and were not observed in the place yet. They leave `in_sync` false even when the file went back to the text the place had, because the place can still take them. An `uncertain` one is never sent again: read the script in the place before you edit it.
- Files that exist only locally and scripts with no local file.
- Unresolved ambiguous scripts, grouped by the duplicated name with a rename suggestion. `ambiguous_groups` counts the names and `ambiguous_scripts` the scripts in them. Inspect `ambiguous_by_category` and `guid_identified_scripts` for [duplicate name handling](workflow.md#review-duplicate-names).

## Team Create observer

`tc/` builds `studioworkflow-tc`, an observer that joins the place's Team Create session directly. It speaks the plugin's localhost protocol. Collaborators' edits appear under `studio/ALIAS/Files` subject to conflict and hold checks. Eligible local edits can be sent automatically. [Verify delivery and saved content separately](workflow.md#what-the-evidence-proves). The Studio plugin syncs while Studio has the place open. The observer covers the time Studio is closed.

Reuse the active authorized observer. The Team Create session uses the signed-in Studio account and works with Studio closed, independently of Open Cloud saved-version reads. See [saving on this connection](studio.md#save-through-team-create) for the requirements. A join is separate and can deliver pending work. Check the alias, local changes and other users first. Use a compatible [verified package](setup.md#native-tools) when available. Only a [source build](#binaries) needs private kiustudio access.

For example, with the default build directory on macOS, a read-only join uses the following command. On Windows use `.\tc\target\release\studioworkflow-tc.exe`.

```sh
tc/target/release/studioworkflow-tc --root "GAME_FOLDER" --place lobby --read-only
```

How it behaves:

- An open process, Start Page or window on another place does not establish Edit ownership for this place. If Studio joins this place on the same account, Team Create can end the observer session. Exit code 3 alone cannot prove that the plugin is ready. Require the matching session, epoch and fresh complete Edit snapshot before writes. During Play or a transition, keep pending work and use only safe reads or local work outside the mirror.
- From files it changes the source of existing scripts only. Creating, renaming and deleting instances use live tools. Use [local Play](play-test.md) for disposable scenarios and Studio for behavior requiring Roblox fidelity.
- The observer caches script paths and metadata between tree changes. Confirm delivery through the bridge. If a transport timeout or disconnect leaves the result unclear, inspect the operation and fresh observed source before considering any retry. See [uncertain writes](workflow.md#investigate-an-uncertain-write).
- Status, collaborators and last write are recorded in `.studio-workflow/tc-ALIAS.json`. Release only your own lease with `disconnect` when authorized. Never write `.studio-workflow/tc-ALIAS.stop` directly. It can stop the observer for everyone.
- Team Create is a private Roblox protocol. A Studio update can break the observer until the engine catches up, and an unofficial client carries account risk. Prefer a dedicated collaborator account.

### Session ends and a settled copy

`status` shows these under `observer`, and `.studio-workflow/tc-ALIAS.json` holds them. A missing field was not told by an older observer: it is never good news.

- `copy` says how settled the observer's copy is. `session` is the Team Create session it belongs to, `outgoing` how many changes still wait to leave, `idle_s` for how long none has waited, and `still_s` for how long the server has added, moved or removed no instance here. The times are from a monotonic clock, as of the last status (every 2 s).
- To read the place after joining, wait until `state` is `live` and `still_s` passes a few seconds with the same `session`, not for a fixed time. Before leaving, wait for `outgoing` 0.
- **An empty queue is no proof that the server kept a change.** It says that nothing waits on this computer. Only a read in a new session shows what the server has, and Roblox does not say when a removal has settled there. An instance that comes back in a new session came from the server.
- `disconnect` lets the observer send what still waits and hear that the server's network side has it before it closes, for up to 5 seconds. `last_end.reason` is then `stop_requested`, or `stop_cut_short` when that time was not enough.
- `last_end` says how the last session ended: `reason`, `stage` (`live`, or the step of the join), `at`, `after_s`, `server_code` (the number the server gave, a value of `Enum.ConnectionError`), `warning` (the last kind of warning), `not_left` (changes that were still here) and `last_batch` (the last write of which something had left: `op`, `edits`, `left`, `age_s`). The log has the same line.
- `unsent` names the first changes that this session could not send. They hold a save (`sync_pending`) until the session is renewed, because the server does not have them.

| `reason` | What ended the session |
|---|---|
| `timeout`, `server_timeout` | Nothing arrived for too long, here or at the server |
| `reset_by_server`, `closed_by_server`, `server_shutdown`, `maintenance`, `idle` | The server ended it. `server_code` says more when there is one |
| `edit_unreadable` | The server could not read something that this observer sent |
| `joined_elsewhere`, `kicked` | The account joined from another program, or was removed from the session |
| `join_refused`, `version_refused`, `ticket_refused`, `join_timeout`, `unreachable` | The join did not get in |
| `studio_open`, `studio_unidentified` | Studio had the place open, or could not be checked, so the join stopped and waits |
| `transfer_interrupted`, `transport_error`, `server_send_error`, `write_failed` | The connection broke during a transfer |
| `protocol` | This observer could not read what the server sent |
| `unknown` | None of these. Nothing is guessed |

An edit that cannot be written for the server ends no session: it is in `first_error` and `unsent`.

`connect` and `disconnect`:

- The observer is shared. Every session that calls `connect` is counted in `users`, and `disconnect` stops it only once no other running session uses it. Forced disconnect affects everyone and requires separate approval. Managed open refuses to evict an observer.
- `connect` accepts a join `timeout` (default 45 seconds). A join can continue after the call returns. Inspect `status` and preserve the pending join. Do not repeat it.
- Leave an existing Studio session intact. Never set `take_over`, force a disconnect or start a competing observer. Respect `auto_reconnect: false` after a manual close.
- `status` inspects both [native tools](#binary-diagnostics-and-repair) without building. Automatic rebuild on `connect` applies only to a local observer build. For a stale local build, `connect` can [rebuild before joining](#source-builds). `rebuild: false` allows the existing binary. Check `observer_build_error` even after a successful join.
- Process identity includes PID and available executable and start information. An ambiguous owner blocks new connections. Joining an existing observer records your use without changing its mode.
- `connect` and `disconnect` report `waited_seconds`. A `disconnect` whose observer is still running after 30 s returns an `error` with the next step.
- Errors from the live DataModel tools include the observer's state and its last error. Those tools reach the local observer directly even when `HTTP_PROXY` or a system proxy is set.

An authorized `connect` can return `connection: "studio-mcp"` when a verified window is available without plugin sync. Inspect the window, targets, `routes` and `edit_refusal` before writing. During Play or refresh, `connected` does not authorize Edit. Use [the compatibility matrix](compatibility.md) to interpret the result. The separate `studio_call` tool `open_place` refuses to open a configured place with an active observer. After an authorized `studio` close with `reconnect: true`, check both the [close result](studio.md#open-save-and-close) and `reconnected`. An uncertain close blocks the requested rejoin.

`live_luau` runs Luau on the observer's local document. Mutations can replicate to collaborators. Rereading that copy cannot prove delivery or persistence. It requires `confirm: true` unless `read_only: true` requests a scratch copy. If `scratch_confirmed: false`, stop and investigate possible live effects. For live mutations `local_ok` describes the observer's copy. Check `delivery.status`, `server_confirmed` and `save_confirmed` [separately](#instances-in-any-state). If `delivery.retry_safe` is false, inspect each effect independently and [preserve uncertain outcomes](workflow.md#what-the-evidence-proves) without resending. Keep `confirm: true` mandatory for `clone_instance` and `delete_instance`, even for an instance created in the current session.

## Binaries

| Binary | Override | Source crate |
| --- | --- | --- |
| `studioworkflow-tc` | `STUDIOWORKFLOW_TC` | `tc/` |
| `play_test` | `STUDIOWORKFLOW_PLAY_TEST` | `tc/` |
| `rbx_query` (`rbxl_query`) | `STUDIOWORKFLOW_RBX_QUERY` | `tools/` |
| `luau_check` (`check_syntax`) | `STUDIOWORKFLOW_LUAU_CHECK` | `tools/` |
| `sw_core` ([optional bridge](prebuilt.md#optional-rust-bridge)) | `STUDIOWORKFLOW_CORE` | `core/` |

Lookup runs separately for each executable on the host running the CLI or MCP server.

1. A nonempty override selects that file directly. Use a native absolute path such as `C:\Local Tools\play_test.exe` on Windows or `/opt/Local Tools/play_test` on macOS. Relative paths, including `C:play_test.exe`, stop lookup. The server does not expand `~` or variables. Unset the override or leave it empty to resume discovery. MCP `play_test` rejects executable arguments.
2. MCP `play_test` and CLI `play-test` check the [workspace-specific binary](#workspace-specific-play-binary).
3. Check the [selected package](prebuilt.md) in the venv. Execution rehashes the requested tool. An integrity failure or an unusable [local manifest installation](setup.md#qualify-an-offline-package) blocks fallback.
4. With no selected installation, use the newest release build under `tc/target`, `tools/target`, `core/target` or `CARGO_TARGET_DIR`. Relative target directories resolve against the repository used for discovery. Prefer an absolute target directory when sharing builds.
5. Finally search absolute PATH directories in order for the exact executable name (`.exe` on Windows), skipping entries without execute access.

For [screen selection and asset reports](play-test.md#select-assets-for-one-screen) require a matching 1.8.8 host and native Play. Check for `asset_paths` in both `play_test` and `seed_assets`. Version 1.8.8 has native packages for Windows x64 and Linux x64, and an experimental one for Apple Silicon. An Intel Mac needs its own build. If the loaded tool lacks `asset_auth`, check the active MCP interpreter and coordinate an approved refresh after [draining outstanding jobs](setup.md#activate-and-roll-back). If the field is available but the result lacks the requested evidence, check which executable ran. Never infer success from an older host silently ignoring a field.

Verify the origin, digest, architecture and execute permissions of overrides, staged copies and local builds independently. A selected but unusable file can fail at launch. Restart MCP after changing binaries or environment settings.

### Binary diagnostics and repair

Call MCP `status` with `mode: "full"`, then read `status.binaries.play_test` and `status.binaries["studioworkflow-tc"]` independently. The top-level `version` identifies the Python server. For each tool check `available`, `source`, `path`, `mtime` (Unix seconds), `age_seconds`, `sha256`, `stale` and `reason`. An unavailable tool can lack file details. Discovery never executes a binary or starts a download.

- A verified package or matching release hash identifies a release. A known older release stays stale even after copying it today.
- A local build stamp records the checkout, source fingerprint and separate output hashes. A different checkout, changed source or changed output requires review. The legacy stamp covers only the observer.
- Without a matching hash or stamp, `source_mtime` compares the effective file with the newest source. This is a heuristic. `stale: null` means unknown or unavailable. Check the executable and feature probe independently. A new timestamp alone cannot prove support.

For a preview, call MCP `update` with `{"binaries":true}`. Omit `confirm` and `restart`. The expected `confirmation_required` error gives guidance without installing anything.

After draining jobs and obtaining permission, call MCP `update` with `{"binaries":true,"confirm":true}`. Omit `restart`. The CLI equivalent is `studioworkflow update --binaries --confirm`. This leaves the plugin, bridge, skills and configuration alone. With a matching pin in a venv it verifies or installs every tool of the package. A damaged installation or invalid manifest requires [manual recovery](prebuilt.md#install-or-repair). With no usable pin or explicit package settings, a source checkout can use the shared [Cargo build](#source-builds) for both tc tools. A wheel alone cannot build them.

When the only blocker is the [workspace Play copy](#workspace-specific-play-binary), this authorization can replace it with the verified package executable. Confirm permission to replace that copy first. The installer checks for active Play processes, stages the replacement, keeps a verified `.bak` for changed bytes and rechecks selection and hashes. Look for `replaced[].backup`, `previous_sha256` and `sha256`. An identical verified copy can yield an empty replacement list.

For `binary_in_use`, let jobs and idle workers exit and check permissions. For `binary_shadowed`, review effective paths and overrides. For `binary_update_failed` verify the package and destination before proceeding. If verification after replacement fails, restoration is attempted only while the files remain safe to replace. For `binary_rollback_failed`, preserve the backup and inspect both hashes before manual recovery. Never overwrite another user's executable or an active process.

If `rebuilding: true`, wait about a minute and repeat the same authorized binary update. Check `ok`, `method` and any `blocked` tools. Overrides, workspace copies or a newer file in another target can still take precedence. Review selection without replacing active files, then check status in the intended launcher. The separate `encoder` field reports [FFmpeg discovery](setup.md#optional-recording-tools).

### Source builds

Skip compilation when a compatible verified package is available. For an authorized build, follow the [serial build instructions](../CONTRIBUTING.md#tests) with `CARGO_BUILD_JOBS=1` and `RAYON_NUM_THREADS=1`. From the checkout, `cargo build --release --locked -j 1 --manifest-path tools/Cargo.toml` builds the offline tools from public crates. Use `tc/Cargo.toml` instead only for the observer or Play with private engine access.

The MCP observer rebuild looks for `cargo.exe` on Windows or `cargo` on macOS in absolute PATH directories. It uses the locked release build with one job and one Rayon thread. MCP servers sharing a target directory coordinate through `.studioworkflow-build.lock` and the recorded process identity. A build can continue after the 15-second wait. If `rebuilding: true`, wait about a minute before repeating the authorized `connect`. Avoid concurrent manual builds. Inspect `.studio-workflow/tc-build.log` locally on failure and keep its contents private.

## Open Cloud

- A change is sent once. After a server error or a lost reply the answer says that the change may have been made: read it back before you repeat the call. Only reads, and calls refused by the rate limit, are tried again.
- A field that the tool does not have is refused and nothing runs. `increment` needs `amount`, a whole number other than 0. A ban without `duration_seconds` has no end. A badge needs a `name`, and `enabled: false` creates it switched off. `bleed_minutes` of a restart is a whole number from 1 to 60. With 0 or without it the servers close at once.
- A write that takes more than 50 seconds, such as the publish of a large place, answers `state: "running"` with a `job_id` and goes on. Read its end with `studio` `action: "wait"`, and do not send it again.
- `cloud_luau` waits up to `wait` seconds (45 by default, and at most when an MCP client calls) and then answers the `task` of a script that still runs. Call it again with that `task`, never with the script.
- A call that the client cancelled sends nothing that had not left yet: a publish during its download or export, or a write that the rate limit holds back.

The Open Cloud tools use the key configured with `init --package-key-file` ([setup](setup.md#open-cloud-key)). Add the scopes each API needs:

| Tools | Scopes |
| --- | --- |
| `game_passes` | `game-pass:*` |
| `developer_products` | `developer-product:*` |
| `cloud_luau` | `universe.place.luau-execution-session:write` |
| `datastore` | `universe-datastores.*` |
| `publish_message` | `universe-messaging-service:publish` |
| `bans` | `universe.user-restriction:*` |
| `badges` | `legacy-universe.badge:*` |
| `packages` | `asset:read`, `asset:write` |

A write whose answer was lost, unreadable or a redirect fails with code `delivery_unknown`: read back what it changes before sending it again. When `cloud_luau` cannot read the state of code that it already sent, it answers with the `task` and a note: call it again with that `task`, not with the script. An accepted product or pass update that could not be read back has `updated: true` and `current_error`.

## Workspace-specific Play binary

The path returned by `studioworkflow.playtest.workspace_binary(root)` is `~/.studioworkflow/bin/<workspace hash>/play_test` with `.exe` on Windows. The hash depends on the resolved workspace. Check it as the launcher user with the intended interpreter, replacing both placeholders.

```sh
PYTHON -I -c "from studioworkflow.playtest import workspace_binary; import sys; print(workspace_binary(sys.argv[1]))" "WORKSPACE"
```

An existing file overrides the packaged executable for this workspace. Check its SHA-256 and execute permissions independently. An explicit `STUDIOWORKFLOW_PLAY_TEST` takes precedence. Back up any owned copy before changing it and leave it alone while in use. A visual run's `report.json` records the selected `binary`.

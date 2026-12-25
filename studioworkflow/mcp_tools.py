"""The short tool list: 13 tools with actions in place of one name for each thing. An action is a tool of mcp.TOOLS
with the same fields and the same confirmations, and every older name still works in tools/call.

A client only calls what it is shown, so the short list goes to the ones that ask for it with `--tools short`. The
Claude Code plugin does not: permission rules saved with the older names would stop matching without a word."""

from __future__ import annotations

import os
from pathlib import Path


LIST = "STUDIOWORKFLOW_TOOLS"  # environment, so that the worker process gets it too
DESCRIPTION_LIMIT = 300
PAGES = Path(__file__).with_name("skill") / "pages"


def same(tool, *actions):
    return {action: (tool, {"action": action}) for action in actions}


# {short tool: (description, default action, {action: (tool, fields it sets)})}. No actions: the tool as it is.
SHORT = {
    "status": ("Call first. Bridge, plugin, observer, pending edits and what to do next. mode=health is the quick form.",
               None, {}),
    "read": ("Scripts of a place, read only. action: read (default: path or paths, start, lines), search (query), "
             "changes, diff (since), history (path or operation), syntax (paths). The files are also under "
             "studio/<place>/Files.", "read", {
                 "read": ("read_script", {}), "search": ("search", {}), "changes": ("changes", {}),
                 "diff": ("place_diff", {}), "history": ("history", {}), "syntax": ("check_syntax", {})}),
    "edit": ("Script edits with a base. action: change (default: edits [{path, old, new}], checked and delivered), "
             "checkout, release, rebase or resume a path, apply (sends one held path, or create=true and paths for new "
             "files), pause, unpause, checkpoint. For free edits write under Files/ and call sync.", "change", {
                 "change": ("change", {}), **same("hold", "checkout", "release", "rebase", "resume"),
                 "apply": ("apply", {}), "pause": ("pause_sync", {"paused": True}),
                 "unpause": ("pause_sync", {"paused": False}), "checkpoint": ("checkpoint", {})}),
    "sync": ("action: wait (default: once, with every saved path in paths; only in_sync and applied are delivered), "
             "finish (last call: syntax, delivery and proof; save=true saves once), verify (all files), connect (join Team "
             "Create without Studio), disconnect. The last two need the user's approval.", "wait", {
                 "wait": ("wait_synced", {}), "finish": ("finish", {}), "verify": ("verify_sync", {}), "connect": ("connect", {}),
                 "disconnect": ("disconnect", {})}),
    "instances": ("The place in the observer, Studio or closed: read source and age_seconds. action: tree (default), get "
                  "(path, paths), find (name, class), set (path, properties or edits), create (parent, class or edits), "
                  "delete (paths), undo, redo (every agent shares it: undo_history). Never repeat an unknown edit.",
                  "tree", {
                      "tree": ("explorer", {}), "get": ("get_instance", {}), "find": ("find_instances", {}),
                      "set": ("set_properties", {}), "create": ("create_instance", {}),
                      "delete": ("delete_instance", {}), **same("undo", "undo", "redo"),
                      "undo_history": ("undo", {"action": "history"})}),
    "luau": ("action: live (code on the open place, Edit; its changes replicate, so confirm, or read_only=true for a "
             "scratch copy in the observer), cloud (script on a Roblox server against the saved place; data stores are "
             "real).", None, {"live": ("live_luau", {}), "cloud": ("cloud_luau", {})}),
    "play": ("The game without Studio. action: run (default: file, or place with source=saved while Studio has it open; "
             "seconds, steps, mode), assets (prepares authorized assets and runs nothing). A long run returns run_id to "
             "read later.", "run", {"run": ("play_test", {}), "assets": ("seed_assets", {})}),
    "studio": ("The open Studio. action: open, save, resolve_save (settles a save without receipt), saved "
               "(checks a version: paths), close, wait, tools (what Studio offers now), call (tool, arguments with a "
               "pinned studio_id). Opening, saving and closing each need the "
               "user's approval. Never stop someone's Play.", None, {
                   **same("studio", "open", "save", "resolve_save", "saved", "close", "wait"),
                   "tools": ("studio_tools", {}), "call": ("studio_call", {})}),
    "place_file": ("Reads a .rbxl or .rbxm file offline. action: tree (default), find (name, class), scan (properties, "
                   "pattern, class, under, group_by), get (path, properties), export (out), run (code: a read-only Luau script "
                   "that sees the file as place).", "tree",
                   same("rbxl_query", "tree", "find", "scan", "get", "export", "run")),
    "console": ("New Studio Output lines from Edit and Play. since=0 reads all that is kept.", None, {}),
    "cloud": ("Open Cloud, as service.action. Anything that writes acts on the live game and needs confirm=true for that "
              "exact action, or shows a preview without it.", None, {
                  **{f"{tool}.{action}": (tool, {"action": action}) for tool, actions in (
                      ("experience", ("info", "update_place", "restart_servers", "publish", "publish_history", "key_check")),
                      ("datastore", ("list_stores", "list", "get", "set", "increment", "delete")),
                      ("game_passes", ("list", "get", "create", "update")),
                      ("developer_products", ("list", "get", "create", "update")),
                      ("badges", ("create", "update")), ("bans", ("list", "get", "ban", "unban")),
                      ("packages", ("list", "publish"))) for action in actions},
                  "publish_message": ("publish_message", {})}),
    "admin": ("action: setup (a game folder: place_id, folder), update (plugin, skill and bridge of this game, when "
              "status asks for it and the user agrees).", None, {"setup": ("setup", {}), "update": ("update", {})}),
    "help": ("The full text and fields of a tool or action: topic such as edit, edit.checkout, an older name such as "
             "wait_synced, or a guide such as pages/save. Without topic: the index.", None, {}),
}

# Writes to the live game whose older tool has no confirmation. It keeps working as it did under its own name.
CONFIRMED = {"cloud": {"game_passes.create", "game_passes.update", "developer_products.create",
                       "developer_products.update", "badges.update"}}


def confirms(name, action):
    return action in CONFIRMED.get(name, ())


INSTRUCTIONS = (
    "In a Roblox game folder call status once. Outside one, admin action=setup with the place_id. place is an alias "
    "of studio-workflow.json, or project/alias in a catalog. Make every edit in the .luau files under "
    "studio/<place>/Files, then call sync action=finish once with all paths: only in_place is delivered, with no "
    "verify after it, and waiting_for_editor goes by itself later. New files need edit action=apply with "
    "create=true and paths. studio/<place>/Source is a read-only mirror: never edit it. instances answers with the "
    "place in the observer, in Studio or closed: read source and age_seconds. Never repeat a write whose result is "
    "unknown: read the target first. Never stop a Play, save, close or reconnect for an edit or check. Get separate "
    "user approval to open Studio, connect, save or start a Play; it then counts for this work and place. Ask each "
    "time, for the exact target, to delete, overwrite with force, publish, restart servers, ban, message, change "
    "player data, prices, passes or badges, run cloud code, spend Robux, take over, close Studio or stop a Play. "
    "confirm=true only for what was approved. A subagent delivers its own files, returns path and state, and does not "
    "save unless told to. Answers, hints and guides can use older names (wait_synced, explorer, studio_call): help says "
    "which tool and action each one is. The client prefixes these names. Do not register the server again. A "
    "StudioWorkflow command named in CLAUDE.md or AGENTS.md comes first. On \"session expired\" use the CLI with --root "
    "GAME_FOLDER.")


def short_list():
    return os.environ.get(LIST, "").strip().lower() == "short"


def resolve(name, arguments):
    """The tool of mcp.TOOLS and its arguments for a short call. An older call comes back as it is."""
    if name not in SHORT or not isinstance(arguments, dict):
        return name, arguments
    _, default, actions = SHORT[name]
    if not actions:
        return name, arguments
    if "action" not in arguments:
        if name == "studio" and not short_list() or name == "read" and "path" not in arguments:
            return name, arguments  # the older tool of the same name
        if default is None:
            raise ValueError(f"{name} needs action: {', '.join(actions)}")
    action = arguments.get("action", default)
    if not isinstance(action, str) or action not in actions:
        if name == "studio":
            return name, arguments  # it says what it accepts
        raise ValueError(f"{name} has no action {action!r}. Choose one of: {', '.join(actions)}")
    tool, fixed = actions[action]
    dropped = {"action"}
    if confirms(name, action):
        if arguments.get("confirm") is not True:
            raise ValueError(f"{name} {action} changes the live game. Nothing was sent. Repeat the call with confirm: true "
                             "only after the user explicitly asked for it.")
        dropped.add("confirm")
    return tool, {**{key: value for key, value in arguments.items() if key not in dropped}, **fixed}


def chosen(tools, name, arguments):
    """resolve for a call about to run. The list shows the fields of every action together, so one that this action
    does not take is refused: ignored, a save or a path asked for would read as done."""
    tool, sent = resolve(name, arguments)
    if sent is arguments:
        return tool, sent
    actions = SHORT[name][2]
    owners = {field: [action for action, (other, fixed) in actions.items()
                      if field in tools[other][2] and field not in fixed]
              for field, value in sent.items() if value and field != "confirm" and field not in tools[tool][2]}
    unused = {field: taken for field, taken in owners.items() if taken}
    if unused:
        told = ". ".join(f"{field} goes with action={', '.join(taken[:6])}" for field, taken in unused.items())
        raise ValueError(f"{name} action={arguments.get('action', SHORT[name][1])} takes no {', '.join(unused)}. "
                         f"Nothing was run. {told}")
    return tool, sent


def canonical(message):
    """The request in the older names, which every rule about order and retries knows. A bad one stays as it is and
    the call itself says what is wrong."""
    params = message.get("params")
    if message.get("method") != "tools/call" or not isinstance(params, dict):
        return message
    try:
        name, arguments = resolve(params.get("name"), params.get("arguments", {}))
    except (ValueError, TypeError):
        return message
    return {**message, "params": {**params, "name": name, "arguments": arguments}}


def is_help(message):
    params = message.get("params")
    return message.get("method") == "tools/call" and isinstance(params, dict) and params.get("name") == "help"


def compact(schema):
    kept = {key: schema[key] for key in ("type", "enum", "const") if key in schema}
    if "type" not in kept and all("type" in one for one in schema.get("oneOf", [{}])):
        kept["type"] = [one["type"] for one in schema["oneOf"]]
    if isinstance(schema.get("items"), dict) and schema["items"].get("type"):
        kept["items"] = {"type": schema["items"]["type"]}
    return kept


def fields(tools, name):
    """The fields of every action together, without their texts. One that differs between actions keeps its types: a
    client sends text for a field without any."""
    _, _, actions = SHORT[name]
    merged = {}
    for tool, fixed in list(actions.values()) or [(name, {})]:
        for field, schema in tools[tool][2].items():
            if field in fixed:
                continue
            one = compact(schema)
            if merged.setdefault(field, one) != one:
                both = [merged[field].get("type"), one.get("type")]
                types = sorted({name for kind in both for name in (kind if isinstance(kind, list) else [kind]) if name})
                if "number" in types and "integer" in types:
                    types.remove("integer")
                merged[field] = {"type": types[0] if len(types) == 1 else types} if all(both) else {}
    if actions:
        merged = {"action": {"type": "string", "enum": list(actions)}, **merged}
    return merged


def describe(tools):
    listed = []
    for name, (description, default, actions) in SHORT.items():
        properties = {"topic": {"type": "string"}} if name == "help" else fields(tools, name)
        required = {"required": ["action"]} if actions and default is None else {}
        listed.append({"name": name, "description": description,
                       "inputSchema": {"type": "object", "properties": properties, **required}})
    return listed


def spelled(name, action):
    return f"{name} action={action}"


def help_text(tools, arguments):
    from . import tool_texts  # the process that only relays reads this module too
    topic = arguments.get("topic") if isinstance(arguments, dict) else None
    if topic is not None and not isinstance(topic, str):
        raise ValueError("topic must be text")
    topic = (topic or "").strip()
    if topic.startswith("mcp__"):
        topic = topic.rpartition("__")[2]  # the name with the prefix the client shows
    guides = {f"pages/{page.stem}": page for page in sorted(PAGES.glob("*.md"))}
    older = {}
    for name, (_, _, actions) in SHORT.items():
        for action, (tool, _) in actions.items():
            older.setdefault(tool, []).append(spelled(name, action))
    if not topic and not short_list():
        return {"tools": list(tools), "guides": list(guides)}
    if not topic:
        return {"tools": {name: list(actions) for name, (_, _, actions) in SHORT.items() if actions},
                "older_names": {tool: calls for tool, calls in older.items() if tool not in SHORT},
                "guides": list(guides)}
    if topic.removesuffix(".md") in guides:
        return {"guide": topic, "text": guides[topic.removesuffix(".md")].read_text(encoding="utf-8")}
    if topic in tools and not short_list():
        text, accepted = tool_texts.whole(topic, *tools[topic][1:])
        return {"tool": topic, "text": text, "fields": accepted}
    name, _, action = topic.partition(".")
    if name in SHORT and name != "help" and (not action or action in SHORT[name][2]):
        _, default, actions = SHORT[name]
        chosen = {action: actions[action]} if action else actions
        if len({tool for tool, _ in chosen.values()}) <= 1:
            tool = next(iter(chosen.values()))[0] if chosen else name
            needs = {"needs_confirm": True} if confirms(name, action) else {}
            text, accepted = tool_texts.whole(tool, *tools[tool][1:])
            return {"tool": name, "actions": list(chosen), **needs, "text": text, "fields": accepted}
        return {"tool": name, "default": default, "next": f"help topic={name}.<action> has the full text",
                "actions": {one: {"older_name": tool, "fields": [f for f in tools[tool][2] if f not in fixed]}
                            for one, (tool, fixed) in chosen.items()}}
    if topic in tools:
        text, accepted = tool_texts.whole(topic, *tools[topic][1:])
        return {"tool": topic, "call": older.get(topic, [topic]), "text": text, "fields": accepted}
    raise ValueError(f"No help for {topic!r}. Call help without topic for the index")

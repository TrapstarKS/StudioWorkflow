"""One confirmed clone on the observer's live Edit model, using its existing run operation."""

import re
import secrets
import time

from . import instance_guards, mcp_batch, mcp_route


# The observer commits the first line as the undo label. Keep user data out of it.
CLONE = r'''
local function resolve(steps)
    local current = game
    for _, step in steps do
        local seen, found = 0, nil
        for _, child in current:GetChildren() do
            if child.Name == step[1] then
                seen += 1
                if seen == step[2] then
                    found = child
                    break
                end
            end
        end
        if not found then
            error("clone path or destination no longer exists", 0)
        end
        current = found
    end
    return current
end

local function segments(instance)
    local names = {}
    while instance ~= game do
        local parent, name = instance.Parent, instance.Name
        local count, index = 0, nil
        for _, sibling in parent:GetChildren() do
            if sibling.Name == name then
                count += 1
                if sibling == instance then
                    index = count
                end
            end
        end
        if not index then
            error("clone path changed during the operation", 0)
        end
        table.insert(names, 1, if count > 1 or name:match("~%d+$") then name .. "~" .. index else name)
        instance = parent
    end
    return names
end

local function check(instance)
    local class = instance.ClassName
    if class == "Script" or class == "LocalScript" or class == "ModuleScript" or instance:IsA("LuaSourceContainer") then
        error("the observer cannot preserve script identity when cloning scripts", 0)
    end
    if not instance.Archivable then
        error("clone requires Archivable on the entire tree", 0)
    end
end

local copy
local function clone()
    local source = resolve(sourceSteps)
    local parent = if parentSteps then resolve(parentSteps) else source.Parent
    local name = newName or source.Name
    if source.Parent == game or parent == game then
        error("clone under a service, not at the root", 0)
    end
    local ancestor = parent
    while ancestor do
        if ancestor == source then
            error("the clone destination must be outside the source", 0)
        end
        ancestor = ancestor.Parent
    end

    check(source)
    local descendants = source:GetDescendants()
    for _, child in descendants do
        check(child)
    end
    local candidate = source:Clone()
    if not candidate or candidate == source or candidate.Parent then
        error("Clone did not return a detached copy", 0)
    end
    copy = candidate
    copy.Name = name
    if copy.Name ~= name or copy.ClassName ~= source.ClassName or #copy:GetDescendants() ~= #descendants then
        error("the clone is incomplete", 0)
    end
    copy.Parent = parent
    if copy.Parent ~= parent or copy.Name ~= name then
        error("the clone did not keep its destination", 0)
    end
    local path, original = segments(copy), segments(source)
    return {
        clone_id = cloneId, path = table.concat(path, "."), path_segments = path,
        cloned_from = table.concat(original, "."), cloned_from_segments = original,
        name = name, class = copy.ClassName, children = #copy:GetChildren(), descendants = #descendants,
    }
end

local ok, result = pcall(clone)
if not ok then
    if copy then
        copy:Destroy()
    end
    error(result, 0)
end
return result
'''


def literal(text):
    """Every byte becomes exactly one decimal escape, including quotes, backslashes and newlines."""
    if not isinstance(text, str) or not text or "\0" in text:
        raise ValueError("clone names must be nonempty strings without NUL")
    return '"' + "".join(f"\\{byte:03d}" for byte in text.encode()) + '"'


def steps(path):
    if not mcp_batch.valid_path(path) or not (parts := mcp_batch.steps(path)):
        raise ValueError("clone needs a path to an instance")
    if any(index > 2**53 - 1 for _, index in parts):
        raise ValueError("clone ordinal out of range")
    return "{" + ",".join("{" + literal(name) + "," + str(index) + "}" for name, index in parts) + "}"


def code(fields, token):
    if not re.fullmatch("[0-9a-f]{16}", token):
        raise ValueError("invalid clone ID")
    if fields.keys() - {"path", "parent", "name"}:
        raise ValueError("clone takes only path, parent and name")
    source = steps(fields.get("path"))
    parent = steps(fields["parent"]) if "parent" in fields else "nil"
    name = literal(fields["name"]) if "name" in fields else "nil"
    return (f'local cloneId = "{token}"\nlocal sourceSteps = {source}\n'
            f'local parentSteps = {parent}\nlocal newName = {name}\n' + CLONE)


RESULT = {"clone_id", "path", "path_segments", "cloned_from", "cloned_from_segments", "name", "class", "children",
          "descendants"}


def identified(value, token, fields):
    return (isinstance(value, dict) and value.keys() == RESULT and value["clone_id"] == token
            and instance_guards.accepts_clone(value, fields))


def run(host, game, place, fields):
    """Caller checks confirmation and pins the route. The observer executes this once without a retry loop."""
    token = secrets.token_hex(8)
    try:
        script = code(fields, token)
    except ValueError as error:
        raise host.ToolError(f"{error}. {mcp_route.NOT_SENT}") from error
    mcp_batch.check_target(host, fields)
    report = host.live_write(game, place, "run", code=script, read_only=False)
    delivery = report.get("delivery") or {}
    status = delivery.get("status")
    changed = report.get("changed_instances")
    value = report.get("value")
    if (report.get("ok") is False and report.get("server_confirmed") is False and report.get("save_confirmed") is False
            and delivery.get("retry_safe") is False and type(changed) is int and report.get("read_only", False) is False):
        if report.get("local_ok") is False and isinstance(report.get("error"), dict) and value is None:
            if status == "failed" and changed == 0 or status in ("partial", "session_ended"):
                return {**report, "source": mcp_route.OBSERVER}
        if (changed > 0 and status in ("sent", "unconfirmed", "partial", "session_ended")
                and report.get("local_ok") is True and identified(value, token, fields)):
            return {**{k: v for k, v in report.items() if k != "value"}, "source": mcp_route.OBSERVER,
                    **{k: v for k, v in value.items() if k != "clone_id"}}
    host.LIVE_EDITS[(str(game.root), place)] = time.time()
    raise host.unreadable_observer_reply(True)

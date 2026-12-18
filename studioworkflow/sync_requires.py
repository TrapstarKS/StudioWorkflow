"""Static require targets of a Luau source, as the script files the Studio plugin names.

Only what can be read without running the code counts: a require whose argument is a chain of
plain names from script, game, workspace or a local bound once to such a chain. Everything else
is left out, so a caller never acts on a guess.
"""
import re

_TOKEN = re.compile(r"""
      (?P<skip>--\[(?P<comment>=*)\[.*?\](?P=comment)\]|--[^\n]*|\s+)
    | (?P<string>"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')
    | (?P<opaque>\[(?P<long>=*)\[.*?\](?P=long)\]|`(?:\\.|[^`\\])*`)
    | (?P<name>[A-Za-z_][A-Za-z0-9_]*)
    | (?P<number>[0-9][A-Za-z0-9_.]*)
    | (?P<other>.)
""", re.S | re.X)
_END = ("end", "")
# The plugin writes these names unescaped; any other name gets %XX escapes and is not resolved here.
_PLAIN = re.compile("[A-Za-z0-9_ -]*[A-Za-z0-9_-]")
_RESERVED = re.compile("con|prn|aux|nul|com[1-9]|lpt[1-9]", re.I)
_CHILD = ("WaitForChild", "FindFirstChild")
# After a chain, any of these means the expression goes on and is not that instance.
_CONTINUES = frozenset((".", ":", "[", "(", "{", ",", "+", "-", "*", "/", "%", "^", "<", ">", "=", "~", "and", "or"))


def _tokens(source):
    return [(match.lastgroup, match.group()) for match in _TOKEN.finditer(source) if match.lastgroup != "skip"]


def _child(parent, name):
    if parent is None or not _PLAIN.fullmatch(name) or _RESERVED.fullmatch(name):
        return None
    return (*parent, name)


def _text(token):
    """The value of a string literal without escapes, else None."""
    kind, text = token
    return text[1:-1] if kind == "string" and "\\" not in text else None


def _chain(tokens, index, script, bound):
    """(instance, next index). An instance is its names from the service down, () is game, None is unknown."""
    def at(offset):
        return tokens[index + offset] if index + offset < len(tokens) else _END

    kind, text = at(0)
    if kind != "name":
        return None, index
    value = {"script": script, "game": (), "workspace": ("Workspace",)}.get(text, bound.get(text))
    index += 1
    while value is not None:
        step, name = at(0)[1], at(1)
        if step == "." and name[0] == "name":
            if name[1] != "Parent":
                value = _child(value, name[1])
            else:
                value = value[:-1] if value else None
            index += 2
        elif step == "[" and _text(name) is not None and at(2)[1] == "]":
            value = _child(value, _text(name))
            index += 3
        elif step == ":" and name[0] == "name" and at(2)[1] == "(" and _text(at(3)) is not None:
            closing = 4
            if name[1] == "WaitForChild" and at(4)[1] == "," and at(5)[0] == "number":
                closing = 6  # a timeout
            if at(closing)[1] != ")":
                return None, index
            if name[1] in _CHILD:
                value = _child(value, _text(at(3)))
            elif name[1] == "GetService" and value == ():
                value = _child(value, _text(at(3)))
            else:
                return None, index
            index += closing + 1
        else:
            break
    return value, index


def _bindings(tokens):
    """How often each name is given a value: by an assignment, as a parameter or as a loop variable."""
    def at(index):
        return tokens[index] if index < len(tokens) else _END

    counts = {}

    def count(name):
        counts[name] = counts.get(name, 0) + 1

    for index, (kind, text) in enumerate(tokens):
        if kind != "name":
            continue
        end = index + 1
        if text == "function":
            while at(end)[1] not in ("(", "") and end - index < 16:
                end += 1
            depth = 0
            while end < len(tokens):
                depth += (tokens[end][1] == "(") - (tokens[end][1] == ")")
                if depth <= 0:
                    break
                if tokens[end][0] == "name":
                    count(tokens[end][1])
                end += 1
        elif text == "for":
            while at(end)[1] not in ("in", "=", "do", ""):
                if at(end)[0] == "name":
                    count(at(end)[1])
                end += 1
        else:
            # `a, b = ...` assigns both.
            while at(end)[1] == "," and at(end + 1)[0] == "name" and end - index < 64:
                end += 2
            if at(end)[1] == "=" and at(end + 1)[1] != "=":
                count(text)
    return counts


def targets(path, source):
    """Sorted paths of the ModuleScript files that the script stored at `path` requires statically."""
    *folders, name = path.split("/")
    script = (*folders, name.split(".")[0])
    tokens = _tokens(source)

    def at(index):
        return tokens[index] if index < len(tokens) else _END

    assigned = _bindings(tokens)
    bound, found = {}, set()
    for index, (kind, text) in enumerate(tokens):
        if kind != "name":
            continue
        if text == "local" and at(index + 1)[0] == "name" and at(index + 2)[1] == "=":
            name = at(index + 1)[1]
            value, end = _chain(tokens, index + 3, script, bound)
            following = at(end)
            # A name assigned twice may be another instance by the time it is used.
            if assigned.get(name) == 1 and following[0] not in ("string", "opaque") and following[1] not in _CONTINUES:
                bound[name] = value
            else:
                bound.pop(name, None)
        elif (text == "require" and at(index + 1)[1] == "("
              and (index == 0 or tokens[index - 1][1] not in (".", ":", "function"))):
            value, end = _chain(tokens, index + 2, script, bound)
            if value and len(value) > 1 and value != script and at(end)[1] == ")":
                found.add("/".join(value) + ".luau")
    return sorted(found)

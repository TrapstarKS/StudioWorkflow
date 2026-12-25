"""What the command line reads, and what it answers to a word it does not take."""

import argparse
import codecs
import difflib
import json
from pathlib import Path
import re
import sys

LIMIT = 1_048_576
# The command that does what a tool of the MCP server, or a word people try, is for.
COMMANDS = {
    "verify_sync": "verify", "check_syntax": "syntax", "wait_synced": "finish --path FILE", "rbxl_query": "rbxl",
    "pause": "pause-outbound", "pause_sync": "pause-outbound", "unpause": "unpause-outbound", "open": "studio-open",
    "close": "studio-close", "save": "studio-save --place PLACE", "saved": "studio-saved --place PLACE",
    "studio": "studio-open, studio-save, studio-saved or studio-close", "log": "console", "publish": "studio-publish",
}


def text_of(data, source):
    """PowerShell writes UTF-16 with a mark, editors a UTF-8 mark, and Python alone would read both in the code page.
    A console and an editor of one PC can use different code pages, so any other encoding is refused, never guessed."""
    marked = data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
    try:
        text = data.decode("utf-16" if marked else "utf-8-sig")
    except UnicodeDecodeError as error:
        found = f"it is not {'UTF-16' if marked else 'UTF-8'} text (byte 0x{data[error.start]:02x} at {error.start})"
        raise ValueError(f"Cannot read {source}: {found}. Nothing was run. Send it as UTF-8. In JSON a letter can also go "
                         "as \\u00e7.") from None
    return text.replace("\r\n", "\n")


def standard_input(limit=LIMIT):
    stream = getattr(sys.stdin, "buffer", None)
    if stream is None:
        return sys.stdin.read(limit + 1).removeprefix("\ufeff")
    data = stream.read(2 * limit + 3)  # UTF-16 takes two bytes for a letter
    if len(data) > 2 * limit + 2:
        raise ValueError(f"Standard input exceeds {limit} bytes")
    return text_of(data, "standard input")


def json_value(raw, option="--json", limit=LIMIT):
    """The value of a JSON option: the text itself, - for standard input or @FILE."""
    if raw == "-":
        raw = standard_input(limit)
    elif raw.startswith("@"):
        path = Path(raw[1:]).expanduser()
        try:
            with path.open("rb") as stream:
                raw = text_of(stream.read(2 * limit + 3), path)
        except OSError as error:
            raise ValueError(f"{option} cannot read {path}: {error.strerror or error}") from None
    if len(raw.encode("utf-8", "surrogatepass")) > limit:
        raise ValueError("JSON input exceeds 1 MiB" if limit == LIMIT else f"JSON input exceeds {limit} bytes")

    def unique(items):
        result = {}
        for name, value in items:
            if name in result:
                raise ValueError(f"Duplicate JSON field {name!r}")
            result[name] = value
        return result
    try:
        return json.loads(raw.removeprefix("\ufeff"), object_pairs_hook=unique)
    except json.JSONDecodeError as error:
        raise ValueError(f"{option} is not valid JSON: {error.msg} at line {error.lineno}, column {error.colno}, near "
                         f"{raw[max(0, error.pos - 15):error.pos + 15]!r}. A shell can drop the quotes: send it with "
                         f"{option} - on standard input or {option} @FILE.") from None


class Parser(argparse.ArgumentParser):
    """Says what to type in the message itself. The usage of a command can be longer than what a caller keeps."""

    commands = None

    def parse_args(self, args=None, namespace=None):
        args, rest = self.parse_known_args(args, namespace)
        if rest:  # without the usage, which here is only the list of commands
            self.exit(2, f"{self.prog}: error: unrecognized arguments: {' '.join(rest)}{self.advice(args, rest)}\n")
        return args

    def advice(self, args, rest):
        command = self.commands.choices.get(getattr(args, "command", None)) if self.commands else None
        if command is None:
            return ""
        options = [option for option in command._option_string_actions if option.startswith("--") and option != "--root"]
        said = []
        for before, word in zip([None, *rest], rest):
            if word.startswith("--"):
                near = difflib.get_close_matches(word.partition("=")[0], options, 1)
                if near:
                    said.append(f"Did you mean {near[0]}?")
            elif not word.startswith("-") and not str(before).startswith("--"):
                option = "--path" if re.search(r"[/\\]|\.luau$", word) else "--place"
                if option in options:
                    said.append(f"Name it: {option} {word}.")
        listed = ", ".join(option for option in options if option != "--help" and not option.startswith("--no-"))
        return ". " + " ".join([*dict.fromkeys(said), f"{args.command} takes {listed or 'no option'}."])

    def error(self, message):
        unknown = re.match(r"argument command: invalid choice: '([^']*)'", message)
        if unknown and self.commands:
            self.exit(2, f"{self.prog}: error: {self.unknown(unknown[1])}\n")
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {message}\n")

    def unknown(self, name):
        from .mcp_tools import SHORT
        tool = name.replace("-", "_")
        tools = {older for _, _, actions in SHORT.values() for older, _ in actions.values()} | SHORT.keys() - {"help"}
        said = [f"there is no command {name!r}."]
        if name == "mcp":
            said.append("The MCP server starts with python -m studioworkflow.mcp --root GAME.")
        elif tool in COMMANDS:
            said.append(f"Use {COMMANDS[tool]}.")
        else:
            known = {**{tool: f"call {tool}" for tool in tools}, **{command: command for command in self.commands.choices}}
            near = difflib.get_close_matches(name, known, 2) if tool not in tools else []
            if near:
                said.append(f"Did you mean {' or '.join(known[word] for word in near)}?")
        if tool in tools:
            said.append(f"The MCP tool runs with call {tool} --json '{{...}}'.")
        return " ".join([*said, "--help lists every command."])

"""Install an installation-scoped Studio plugin and optional login launcher."""

from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager
import hashlib
import http.client
import io
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import subprocess
import sys
import time
from types import SimpleNamespace
import uuid
import xml.etree.ElementTree as ET
import zlib

from . import bridge_ports, linux
from .bridge import Workspace, atomic_write, lock_file, read_text
from .bridge_ports import bind_failure, preflight, windows_port
from .config import CONFIG_NAME, read_config, validate_config, validate_places


PACKAGE_ROOT = Path(__file__).resolve().parent
SKILL_MARKER = "StudioWorkflow managed skill\n"
INSTRUCTIONS_START = "<!-- studioworkflow:start -->"
INSTRUCTIONS_END = "<!-- studioworkflow:end -->"
GITIGNORE_START = "# studioworkflow:start"
GITIGNORE_END = "# studioworkflow:end"
PLUGIN_METADATA_PREFIX = "StudioWorkflow installation metadata: "
PLUGIN_LOCK_NAME = ".studioworkflow-install.lock"


def parse_places(values):
    places = {}
    for value in values:
        if not isinstance(value, str):
            raise ValueError("Use alias=PLACE_ID for every place")
        name, separator, number = value.strip().partition("=")
        if not separator or not re.fullmatch(r"[0-9]+", number):
            raise ValueError("Use a safe lowercase alias and positive Place ID: lobby=123456")
        if name in places:
            raise ValueError("Duplicate place alias")
        places[name] = {"place_id": int(number)}
    return validate_places(places)


def local_app_data():
    """The real Local AppData, even when a host redirects LOCALAPPDATA for its child processes."""
    if sys.platform == "win32":
        import winreg
        try:
            # Explorer's registered folder is not redirected per process like the environment is.
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders") as key:
                folder = winreg.QueryValueEx(key, "Local AppData")[0]
            if folder and Path(folder).is_dir():
                return Path(folder)
        except OSError:
            pass
    value = os.environ.get("LOCALAPPDATA")
    return Path(value) if value else None


def user_home():
    """Hosts may redirect HOME/USERPROFILE for the processes they start."""
    local = local_app_data() if sys.platform == "win32" else None
    if local is not None and local.parent.name == "AppData":
        return local.parent.parent
    return Path.home()


def plugin_directory():
    if sys.platform == "darwin":
        settings = Path.home() / "Library/Roblox/GlobalSettings_13.xml"
        fallback = Path.home() / "Documents/Roblox/Plugins"
    elif sys.platform == "win32":
        local_data = local_app_data()
        if not local_data:
            raise ValueError("LOCALAPPDATA is unavailable; provide --plugins-dir")
        settings = Path(local_data) / "Roblox/GlobalSettings_13.xml"
        fallback = Path(local_data) / "Roblox/Plugins"
    elif sys.platform == "linux":
        # No Studio reads this folder. It keeps the port and Place ID of each installation apart, as on other systems.
        return linux.data_directory() / "plugins"
    else:
        raise ValueError("Studio plugin discovery supports macOS and Windows; provide --plugins-dir")
    if settings.exists():
        try:
            node = ET.parse(settings).find(".//QDir[@name='PluginsDir']")
        except ET.ParseError as error:
            raise ValueError(f"Invalid Roblox settings XML: {settings}") from error
        if node is not None and node.text and node.text.strip():
            return Path(os.path.expandvars(node.text.strip())).expanduser()
    return fallback


def free_port(excluded=()):
    if os.name == "nt":
        return windows_port(set(excluded))
    # Rejected candidates stay bound until the end, or the OS keeps handing back the
    # same port, reserved by an installation whose server is stopped.
    with ExitStack() as candidates:
        for _ in range(len(excluded) + 1):
            server = candidates.enter_context(socket.socket())
            server.bind(("127.0.0.1", 0))
            port = server.getsockname()[1]
            if port not in excluded:
                return port
    raise ValueError("Could not find an unreserved local port")


def _plugin_name(identity):
    return f"StudioWorkflow-{identity}.rbxmx"


def _plugin_metadata(config, source):
    return {"version": 1, "installation_id": config["installation_id"],
            "port": config["port"],
            "place_ids": sorted(place["place_id"] for place in config["places"].values()),
            "source_sha256": hashlib.sha256(source.encode("utf-8")).hexdigest()}


def _plugin_xml(config, key):
    source = (PACKAGE_ROOT / "observer.luau").read_text(encoding="utf-8")
    if source.count("__WORKFLOW_CONFIGURATION__") != 1:
        raise ValueError("Observer template must contain exactly one configuration token")
    embedded = {
        "endpoint": f"http://localhost:{config['port']}",
        "key": key,
        "places": {str(place["place_id"]): name for name, place in config["places"].items()},
        "controller_key": "StudioWorkflow_" + config["installation_id"],
    }
    encoded = json.dumps(embedded, ensure_ascii=True)
    delimiter = "=="
    while f"]{delimiter}]" in encoded:
        delimiter += "="
    expression = f"HttpService:JSONDecode([{delimiter}[{encoded}]{delimiter}])"
    source = source.replace("__WORKFLOW_CONFIGURATION__", expression)
    model = ET.Element("roblox", version="4")
    model.append(ET.Comment(PLUGIN_METADATA_PREFIX + json.dumps(_plugin_metadata(config, source), sort_keys=True)))
    instance = ET.SubElement(model, "Item", {"class": "Script", "referent": "RBX0"})
    properties = ET.SubElement(instance, "Properties")
    ET.SubElement(properties, "string", name="Name").text = "StudioWorkflow"
    ET.SubElement(properties, "ProtectedString", name="Source").text = source
    ET.SubElement(properties, "bool", name="Disabled").text = "false"
    output = ET.tostring(model, encoding="unicode")
    ET.fromstring(output)
    return output


def _installed_plugin_metadata(path):
    """Never returns the plugin's embedded authentication key."""
    identity = re.fullmatch(r"StudioWorkflow-([a-f0-9]{16})\.rbxmx", path.name)
    if identity is None or path.is_symlink() or not path.is_file():
        return None
    try:
        model = ET.fromstring(path.read_bytes(), parser=ET.XMLParser(target=ET.TreeBuilder(insert_comments=True)))
    except (ET.ParseError, OSError):
        return None
    items = model.findall(".//Item")
    if model.tag != "roblox" or len(items) != 1 or items[0].get("class") != "Script":
        return None
    name = items[0].find("Properties/string[@name='Name']")
    source_node = items[0].find("Properties/ProtectedString[@name='Source']")
    if name is None or name.text != "StudioWorkflow" or source_node is None or not source_node.text:
        return None
    source = source_node.text
    embedded = re.findall(r"HttpService:JSONDecode\(\[(=*)\[(.*?)\]\1\]\)", source, re.S)
    if len(embedded) != 1:
        return None
    try:
        configuration = json.loads(embedded[0][1])
        if (not isinstance(configuration, dict)
                or configuration.get("controller_key") != "StudioWorkflow_" + identity[1]
                or not isinstance(configuration.get("key"), str)
                or not configuration["key"]
                or not isinstance(configuration.get("endpoint"), str)
                or not isinstance(configuration.get("places"), dict)):
            return None
        endpoint = re.fullmatch(r"http://(?:localhost|127\.0\.0\.1):([0-9]+)", configuration["endpoint"])
        if endpoint is None:
            return None
        places = {}
        for place_id, alias in configuration["places"].items():
            if (not isinstance(place_id, str) or not re.fullmatch(r"[1-9][0-9]*", place_id)
                    or not isinstance(alias, str) or alias in places):
                return None
            places[alias] = {"place_id": int(place_id)}
        config = validate_config({"version": 1, "installation_id": identity[1],
                                  "port": int(endpoint[1]), "places": places})
    except (ValueError, TypeError):
        return None
    expected = _plugin_metadata(config, source)
    metadata = [node.text[len(PLUGIN_METADATA_PREFIX):] for node in model
                if node.tag is ET.Comment and (node.text or "").startswith(PLUGIN_METADATA_PREFIX)]
    # Older plugins have no metadata comment; their filename, controller key and
    # runtime configuration identify the same installation.
    if metadata:
        try:
            valid = len(metadata) == 1 and json.loads(metadata[0]) == expected
        except ValueError:
            valid = False
        if not valid:
            raise ValueError(f"StudioWorkflow plugin metadata differs from its source: {path}")
    return expected


@contextmanager
def _plugin_directory_locks(directories):
    with ExitStack() as locks:
        for directory in sorted(set(directories), key=str):
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / PLUGIN_LOCK_NAME
            if path.is_symlink() or (path.exists() and not path.is_file()):
                raise ValueError(f"Plugin installation lock must be a regular file: {path}")
            stream = locks.enter_context(path.open("a+b"))
            lock_file(stream)
        # Never unlink the lock files: concurrent lockers could end up split between
        # the old inode and a new file.
        yield


def _read_record(workspace):
    path = workspace.state / "installation.json"
    if not path.exists():
        return {}
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("Invalid installation record; no installed files were changed") from error
    if not isinstance(record, dict):
        raise ValueError("Invalid installation record")
    return record


def _record_matches(record, root, identity):
    if record and (record.get("root") != str(root) or record.get("installation_id") != identity):
        raise ValueError("Installation record belongs to another workspace")


def _owned_plugin(record, root, identity, written=None):
    """`written` is the hash of the plugin about to be installed. A setup killed before its record left it there."""
    _record_matches(record, root, identity)
    if not record.get("plugin"):
        return None
    plugin = Path(record["plugin"])
    directory = Path(record.get("plugin_directory", ""))
    if not plugin.is_absolute() or not directory.is_absolute():
        raise ValueError("Invalid plugin ownership record")
    expected = directory / _plugin_name(identity)
    if plugin != expected or plugin.is_symlink() or directory.resolve() != directory:
        raise ValueError("Plugin path differs from its recorded installation destination")
    if plugin.exists():
        actual = hashlib.sha256(plugin.read_bytes()).hexdigest()
        if actual not in (record.get("plugin_sha256"), written):
            raise ValueError("Installed plugin was replaced or changed; refusing to overwrite or delete it")
    return plugin


def _skill_files():
    """{path inside the skill folder: text}. SKILL.md is what an agent always reads; it names the pages."""
    folder = PACKAGE_ROOT / "skill"
    return {path.relative_to(folder).as_posix(): path.read_text(encoding="utf-8")
            for path in (folder / "SKILL.md", *sorted((folder / "pages").glob("*.md")))}


def _agent_files(root, agent):
    if agent is None:
        return {}
    if agent not in {"codex", "claude", "both"}:
        raise ValueError("Agent must be codex, claude or both")
    skill = _skill_files()
    changes = {}
    for name, document in (("codex", "AGENTS.md"), ("claude", "CLAUDE.md")):
        if agent not in {name, "both"}:
            continue
        directory = root / (".agents" if name == "codex" else ".claude") / "skills/studioworkflow"
        marker = directory / ".studioworkflow-owned"
        # A setup that failed leaves empty folders, and a killed one the temporary file of its first write.
        found = directory.exists() and any(not path.is_dir() and not path.name.startswith(".workflow-")
                                           for path in directory.rglob("*"))
        if found and (not marker.is_file() or marker.read_text(encoding="utf-8") != SKILL_MARKER):
            raise ValueError(f"An unrelated skill already exists at {directory}")
        if any(folder.is_symlink() or not folder.resolve().is_relative_to(root)
               for folder in (directory, directory / "pages")):
            raise ValueError("Agent skill directory escapes the workspace")
        # First: without it, a setup killed halfway would find an unrelated skill here when repeated.
        changes[marker] = SKILL_MARKER
        changes.update({directory / name: text for name, text in skill.items()})
        path = root / document
        if path.is_symlink():
            raise ValueError("Agent instructions must be a workspace file")
        content = path.read_text(encoding="utf-8") if path.exists() else ""
        block = (f"{INSTRUCTIONS_START}\n"
                 "For Roblox Studio source work in this workspace, read "
                 f"{'.agents' if name == 'codex' else '.claude'}/skills/studioworkflow/SKILL.md.\n"
                 f"{INSTRUCTIONS_END}")
        if content.count(INSTRUCTIONS_START) != content.count(INSTRUCTIONS_END) or content.count(INSTRUCTIONS_START) > 1:
            raise ValueError(f"Invalid StudioWorkflow instructions block in {path}")
        if INSTRUCTIONS_START in content:
            start = content.index(INSTRUCTIONS_START)
            end = content.index(INSTRUCTIONS_END, start) + len(INSTRUCTIONS_END)
            content = content[:start] + block + content[end:]
        else:
            content = content.rstrip() + ("\n\n" if content.strip() else "") + block + "\n"
        changes[path] = content
    return changes


MARKETPLACE_NAME = "studioworkflow-local"


def claude_plugin(output=None, *, install=False, config_dirs=()):
    """A local Claude Code marketplace with the plugin. The MCP server finds the workspace from the
    directory Claude Code was opened in, so one plugin serves every game."""
    from . import __version__
    from .mcp_transport import interpreter
    output = Path(output or user_home() / ".studio-workflow" / "claude-marketplace").expanduser().resolve()
    plugin = output / "plugins" / "studioworkflow"
    contents = {**{f"skills/studioworkflow/{name}": text for name, text in _skill_files().items()},
                "commands/setup.md": (PACKAGE_ROOT / "claude/setup.md").read_text(encoding="utf-8")}
    python, extra = interpreter()
    # Saved deny rules and hooks name the longer tools, so the short list stays the user's choice.
    server = {"mcpServers": {"studioworkflow": {"command": python, "args": ["-m", "studioworkflow.mcp"],
                                                **({"env": extra} if extra else {})}}}
    # Claude Code caches plugins by version, so the version includes a digest of the contents.
    digest = hashlib.sha256(json.dumps([contents, server], sort_keys=True).encode("utf-8")).hexdigest()[:10]
    version = f"{__version__}+{digest}"
    description = ("Roblox games without opening Studio: Team Create sync of scripts to local files, live DataModel "
                   "editing, Roblox Studio control and MCP proxy, and Open Cloud tools.")
    files = {
        output / ".claude-plugin" / "marketplace.json": {
            "name": MARKETPLACE_NAME, "owner": {"name": "StudioWorkflow"},
            "description": "StudioWorkflow for this computer (points at the local StudioWorkflow installation)",
            "plugins": [{"name": "studioworkflow", "source": "./plugins/studioworkflow",
                         "description": description, "version": version}],
        },
        plugin / ".claude-plugin" / "plugin.json": {
            "name": "studioworkflow", "version": version, "description": description,
            "author": {"name": "TrapstarKS"}, "homepage": "https://github.com/TrapstarKS/StudioWorkflow",
        },
        plugin / ".mcp.json": server,
    }
    for path, content in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps(content, indent=2) + "\n", 0o644)
    for relative, text in contents.items():
        (plugin / relative).parent.mkdir(parents=True, exist_ok=True)
        atomic_write(plugin / relative, text, 0o644)
    result = {"marketplace": str(output), "plugin": str(plugin), "version": version, "python": sys.executable}
    commands = [["plugin", "marketplace", "add", str(output)],
                ["plugin", "install", f"studioworkflow@{MARKETPLACE_NAME}"]]
    if not install:
        prefixes = [f"set CLAUDE_CONFIG_DIR={directory}&& " if os.name == "nt" else f"CLAUDE_CONFIG_DIR={directory} "
                    for directory in config_dirs] or [""]
        result["next"] = [prefix + subprocess.list2cmdline(["claude", *command])
                          for prefix in prefixes for command in commands]
        return result
    import shutil
    claude = shutil.which("claude")
    if claude is None:
        raise ValueError("Claude Code (claude) is not on PATH; run claude-plugin without --install and follow 'next'")
    result["installs"] = [_install_plugin(claude, commands, directory) for directory in (config_dirs or [None])]
    result["installed"] = all(install["ok"] for install in result["installs"])
    result["next"] = "Restart Claude Code; the studioworkflow tools and skill load in any StudioWorkflow game folder."
    return result


def _plugin_disabled(listing, name):
    """Parses the Status line of the plugin's block in `claude plugin list`."""
    inside = False
    for line in listing.splitlines():
        stripped = line.strip()
        entry = stripped.lstrip("❯>*- ").strip()
        if "@" in entry and ":" not in entry:
            inside = entry == name
            continue
        if inside and stripped.lower().startswith("status:"):
            return "disabled" in stripped.lower()
    return False


def _install_plugin(claude, commands, config_dir=None):
    environment = dict(os.environ)
    if config_dir:
        environment["CLAUDE_CONFIG_DIR"] = str(Path(config_dir).expanduser().resolve())

    def run(*arguments):
        done = subprocess.run([claude, *arguments], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", env=environment)
        return {"command": " ".join(arguments), "ok": done.returncode == 0, "output": (done.stdout + done.stderr).strip()}

    listing = run("plugin", "marketplace", "list")
    first = (["plugin", "marketplace", "update", MARKETPLACE_NAME] if MARKETPLACE_NAME in listing["output"]
             else commands[0])
    steps = [run(*first)]
    installed = f"studioworkflow@{MARKETPLACE_NAME}" in run("plugin", "list")["output"]
    steps.append(run("plugin", "update", commands[1][-1]) if installed else run(*commands[1]))
    # An update keeps a disabled plugin disabled, and then none of its tools load.
    if _plugin_disabled(run("plugin", "list")["output"], commands[1][-1]):
        steps.append(run("plugin", "enable", commands[1][-1]))
    return {"config_dir": environment.get("CLAUDE_CONFIG_DIR", "default"), "ok": all(s["ok"] for s in steps),
            "steps": [{**step, "output": step["output"][-400:]} for step in steps]}


def _gitignore_content(root, plugin):
    path = root / ".gitignore"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("Workspace .gitignore must be a regular file")
    content = read_text(path) or ""
    patterns = ["/studio-workflow.json", "/.studio-workflow/", "/studio/"]
    if plugin.is_relative_to(root):
        relative = plugin.relative_to(root).as_posix()
        patterns.append("/" + re.sub(r"([\\*?\[\]#! ])", r"\\\1", relative))
    block = "\n".join([GITIGNORE_START, *patterns, GITIGNORE_END])
    if content.count(GITIGNORE_START) != content.count(GITIGNORE_END) or content.count(GITIGNORE_START) > 1:
        raise ValueError("Invalid StudioWorkflow block in workspace .gitignore")
    if GITIGNORE_START in content:
        start = content.index(GITIGNORE_START)
        try:
            end = content.index(GITIGNORE_END, start) + len(GITIGNORE_END)
        except ValueError as error:
            raise ValueError("Invalid StudioWorkflow block in workspace .gitignore") from error
        return content[:start] + block + content[end:]
    separator = ("\n" if content.endswith("\n") else "\n\n") if content else ""
    return content + separator + block + "\n"


def _write_transaction(changes, after=None, *, expected=None):
    previous = {}
    for path in changes:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"Installation destination is not a regular file: {path}")
        previous[path] = (read_text(path), path.stat().st_mode & 0o777) if path.exists() else None
        if expected is not None and expected[path] != (previous[path][0] if previous[path] else None):
            raise ValueError("Installation changed during startup preparation")
    written = []
    try:
        for path, content in changes.items():
            if expected is None:
                atomic_write(path, content)
            elif content is None:
                if path.is_symlink() or read_text(path) != expected[path]:
                    raise ValueError("Startup launcher changed during migration")
                path.unlink()
            else:
                atomic_write(path, content, previous=expected[path])
            written.append(path)
        return after() if after is not None else None
    except BaseException as error:
        for path in reversed(written):
            old = previous[path]
            try:
                if path.is_symlink() or read_text(path) != changes[path]:
                    error.add_note("Installation changed during rollback. Check installed files.")
                    continue
                if old is None:
                    path.unlink(missing_ok=True)
                else:
                    atomic_write(path, old[0], old[1])
            except (OSError, UnicodeError):
                error.add_note("Installation rollback failed. Check installed files.")
        raise


def configure(root, places, *, port=None, plugins_dir=None, auto_sync=None, debounce=None, agent=None,
              package_owner=None, package_key_file=None):
    root = Path(root).expanduser().resolve()
    if root.exists() and not root.is_dir():
        raise ValueError("Workspace root must be a directory")
    places = validate_places(places)
    config_path = root / CONFIG_NAME
    old = read_config(root) if config_path.exists() else {}
    if old:
        for name, definition in places.items():
            existing = old["places"].get(name)
            if existing and existing["place_id"] != definition["place_id"]:
                raise ValueError(f"Place alias {name} already belongs to Place ID {existing['place_id']}; use a new workspace rather than reassigning it")
        places = validate_places({**old["places"], **places})
    config = dict(old) if old else {
        # Automatic allocation happens under the shared plugin-directory lock.
        "version": 1, "port": 1024 if port is None else port,
        "installation_id": uuid.uuid4().hex[:16], "places": places,
    }
    config["places"] = places
    for name, value in (("port", port), ("auto_sync", auto_sync), ("sync_debounce_seconds", debounce),
                        ("package_owner", package_owner), ("package_api_key_file", package_key_file)):
        if value is not None:
            config[name] = value
    config = validate_config(config)
    config["minimum_observer_protocol"] = 3
    state = root / ".studio-workflow"
    if not state.resolve().is_relative_to(root):
        raise ValueError("Workspace state directory escapes the workspace")
    key_path = state / "key"
    key = key_path.read_text(encoding="utf-8").strip() if key_path.exists() else secrets.token_urlsafe(32)
    if not key or len(key) > 1024 or any(ord(character) < 32 for character in key):
        raise ValueError("Invalid workspace authentication key")
    record_path = state / "installation.json"
    temporary_workspace = SimpleNamespace(root=root, state=state)
    record = _read_record(temporary_workspace)
    written = hashlib.sha256(_plugin_xml(config, key).encode("utf-8")).hexdigest()
    owned = _owned_plugin(record, root, config["installation_id"], written)
    directory = Path(plugins_dir) if plugins_dir is not None else (
        owned.parent if owned is not None else plugin_directory())
    directory = directory.expanduser().resolve()
    if directory.exists() and not directory.is_dir():
        raise ValueError("Plugin destination must be a directory")
    plugin = directory / _plugin_name(config["installation_id"])

    def unowned():
        return plugin.exists() and plugin != owned and hashlib.sha256(plugin.read_bytes()).hexdigest() != written
    if unowned():
        raise ValueError("Plugin destination already contains an unowned file")
    changes = _agent_files(root, agent)
    changes[root / ".gitignore"] = _gitignore_content(root, plugin)
    directories = [directory, owned.parent] if owned is not None else [directory]
    with _plugin_directory_locks(directories):
        current = read_config(root) if config_path.exists() else {}
        if current != old or _read_record(temporary_workspace) != record:
            raise ValueError("Workspace installation changed during setup; run init again")
        if key_path.exists() and key_path.read_text(encoding="utf-8").strip() != key:
            raise ValueError("Workspace authentication changed during setup; run init again")
        _owned_plugin(record, root, config["installation_id"], written)
        if unowned():
            raise ValueError("Plugin destination already contains an unowned file")
        reserved_ports = set()
        place_ids = {place["place_id"] for place in places.values()}
        for existing in sorted(directory.glob("StudioWorkflow-*.rbxmx")):
            if existing in (owned, plugin):
                continue
            metadata = _installed_plugin_metadata(existing)
            if metadata is None:
                continue
            overlap = place_ids.intersection(metadata["place_ids"])
            if overlap:
                raise ValueError(f"Place ID(s) {', '.join(map(str, sorted(overlap)))} already belong to {existing}; use its workspace or uninstall that installation first")
            reserved_ports.add(metadata["port"])
        if not old and port is None:
            config["port"] = free_port(reserved_ports)
        elif config["port"] in reserved_ports:
            raise ValueError(f"Port {config['port']} is already configured by another StudioWorkflow plugin; choose a different --port")
        source = _plugin_xml(config, key)
        next_record = {**record, "root": str(root), "installation_id": config["installation_id"],
                       "plugin": str(plugin), "plugin_directory": str(directory),
                       "plugin_sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
                       "python_executable": sys.executable, "module_directory": str(PACKAGE_ROOT.parent),
                       "command": [sys.executable, "-m", "studioworkflow", "--root", str(root)]}
        changes.update({config_path: json.dumps(config, indent=2) + "\n", key_path: key,
                        plugin: source, record_path: json.dumps(next_record, indent=2) + "\n"})
        database = state / "index.sqlite3"
        database_existed = database.exists()
        try:
            workspace = _write_transaction(changes, after=lambda: Workspace(root))
        except BaseException:
            if not database_existed:
                for suffix in ("", "-wal", "-shm"):
                    Path(str(database) + suffix).unlink(missing_ok=True)
            raise
        if owned is not None and owned != plugin:
            owned.unlink(missing_ok=True)
    return workspace, plugin


def module_environment():
    environment = dict(os.environ)
    tool_root = str(PACKAGE_ROOT.parent)
    existing = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = tool_root + (os.pathsep + existing if existing else "")
    environment["PYTHONUNBUFFERED"] = "1"
    return environment


def _windows_startup_folder():
    import ctypes
    folder_id = (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID("B97D20BB-F46A-4C97-BA10-5E3608430854").bytes_le)
    get_folder = ctypes.WinDLL("shell32").SHGetKnownFolderPath
    get_folder.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
    get_folder.restype = ctypes.c_long
    free = ctypes.WinDLL("ole32").CoTaskMemFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = None
    path = ctypes.c_wchar_p()
    try:
        status = get_folder(folder_id, 0, None, ctypes.byref(path))
        if status or not path.value or not Path(path.value).is_absolute():
            raise ValueError(f"Cannot resolve Windows Startup folder (HRESULT 0x{status & 0xffffffff:08X})")
        return Path(path.value)
    finally:
        free(path)


def _startup_path(workspace):
    identity = workspace.config["installation_id"]
    if sys.platform == "darwin":
        return Path.home() / "Library/LaunchAgents" / f"local.studioworkflow.{identity}.plist"
    if sys.platform == "win32":
        return _windows_startup_folder() / f"StudioWorkflow-{identity}.vbs"
    if sys.platform == "linux":
        return linux.unit_path(identity)
    raise ValueError("Login startup supports Windows, macOS and Linux")


def _vbs_string(value):
    fragments = []
    literal = ""
    for character in str(value):
        if 32 <= ord(character) <= 126:
            literal += character.replace('"', '""')
            continue
        if literal:
            fragments.append('"' + literal + '"')
            literal = ""
        encoded = character.encode("utf-16-le")
        for offset in range(0, len(encoded), 2):
            fragments.append(f"ChrW({int.from_bytes(encoded[offset:offset + 2], 'little')})")
    if literal or not fragments:
        fragments.append('"' + literal + '"')
    return " & ".join(fragments)


# launchd restarts a supervisor that crashed. One that a stop request ended stays ended until the next login.
MAC_KEEP_ALIVE = {"SuccessfulExit": False}


def _launcher_source(workspace, *, python_path=None, executable=None, keep_alive=MAC_KEEP_ALIVE):
    arguments = [executable or sys.executable, "-m", "studioworkflow", "--root", str(workspace.root), "run"]
    if sys.platform == "darwin":
        import plistlib
        return plistlib.dumps({
            "Label": f"local.studioworkflow.{workspace.config['installation_id']}",
            "ProgramArguments": arguments, "WorkingDirectory": str(workspace.root),
            "RunAtLoad": True, "KeepAlive": keep_alive, "ThrottleInterval": 10,
            # Without it launchd slows the CPU and the disk of the bridge down. True is the file of 1.7.2 and older.
            **({} if keep_alive is True else {"ProcessType": "Interactive"}),
            "EnvironmentVariables": {"PYTHONPATH": module_environment()["PYTHONPATH"], "PYTHONUNBUFFERED": "1"},
            "StandardOutPath": str(workspace.state / "launcher.log"),
            "StandardErrorPath": str(workspace.state / "launcher-error.log"),
        }).decode("utf-8")
    if sys.platform == "linux":
        return linux.unit_source(workspace.root, arguments, {
            "PYTHONPATH": str(python_path or PACKAGE_ROOT.parent), "PYTHONUNBUFFERED": "1"})
    command = subprocess.list2cmdline(arguments)
    return ("Set shell = CreateObject(\"WScript.Shell\")\n"
            f"shell.CurrentDirectory = {_vbs_string(workspace.root)}\n"
            f"shell.Environment(\"PROCESS\")(\"PYTHONPATH\") = {_vbs_string(python_path or PACKAGE_ROOT.parent)}\n"
            f"shell.Run {_vbs_string(command)}, 0, False\n")


def _launcher_text(path):
    if not path.is_absolute() or path.is_symlink() or path.resolve() != path:
        raise ValueError("Startup path must be absolute and cannot redirect to another file")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 131072:
        raise ValueError("Startup launcher must be a regular, unlinked file under 128 KiB")
    try:
        return read_text(path)
    except UnicodeError:
        raise ValueError("Startup destination contains an unrecognized file") from None


def _verified_launcher(path, record, written=None):
    text = _launcher_text(path)
    if text is not None and text != written and hashlib.sha256(text.encode()).hexdigest() != record.get("startup_sha256"):
        raise ValueError("Startup launcher was replaced or changed; refusing to overwrite or delete it")
    return text


def _launcher_module(workspace, record, text):
    # Match generated launchers byte for byte without evaluating VBScript or importing their modules.
    if sys.platform == "darwin":
        # Up to 1.7.2 KeepAlive was simply true.
        if text in (_launcher_source(workspace), _launcher_source(workspace, keep_alive=True)):
            return PACKAGE_ROOT.parent
        return None
    for executable in {sys.executable, record.get("python_executable")}:
        if not executable or not Path(executable).is_absolute():
            continue
        paths = [PACKAGE_ROOT.parent]
        if record.get("module_directory"):
            paths.append(Path(record["module_directory"]))
        venv = Path(executable).parent.parent
        if venv.name == ".venv" and Path(executable).parent.name.lower() == "scripts":
            paths.extend([venv.parent, venv / "Lib/site-packages"])
        elif venv.name == ".venv" and sys.platform == "linux":
            paths.extend([venv.parent, *venv.glob("lib/python3.*/site-packages")])
        for module in paths:
            if not module.is_absolute():
                continue
            if text == _launcher_source(workspace, python_path=module, executable=executable):
                return module
    return None


def package_version(module):
    """The version in the copy of this package under `module`, read without importing it, or None."""
    if module.drive.startswith("\\\\") or module.resolve() != module:
        return None
    init = module / "studioworkflow/__init__.py"
    if not init.is_file() or init.resolve() != init:
        return None
    with init.open("rb") as stream:
        version = re.search(rb"""(?m)^__version__ = ["']([0-9]{1,5}(?:\.[0-9]{1,5}){2})["']\r?$""", stream.read(8192))
    return version[1].decode("ascii") if version else None


def other_copy(workspace):
    """(version, Python) of the StudioWorkflow that set this workspace up. None when it is this copy, or when it is not
    there to be used. Only for a message: nothing here runs it."""
    try:
        record = _read_record(workspace)
        _record_matches(record, workspace.root, workspace.config["installation_id"])
        module, python = Path(record["module_directory"]), Path(record["python_executable"])
        if not module.is_absolute() or module == PACKAGE_ROOT.parent or not python.is_absolute():
            return None
        version = package_version(module)
        return (version, str(python)) if version and python.is_file() else None
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        return None


def startup_status(workspace):
    """Report the actual login target. Never start a process or load code from it."""
    from . import __version__
    result = {"path": None, "python_path": None, "version": None, "current": False,
              "plugin_version": None, "package_version": __version__}
    try:
        if failure := bind_failure(workspace):
            result["bind_failure"] = failure
            result["warning"] = failure["error"] + " " + failure["action"]
        record = _read_record(workspace)
        _record_matches(record, workspace.root, workspace.config["installation_id"])
        result["plugin_version"] = _recorded_plugin_release(record)[1]
        if not record.get("startup"):
            return dict(result, configured=False)
        result["configured"] = True
        path = _startup_path(workspace)
        result["path"] = str(path)
        text = _launcher_text(path)
        if text is None:
            return dict(result, warning="Login launcher is missing from the system startup folder")
        module = _launcher_module(workspace, record, text)
        if module is None:
            return dict(result, warning="Cannot identify the login launcher. Check its ownership and Python path.")
        result["python_path"] = str(module)
        result["version"] = package_version(module)
        if (path != Path(record["startup"]) or record.get("startup_platform") != sys.platform
                or hashlib.sha256(text.encode()).hexdigest() != record.get("startup_sha256")):
            result["warning"] = "The login launcher differs from the installation record"
        elif text != _launcher_source(workspace) or result["version"] != __version__:
            result["warning"] = "The login launcher uses different or unverified Python code"
        else:
            result["current"] = True
    except (OSError, ValueError, TypeError, RuntimeError, KeyError):
        result["warning"] = "Cannot verify the login launcher or its package version"
    return result


def _startup_plan(workspace, *, refresh=False):
    destination = _startup_path(workspace)
    record_path = workspace.state / "installation.json"
    record_text = read_text(record_path)
    record = _read_record(workspace)
    _record_matches(record, workspace.root, workspace.config["installation_id"])
    if record_text != read_text(record_path):
        raise ValueError("Installation record changed during startup preparation")
    prior = Path(record["startup"]) if record.get("startup") else None
    if prior and (record.get("startup_platform") != sys.platform or prior.name != destination.name):
        raise ValueError("Startup path differs from its recorded installation destination")
    source = _launcher_source(workspace)
    next_record = {**record, "root": str(workspace.root), "installation_id": workspace.config["installation_id"],
                   "startup": str(destination), "startup_platform": sys.platform,
                   "startup_sha256": hashlib.sha256(source.encode()).hexdigest()}
    changes = {destination: source, record_path: json.dumps(next_record, indent=2) + "\n"}
    if not prior:
        # A launcher without a record belongs to nobody, so a setup killed in between could not be repeated.
        changes = dict(reversed(changes.items()))
    expected = {record_path: record_text}
    if prior == destination:
        expected[destination] = _verified_launcher(destination, record, source)
        if refresh and expected[destination] is None:
            raise ValueError("Recorded login launcher is missing. Use init --startup to explicitly enable login again.")
    else:
        existing = expected[destination] = _launcher_text(destination)
        if prior:
            legacy = Path("Microsoft/Windows/Start Menu/Programs/Startup")
            if sys.platform != "win32" or prior.parent.parts[-len(legacy.parts):] != legacy.parts:
                raise ValueError("Recorded launcher is outside the legacy Startup folder")
            old = _verified_launcher(prior, record)
            if old is None or _launcher_module(workspace, record, old) is None:
                raise ValueError("Cannot verify the legacy launcher for this workspace")
            changes[prior] = None
            expected[prior] = old
        if existing is not None and (not prior or _launcher_module(workspace, record, existing) is None):
            raise ValueError("Startup destination already contains an unowned file")
    return destination, changes, expected


def _unloaded(service):
    """Take a service out of launchd. False when it stays there. bootout answers 36, or 3 once the service is gone,
    while the supervisor still closes the bridge."""
    def loaded():
        return subprocess.run(["launchctl", "print", service], stdin=subprocess.DEVNULL,
                              capture_output=True).returncode == 0
    if not loaded():
        return True
    answer = subprocess.run(["launchctl", "bootout", service], stdin=subprocess.DEVNULL, capture_output=True)
    deadline = time.monotonic() + (30 if answer.returncode in (0, 3, 36) else 0)
    while loaded():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)
    return True


def install_startup(workspace, *, before_launch=None, after_launch=None):
    destination, changes, expected = _startup_plan(workspace, refresh=before_launch is not None)

    def activate():
        if _launcher_text(destination) != changes[destination]:
            raise ValueError("Login launcher changed after restart preparation")
        if before_launch:
            before_launch()
            if _launcher_text(destination) != changes[destination]:
                raise ValueError("Login launcher changed during bridge shutdown")
        if sys.platform == "darwin":
            domain = f"gui/{os.getuid()}"
            service = domain + f"/local.studioworkflow.{workspace.config['installation_id']}"
            if not _unloaded(service):
                subprocess.run(["launchctl", "bootout", service], check=True)
            for delay in (0.5, 2, None):
                loaded = subprocess.run(["launchctl", "bootstrap", domain, str(destination)])
                # 5 and 37: launchd is still removing the previous copy of this service.
                if loaded.returncode not in (5, 37) or delay is None:
                    break
                time.sleep(delay)
            if loaded.returncode:
                raise subprocess.CalledProcessError(loaded.returncode, "launchctl bootstrap")
        elif sys.platform == "linux":
            if not before_launch:
                _stop_supervisor(workspace)
            linux.activate(destination, fresh=expected[destination] is None)
        else:
            subprocess.run(["wscript.exe", "//B", str(destination)], check=True, timeout=10)
        if after_launch:
            after_launch()
    _write_transaction(changes, after=activate, expected=expected)
    if sys.platform == "linux":
        linux.outlive_logout()
    return destination


def remove_startup(workspace):
    from .supervisor import request_stop
    record = _read_record(workspace)
    _record_matches(record, workspace.root, workspace.config["installation_id"])
    if not record.get("startup"):
        request_stop(workspace.state / "supervisor.stop", workspace.config["installation_id"], command="uninstall")
        return
    destination = Path(record["startup"])
    if record.get("startup_platform") != sys.platform or destination != _startup_path(workspace):
        raise ValueError("Startup path differs from its recorded installation destination")
    _verified_launcher(destination, record)
    request_stop(workspace.state / "supervisor.stop", workspace.config["installation_id"], command="uninstall")
    if sys.platform == "darwin":
        service = f"gui/{os.getuid()}/local.studioworkflow.{workspace.config['installation_id']}"
        if not _unloaded(service):
            subprocess.run(["launchctl", "bootout", service], check=True)
    elif sys.platform == "linux":
        linux.deactivate(destination)
    destination.unlink(missing_ok=True)
    for name in ("startup", "startup_platform", "startup_sha256"):
        record.pop(name, None)
    atomic_write(workspace.state / "installation.json", json.dumps(record, indent=2) + "\n")


def uninstall(workspace):
    record = _read_record(workspace)
    plugin = _owned_plugin(record, workspace.root, workspace.config["installation_id"])
    remove_startup(workspace)
    if plugin is not None:
        plugin.unlink(missing_ok=True)
    record = _read_record(workspace)
    for name in ("plugin", "plugin_directory", "plugin_sha256"):
        record.pop(name, None)
    if record:
        atomic_write(workspace.state / "installation.json", json.dumps(record, indent=2) + "\n")


def _recorded_plugin_release(record):
    """Read the marker only from a copy matching the recorded destination and full hash."""
    if not record.get("plugin"):
        return None, None
    try:
        path = Path(record["plugin"])
        directory = Path(record["plugin_directory"])
        if (not path.is_absolute() or path.drive.startswith("\\\\")
                or path != directory / _plugin_name(record["installation_id"])
                or path.resolve() != path or not path.is_file()):
            return None, None
        with path.open("rb") as stream:
            xml = stream.read(2 * 1024 * 1024 + 1)
        if len(xml) > 2 * 1024 * 1024 or hashlib.sha256(xml).hexdigest() != record.get("plugin_sha256"):
            return None, None
        source = ET.fromstring(xml).findtext("./Item/Properties/ProtectedString[@name='Source']") or ""
        versions = re.findall(r'(?m)^local pluginVersion = "([0-9]{1,5}(?:\.[0-9]{1,5}){2})"$', source)
        return record["plugin_sha256"], versions[0] if len(versions) == 1 else None
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, ET.ParseError):
        return None, None


def plugin_state(root, *, require_bridge=None):
    from . import __version__
    root = Path(root).expanduser().resolve()
    config = read_config(root)
    state = root / ".studio-workflow"
    record = _read_record(SimpleNamespace(root=root, state=state))
    _record_matches(record, root, config["installation_id"])
    plugin = Path(record["plugin"]) if record.get("plugin") else None
    installed = plugin is not None and plugin.is_file()
    if require_bridge is None:
        key = (state / "key").read_text(encoding="utf-8").strip()
    else:
        port = config["port"]
        owner = bridge_ports.health_owner(require_bridge, port)
        if (owner is None or owner != require_bridge.verified_owner
                or state != require_bridge.state or config != require_bridge.config):
            raise ValueError("Cannot verify plugin without workspace bridge ownership")
        key = bridge_ports.health_key(state)
        if bridge_ports.health_owner(require_bridge, port) != owner:
            raise ValueError("Workspace bridge changed during plugin verification")
    expected = hashlib.sha256(_plugin_xml(config, key).encode("utf-8")).hexdigest()
    digest, version = _recorded_plugin_release(record)
    current = installed and not plugin.is_symlink() and digest == expected
    return {"installed": installed, "current": current,
            "version": version, "package_version": __version__,
            "installed_from": record.get("module_directory")}


LOOPBACK_LISTENERS = (b"\0\0\0\0", b"\x7f\0\0\x01")  # 0.0.0.0 and 127.0.0.1 as the TCP table stores them


def port_listening(port):
    """Reads the Windows TCP table, because a refused local connect takes about 2 s there (Windows retries
    the SYN). None elsewhere, where a refused connect fails at once."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    try:
        table = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    except (OSError, AttributeError):
        return None
    table.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL, wintypes.ULONG, ctypes.c_int,
                      wintypes.ULONG]
    table.restype = wintypes.DWORD
    size = wintypes.DWORD(4096)
    for _ in range(4):  # the table can grow between the size query and the copy
        if not 4 <= size.value <= 4 * 1024 * 1024:
            return None
        buffer = ctypes.create_string_buffer(size.value)
        status = table(buffer, ctypes.byref(size), False, socket.AF_INET, 0, 0)  # TCP_TABLE_BASIC_LISTENER
        if status == 0:
            break
        if status != 122:  # ERROR_INSUFFICIENT_BUFFER
            return None
    else:
        return None
    count = wintypes.DWORD.from_buffer(buffer).value
    if count > (len(buffer) - 4) // 20:
        return None
    # MIB_TCPROW: state, local address, local port (network order, low 16 bits), remote address, remote port
    for _, address, local_port, _, _ in (wintypes.DWORD * 5 * count).from_buffer(buffer, 4):
        if socket.ntohs(local_port & 0xFFFF) == port and address.to_bytes(4, "little") in LOOPBACK_LISTENERS:
            return True
    return False


HEALTH_LIMIT = 2 * 1024 * 1024


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


class _HealthReader(io.RawIOBase):
    """Bound every socket read, including slow headers and chunk framing."""
    def __init__(self, sock, deadline):
        self.sock = sock
        self.deadline = deadline
        self.remaining = HEALTH_LIMIT + 65536
        self.stream = sock.makefile("rb", buffering=0)

    def readable(self):
        return True

    def readinto(self, buffer):
        if self.remaining <= 0:
            raise ValueError("Health response too large")
        self.sock.settimeout(_remaining(self.deadline))
        count = self.stream.readinto(memoryview(buffer)[:self.remaining])
        self.remaining -= count
        return count

    def close(self):
        try:
            if hasattr(self, "stream"):
                self.stream.close()
        finally:
            super().close()


def _health_response(sock, deadline, **options):
    # HTTPResponse only needs makefile("rb"). Keep the socket alive through HTTP/1.0 close.
    source = SimpleNamespace(makefile=lambda mode: io.BufferedReader(_HealthReader(sock, deadline)))
    return http.client.HTTPResponse(source, **options)


def _valid_health(health):
    if not isinstance(health, dict) or health.get("ok") is not True or "error" in health:
        return False
    if health.get("code") is not None and not isinstance(health["code"], dict):
        return False
    places = health.get("status")
    if places is None:
        return True
    if not isinstance(places, dict):
        return False
    for item in places.values():
        if not isinstance(item, dict) or not isinstance(item.get("state"), str):
            return False
        age = item.get("heartbeat_age_seconds")
        if age is not None and (type(age) not in (int, float) or not math.isfinite(age)):
            return False
    return True


def probe_bridge(workspace, timeout, *, on_verified=None, connect_timeout=None, include_status=True):
    """Return (health, problem). Never forward a peer's headers, error text or exception.

    An explicit connect budget leaves timeout for the reply.
    """
    port = workspace.config.get("port")
    if type(port) is not int or not 1024 <= port <= 65535:
        return None, "unverified_owner"
    if type(timeout) not in (int, float) or not 0 < timeout <= 30:
        return None, "timeout"
    if connect_timeout is not None and (type(connect_timeout) not in (int, float) or not 0 < connect_timeout <= 30):
        return None, "timeout"
    deadline = time.monotonic() + timeout + (connect_timeout or 0)
    try:
        listening = port_listening(port)
        if listening is False:
            return None, "not_running"
        owner = bridge_ports.health_owner(workspace, port)
        if owner is None:
            return None, "unverified_owner" if listening is True else "no_owner"
        remaining = _remaining(deadline)
        connect = remaining if connect_timeout is None else min(remaining, connect_timeout)
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=connect)) as connection:
            connection.auto_open = False
            connection.set_debuglevel(0)
            connection.response_class = lambda sock, **kw: _health_response(sock, deadline, **kw)
            connection.connect()
            if connect_timeout is not None:
                deadline = min(deadline, time.monotonic() + timeout)
            sock = connection.sock
            if sock is None:
                return None, "no_answer"
            sock.settimeout(_remaining(deadline))
            if bridge_ports.health_owner(workspace, port) != owner or connection.sock is not sock:
                return None, "owner_changed"
            _remaining(deadline)
            try:
                key = bridge_ports.health_key(workspace.state)
            except (OSError, ValueError):
                return None, "key_unavailable"
            if not key:
                return None, "key_unavailable"
            sock.settimeout(_remaining(deadline))
            if bridge_ports.health_owner(workspace, port) != owner or connection.sock is not sock:
                return None, "owner_changed"
            _remaining(deadline)
            path = "/health" if include_status else "/health?status=0"
            connection.request("GET", path, headers={"X-Studio-Workflow-Key": key})
            with closing(connection.getresponse()) as response:
                if type(response.status) is not int or not 100 <= response.status <= 599:
                    return None, "invalid_response"
                if response.status != 200:
                    return None, f"http_{response.status}"
                length = response.length
                if type(length) is int and length > HEALTH_LIMIT:
                    return None, "invalid_response"
                body = response.read(HEALTH_LIMIT + 1)
                if len(body) > HEALTH_LIMIT or type(length) is int and len(body) != length:
                    return None, "invalid_response"
            if bridge_ports.health_owner(workspace, port) != owner:
                return None, "owner_changed"
            health = json.loads(body)
            _remaining(deadline)
            if not _valid_health(health):
                return None, "invalid_response"
            if on_verified is not None:
                on_verified(owner)
            return health, None
    except ConnectionRefusedError:
        return None, "not_running"
    except TimeoutError:
        return None, "timeout"
    except OSError:
        return None, "no_answer"
    except (ValueError, TypeError, OverflowError, RuntimeError, http.client.HTTPException):
        return None, "invalid_response"


def bridge_health(workspace, timeout=2):
    return probe_bridge(workspace, timeout)[0]


def _supervisor_running(workspace):
    path = workspace.state / "supervisor.lock"
    if not path.exists():
        return False
    with path.open("a+b") as lock:
        try:
            lock_file(lock, blocking=False)
        except BlockingIOError:
            return True
    return False


def _stop_supervisor(workspace, timeout=50):
    """A service that finds another supervisor running exits at once and stays stopped."""
    from .supervisor import request_stop
    if not _supervisor_running(workspace):
        return
    request_stop(workspace.state / "supervisor.stop", workspace.config["installation_id"])
    deadline = time.monotonic() + timeout
    while _supervisor_running(workspace):
        if time.monotonic() >= deadline:
            raise ValueError("The running bridge did not stop. Run studioworkflow stop, then init --startup again")
        time.sleep(0.2)


def _start_direct(workspace):
    flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | 0x08000000) if os.name == "nt" else 0
    command = [sys.executable, "-m", "studioworkflow", "--root", str(workspace.root), "run"]
    options = dict(cwd=workspace.root, env=module_environment(), stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=os.name != "nt",
                   close_fds=True)
    if os.name == "nt":
        from .mcp import windows_breakaway_allowed
        if windows_breakaway_allowed():
            try:
                return subprocess.Popen(command, creationflags=flags | 0x01000000, **options)
            except OSError as error:
                if getattr(error, "winerror", None) not in (5, 87, 1314):
                    raise
    return subprocess.Popen(command, creationflags=flags, **options)


def _restart_error(phase, error):
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        detail = "timed out"
    elif isinstance(error, subprocess.CalledProcessError):
        detail = f"exit code {error.returncode}"
    elif type(error) is ValueError:
        detail = str(error)
    else:
        detail = type(error).__name__
    if getattr(error, "__notes__", None):
        detail += ". Check files after incomplete rollback"
    return f"{phase} failed ({detail})"


def _stopped_by_update(workspace):
    """An earlier update was killed after it stopped the bridge and before it started it again."""
    try:
        heartbeat = json.loads(read_text(workspace.state / "supervisor.heartbeat"))
        command = read_text(workspace.state / "supervisor.origin").split()[3]
        return (heartbeat["state"], heartbeat["reason"], command) == ("stopped", "stop_requested", "update")
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        return False


def restart_bridge(workspace, timeout=20):
    from . import code_fingerprint
    from .supervisor import core_status, helper_busy, request_stop

    phase = "Startup validation"
    requested = stopped = False
    current = False
    started_at = time.time()

    def failed(report):
        return dict(report, restarted=False, status="bridge_bind_failed", next=report["action"])

    def stop():
        nonlocal phase, requested, stopped
        if running:
            phase = "Supervisor stop request"
            request_stop(workspace.state / "supervisor.stop", workspace.config["installation_id"], command="update")
            requested = True
            phase = "Waiting for bridge shutdown"
            # Rust may finish a 15 s call and then drain the helper for another 30 s.
            rust = core_status(workspace)["core"] == "rust"
            drain = max(timeout, 50) if rust else timeout
            deadline = time.monotonic() + drain
            while (_supervisor_running(workspace) or bridge_health(workspace, 1) is not None
                   or (rust and helper_busy(workspace))):
                if time.monotonic() >= deadline:
                    raise TimeoutError
                time.sleep(0.5)
            stopped = True
        phase = "Login launcher activation"

    def verify():
        nonlocal phase, current
        phase = "Waiting for bridge health"
        deadline = time.monotonic() + timeout
        while True:
            if bind_failure(workspace, since=started_at):
                raise RuntimeError("bridge_bind_failed")
            health = bridge_health(workspace, 1)
            if isinstance(health, dict) and health.get("ok") is True:
                code = health.get("code")
                current = isinstance(code, dict) and code.get("fingerprint") == code_fingerprint()
                return
            if time.monotonic() >= deadline:
                raise TimeoutError
            time.sleep(0.5)

    failures = (OSError, ValueError, RuntimeError, TypeError, subprocess.SubprocessError)
    try:
        record = _read_record(workspace)
        _record_matches(record, workspace.root, workspace.config["installation_id"])
        if "port" in workspace.config and (report := preflight(workspace)):
            return failed(report)
        running = bridge_health(workspace) is not None or _supervisor_running(workspace)
        if record.get("startup"):
            # Commit the launcher, record and migration under rollback before requesting a stop.
            install_startup(workspace, before_launch=stop, after_launch=verify)
        elif running or _stopped_by_update(workspace):
            stop()
            phase = "Direct bridge launch"
            _start_direct(workspace)
            verify()
        else:
            return {"restarted": False, "status": "offline",
                    "reason": "The bridge was not running. Start it with run or the MCP server."}
        return {"restarted": True, "current": current, "status": "restarted"}
    except failures as error:
        if report := bind_failure(workspace, since=started_at):
            return failed(report)
        reason = _restart_error(phase, error)
        if not requested:
            return {"restarted": False, "status": "kept", "error": reason}
        if not stopped:
            return {"restarted": False, "status": "stop_unconfirmed", "error": reason}
        try:
            phase = "Direct bridge recovery"
            _start_direct(workspace)
            verify()
        except failures as recovery:
            if report := bind_failure(workspace, since=started_at):
                return failed(report)
            return {"restarted": False, "status": "recovery_failed", "error": reason,
                    "recovery_error": _restart_error(phase, recovery), "next": "Check .studio-workflow/supervisor.log"}
        return {"restarted": True, "current": current, "status": "restarted_without_startup", "error": reason}


def _rebuild_tc(root):
    from . import binaries
    # Keep the running server's job table when launched with python -m.
    mcp = sys.modules.get("__main__")
    if getattr(getattr(mcp, "__spec__", None), "name", None) != "studioworkflow.mcp":
        from . import mcp
    repo = binaries.REPOSITORY
    inputs = ("pyproject.toml", "tc/Cargo.toml", "tc/Cargo.lock", "tc/src/main.rs", "tc/src/bin/play_test.rs")
    if repo != mcp.REPOSITORY or not all((repo / name).is_file() for name in inputs):
        return "failed", "No matching package or tc source installation. See docs/prebuilt.md."
    state = Path(root).resolve() / ".studio-workflow"
    log = state / "tc-build.log"
    if not state.is_dir() or state.resolve() != state or log.resolve() != log:
        return "failed", "Expected a local workspace state folder and build log."
    if log.exists():
        info = log.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return "failed", "Invalid build log. Check .studio-workflow/tc-build.log locally."
    try:
        return mcp.rebuild_observer(log)
    except mcp.ToolError:
        return "failed", "Cannot track Cargo. Check the target directory and build log locally."


def binary_update_plan(root):
    """Read-only preview for callers without explicit confirmation."""
    from . import binaries
    status = binaries.binary_status(root)
    row = status["play_test"]
    action = row.get("action", "After approval use update with binaries=true and confirm=true.")
    if row.get("source") == "override":
        action = f"Remove the play_test override for {row.get('path')} before updating."
    return {"ok": False, "code": "confirmation_required", "binaries": status, "action": action}


def update_binaries(root) -> dict:
    """Native-only repair. The MCP caller must require binaries=true and confirm=true."""
    import zipfile
    from . import binaries, bridge_repair, prebuilt
    try:
        archive = prebuilt.configured_archive()
        release = prebuilt.selected(prebuilt.host_target())
        if release and sys.prefix != sys.base_prefix:
            folder = prebuilt.install(release, archive)
            method = "prebuilt"
        elif archive or os.environ.get(prebuilt.MANIFEST_ENV) or os.environ.get(prebuilt.PIN_ENV):
            return {"ok": False, "error": "Use a matching pinned ZIP in the setup venv. See docs/prebuilt.md."}
        else:
            outcome, detail = _rebuild_tc(root)
            if outcome == "running":
                return {"ok": False, "rebuilding": True, "build_seconds": detail,
                        "next": "Repeat update with binaries=true and confirm=true in about a minute."}
            if outcome != "built":
                return {"ok": False, "error": detail}
            method = "cargo"
            folder = binaries.build_folder()
    except (OSError, ValueError, RuntimeError, http.client.HTTPException, zipfile.BadZipFile, zlib.error):
        return {"ok": False, "error": "Native update failed. Check permissions, pins and docs/prebuilt.md locally."}

    status = binaries.binary_status(root)
    blocked = [name for name, row in status.items()
               if not row["available"] or row["stale"] is not False or row["source"] != method
               or Path(row["path"]) != folder / binaries.file_name(name)]
    result = {"ok": not blocked, "method": method, "binaries": status}
    if blocked:
        paths = ", ".join(status[name].get("path") or name for name in blocked)
        action = f"Check the effective paths and overrides for {paths} before retrying."
        result.update(blocked=blocked, code="binary_shadowed", next=action, action=action)
    play = status["play_test"]
    if (method == "prebuilt" and blocked == ["play_test"] and play["source"] == "workspace"
            and play.get("sha256") and isinstance(release.files, dict)):
        source = folder / binaries.file_name("play_test")
        expected = release.files.get(source.name)
        try:
            if not prebuilt._digest(expected) or prebuilt.installed(source.name, fresh=True) != source:
                raise ValueError("Unverified package")
            with bridge_repair.replace_play(root, play, source, expected) as replaced:
                current = binaries.binary_status(root)
                if (current["play_test"].get("sha256") != expected
                        or current["play_test"]["source"] != "workspace"
                        or current["play_test"]["path"] != play["path"]
                        or any(current["studioworkflow-tc"].get(key) != status["studioworkflow-tc"].get(key)
                               for key in ("sha256", "path", "source"))
                        or any(not row["available"] or row["stale"] is not False for row in current.values())):
                    raise ValueError("Effective tools changed")
                return {"ok": True, "method": method, "binaries": current, "replaced": replaced}
        except bridge_repair.RollbackFailed as error:
            result.update(code="binary_rollback_failed", backup=error.backup)
            action = f"Inspect {play['path']} and the preserved backup {error.backup} before retrying."
        except (bridge_repair.InUse, BlockingIOError, PermissionError):
            result.update(code="binary_in_use")
            action = (f"Wait for Play runs, idle Play workers and other updates to exit. "
                      f"Check permissions for {play['path']} and retry.")
        except (OSError, ValueError, RuntimeError):
            result.update(code="binary_update_failed")
            action = f"Check the pinned package and the integrity of {play['path']}. No replacement confirmed."
        result.update(next=action, action=action)
    return result


def update(root, *, restart=True):
    root = Path(root).expanduser().resolve()
    config = read_config(root)
    owned = [name for name, folder in (("codex", ".agents"), ("claude", ".claude"))
             if (root / folder / "skills/studioworkflow/.studioworkflow-owned").is_file()]
    agent = "both" if len(owned) == 2 else owned[0] if owned else None
    before = plugin_state(root)
    workspace, plugin = configure(root, config["places"], agent=agent)
    result = {"plugin": str(plugin), "plugin_updated": not before["current"], "skills_updated": owned}
    if restart:
        result["bridge"] = restart_bridge(workspace)
        if "error" in result["bridge"]:
            result.update(ok=False, error=result["bridge"]["error"])
            if result["bridge"].get("code") == "bridge_bind_failed":
                result.update(code="bridge_bind_failed", action=result["bridge"]["action"])
    if result["plugin_updated"]:
        result["next"] = "Reopen the place in Studio so it loads the updated plugin"
    if "action" in result:
        result["next"] = result["action"]
    return result

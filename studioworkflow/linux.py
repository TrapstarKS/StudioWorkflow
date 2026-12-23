"""What Linux needs of its own: process identity, the systemd user service and the packages a Play draws with."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

NO_STUDIO = ("Roblox Studio has no Linux version. play_test, search, check_syntax and rbxl_query work without it. "
             "To sync files with a Studio on another computer, see the Linux section of docs/setup.md.")
NO_FONTS = ("Pictures have no interface text and no default sky: Play draws them with files of Roblox Studio, and this "
            "computer has none. studioworkflow studio-fonts tells what it downloads from Roblox and where to. "
            "Add --confirm to do it.")
NO_SERVICE = ("This Linux session has no systemd user manager, so the bridge cannot start at login. It is running now "
              "and an MCP client starts it again when needed.")
NO_LINGER = ("The bridge stops when your last login session ends. To keep it after logout, run once: "
             'sudo loginctl enable-linger "$USER"')


def process_identity(pid):
    """(exe name, start time in Unix seconds), None for a dead PID, or unknown parts as None."""
    if type(pid) is not int or not 0 < pid <= 0x7fffffff:
        return None
    try:
        stamp = _start_stamp(pid)
        if stamp is None:
            return None
        try:
            # An update replaces the file of a running program, and the kernel then marks its link.
            name = os.path.basename(os.readlink(f"/proc/{pid}/exe").removesuffix(" (deleted)"))
        except PermissionError:  # Another user's process. Its start time still tells a reused PID.
            name = None
        # The PID can change owners between the two reads.
        return (name or None, stamp) if _start_stamp(pid) == stamp else (None, None)
    except (FileNotFoundError, ProcessLookupError):
        return None if os.path.isdir("/proc/self") and not os.path.isdir(f"/proc/{pid}") else (None, None)
    except (OSError, ValueError, IndexError):
        return None, None


def named_pids(name):
    """Processes whose executable file has exactly this name. Another user's hides its file and shows only a title."""
    found = set()
    for entry in os.listdir("/proc"):
        if not entry.isdecimal():
            continue
        try:
            try:
                running = os.path.basename(os.readlink(f"/proc/{entry}/exe").removesuffix(" (deleted)"))
            except PermissionError:
                running = Path(f"/proc/{entry}/comm").read_text(encoding="utf-8", errors="replace").rstrip("\n")
        except (FileNotFoundError, ProcessLookupError):  # Ended meanwhile, or a kernel thread.
            continue
        if running == name:
            found.add(int(entry))
    return found


def _start_stamp(pid):
    # The command name can hold spaces and parentheses. State is field 3 and the start time field 22.
    fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()
    if fields[0] in "ZX":
        return None
    # btime moves only when the clock is set by hand or in a jump. The process then no longer matches its record.
    with open("/proc/stat", encoding="ascii") as source:
        boot = next(int(line.split()[1]) for line in source if line.startswith("btime "))
    return boot + int(fields[19]) / os.sysconf("SC_CLK_TCK")


# --- login service ---

def data_directory():
    configured = os.environ.get("XDG_DATA_HOME", "")
    return (Path(configured) if os.path.isabs(configured) else Path.home() / ".local/share") / "studioworkflow"


def studio_directory():
    return data_directory() / "studio"


def studio_fonts():
    """The folder of `studio-fonts`, which the engine reads like a Studio, or None."""
    folder = studio_directory()
    return folder if (folder / "content" / "fonts").is_dir() else None


def text_problem():
    """Why a picture shows no interface text on this machine, or None."""
    return None if os.environ.get("KIUSTUDIO_STUDIO_DIR") or studio_fonts() else NO_FONTS


def unit_path(identity):
    configured = os.environ.get("XDG_CONFIG_HOME", "")
    base = Path(configured) if os.path.isabs(configured) else Path.home() / ".config"
    # The home or its .config can be a link.
    return (base / "systemd/user").resolve() / f"studioworkflow-{identity}.service"


def _quoted(value, *, command=True):
    value = str(value)
    if not value.isprintable():
        raise ValueError("The service cannot use a path with control characters")
    value = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return '"' + (value.replace("$", "$$") if command else value) + '"'


def unit_source(root, arguments, environment):
    lines = ["[Unit]", "Description=StudioWorkflow bridge", "", "[Service]",
             # systemd refuses quotes and backslashes in the path of the program itself, and a folder can have them.
             "ExecStart=/bin/sh -c " + " ".join(map(_quoted, ['exec "$0" "$@"', *arguments])),
             "WorkingDirectory=" + str(root).replace("%", "%%"),
             *("Environment=" + _quoted(f"{name}={value}", command=False) for name, value in environment.items()),
             # The default KillMode also ends the bridge of a supervisor that was killed, which would keep the port.
             # The supervisor exits with 0 when `stop` asks it to.
             "Restart=on-failure", "RestartSec=10", "", "[Install]", "WantedBy=default.target"]
    return "\n".join(lines) + "\n"


def _systemctl(*arguments, check=True):
    # An MCP client can start the server without the variable that leads to the user's service manager.
    environment = {"XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}", **os.environ}
    return subprocess.run(["systemctl", "--user", *arguments], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          timeout=30, check=check, env=environment)


def service_available():
    if not shutil.which("systemctl"):
        return False
    try:
        return _systemctl("show-environment", check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _linger(action=None):
    """Whether this user's services outlive the last login. `action` enable or disable changes it."""
    if not shutil.which("loginctl"):
        return None
    try:
        if action:
            subprocess.run(["loginctl", "--no-ask-password", f"{action}-linger"], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=30)
        value = subprocess.run(["loginctl", "show-user", str(os.getuid()), "--property=Linger", "--value"],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return {"yes": True, "no": False}.get(value)


def activate(path, *, fresh):
    """Start the service now and at login. A `fresh` one that fails leaves nothing enabled."""
    for arguments in (("daemon-reload",), ("enable", path.name), ("restart", path.name)):
        done = _systemctl(*arguments, check=False)
        if done.returncode:
            if fresh:
                _systemctl("disable", "--now", path.name, check=False)
            raise ValueError(f"systemctl --user {arguments[0]} failed: {done.stderr.strip()[-300:]}")


def _terminal_only():
    # A desktop session outlives its terminals. Over SSH, closing the last terminal is the logout.
    return os.environ.get("XDG_SESSION_TYPE") not in ("x11", "wayland")


def _linger_mark():
    return data_directory() / "linger-enabled"


def outlive_logout():
    """Keep the service after a terminal-only session ends. The mark lets the last uninstall undo only this."""
    if _terminal_only() and _linger() is False and _linger("enable") is True:
        _linger_mark().parent.mkdir(parents=True, exist_ok=True)
        _linger_mark().touch()


def deactivate(path):
    if service_available():
        _systemctl("disable", "--now", path.name, check=False)
    else:
        (path.parent / "default.target.wants" / path.name).unlink(missing_ok=True)
    path.unlink(missing_ok=True)
    if service_available():
        _systemctl("daemon-reload", check=False)
    if _linger_mark().exists() and not any(path.parent.glob("studioworkflow-*.service")):
        # Another service of this user may have come to depend on it.
        if not any((path.parent / "default.target.wants").glob("*")):
            _linger("disable")
        _linger_mark().unlink()


def service_note():
    return NO_LINGER if _terminal_only() and _linger() is False else None


# --- drawing without a graphics card ---

def _packages():
    try:
        release = dict(line.split("=", 1) for line in
                       Path("/etc/os-release").read_text(encoding="utf-8").splitlines() if "=" in line)
    except (OSError, ValueError):
        release = {}
    family = f"{release.get('ID', '')} {release.get('ID_LIKE', '')}".replace('"', "").split()
    if {"debian", "ubuntu"} & set(family):
        return "sudo apt-get install libvulkan1 mesa-vulkan-drivers"
    if {"fedora", "rhel", "centos"} & set(family):
        return "sudo dnf install vulkan-loader mesa-vulkan-drivers"
    if "arch" in family:
        return "sudo pacman -S vulkan-icd-loader vulkan-swrast"
    if {"suse", "opensuse"} & set(family):
        return "sudo zypper install libvulkan1 libvulkan_lvp"
    if "alpine" in family:
        return None  # The executables need glibc.
    return "the Vulkan loader and Mesa's software driver (lavapipe) with your package manager"


def vulkan_problem():
    """What a picture lacks on this machine, with the package to install, or None."""
    import ctypes
    loader = True
    try:
        ctypes.CDLL("libvulkan.so.1")
    except OSError:
        loader = False
    folders = [Path(base) / "vulkan/icd.d" for base in ("/usr/share", "/etc", "/usr/local/share")]
    # A Play does not pass on VK_DRIVER_FILES and similar variables.
    driver = any(next(folder.glob("*.json"), None) for folder in folders if folder.is_dir())
    if loader and driver:
        return None
    install = _packages()
    missing = "the Vulkan loader (libvulkan.so.1)" if not loader else "a Vulkan driver"
    return (f"play_test needs {missing} to take a picture. No graphics card is required. "
            + (f"Install: {install}" if install else "Use a distribution with glibc."))

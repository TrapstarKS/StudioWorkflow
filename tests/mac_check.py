"""One command that checks StudioWorkflow on a real Mac in under five minutes and records the result.

    .venv/bin/python tests/mac_check.py
    .venv/bin/python tests/mac_check.py --workspace "$HOME/Roblox/Test" --place test

The first form needs no Studio and no account. It uses a temporary workspace and removes its own login item.
The second also opens and closes a place. Use a disposable place that `init` already configured: closing can ask
Studio to save it. Results go to build/mac-check.json, without personal paths."""

import argparse
import ctypes
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener
import zipfile
import zlib

ROOT = Path(__file__).resolve().parents[1]
BUDGET_SECONDS = 290
# The default sky is drawn only when its six sides, the sun and the moon are all there. The last two have their own package.
# The default character has a face from textures2: without it the picture counts as incomplete, even seen from behind.
PICTURE_FILES = {"content-fonts.zip": "content/fonts", "content-textures3.zip": "PlatformContent/pc/textures",
                 "content-sky.zip": "content/sky", "content-textures2.zip": "content/textures"}
PLACE = """<roblox version="4">
  <Item class="Workspace" referent="W"><Properties><string name="Name">Workspace</string></Properties>
    <Item class="Part" referent="B"><Properties><string name="Name">Floor</string><bool name="Anchored">true</bool>
      <Vector3 name="size"><X>60</X><Y>2</Y><Z>60</Z></Vector3>
      <Color3uint8 name="Color3uint8">4286545791</Color3uint8></Properties></Item>
    <Item class="Part" referent="C"><Properties><string name="Name">Block</string><bool name="Anchored">true</bool>
      <Vector3 name="size"><X>6</X><Y>6</Y><Z>6</Z></Vector3><token name="Material">848</token>
      <CoordinateFrame name="CFrame"><X>-8</X><Y>4</Y><Z>-18</Z><R00>0.866</R00><R01>0</R01><R02>0.5</R02><R10>0</R10>
        <R11>1</R11><R12>0</R12><R20>-0.5</R20><R21>0</R21><R22>0.866</R22></CoordinateFrame>
      <Color3uint8 name="Color3uint8">4294920264</Color3uint8></Properties></Item>
    <Item class="Part" referent="D"><Properties><string name="Name">Ball</string><bool name="Anchored">true</bool>
      <Vector3 name="size"><X>7</X><Y>7</Y><Z>7</Z></Vector3><token name="shape">0</token>
      <CoordinateFrame name="CFrame"><X>8</X><Y>4.5</Y><Z>-18</Z><R00>1</R00><R01>0</R01><R02>0</R02><R10>0</R10>
        <R11>1</R11><R12>0</R12><R20>0</R20><R21>0</R21><R22>1</R22></CoordinateFrame>
      <Color3uint8 name="Color3uint8">4280193279</Color3uint8></Properties></Item>
  </Item>
  <Item class="StarterGui" referent="G"><Properties><string name="Name">StarterGui</string></Properties>
    <Item class="ScreenGui" referent="H"><Properties><string name="Name">Gui</string></Properties>
      <Item class="TextLabel" referent="T"><Properties><string name="Name">Title</string>
        <string name="Text">StudioWorkflow draws this text</string><float name="TextSize">28</float>
        <UDim2 name="Size"><XS>0</XS><XO>480</XO><YS>0</YS><YO>60</YO></UDim2>
        <UDim2 name="Position"><XS>0.5</XS><XO>-240</XO><YS>0</YS><YO>40</YO></UDim2></Properties></Item>
    </Item>
  </Item>
  <Item class="ServerScriptService" referent="S"><Properties><string name="Name">ServerScriptService</string></Properties>
    <Item class="Script" referent="M"><Properties><string name="Name">Main</string>
      <ProtectedString name="Source"><![CDATA[print("mac-check " .. 6 * 7)
workspace:SetAttribute("Answer", 6 * 7)]]></ProtectedString></Properties></Item>
  </Item>
</roblox>
"""


class Skipped(Exception):
    pass


class Check:
    def __init__(self, options):
        self.options = options
        self.started = time.monotonic()
        self.steps = []

    def left(self):
        return max(0.0, BUDGET_SECONDS - (time.monotonic() - self.started))

    def step(self, name, function, *arguments):
        begun = time.monotonic()
        try:
            if self.left() < 5:
                raise Skipped("no time left in the five minutes")
            detail, state = function(*arguments), "ok"
        except Skipped as reason:
            detail, state = str(reason), "skipped"
        except KeyboardInterrupt:
            raise
        except Exception as error:
            detail, state = f"{type(error).__name__}: {error}", "failed"
        seconds = round(time.monotonic() - begun, 1)
        self.steps.append({"step": name, "state": state, "seconds": seconds, "detail": clean(detail)})
        shown = clean(detail) if state == "failed" else json.dumps(clean(detail), ensure_ascii=False)[:300]
        print(f"[{state:>7}] {name} ({seconds} s) {shown}", flush=True)

    def command(self, *arguments, timeout=60, codes=(0,), env=None, cleanup=False):
        result = subprocess.run([str(part) for part in arguments], cwd=ROOT, capture_output=True, text=True,
                                encoding="utf-8", errors="replace",
                                timeout=timeout if cleanup else min(timeout, self.left() + 5),
                                env={**os.environ, "PYTHONPATH": str(ROOT), **(env or {})})
        if result.returncode not in codes:
            raise RuntimeError(f"exit code {result.returncode}: {(result.stderr or result.stdout).strip()[-600:]}")
        return result.stdout

    def workflow(self, root, *arguments, **options):
        return self.command(sys.executable, "-m", "studioworkflow", "--root", root, *arguments, **options)


def clean(value):
    """No home folder, account name or temporary path leaves in the report."""
    if isinstance(value, dict):
        return {key: clean(item) for key, item in value.items()}
    if isinstance(value, list):
        return [clean(item) for item in value]
    if isinstance(value, str):
        for path, name in ((str(ROOT), "<checkout>"), (str(Path.home()), "~"),
                           (os.path.realpath(tempfile.gettempdir()), "<temp>"), (tempfile.gettempdir(), "<temp>")):
            value = value.replace(path, name)
        return value
    return value


def mac_only():
    if sys.platform != "darwin":
        raise Skipped("needs macOS")


def host(check):
    detail = {"system": platform.platform(), "machine": platform.machine(), "python": platform.python_version()}
    if sys.platform == "darwin":
        translated = subprocess.run(["/usr/sbin/sysctl", "-n", "sysctl.proc_translated"], capture_output=True, text=True)
        detail["macos"] = platform.mac_ver()[0]
        detail["translated_python"] = translated.stdout.strip() == "1"
        from studioworkflow import mac_windows, studio
        detail["accessibility"] = mac_windows.trusted()
        detail["studio_mcp"] = studio.studio_mcp_command() is not None
        begun = time.monotonic()
        for _ in range(20):
            time.sleep(0.05)
        detail["pause_of_50_ms"] = round((time.monotonic() - begun) * 50)  # macOS may stretch it, by up to 75 ms or more
    from studioworkflow import __version__, binaries, play_video
    detail["studioworkflow"] = __version__
    detail["encoder"] = play_video.encoder_status(ROOT)["status"]
    detail["tools"] = {}
    for name in binaries.OVERRIDES:
        try:
            detail["tools"][name] = tool(name) is not None
        except RuntimeError as error:
            detail["tools"][name] = str(error)
    return detail


def tool(name):
    from studioworkflow import binaries, prebuilt
    override = os.environ.get(binaries.OVERRIDES[name])
    if override:
        if not Path(override).is_file():
            raise RuntimeError(f"{binaries.OVERRIDES[name]} names a file that does not exist: {override}")
        return Path(override)
    found = binaries.built(name)
    return found[0] if found else prebuilt.installed(binaries.file_name(name))


def unit_tests(check, module, **variables):
    result = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", module + ".py"], cwd=ROOT,
                            capture_output=True, text=True, timeout=min(90, check.left()), env={**os.environ, **variables})
    # unittest writes a dot for each test, with no new line after it.
    summary = re.findall(r"^[.sxFEu]*?(Ran .*|OK.*|FAILED.*|FSEvents .*|Studio lookup.*|\d+ rounds.*)$", result.stderr, re.M)
    if result.returncode:
        # The end of each block has the line that failed and its message. This run can be the only one on such a Mac.
        blocks = re.split(r"^={70}\n", re.split(r"^-{70}\nRan ", result.stderr, flags=re.M)[0], flags=re.M)[1:]
        blocks = [f"{block.splitlines()[0]}\n{block.strip()[-900:]}" for block in blocks[:10]] or [result.stderr[-2000:]]
        raise RuntimeError("; ".join(summary) + "\n" + "\n\n".join(blocks))
    return summary


def file_notices(check):
    mac_only()
    return unit_tests(check, "test_folder_watch", SW_TEST_SECONDS="15")


def signatures(check):
    mac_only()
    checked = []
    for name in ("sw_core", "rbx_query", "luau_check", "play_test", "studioworkflow-tc"):
        path = tool(name)
        # Intel runs a program without a signature, and one linked on another system has none.
        if path is not None and (platform.machine() == "arm64"
                                 or not subprocess.run(["/usr/bin/codesign", "-d", path], capture_output=True).returncode):
            check.command("/usr/bin/codesign", "--verify", "--strict", path, timeout=20)
            checked.append(name)
    if not checked:
        raise Skipped("no signed native tools installed or built")
    return checked


def health(folder):
    state = json.loads((folder / "studio-workflow.json").read_text(encoding="utf-8"))
    key = (folder / ".studio-workflow/key").read_text(encoding="utf-8").strip()
    request = Request(f"http://127.0.0.1:{state['port']}/health?status=0", headers={"X-Studio-Workflow-Key": key})
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=2) as response:
            return json.load(response).get("ok") is True
    except (URLError, HTTPException, OSError, ValueError):
        return False


def until(condition, seconds, message):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.25)
    raise RuntimeError(message)


def children(pid):
    listing = subprocess.run(["/usr/bin/pgrep", "-P", str(pid)], capture_output=True, text=True, timeout=10)
    return [int(line) for line in listing.stdout.split()]


def running(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def last_lines(game):
    """What the bridge and its supervisor wrote, for a failure whose folder is about to go."""
    return "\n".join(f"--- {path.name}\n" + "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-25:])
                     for path in sorted((game / ".studio-workflow").glob("*.log")))


def login_service(check, folder):
    """Install the LaunchAgent, let launchd restart it after a crash, check that stop holds, then remove it."""
    mac_only()
    if subprocess.run(["/bin/launchctl", "print", f"gui/{os.getuid()}"], capture_output=True).returncode:
        raise Skipped("this user has no login session on the screen, and login items need one")
    game = folder / "game"
    game.mkdir()
    timings = {}

    def shown(name, value):
        listing = subprocess.run(["/bin/launchctl", "print", service], capture_output=True, text=True, timeout=10)
        found = re.search(rf"^\s*{name} = ({value})", listing.stdout, re.M)
        return found and found[1]

    def service_pid():
        return int(shown("pid", r"\d+") or 0) or None

    def wait(condition, seconds, message):
        until(condition, min(seconds, check.left()), message)

    begun = time.monotonic()
    check.workflow(game, "init", "--place", "check=1", "--plugins-dir", folder / "plugins", "--startup", timeout=60)
    try:
        identity = json.loads((game / "studio-workflow.json").read_text(encoding="utf-8"))["installation_id"]
        service = f"gui/{os.getuid()}/local.studioworkflow.{identity}"
        plist = Path.home() / f"Library/LaunchAgents/local.studioworkflow.{identity}.plist"
        # High limits, for a slow machine. No passing check gets near them.
        wait(lambda: health(game), 60, "the bridge did not answer after init --startup")
        timings["start"] = round(time.monotonic() - begun, 1)
        first = service_pid()
        if not first:
            raise RuntimeError("launchd does not show the process of the service")
        timings["spawn_type"] = shown("spawn type", r"\w+")  # "interactive": launchd does not slow it down
        orphans = children(first)
        if not orphans:
            raise RuntimeError("the supervisor shows no bridge process")
        begun = time.monotonic()
        os.kill(first, signal.SIGKILL)
        wait(lambda: not any(running(pid) for pid in orphans), 30, "the bridge outlived its supervisor")
        wait(lambda: service_pid() not in (None, first) and children(service_pid()) and health(game), 90,
              "launchd did not start a new supervisor and bridge after a crash")
        timings["restart_after_crash"] = round(time.monotonic() - begun, 1)
        check.workflow(game, "stop")
        wait(lambda: not service_pid() and not health(game), 60, "stop did not end the service")
        time.sleep(12)  # launchd waits 10 s between starts
        if service_pid():
            raise RuntimeError("launchd started the service again after a stop")
    except Exception as error:
        raise RuntimeError(f"{error}\n{last_lines(game)}") from error
    finally:
        check.workflow(game, "uninstall", timeout=50, cleanup=True)
    if plist.exists() or subprocess.run(["/bin/launchctl", "print", service], capture_output=True).returncode == 0:
        raise RuntimeError("uninstall left the login item behind")
    return timings


def pixels(path):
    """(width, height, color) of a PNG with 8 bits per channel. color(x, y) is the mean of 9 x 9 pixels, 0 to 1 across."""
    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise RuntimeError("the picture is not a PNG")
    offset, body, header = 8, b"", None
    while offset < len(data):
        length, kind = struct.unpack_from(">I4s", data, offset)
        chunk = data[offset + 8:offset + 8 + length]
        if kind == b"IHDR":
            header = struct.unpack(">IIBBBBB", chunk)
        elif kind == b"IDAT":
            body += chunk
        offset += length + 12
    width, height, depth, layout, *_, interlaced = header
    step = {2: 3, 6: 4}.get(layout)
    if depth != 8 or step is None or interlaced:
        raise RuntimeError(f"a PNG of another kind: {header}")
    raw, stride, rows = zlib.decompress(body), width * step, []
    above = bytes(stride)
    for y in range(height):
        start = y * (stride + 1)
        kind, line = raw[start], bytearray(raw[start + 1:start + 1 + stride])
        if kind == 2:
            line = bytearray((value + up) & 255 for value, up in zip(line, above))
        elif kind:
            for i in range(stride):
                left, corner = (line[i - step], above[i - step]) if i >= step else (0, 0)
                if kind == 1:
                    guess = left
                elif kind == 3:
                    guess = (left + above[i]) // 2
                else:
                    guess = min((left, above[i], corner), key=lambda value: abs(left + above[i] - corner - value))
                line[i] = (line[i] + guess) & 255
        above = bytes(line)
        rows.append(above)

    def color(x, y):
        x, y = round(x * width), round(y * height)
        near = [rows[row][column * step:column * step + 3] for row in range(y - 4, y + 5) for column in range(x - 4, x + 5)]
        return tuple(sum(pixel[i] for pixel in near) // len(near) for i in range(3))

    return width, height, color


def missing(color):
    """What the picture of the sample place does not show where it has to be."""
    red, ball, floor = color(0.41, 0.46), color(0.61, 0.43), color(0.16, 0.83)
    return [name for name, shown in (
        ("the red block", red[0] > 1.5 * max(red[1:])),
        ("the blue ball", ball[2] > 3 * ball[0]),
        ("the gray floor", max(floor) - min(floor) < 30),
    ) if not shown]


def sample(check, folder):
    """A configured game folder with one place file and no running service."""
    game = folder / "play"
    if not game.exists():
        game.mkdir()
        check.workflow(game, "init", "--place", "check=1", "--plugins-dir", folder / "play-plugins")
        (game / "check.rbxlx").write_text(PLACE, encoding="utf-8")
    return game


def offline(check, folder):
    """rbx_query reads the place file and luau_check finds the script with an error."""
    checked = []
    if tool("rbx_query"):
        found = check.workflow(sample(check, folder), "rbxl", "--file", folder / "play/check.rbxlx", "--action", "find",
                               "--name", "Floor", timeout=20)
        if "Workspace" not in found or "Floor" not in found:
            raise RuntimeError("rbx_query did not find the part: " + found[:300])
        checked.append("rbx_query")
    if tool("luau_check"):
        scripts = sample(check, folder) / "studio/check/Files/ServerScriptService"
        scripts.mkdir(parents=True, exist_ok=True)
        (scripts / "Good.server.luau").write_text("print(1)\n", encoding="utf-8")
        (scripts / "Bad.server.luau").write_text("local = 1\n", encoding="utf-8")
        errors = check.workflow(folder / "play", "syntax", timeout=20)
        if "Bad.server.luau" not in errors or "Good.server.luau" in errors:
            raise RuntimeError("luau_check did not tell the scripts apart: " + errors[:300])
        checked.append("luau_check")
    if not checked:
        raise Skipped("rbx_query and luau_check are not installed. Build them with tc/mac/build.py")
    return checked


def studio_files(folder):
    """The fonts, the sky and the surfaces of a picture are files of Studio. A Mac without it, as in a CI, gets them from
    Roblox for this check alone."""
    apps = [base / "RobloxStudio.app" for base in (Path("/Applications"), Path.home() / "Applications")]
    if os.environ.get("KIUSTUDIO_STUDIO_DIR") or sys.platform == "darwin" and any(app.exists() for app in apps):
        return "of the installed Studio"
    from studioworkflow import studio_fonts
    root, deadline, count = (folder / "studio").resolve(), time.monotonic() + 60, 0
    version = json.loads(studio_fonts._text(studio_fonts.CURRENT, 65536, deadline))["clientVersionUpload"]
    address = f"{studio_fonts.FILES}/{version}-"
    listed = studio_fonts._text(address + "rbxPkgManifest.txt", 1024 * 1024, deadline).splitlines()
    for package, place in PICTURE_FILES.items():
        digest, size = listed[listed.index(package) + 1:][:2]
        with tempfile.TemporaryFile() as data:
            studio_fonts._download(address + package, data, int(size), deadline)
            data.seek(0)
            if hashlib.file_digest(data, lambda: hashlib.md5(usedforsecurity=False)).hexdigest() != digest.lower():
                raise RuntimeError(f"{package} does not match the sum Roblox lists")
            with zipfile.ZipFile(data) as bundle:
                for item in bundle.infolist():
                    name = item.orig_filename.replace("\\", "/")
                    if name.endswith("/"):
                        continue
                    path = (root / place / name).resolve()
                    if not path.is_relative_to(root):
                        raise RuntimeError(f"unsafe file in {package}")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(bundle.read(item))
                    count += 1
    os.environ["KIUSTUDIO_STUDIO_DIR"] = str(root)
    return f"{count} files from Roblox"


def metal():
    device = ctypes.CDLL("/System/Library/Frameworks/Metal.framework/Metal").MTLCreateSystemDefaultDevice
    device.argtypes, device.restype = [], ctypes.c_void_p
    return bool(device())


def play(check, folder, picture=True):
    if tool("play_test") is None:
        raise Skipped("play_test is not installed. Build it with tc/mac/build.py")
    if picture and sys.platform == "darwin" and not metal():
        raise Skipped("this Mac offers no Metal device, as in some virtual machines")
    game = sample(check, folder)
    # The place has no SpawnLocation. The character falls from a height of 100 studs for a second, out of sight of the floor.
    steps = json.dumps([{"wait": "workspace:GetAttribute('Answer') == 42", "timeout": 10},
                        *([{"wait": 2}, {"capture": True}] if picture else [])])
    begun = time.monotonic()
    # A failed Play exits with 1 and still reports.
    report = json.loads(check.workflow(game, "play-test", "--file", "check.rbxlx", "--seconds", "20", "--steps", steps,
                                       timeout=230, codes=(0, 1)))  # the Play ends by itself before and says why
    shots = (report.get("visual") or {}).get("captures") or []
    kept = check.options.output.with_suffix(".png")  # somebody has to look at it: colors do not tell a right picture
    if picture and shots and shots[0].get("path"):
        kept.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(shots[0]["path"], kept)
    if report.get("ok") is not True:
        why = {key: report[key] for key in ("summary", "error", "asset_note", "asset_summary") if key in report}
        raise RuntimeError("the Play failed: " + json.dumps({**why, **report})[:1500])
    if not picture:
        return {"seconds": round(time.monotonic() - begun, 1)}
    if "mac-check 42" not in Path(report["log"]).read_text(encoding="utf-8"):
        raise RuntimeError("the script of the place did not print")
    if len(shots) != 1:
        raise RuntimeError(f"expected one picture, found {len(shots)}")
    width, height, color = pixels(kept)
    if missing(color):
        raise RuntimeError("the picture does not show " + ", ".join(missing(color)))
    return {"seconds": round(time.monotonic() - begun, 1), "picture": [width, height]}


def studio_cycle(check, workspace, place):
    """Open, wait for the inventory, check which process has the place, then close."""
    mac_only()
    if workspace is None:
        raise Skipped("give --workspace and --place to open and close a disposable place")
    detail = {}
    begun = time.monotonic()
    opened = json.loads(check.workflow(workspace, "studio-open", "--place", place, timeout=120))
    detail["open"] = {"state": opened.get("state"), "watch": opened.get("launch_watch"),
                      "seconds": round(time.monotonic() - begun, 1)}
    if opened.get("state") == "already_open":
        raise RuntimeError("the place was already open, so nothing was closed. Close it and repeat")
    check.workflow(workspace, "wait-ready", "--place", place, "--timeout", "90", timeout=100)
    status = json.loads(check.workflow(workspace, "status", "--place", place))[place]
    detail["ready_seconds"] = round(time.monotonic() - begun, 1)
    detail["process_identified"] = bool(status.get("studio_process"))
    begun = time.monotonic()
    closed = json.loads(check.workflow(workspace, "studio-close", "--place", place, timeout=120))
    detail["close"] = {"state": closed.get("state"), "seconds": round(time.monotonic() - begun, 1),
                       "problem": closed.get("problem"), "note": closed.get("note")}
    if closed.get("state") != "closed" or not detail["process_identified"]:
        raise RuntimeError(json.dumps(clean(detail)))
    return detail


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workspace", type=Path, help="configured game folder of a disposable place")
    parser.add_argument("--place", help="its alias")
    parser.add_argument("--output", type=Path, default=ROOT / "build/mac-check.json",
                        help="the report. The picture of the Play goes beside it, as .png")
    parser.add_argument("--tools", action="store_true", help="every native tool has to be installed and work: "
                        "a skipped check of them is a failure. Without Studio, its fonts and sky come from Roblox for the picture")
    options = parser.parse_args(argv)
    if (options.workspace is None) != (options.place is None):
        parser.error("give --workspace and --place together")
    sys.path.insert(0, str(ROOT))
    check = Check(options)
    with tempfile.TemporaryDirectory(prefix="sw-mac-check-") as scratch:
        folder = Path(scratch).resolve()
        check.step("host", host, check)
        check.step("macOS modules against the system", unit_tests, check, "test_mac_native")
        check.step("macOS paths with doubles", unit_tests, check, "test_mac_port")
        check.step("file notices against the disk", file_notices, check)
        before = len(check.steps)
        if options.tools:
            check.step("files of Studio for the picture", studio_files, folder)
        check.step("signatures of the native tools", signatures, check)
        check.step("offline tools", offline, check, folder)
        check.step("Play without a picture", play, check, folder, False)
        check.step("Play with a picture", play, check, folder)
        check.step("second Play", play, check, folder)
        needed = check.steps[before:] if options.tools else []
        check.step("login service", login_service, check, folder)
        check.step("Studio open and close", studio_cycle, check, options.workspace and options.workspace.resolve(),
                   options.place)
    failed = [step["step"] for step in check.steps if step["state"] == "failed"
              or step["state"] == "skipped" and step in needed]
    report = {"ok": not failed, "seconds": round(time.monotonic() - check.started, 1), "steps": check.steps}
    options.output.parent.mkdir(parents=True, exist_ok=True)
    options.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{'OK' if not failed else 'FAILED: ' + ', '.join(failed)} in {report['seconds']} s. Result: {options.output}")
    return bool(failed)


if __name__ == "__main__":
    sys.exit(main())

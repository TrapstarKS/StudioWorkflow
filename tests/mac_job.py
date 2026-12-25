"""Every check a Mac can make without Roblox Studio, in one run that never stops at the first failure.

    python3 tests/mac_job.py
    python3 tests/mac_job.py --only build check

.github/workflows/mac-arm.yml runs this on Apple Silicon, and test.yml runs its PARTS on Intel. It installs StudioWorkflow like a user, in
temporary folders, and removes its own login item. Logs and summary.md go to build/mac-job. The exit code is 1 when
any stage failed. tests/mac_check.py is the short check for a Mac with Studio."""

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "build/mac-job"
KINDS = ("install", "suite", "build", "check", "rust", "native", "play")
# Side by side on GitHub, the suite once for each Python. play needs the installation of install, and check the
# executables of build.
PARTS = {"user": ("install", "suite", "play"), "suite": ("suite",), "tools": ("build", "check"),
         "rust": ("rust", "native")}
CRATES = ("tools", "core")
TAIL_LINES, TAIL_CHARACTERS = 120, 12_000
SUMMARY_LIMIT = 900_000  # GitHub drops a step summary above 1 MiB
ERRORS, MESSAGE_CHARACTERS = 10, 4000  # GitHub keeps 10 errors per step and 4096 characters of each
TOLD = re.compile(r"\[ *(ok|skipped|failed)\] |skipped \d+: |Ran \d+ |test result: ")  # the lines that count what ran
MARKS = {"ok": "✅", "failed": "❌", "skipped": "⚪"}


@dataclass
class Stage:
    name: str
    kind: str
    commands: list
    seconds: int
    env: dict | None = None
    cwd: Path = ROOT
    after: list | None = None  # runs whatever happens, and its failure counts
    skip: str | None = None
    logs: Path | None = None  # folder whose *.log files explain a failure, read before `after` removes it


@dataclass
class Result:
    stage: Stage
    state: str
    seconds: float
    detail: str
    log: Path


def end(process):
    try:
        if os.name == "nt":
            process.kill()
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    process.wait()


def call(command, log, deadline, stage):
    """None, or why the command failed. A function gets the log and the deadline, and answers the same."""
    if callable(command):
        try:
            return command(log, deadline)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return f"{type(error).__name__}: {error}"
    shown = " ".join(str(part) for part in command)
    log.write(f"$ {shown}\n".encode())
    log.flush()
    try:
        process = subprocess.Popen([str(part) for part in command], cwd=stage.cwd, stdin=subprocess.DEVNULL, stdout=log,
                                   stderr=subprocess.STDOUT, start_new_session=True,
                                   env={**os.environ, "PYTHONFAULTHANDLER": "1", "PYTHONUTF8": "1", **(stage.env or {})})
    except OSError as error:
        return f"{shown}: {error}"
    try:
        code = process.wait(max(1, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        end(process)
        return f"{shown}: no end after {stage.seconds} s"
    except BaseException:  # it has a session of its own, so Ctrl-C does not reach it
        end(process)
        raise
    return f"{shown}: exit code {code}" if code else None


def run(stage, folder, number):
    log = folder / f"{number:02d}-{re.sub('[^a-z0-9]+', '-', stage.name.lower()).strip('-')}.log"
    begun = time.monotonic()
    if stage.skip:
        log.write_text(stage.skip + "\n", encoding="utf-8")
        return Result(stage, "skipped", 0.0, stage.skip, log)
    failures = []
    with log.open("wb") as stream:
        for command in stage.commands:
            failure = call(command, stream, begun + stage.seconds, stage)
            if failure:
                failures.append(failure)
                break
        for path in sorted(stage.logs.glob("*.log")) if failures and stage.logs else ():
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
            stream.write(f"--- {path.name}\n{chr(10).join(lines)}\n".encode())
            stream.flush()
        for command in stage.after or ():
            failure = call(command, stream, time.monotonic() + 60, stage)
            if failure:
                failures.append(failure)
    return Result(stage, "failed" if failures else "ok", time.monotonic() - begun, "; ".join(failures), log)


def text(log):
    """A log without colors, home folder or temporary paths."""
    value = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", log.read_text(encoding="utf-8", errors="replace"))
    for path, name in ((str(ROOT), "<checkout>"), (os.path.realpath(tempfile.gettempdir()), "<temp>"),
                       (tempfile.gettempdir(), "<temp>"), (str(Path.home()), "~")):
        value = value.replace(path, name)
    return value


def tail(log):
    return "\n".join(text(log).splitlines()[-TAIL_LINES:])[-TAIL_CHARACTERS:]


def login_session():
    """Whether this user has a session on the screen. Without one macOS starts no login item."""
    return sys.platform == "darwin" and subprocess.run(["/bin/launchctl", "print", f"gui/{os.getuid()}"],
                                                       capture_output=True).returncode == 0


def facts():
    values = {"macOS": platform.mac_ver()[0] or platform.platform(), "machine": platform.machine(),
              "Python": platform.python_version()}
    if sys.platform == "darwin":
        sys.path.insert(0, str(ROOT))

        def accessibility():
            from studioworkflow import mac_windows
            return mac_windows.trusted()


        def encoder():
            from studioworkflow import play_video
            return play_video.encoder_status(ROOT)["status"]

        for name, read in (("Accessibility granted", accessibility), ("login session", login_session), ("FFmpeg", encoder),
                           ("Studio", Path("/Applications/RobloxStudio.app").exists)):
            try:
                values[name] = read()
            except Exception as error:  # what the stages are here to tell must not stop them
                values[name] = f"unknown ({type(error).__name__})"
    return values


def summary(results, waiting, host):
    lines = ["## StudioWorkflow on " + ", ".join(f"{name}: {value}" for name, value in host.items()), "",
             "| | Stage | Seconds | Detail |", "| --- | --- | ---: | --- |"]
    for result in results:
        detail = result.detail.replace("|", "\\|").replace("\n", " ")[:400]
        lines.append(f"| {MARKS[result.state]} | {result.stage.name} | {result.seconds:.0f} | {detail} |")
    lines += [f"| ⏳ | {stage.name} | | has not run |" for stage in waiting]
    for result in results:
        # A stage that passed can still have skipped tests, and its last lines say why.
        body = tail(result.log) if result.state == "failed" else "\n".join(text(result.log).splitlines()[-25:])
        lines += ["", f"<details{' open' if result.state == 'failed' else ''}><summary>{MARKS[result.state]} "
                  f"{result.stage.name}</summary>", "", "````text", body.replace("````", "'''"), "````", "</details>"]
    return "\n".join(lines) + "\n"


def write_summary(content):
    (OUTPUT / "summary.md").write_text(content, encoding="utf-8")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        Path(os.environ["GITHUB_STEP_SUMMARY"]).write_text(content[:SUMMARY_LIMIT], encoding="utf-8")


def announce(kind, title, message):
    message = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    title = title.replace("%", "%25").replace(":", "%3A").replace(",", "%2C")
    print(f"::{kind} title={title}::{message}", flush=True)


def annotate(results, host):
    """The result on the page of the run. A log needs a GitHub login, and these do not."""
    facts = ", ".join(f"{name}: {value}" for name, value in host.items())
    table = "\n".join(f"[{result.state}] {result.stage.name} ({result.seconds:.0f} s) {result.detail[:200]}"
                      for result in results)
    announce("notice", "Every stage", f"{facts}\n{table}"[:MESSAGE_CHARACTERS])
    for result in results[:ERRORS - 1]:  # it keeps ten notices too
        told = [line for line in text(result.log).splitlines() if TOLD.match(line)] if result.state != "skipped" else ()
        if told:
            announce("notice", result.stage.name, "\n".join(told)[:MESSAGE_CHARACTERS])
    failed = [result for result in results if result.state == "failed"]
    for result in failed:
        detail = result.detail[:400]
        room = max(1, ERRORS // len(failed)) * MESSAGE_CHARACTERS - len(detail) - 1
        message = f"{detail}\n{tail(result.log)[-room:]}"
        for start in range(0, len(message), MESSAGE_CHARACTERS):
            announce("error", result.stage.name, message[start:start + MESSAGE_CHARACTERS])


def published():
    """(address, None) of this version's package for this Mac, or (None, why there is none)."""
    sys.path.insert(0, str(ROOT))
    from studioworkflow import __version__, prebuilt
    target = prebuilt.host_target()
    release = prebuilt.RELEASES.get((__version__, target))
    if release is None:
        return None, f"StudioWorkflow {__version__} has no package for {target}"
    try:
        with urlopen(Request(release.url, method="HEAD"), timeout=30):
            pass
    except HTTPError as error:
        if error.code == 404:
            return None, f"The package for {target} is not published yet"
    except OSError:
        pass  # no answer is not an absent package: setup tries, and its failure shows
    return release.url, None


def healthy(command):
    """doctor finds everything right except the place, which no Studio has open."""
    def check(log, deadline):
        limit = min(deadline, time.monotonic() + 45)
        while True:
            answer = subprocess.run([str(part) for part in (*command, "doctor")], capture_output=True, timeout=60)
            found = json.loads(answer.stdout or b"{}").get("checks", [])
            wrong = sorted(item["name"] for item in found if not item["ok"])
            if wrong == ["studio"]:
                return None
            if time.monotonic() > limit:
                log.write(answer.stdout + answer.stderr)
                return f"doctor: {', '.join(wrong) or 'no answer'}"
            time.sleep(1)  # launchd is still starting the bridge
    return check


def stages(pythons, scratch):
    tools = scratch / "tools"
    game = scratch / "My Game & café"
    copy = scratch / "StudioWorkflow"
    found, missing = published()
    # Setup downloads the package of the version. Before it is published only the rest of setup can run.
    setup = {} if found else {"STUDIOWORKFLOW_SKIP_BINARIES": "1"}
    installed = copy / ".venv/bin/python"
    command = [installed, "-I", "-m", "studioworkflow", "--root", game]
    options = ["--place", "lobby=123456"]
    options += [] if os.environ.get("GITHUB_ACTIONS") else ["--plugins-dir", scratch / "plugins"]
    session = login_session()
    options += ["--startup"] if session else []
    running = [healthy(command), [*command, "status"]] if session else []
    yield Stage("StudioWorkflow installed like a user" + ("" if session else ", with no login session to start it in"),
                "install", [["git", "clone", "--quiet", "--no-hardlinks", ROOT, copy],
                            ["sh", copy / "setup.sh", game, "--agent", "both", *options],
                            [installed, "-I", copy / "tests/check_install.py"], *running,
                            ["sh", copy / "setup.sh", game, *options], *running],
                420, env=setup, after=[[*command, "uninstall"]], logs=game / ".studio-workflow")
    for python in pythons:
        yield Stage(f"Python suite on {python}", "suite",
                    [[python, "tests/run.py", "-j", "4", "--slowest", "10",
                      "--memory", scratch / f"memory-{Path(python).name}.json"]], 1200)
    # On GitHub a missing compiler fails, or nobody would notice that nothing was built.
    rust = None if os.environ.get("GITHUB_ACTIONS") or shutil.which("cargo") else "Rust is not installed (rustup.rs)"
    yield Stage("Executables built, signed and checked", "build",
                [[sys.executable, "tc/mac/build.py", tools, *(part for crate in CRATES for part in ("--crate", crate))]],
                1500, skip=rust)
    built = {} if rust else {"STUDIOWORKFLOW_RBX_QUERY": str(tools / "rbx_query"), "STUDIOWORKFLOW_CORE":
                             str(tools / "sw_core"), "STUDIOWORKFLOW_LUAU_CHECK": str(tools / "luau_check")}
    yield Stage("Check for a Mac without Studio", "check",
                [[sys.executable, "tests/mac_check.py", "--output", OUTPUT / "mac-check.json"]], 400, env=built)
    for crate in CRATES:
        manifest = f"{crate}/Cargo.toml"
        env = {"CARGO_TARGET_DIR": str(ROOT / crate / "target"), "RAYON_NUM_THREADS": "1"}
        yield Stage(f"Rust tests of {crate}", "rust", [["cargo", "test", "--release", "--locked", "--no-fail-fast",
                                                        "--manifest-path", manifest, "--", "--test-threads=1"]], 1500, env,
                    skip=rust)
        yield Stage(f"Python tests of the executables of {crate}", "native", [
            ["cargo", "build", "--release", "--locked", "--manifest-path", manifest],
            [sys.executable, "-I", "tests/check_native.py", crate]], 900, env, skip=rust)
    # From the copy, which has nothing built: a check prefers what this checkout built to what setup installed.
    yield Stage("Published package: a Play with a picture", "play",
                [[installed, copy / "tests/mac_check.py", "--tools", "--output", OUTPUT / "mac-check-published.json"]], 400,
                skip=missing)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--python", action="append", help="interpreter for the suite, repeatable (default: this one)")
    parser.add_argument("--only", action="extend", nargs="+", choices=KINDS,
                        help="stages to run. check uses the executables of build, and play the installation of install")
    parser.add_argument("--part", choices=PARTS, help="the stages of one GitHub job. Those this Mac cannot run are skipped")
    args = parser.parse_args(argv)
    kinds = args.only or PARTS.get(args.part, KINDS)
    shutil.rmtree(OUTPUT, ignore_errors=True)
    OUTPUT.mkdir(parents=True)
    host, results = facts(), []
    if os.environ.get("GITHUB_ACTIONS"):
        # setup-python turns every traceback line into an error, and they would use up the ten.
        print("::remove-matcher owner=python::", flush=True)
    with tempfile.TemporaryDirectory(prefix="sw-mac-job-", ignore_cleanup_errors=True) as scratch:
        waiting = [stage for stage in stages(args.python or [sys.executable], Path(scratch).resolve())
                   if stage.kind in kinds]
        if args.only and "build" not in args.only:
            for stage in waiting:
                if stage.kind == "check":
                    stage.env = None  # It names what the build would have left.
        while waiting:
            write_summary(summary(results, waiting, host))
            stage = waiting.pop(0)
            print(f"::group::{stage.name}", flush=True)
            result = run(stage, OUTPUT, len(results) + 1)
            if args.only and result.state == "skipped":  # Asked for by name, it has to run.
                result.state = "failed"
            results.append(result)
            print(text(result.log)[-200_000:])
            print("::endgroup::")
            print(f"[{result.state}] {stage.name} ({result.seconds:.0f} s) {result.detail}", flush=True)
    write_summary(summary(results, (), host))
    if os.environ.get("GITHUB_ACTIONS"):
        annotate(results, host)
    failed = [result for result in results if result.state == "failed"]
    for result in failed:
        print(f"\n===== {result.stage.name}: {result.detail}\n{tail(result.log)}")
    print("\n" + "\n".join(f"[{result.state:>7}] {result.stage.name}: {result.detail or 'passed'}" for result in results))
    return int(bool(failed))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())

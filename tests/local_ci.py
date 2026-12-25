"""Test one commit the way .github/workflows/test.yml does, on this machine, and keep the result.

    python tests/local_ci.py              the public jobs: wheel, tools/, core/ and the suite on both Pythons
    python tests/local_ci.py --engine     also tc/, which needs access to the private engine

The commit is tested in a clean copy, so the working tree can be edited meanwhile. Another run continues the result of
the commit, and a crate tested with the same sources counts while its executables keep their bytes. See CONTRIBUTING.md."""

import argparse
from collections import Counter
from contextlib import contextmanager, redirect_stdout, suppress
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import time
import tomllib
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import edit_cycle
import turn
from studioworkflow import binaries, prebuilt


def chosen_folder():
    """The variable, then `git config studioworkflow.ciFolder`, which all worktrees of a clone share, then build/ci."""
    if folder := os.environ.get("STUDIOWORKFLOW_CI_FOLDER"):
        return Path(folder).resolve()
    found = ""
    if (ROOT / ".git").exists():  # the source archive has none, and its suite imports this module
        with suppress(OSError):
            found = subprocess.run(["git", "config", "--get", "studioworkflow.ciFolder"], cwd=ROOT,
                                   stdout=subprocess.PIPE, text=True, encoding="utf-8").stdout.strip()
    return (ROOT / (found or "build/ci")).resolve()


# A release executable keeps the path of its build folder in it. Name one outside your home folder for a release.
WORK = chosen_folder()
PYTHONS = ("3.11", "3.14")
CRATES = ("tools", "core")
# What the tests of a crate read outside its folder, besides the scripts that run them.
INPUTS = {"tools": (), "core": ("studioworkflow",), "tc": ("tests/fixtures",)}
# Scripts that build another system's executables here: SCRIPT --profile release OUTPUT. They cannot run here.
# sccache can hand over an object built in another checkout, which names that folder. Nothing shipped comes from it.
UNSHARED = {"RUSTC_WRAPPER": ""}
CROSS = {"linux-x64": ["tc/linux/build.py"], "macos-arm64": ["tc/mac/build.py", "--target", "macos-arm64"],
         "macos-x64": ["tc/mac/build.py", "--target", "macos-x64"]}
# Official builds that need no installer, used when this Windows machine lacks a version: (address, SHA-256).
DOWNLOADS = {
    "3.11": ("https://api.nuget.org/v3-flatcontainer/python/3.11.9/python.3.11.9.nupkg",
             "9283876d58c017e0e846f95b490da3bca0fc0a6ee1134b2870677cfb7eec3c67"),
    "3.14": ("https://api.nuget.org/v3-flatcontainer/python/3.14.11/python.3.14.11.nupkg",
             "8a4fa1ea5416120d30b6488ac4757cd0ccca3f132e3b7da22d696ccad30090ae"),
    "lune": ("https://github.com/lune-org/lune/releases/download/v0.10.5/lune-0.10.5-windows-x86_64.zip",
             "ad0305f5cc6d7ff20996644b40bf7de0de613812f431ca241456e16f9fc89cda"),
}


class Failed(RuntimeError):
    pass


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def unchanged(files, folder):
    """Whether `folder` still has these files with these SHA-256 values."""
    return bool(files) and all((folder / name).is_file() and digest(folder / name) == value
                               for name, value in files.items())


class Report:
    """What ran, for one commit. package.py reads it and refuses a commit without a complete pass."""

    def __init__(self, folder, commit, tree, version, engine, fresh=False):
        self.path = folder / f"{commit}.json"
        self.logs = folder / commit[:12]
        self.crates = folder / "crates"
        self.fresh = fresh
        self.data = {"commit": commit, "tree": tree, "version": version, "target": prebuilt.host_target(),
                     "host": platform.platform(), "engine": engine, "passed": False, "seconds": 0,
                     "steps": [], "python": {}, "rust": {}, "files": {}, "dist": {}, "cross": {}}
        earlier = None if fresh else self.read(self.path)
        if earlier and all(earlier.get(name) == self.data[name] for name in ("tree", "version", "target", "host")):
            self.data.update({name: earlier.get(name, {}) for name in ("python", "dist")})
            self.data["steps"] = [step for step in earlier["steps"] if step["passed"]]
            self.data["engine"] = engine or "tc" in earlier["rust"]
        else:
            shutil.rmtree(self.logs, ignore_errors=True)
        for path in (self.logs, self.crates):
            path.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def read(path):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def crate(self, name, key, folder):
        """An earlier build of these sources, if its executables are still in `folder`. Its tests count once "passed"."""
        found = None if self.fresh else self.read(self.crates / f"{name}-{key[:16]}.json")
        if not found or found["key"] != key or not unchanged(found["files"], folder):
            return {}
        if "passed" in found:
            self.keep(name, found)
            print(f"kept          {name}, tested in {found['commit'][:12]}", flush=True)
        return found

    def keep(self, name, found):
        self.write(self.crates / f"{name}-{found['key'][:16]}.json", found)
        if "passed" in found:
            self.data["rust"][name] = found
            self.data["files"].update(found["files"])

    def suites(self):
        """Forget the suites that ran with another wheel or other executables."""
        self.data["python"] = {name: found for name, found in self.data["python"].items()
                               if found["files"] == self.data["files"]}

    @contextmanager
    def step(self, name):
        """Each step is a turn, so another heavy command can enter between two."""
        with turn.hold():
            yield from self.logged(name)

    def logged(self, name):
        """Its output goes to a log. Only a failure prints it."""
        log = self.logs / f"{len(list(self.logs.glob('*.log'))) + 1:02}-{name.replace(' ', '-')}.log"
        started, entry = time.monotonic(), {"name": name, "passed": False}
        self.data["steps"] = [step for step in self.data["steps"] if step["name"] != name] + [entry]
        with log.open("w", encoding="utf-8", errors="replace") as stream:
            def run(command, **options):
                if options.get("env") and turn.MARK in os.environ:  # that copy is older than this turn
                    options["env"] = {**options["env"], turn.MARK: os.environ[turn.MARK]}
                stream.write("> " + subprocess.list2cmdline(map(str, command)) + "\n")
                stream.flush()
                done = subprocess.run(list(map(str, command)), stdin=subprocess.DEVNULL, stdout=stream,
                                      stderr=subprocess.STDOUT, **options)
                if done.returncode:
                    raise Failed(f"{name} ended with code {done.returncode}")
            run.stream = stream
            try:
                yield run
                entry["passed"] = True
            except (Failed, RuntimeError, OSError, subprocess.CalledProcessError) as error:
                stream.write(f"\n{error}\n")
                raise Failed(str(error)) from error
            finally:
                entry["seconds"] = round(time.monotonic() - started, 1)
                self.data["seconds"] = round(sum(step["seconds"] for step in self.data["steps"]), 1)
                stream.flush()
                self.save()  # a run that is stopped keeps the steps before
                print(f"{'ok  ' if entry['passed'] else 'FAIL'} {entry['seconds']:6.1f}s {name}", flush=True)
                if not entry["passed"]:
                    print(log.read_text(encoding="utf-8", errors="replace")[-8000:], flush=True)

    @staticmethod
    def write(path, data):
        path.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")

    def save(self):
        self.write(self.path, self.data)


def git(*arguments, cwd=ROOT):
    return subprocess.run(["git", *map(str, arguments)], cwd=cwd, stdout=subprocess.PIPE, check=True,
                          text=True, encoding="utf-8").stdout.strip()


@contextmanager
def alone():
    """Worktrees share this folder, so one run at a time. The system frees the lock of a run that dies."""
    from studioworkflow.bridge import lock_file
    WORK.mkdir(parents=True, exist_ok=True)
    with (WORK / "run.lock").open("a+b") as lock:
        try:
            lock_file(lock, blocking=False)
        except BlockingIOError:
            raise SystemExit(f"Another run is using {WORK}. Wait for it, or set STUDIOWORKFLOW_CI_FOLDER to another "
                             "folder, where everything compiles from zero.") from None
        yield


def clean_copy(commit, folder):
    """A clone with objects of its own: it outlives the checkout that made it, and another one can use it. Files that
    did not change keep their dates, so Cargo reuses work."""
    if not (folder / ".git").exists():
        folder.parent.mkdir(parents=True, exist_ok=True)
        # Git for Windows would turn the files into CRLF, and the release ships the bytes of the commit.
        subprocess.run(["git", "clone", "-q", "--no-local", "--no-checkout", "-c", "core.autocrlf=false",
                        str(ROOT), str(folder)], check=True)
    git("fetch", "-q", ROOT, commit, cwd=folder)
    git("checkout", "-q", "--force", "--detach", commit, cwd=folder)
    git("clean", "-ffdxq", cwd=folder)
    if git("rev-parse", "HEAD", cwd=folder) != commit or git("status", "--porcelain", cwd=folder):
        raise Failed("The copy of the commit is not clean")


def fetch(name, folder):
    """Download once, and only accept the reviewed bytes."""
    address, expected = DOWNLOADS[name]
    done = folder / f"{name}-{expected[:12]}"
    if not done.is_dir():
        with urllib.request.urlopen(address, timeout=120) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != expected:
            raise Failed(f"Unexpected bytes from {address}")
        partial = folder / f"{name}.{os.getpid()}"
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            archive.extractall(partial)
        partial.rename(done)
    return done


def interpreter(version):
    """An installed Python of this version, or the official Windows build."""
    if Path(version).is_file():
        return Path(version).resolve()
    commands = ([["py", f"-{version}"]] if os.name == "nt" else []) + [[f"python{version}"]]
    for command in commands:
        if shutil.which(command[0]):
            found = subprocess.run([*command, "-I", "-c", "import sys; print(sys.executable)"],
                                   capture_output=True, text=True)
            if not found.returncode:
                return Path(found.stdout.strip())
    if os.name != "nt":
        raise Failed(f"Python {version} is not installed")
    return fetch(version, WORK / "downloads") / "tools" / "python.exe"


def scripts(environment):
    return environment / ("Scripts" if os.name == "nt" else "bin")


def program(environment, name):
    return scripts(environment) / binaries.file_name(name)


def sources(commit, crate, *others):
    """Changes with anything in the crate, known or new, except the scripts of the other systems, and with `others`."""
    scripts = {script.rpartition("/")[0] for script, *_ in CROSS.values()}
    parts = [entry for entry in git("ls-tree", f"{commit}:{crate}").splitlines()
             if f"{crate}/{entry.split(maxsplit=3)[3]}" not in scripts]
    parts.append(git("rev-parse", *(f"{commit}:{path}" for path in others)))
    found = hashlib.sha256("\n".join(parts).encode())
    for script in (__file__, edit_cycle.__file__):
        found.update(Path(script).read_bytes())
    found.update(os.environ.get("RUSTFLAGS", "").encode())
    found.update(subprocess.run(["rustc", "-Vv"], cwd=ROOT / crate, capture_output=True, check=True).stdout)
    return found.hexdigest()


def rust(report, crate, source, target, env, names, jobs):
    """The tests and the release build of one crate, and the path of each executable."""
    built = {name: target / "release" / binaries.file_name(name) for name in names}
    key = sources(report.data["commit"], crate, *INPUTS[crate])
    found = report.crate(crate, key, target / "release")
    if "passed" in found:
        return built
    manifest = source / crate / "Cargo.toml"
    options = ["--timings", "--locked", "-j", jobs, "--manifest-path", manifest, "--target-dir", target]
    shipped = [part for name in names for part in ("--bin", name)]  # each one optimises the whole program
    # So would each harness of the engine: they have a build of their own, and the suite tests the release executables.
    builds = {"release build": ["--release", *shipped], "tests build": ["--profile", "edit", "--tests"]} \
        if crate == "tc" else {"release build": ["--release", *shipped, "--tests"]}
    if found and len(builds) > 1:
        print(f"kept          {crate} {next(iter(builds))}", flush=True)
        del builds[next(iter(builds))]
    for name, wanted in builds.items():
        with report.step(f"{crate} {name}") as run:
            messages = edit_cycle.cargo_build("cargo", [*wanted, *options],
                                              {**env, **UNSHARED} if name == "release build" else env, source, run.stream)
        if name == "release build":
            found = {"key": key, "commit": report.data["commit"],
                     "files": {path.name: digest(path) for path in built.values()}}
            report.keep(crate, found)
    with report.step(f"{crate} tests") as run:
        with redirect_stdout(run.stream):
            passed, ignored = edit_cycle.run_rust_tests(edit_cycle.harnesses(messages), manifest.parent, env, jobs)
    report.keep(crate, {**found, "passed": passed, "ignored": ignored})
    return built


def cross(report, target, source, output, env):
    """The executables for another system, built and not run. The commit that pins them changes no crate: they stay."""
    folder = CROSS[target][0].rpartition("/")[0]
    keys = "".join(sources(report.data["commit"], crate, folder) for crate in (*CRATES, "tc"))
    key = hashlib.sha256(keys.encode()).hexdigest()
    found = report.crate(target, key, output)
    if found:
        print(f"kept          {target}, built in {found['commit'][:12]}", flush=True)
    else:
        shutil.rmtree(output, ignore_errors=True)
        with report.step(f"{target} build") as run:
            script, *options = CROSS[target]
            # The clean copy deletes what is not in the commit, and a run that is cut off must go on from here.
            run([sys.executable, script, "--profile", "release", *options, output], cwd=source,
                env={**env, **UNSHARED, "CARGO_TARGET_DIR": str(WORK / "target" / target)})
        found = {"key": key, "commit": report.data["commit"],
                 "files": {path.name: digest(path) for path in sorted(output.iterdir())}}
        report.keep(target, found)
    report.data["cross"][target] = found["files"]


def suite(report, version, source, dist, env, native, jobs):
    """Install the wheel in a new environment and run every test of the checkout with it."""
    python = interpreter(version)
    version, wanted = version if not Path(version).is_file() else python.parent.name, version
    if version in report.data["python"]:
        print(f"kept          python {version}", flush=True)
        return
    environment = WORK / f"venv-{version if version == wanted else 'given'}"
    wheel, = dist.glob("*.whl")
    with report.step(f"python {version} install") as run:
        shutil.rmtree(environment, ignore_errors=True)
        run([python, "-I", "-m", "venv", environment])
        run([program(environment, "python"), "-I", "-m", "pip", "install", "-q", "--no-index", "--no-deps", wheel])
        run([program(environment, "studioworkflow"), "--version"], cwd=WORK)
        run([program(environment, "python"), "-I", source / "tests" / "check_install.py"], cwd=WORK)
    results, answers = report.logs / f"python-{version}.json", report.logs / f"python-{version}-last.json"
    # The interpreter and its exact version. With --python PATH two of them can have the same name here.
    made = environment / "pyvenv.cfg"
    ran = {"files": report.data["files"], "interpreter": made.read_text(encoding="utf-8") if made.is_file() else ""}
    earlier = None if report.fresh else report.read(results)
    if names := unfinished(earlier, ran):
        print(f"retry         {len(names)} of the {len(earlier['tests'])} tests on python {version}", flush=True)
    with report.step(f"python {version} tests") as run:
        answers.unlink(missing_ok=True)
        try:
            run([program(environment, "python"), "tests/run.py", "-j", jobs, "--slowest", 15, "--report", answers,
                 "--memory", WORK / f"memory-{version}.json", *names],
                cwd=source, env=env)
        finally:
            if found := report.read(answers):
                if names:
                    found["tests"] = {**earlier["tests"], **found["tests"]}
                    found["retried"] = sorted({*earlier.get("retried", ()), *earlier["failures"]})
                report.write(results, {**found, **ran})
            else:  # the next run must not ask for the same names again
                results.unlink(missing_ok=True)
        if not found or {outcome for outcome, _ in found["tests"].values()} - {"passed", "skipped"}:
            raise Failed("The suite left tests without a pass")
        if left_out := unproved(found["tests"], native, found["skipped"]):
            raise Failed(f"Tests of a built executable did not run: {', '.join(left_out)}")
    outcomes = Counter(outcome for outcome, _ in found["tests"].values())
    report.data["python"][version] = {"version": found["python"], "seconds": found["seconds"],
                                      "outcomes": dict(outcomes), "skipped": found["skipped"],
                                      "retried": found.get("retried", []),
                                      "files": dict(report.data["files"])}
    report.save()


# Suites of the public executables. With those built, none of their tests has a reason to skip.
STRICT = {name for tool in ("luau_check", "rbx_query", "sw_core") for name in edit_cycle.SUITES[tool]}


def unfinished(earlier, ran):
    """The tests that did not pass with these files and this Python. Empty, for the whole suite, when some may have no
    outcome: after a crash, or when a module did not load or a shared fixture failed."""
    try:
        names = [name for name, (outcome, _) in earlier["tests"].items() if outcome != "passed"]
        known = (all(earlier[name] == value for name, value in ran.items()) and earlier["crashes"] == 0
                 and set(earlier["failures"]) <= set(names))
    except (AttributeError, KeyError, TypeError, ValueError):
        return []
    known = known and all(re.fullmatch(r"test_\w+\.\w+\.test\w*", name) for name in names)
    return names if known and len(" ".join(names)) < 20_000 else []  # Windows takes 32,767 characters in a command


def unproved(tests, native, reasons=()):
    """Tests of the built executables that skipped, their suites that are missing from the results, and the reasons
    of any other skip that say an executable is not built when it is."""
    needed = {name for tool in native for name in edit_cycle.SUITES[tool]}
    skipped = {name for name, (outcome, _) in tests.items()
               if outcome == "skipped" and name.split(".", 1)[0] in STRICT & needed}
    denied = {reason for reason in reasons if any(f"{tool} is not built" in reason for tool in native)}
    return sorted(skipped | denied | (needed - {name.split(".", 1)[0] for name in tests}))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--commit", default="HEAD", help="what to test (default HEAD)")
    parser.add_argument("--engine", action="store_true", help="also build and test tc/")
    parser.add_argument("--native", action="store_true", help="stop after the executables, for package.py --pin")
    parser.add_argument("--cross", action="append", default=[], choices=CROSS, metavar="TARGET",
                        help=f"also build, without running, {', '.join(CROSS)}")
    parser.add_argument("--python", action="append", help=f"version or path, repeatable (default {', '.join(PYTHONS)})")
    parser.add_argument("--fresh", action="store_true", help="run every step again, whatever passed before")
    parser.add_argument("--now", action=turn.Now)
    parser.add_argument("-j", "--jobs", type=int, default=6, help="compiler jobs and tests at the same time")
    args = parser.parse_args(argv)
    with alone():
        return check(args)


def check(args):
    (WORK / "downloads").mkdir(exist_ok=True)
    commit = git("rev-parse", "--verify", f"{args.commit}^{{commit}}")
    if git("status", "--porcelain"):
        print("Uncommitted changes in this checkout are not part of the test.")
    version = tomllib.loads(git("show", f"{commit}:pyproject.toml"))["project"]["version"]
    report = Report(WORK / "results", commit, git("rev-parse", f"{commit}^{{tree}}"), version, args.engine, args.fresh)
    print(f"Testing {commit[:12]}, version {version}", flush=True)
    if not (WORK / "target").is_dir():
        print(f"{WORK} is cold: everything compiles once. Keep one folder for all versions.", flush=True)
    source, dist = WORK / "source", WORK / "dist"
    env = {name: value for name, value in os.environ.items()
           if not name.startswith(("STUDIOWORKFLOW_", "SW_", "CARGO_TARGET_DIR"))}
    # The scripts of the other systems have no option for the jobs.
    env.update(CARGO_BUILD_JOBS=str(args.jobs), RAYON_NUM_THREADS="1", RUST_TEST_THREADS="1", SW_TEST_GPU="0")
    try:
        with report.step("clean copy"):
            clean_copy(commit, source)
        if not unchanged(report.data["dist"], dist):
            with report.step("wheel and source archive") as run:
                shutil.rmtree(dist, ignore_errors=True)
                builder = WORK / "venv-build"
                if not program(builder, "pyproject-build").is_file():
                    run([interpreter(PYTHONS[-1]), "-I", "-m", "venv", "--clear", builder])
                    run([program(builder, "python"), "-I", "-m", "pip", "install", "-q", "build==1.3.0",
                         "setuptools==80.9.0"])
                run([program(builder, "python"), "-I", "-m", "build", "--no-isolation", "--outdir", dist, source])
            report.data["dist"] = {path.name: digest(path) for path in dist.iterdir()}
        report.data["files"].update(report.data["dist"])
        native = {}
        for crate in (*CRATES, *(("tc",) if report.data["engine"] else ())):
            names = [name for name, owner in binaries.CRATES.items() if owner == crate]
            native.update(rust(report, crate, source, WORK / "target" / crate, env, names, args.jobs))
        for name, path in native.items():
            env.update(dict.fromkeys(edit_cycle.variables(name), str(path)))
        report.suites()
        for target in args.cross:
            cross(report, target, source, WORK / "cross" / target,
                  dict(env, CARGO_TARGET_DIR=str(WORK / "target" / "cross")))
        archive, = dist.glob("*.tar.gz")
        env.update(STUDIOWORKFLOW_TEST_WHEEL=str(next(dist.glob("*.whl"))), STUDIOWORKFLOW_TEST_SDIST=str(archive))
        if os.name == "nt":
            env["PATH"] = str(fetch("lune", WORK / "downloads")) + os.pathsep + env["PATH"]
        for wanted in () if args.native else args.python or PYTHONS:
            suite(report, wanted, source, dist, env, native, args.jobs)
        report.data["passed"] = bool(report.data["python"])
    except (Failed, OSError, subprocess.CalledProcessError, ValueError) as error:
        report.data["error"] = str(error)
        print(f"Stopped: {error}", file=sys.stderr)
    report.save()
    for name, found in report.data["python"].items():
        print(f"python {name}: {found['outcomes']}")
    fine = "error" not in report.data
    print(f"{'PASSED' if fine else 'FAILED'} {commit[:12]} in {report.data['seconds']:.0f}s, "
          f"summary in {report.path}")
    return 0 if fine else 1


if __name__ == "__main__":
    for output in (sys.stdout, sys.stderr):
        output.reconfigure(errors="backslashreplace")  # a test may print what this console cannot
    turn.lower_priority()
    sys.exit(main())

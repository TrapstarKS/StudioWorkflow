"""Partial local feedback only. See CONTRIBUTING.md for release validation."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from threading import Timer
from time import monotonic
import tomllib

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

import turn
from studioworkflow import binaries


JOBS = "6"  # compiler jobs, and Rust tests at the same time
TEST_SECONDS = 180  # for one process of Rust tests
SCOPES = {
    "python": (),
    "syntax": ("luau_check",),
    "query": ("rbx_query",),
    "tools": ("luau_check", "rbx_query"),
    "core": ("sw_core",),
    "play": ("play_test",),
    "observer": ("studioworkflow-tc",),
    "tc": ("play_test", "studioworkflow-tc"),
    "all": ("luau_check", "rbx_query", "sw_core", "play_test", "studioworkflow-tc"),
}
SUITES = {
    "luau_check": ("test_syntax",),
    "rbx_query": ("test_rbxl",),
    "sw_core": ("test_core_protocol", "test_core_supervisor"),
    "play_test": ("test_playtest",),
    "studioworkflow-tc": ("test_transport_recovery",),
}


@contextmanager
def stage(label):
    start = monotonic()
    print(f"Starting {label}", flush=True)
    try:
        yield
    finally:
        print(f"{label} elapsed {monotonic() - start:.2f}s", flush=True)


# sccache puts every CARGO_* variable in the key of each Rust object. These change none, so a shell that sets one more
# would compile the whole engine again. The network ones may be needed to fetch it, and go in the command.
NETWORK = {"CARGO_NET_GIT_FETCH_WITH_CLI": "net.git-fetch-with-cli", "CARGO_NET_OFFLINE": "net.offline"}


def cargo_build(cargo, options, env, folder, log=None):
    """Cargo's messages. One command builds everything a profile needs: an antivirus may delete a build script that
    just ran, and the next command would then compile again all that depends on it."""
    settings = [part for name, key in NETWORK.items() if env.get(name) for part in ("--config", f"{key}={env[name]}")]
    env = {name: value for name, value in env.items() if name not in NETWORK and not name.startswith("CARGO_TERM_")}
    command = [cargo, "build", *settings, *map(str, options), "--message-format=json-render-diagnostics"]
    if log:
        log.write("> " + subprocess.list2cmdline(map(str, command)) + "\n")
        log.flush()
    with subprocess.Popen(command, cwd=folder, env=env, stdout=subprocess.PIPE, stderr=log) as process:
        messages = [json.loads(line) for line in process.stdout]
        if process.wait():
            raise RuntimeError("Cargo build failed")
    if not all(isinstance(message, dict) for message in messages):
        raise RuntimeError("Invalid Cargo output")
    return messages


def harnesses(messages, names=None):
    """[(target name, executable)] of the test harnesses, in Cargo's order: the library's and those of `names`."""
    return [(item["target"]["name"], item["executable"]) for item in messages
            if item.get("reason") == "compiler-artifact" and item["profile"]["test"] and item.get("executable")
            and (names is None or item["target"]["name"] in names or item["target"]["kind"] != ["bin"])]


def artifacts(messages, manifest, folder, names):
    selected = {}
    for msg in messages:
        if msg.get("reason") != "compiler-artifact" or msg["profile"]["test"] or not msg.get("executable"):
            continue
        target = msg["target"]
        name = target["name"]
        if name not in names or target["kind"] != ["bin"]:
            continue
        path = folder / binaries.file_name(name)
        if (name in selected or Path(msg["manifest_path"]) != manifest
                or Path(msg["executable"]) != path or type(msg["fresh"]) is not bool
                or path.resolve(strict=True) != path or not path.is_file() or not os.access(path, os.X_OK)):
            raise RuntimeError(f"Unverified edit executable for {name}")
        selected[name] = (path, msg["fresh"])
    if set(selected) != set(names):
        raise RuntimeError("Cargo did not report every requested edit executable")
    return selected


@contextmanager
def committed(lock):
    """A Cargo that ignores resolver.lockfile-path would write the local engine's paths into the committed lock."""
    before = lock.read_bytes() if lock.is_file() else None
    try:
        yield
    finally:
        if (lock.read_bytes() if lock.is_file() else None) != before:
            if before is not None:
                lock.write_bytes(before)
            raise RuntimeError(f"Cargo changed {lock}, so its committed content was put back. "
                               "Use Cargo 1.97 or newer with --engine-config")


def build(crate, names, env, rust_tests, config=None):
    manifest = ROOT / crate / "Cargo.toml"
    target = (binaries.configured_target(ROOT) or ROOT / crate / "target").resolve()
    folder = target / "edit"
    if folder.resolve() != folder:
        raise RuntimeError("Redirected edit output directory")
    cache = "existing edit cache" if any((folder / name).is_dir() for name in ("deps", "build")) \
        else "cold edit cache"
    cargo = binaries.on_path(binaries.file_name("cargo"))
    if not cargo:
        raise RuntimeError("Cargo is required on an absolute PATH entry")
    # A local engine resolves to paths, which the committed lock cannot describe. The configuration names its own lock.
    resolution = ["--config", str(config)] if config else ["--locked"]
    options = ["--profile", "edit", *resolution, "-j", JOBS, "--manifest-path", str(manifest),
               "--target-dir", str(target)]
    for name in names:
        options.extend(["--bin", name])

    if rust_tests:
        options.append("--tests")

    with stage(f"{crate} build ({cache})"):
        messages = cargo_build(cargo, options, env, ROOT)
        selected = artifacts(messages, manifest, folder, names)
        for name, (_, fresh) in selected.items():
            print(name, "fresh" if fresh else "compiled", flush=True)
    if rust_tests:
        with stage(f"{crate} Rust tests"):
            run_rust_tests(harnesses(messages, names), manifest.parent, env)
    return {variable: str(path) for name, (path, _) in selected.items() for variable in variables(name)}


def run_rust_tests(built, folder, env, jobs=int(JOBS)):
    """Every harness in a few processes side by side, each with a temporary folder of its own. Inside one the tests run
    in order, as Cargo runs them: a process for each test costs more than most of the tests."""
    env = dict(env, CARGO_MANIFEST_DIR=str(folder))
    found, ignored = [], 0
    for target, executable in built:
        def names(*options):
            listed = subprocess.run([executable, "--list", "--format", "terse", *options], cwd=folder, env=env,
                                    capture_output=True, text=True, encoding="utf-8", check=True).stdout
            return [line.removesuffix(": test") for line in listed.splitlines() if line.endswith(": test")]

        left_out = set(names("--ignored"))
        ignored += len(left_out)
        found.append((target, executable, [name for name in names() if name not in left_out]))
    total = sum(len(tests) for _, _, tests in found)
    if not total:
        raise RuntimeError("Cargo built no Rust test")
    size = min(100, -(-total // (jobs * 8)))  # a Windows command line holds 32,767 characters
    # Neighbours stay together, as in Cargo's own run: what one kind of test leaves behind can slow another kind.
    batches = [(target, executable, tests[start:start + size]) for target, executable, tests in found
               for start in range(0, len(tests), size)]

    def run(target, executable, tests):
        """(seconds of each test, output of each failure)"""
        times, output, last = [], [], monotonic()
        with tempfile.TemporaryDirectory(prefix="swr", ignore_cleanup_errors=True) as scratch:
            process = subprocess.Popen([executable, "--exact", "--test-threads=1", *tests], cwd=folder,
                                       env={**env, **dict.fromkeys(("TEMP", "TMP", "TMPDIR"), scratch)},
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            limit = Timer(TEST_SECONDS, process.kill)
            limit.start()
            for line in process.stdout:
                line = line.decode("utf-8", "replace")
                output.append(line)
                if done := re.match(r"test (\S+)(?: - should panic)? \.\.\. ", line):
                    times.append((monotonic() - last, f"{target}::{done[1]}"))
                    last = monotonic()
            code = process.wait()
            limit.cancel()
        text = "".join(output)
        results = re.findall(r"(?m)^test result: \w+\. (\d+) passed; (\d+) failed; 0 ignored", text)
        if code == 0 and results == [(str(len(tests)), "0")]:
            return times, {}
        failed = set(re.findall(r"(?m)^    (\S+)$", text.rpartition("\nfailures:\n")[2])) & set(tests)
        if len(results) == 1 and failed and int(results[0][0]) + len(failed) == len(tests):
            return times, {f"{target}::{name}": text for name in failed}
        if len(tests) == 1:
            return times, {f"{target}::{tests[0]}": f"{text}\nEnded with code {code}"}
        # A crash or the time limit took the whole batch. Alone, each test says which one it was.
        alone = [run(target, executable, [name]) for name in tests]
        failures = {name: said for _, broken in alone for name, said in broken.items()}
        return ([item for seconds, _ in alone for item in seconds],
                failures or {f"{target}::{tests[0]} and {len(tests) - 1} more, only together": text})

    times, failures = [], {}
    with ThreadPoolExecutor(jobs) as pool:
        for seconds, broken in pool.map(lambda batch: run(*batch), batches):
            times += seconds
            failures.update(broken)
            for name, text in broken.items():
                print(f"\nFAILED: {name}\n{text[-6000:]}", flush=True)
    for seconds, name in sorted(times, reverse=True)[:5]:
        print(f"{seconds:7.2f}s {name}")
    print(f"test result: {total - len(failures)} passed; {len(failures)} failed; {ignored} ignored", flush=True)
    if failures:
        raise RuntimeError("Failed Rust tests: " + ", ".join(sorted(failures)))
    return total, ignored


def variables(name):
    """test_core_protocol looks for old debug builds too unless its own variable names the binary."""
    return (binaries.OVERRIDES[name], *(("SW_CORE_TEST_BINARY",) if name == "sw_core" else ()))


def cycle(scope, rust_tests, config=None):
    env = dict(os.environ, CARGO_BUILD_JOBS=JOBS, RAYON_NUM_THREADS="1", RUST_TEST_THREADS="1",
               SW_TEST_GPU="0")
    for name in binaries.OVERRIDES:
        for key in variables(name):
            env.pop(key, None)
    overrides = {}
    for crate in ("tools", "core", "tc"):
        names = [name for name in SCOPES[scope] if binaries.CRATES[name] == crate]
        if names:
            with turn.hold(), committed(ROOT / crate / "Cargo.lock"):
                overrides.update(build(crate, names, env, rust_tests, config if crate == "tc" else None))
    suites = ["test_protocol_integration", *(suite for name in SCOPES[scope] for suite in SUITES[name])]
    env = dict(env, **overrides, PYTHONPATH=os.pathsep.join(map(str, (ROOT, ROOT / "tests"))))
    with stage("Python " + " ".join(suites)):
        subprocess.run([sys.executable, str(ROOT / "tests" / "run.py"), *suites], cwd=ROOT, env=env, check=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scope", choices=SCOPES)
    parser.add_argument("--rust-tests", action="store_true", help="also test the selected Rust binaries")
    parser.add_argument("--engine-config", type=Path, help="Cargo configuration outside the checkout that builds tc/ "
                        "with a local engine and sets resolver.lockfile-path")
    parser.add_argument("--now", action=turn.Now)
    args = parser.parse_args(argv)
    if args.scope == "python" and args.rust_tests:
        parser.error("--rust-tests requires a native scope")
    if args.engine_config:
        try:
            config = args.engine_config.resolve(strict=True)
            lock = tomllib.loads(config.read_text(encoding="utf-8")).get("resolver", {}).get("lockfile-path")
        except (OSError, ValueError) as error:
            parser.error(f"--engine-config: {error}")
        if (config.is_relative_to(ROOT) or not lock or not Path(lock).is_absolute()
                or Path(lock).resolve().is_relative_to(ROOT)):
            parser.error("--engine-config and its absolute resolver.lockfile-path must be outside this checkout")
        args.engine_config = config
    start = monotonic()
    status = "incomplete"
    try:
        cycle(args.scope, args.rust_tests, args.engine_config)
        status = "completed"
        return 0
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        print(f"Edit cycle failed ({error})", file=sys.stderr)
        return 1
    finally:
        elapsed = monotonic() - start - turn.waited
        budget = "exceeded 600s" if elapsed > 600 else "within 600s"
        print(f"Partial development run ({args.scope}) {status}, total {elapsed:.2f}s, {budget}. "
              "Never qualifies a release or performance baseline.", flush=True)


if __name__ == "__main__":
    for output in (sys.stdout, sys.stderr):
        output.reconfigure(errors="backslashreplace")  # a test may print what this console cannot
    turn.lower_priority()
    sys.exit(main())

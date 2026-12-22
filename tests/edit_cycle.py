"""Partial local feedback only. See CONTRIBUTING.md for release validation."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic
import tomllib

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from studioworkflow import binaries


JOBS = "6"  # compiler jobs only, Rust tests stay serial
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


def artifacts(lines, manifest, folder, names):
    selected = {}
    for line in lines:
        msg = json.loads(line)
        if not isinstance(msg, dict):
            raise RuntimeError("Invalid Cargo output")
        if msg.get("reason") != "compiler-artifact" or not msg.get("executable"):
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
    cache = "existing edit cache" if (folder / "deps").is_dir() else "cold edit cache"
    cargo = binaries.on_path(binaries.file_name("cargo"))
    if not cargo:
        raise RuntimeError("Cargo is required on an absolute PATH entry")
    # A local engine resolves to paths, which the committed lock cannot describe. The configuration names its own lock.
    resolution = ["--config", str(config)] if config else ["--locked"]
    options = ["--profile", "edit", *resolution, "-j", JOBS, "--manifest-path", str(manifest),
               "--target-dir", str(target)]
    for name in names:
        options.extend(["--bin", name])

    with stage(f"{crate} build ({cache})"):
        command = [cargo, "build", *options, "--message-format=json-render-diagnostics"]
        with subprocess.Popen(command, cwd=ROOT, env=env, stdout=subprocess.PIPE) as process:
            selected = artifacts(process.stdout, manifest, folder, names)
            if process.wait():
                raise RuntimeError(f"Cargo build failed for {crate}")
        for name, (_, fresh) in selected.items():
            print(name, "fresh" if fresh else "compiled", flush=True)
    if rust_tests:
        library = ["--lib"] if (manifest.parent / "src" / "lib.rs").is_file() else []
        with stage(f"{crate} Rust tests"):
            subprocess.run([cargo, "test", *options, *library, "--", "--test-threads=1"], cwd=ROOT, env=env, check=True)
    return {variable: str(path) for name, (path, _) in selected.items() for variable in variables(name)}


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
            with committed(ROOT / crate / "Cargo.lock"):
                overrides.update(build(crate, names, env, rust_tests, config if crate == "tc" else None))
    suites = ["test_protocol_integration", *(suite for name in SCOPES[scope] for suite in SUITES[name])]
    env = dict(env, **overrides, PYTHONPATH=os.pathsep.join(map(str, (ROOT, ROOT / "tests"))))
    with stage("Python " + " ".join(suites)):
        subprocess.run([sys.executable, "-m", "unittest", *suites], cwd=ROOT, env=env, check=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scope", choices=SCOPES)
    parser.add_argument("--rust-tests", action="store_true", help="also test the selected Rust binaries")
    parser.add_argument("--engine-config", type=Path, help="Cargo configuration outside the checkout that builds tc/ "
                        "with a local engine and sets resolver.lockfile-path")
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
        elapsed = monotonic() - start
        budget = "exceeded 600s" if elapsed > 600 else "within 600s"
        print(f"Partial development run ({args.scope}) {status}, total {elapsed:.2f}s, {budget}. "
              "Never qualifies a release or performance baseline.", flush=True)


if __name__ == "__main__":
    sys.exit(main())

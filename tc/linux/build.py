"""Build the Linux x64 executables on any system: python tc/linux/build.py [--profile release] [--crate tc ...] OUTPUT

Needs Rust with the x86_64-unknown-linux-gnu target, cargo-zigbuild and Zig (CARGO_ZIGBUILD_ZIG_PATH, or `zig` in PATH).
tc/ also needs read access to its private engine."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

REPOSITORY = Path(__file__).resolve().parents[2]
TARGET = "x86_64-unknown-linux-gnu"
# RHEL 8, Debian 10 and Ubuntu 20.04 or newer.
GLIBC = "2.28"
TOOLS = {"tc": ("studioworkflow-tc", "play_test"), "tools": ("rbx_query", "luau_check"), "core": ("sw_core",)}


def sound(zig, folder):
    """asound.c as the static library alsa-sys links, in place of its pkg-config lookup."""
    folder.mkdir(parents=True, exist_ok=True)
    library = folder / "libasound.a"
    library.unlink(missing_ok=True)
    source = Path(__file__).with_name("asound.c")
    subprocess.run([zig, "cc", "-target", f"x86_64-linux-gnu.{GLIBC}", "-O2", "-fPIC", "-c", source, "-o", "asound.o"],
                   check=True, cwd=folder)
    subprocess.run([zig, "ar", "rcs", library.name, "asound.o"], check=True, cwd=folder)
    override = f"target.{TARGET}.alsa"
    return ["--config", f'{override}.rustc-link-lib=["static=asound"]',
            "--config", f"{override}.rustc-link-search={json.dumps([folder.as_posix()])}"]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("output", type=Path, help="folder that receives the executables")
    parser.add_argument("--profile", default="release")
    parser.add_argument("--crate", action="append", choices=TOOLS, help="default: tc, tools and core")
    args = parser.parse_args()
    zig = os.environ.get("CARGO_ZIGBUILD_ZIG_PATH") or shutil.which("zig")
    if not zig or not shutil.which("cargo-zigbuild"):
        parser.exit(1, "Install cargo-zigbuild and Zig, or set CARGO_ZIGBUILD_ZIG_PATH.\n")
    args.output.mkdir(parents=True, exist_ok=True)
    for crate in args.crate or TOOLS:
        manifest = REPOSITORY / crate / "Cargo.toml"
        target = Path(os.environ.get("CARGO_TARGET_DIR") or REPOSITORY / crate / "target").resolve()
        options = sound(zig, target / "linux-sound") if crate == "tc" else []
        subprocess.run(["cargo", "zigbuild", "--locked", "--profile", args.profile, "--manifest-path", manifest,
                        "--target", f"{TARGET}.{GLIBC}", *options,
                        *(part for name in TOOLS[crate] for part in ("--bin", name))], check=True)
        for name in TOOLS[crate]:
            shutil.copy2(target / TARGET / args.profile / name, args.output / name)
            print(args.output / name, file=sys.stderr)


if __name__ == "__main__":
    main()

"""Build, sign and pack the macOS executables: python tc/mac/build.py [--profile release] [--crate tools ...] OUTPUT

On a Mac: needs Rust and the Xcode command line tools (`xcode-select --install`), and read access to the private
engine for tc/. With --notices it also writes the ZIP and its manifest.

On another system: also needs the aarch64-apple-darwin target, cargo-zigbuild and Zig (CARGO_ZIGBUILD_ZIG_PATH, or
`zig` in PATH). No Apple SDK takes part. Zig brings open headers and libSystem, and stubs() names the frameworks, whose
symbols are only looked up on the Mac, some of them at the first call. Run the result on a Mac before you ship it."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import struct
import subprocess
import sys

REPOSITORY = Path(__file__).resolve().parents[2]
MINIMUM_MACOS = "11.0"
TARGETS = {"macos-arm64": "aarch64-apple-darwin", "macos-x64": "x86_64-apple-darwin"}
TOOLS = {"tc": ("studioworkflow-tc", "play_test"), "tools": ("rbx_query", "luau_check"), "core": ("sw_core",)}
# The version folder in each framework's own name. It is the same in Apple's SDKs from 11.3 to 26.5.
FRAMEWORKS = {"AppKit": "C", "AudioToolbox": "A", "AVFAudio": "A", "AVFoundation": "A", "CoreAudio": "A",
              "CoreFoundation": "A", "CoreGraphics": "A", "CoreServices": "A", "Foundation": "C", "IOSurface": "A",
              "Metal": "A", "QuartzCore": "A", "Security": "A"}
# What those frameworks and the Objective-C runtime export starts like this.
SYSTEM_SYMBOLS = ("_objc_", "_OBJC_", "__objc_", "___CFConstantString", "_CF", "_kCF", "_CG", "_kCG", "_CA", "_kCA", "_MTL",
                  "_NS", "_Audio", "_kAudio", "_AU", "_kAU", "_AV", "_IOSurface", "_kIOSurface", "_Sec", "_kSec",
                  "_FSEvent", "_kFSEvent",
                  "_class_", "_imp_", "_ivar_", "_method_", "_object_", "_property_", "_protocol_", "_sel_")
# A library's name and no symbols, for the linker.
STUB = """--- !tapi-tbd
tbd-version: 4
targets: [ arm64-macos, x86_64-macos ]
install-name: '%s'
current-version: 1
compatibility-version: 1
...
"""
LC_DYLD_INFO = 0x22
LC_CODE_SIGNATURE = 0x1D
LC_LOAD_DYLIB = 0xC
SUPERBLOB, CODE_DIRECTORY = 0xFADE0CC0, 0xFADE0C02
AD_HOC = 0x2


class Unsigned(ValueError):
    pass


def commands(data):
    """(command, offset) of each load command of a 64-bit little-endian Mach-O file."""
    if data[:4] != b"\xcf\xfa\xed\xfe":
        raise ValueError("Expected a 64-bit Mach-O file")
    count, = struct.unpack_from("<I", data, 16)
    offset = 32
    for _ in range(count):
        command, size = struct.unpack_from("<II", data, offset)
        if size < 8:
            raise ValueError("Damaged load commands")
        yield command, offset
        offset += size


def libraries(data):
    names = []
    for command, offset in commands(data):
        if command & 0x7FFFFFFF in (LC_LOAD_DYLIB, 0x18, 0x1F):  # also weak and re-exported
            start = offset + struct.unpack_from("<I", data, offset + 8)[0]
            names.append(data[start:data.index(b"\0", start)].decode())
    return names


def deferred(data):
    """Symbols the macOS loader looks for in every library. Read from its own bind table: Zig leaves the library
    number of these at 0 in the symbol table."""
    names = set()
    for command, offset in commands(data):
        if command & 0x7FFFFFFF != LC_DYLD_INFO:
            continue
        tables = struct.unpack_from("<10I", data, offset + 8)
        for start, size in (tables[2:4], tables[6:8]):  # bind and lazy bind
            position, end, anywhere, name = start, start + size, False, ""
            while position < end:
                operation, value = data[position] & 0xF0, data[position] & 0x0F
                position += 1
                if operation in (0x10, 0x20):  # a library by number
                    anywhere = False
                elif operation == 0x30:  # a special place: -2 is every library
                    anywhere = value == 0x0E
                elif operation == 0x40:
                    stop = data.index(b"\0", position)
                    name, position = data[position:stop].decode(), stop + 1
                elif 0x90 <= operation <= 0xC0 and anywhere:  # bind what was set so far, in any order
                    names.add(name)
                for _ in range({0x20: 1, 0x60: 1, 0x70: 1, 0x80: 1, 0xA0: 1, 0xC0: 2}.get(operation, 0)):
                    while data[position] & 0x80:  # ULEB128 operands
                        position += 1
                    position += 1
    return sorted(names)


def verify_signature(data):
    """Check every page hash of an ad hoc signature, as the kernel of Apple Silicon does before it runs the file."""
    found = [struct.unpack_from("<II", data, offset + 8) for command, offset in commands(data)
             if command == LC_CODE_SIGNATURE]
    if len(found) != 1:
        raise Unsigned("No code signature")
    start, size = found[0]
    blob = data[start:start + size]
    magic, _, count = struct.unpack_from(">III", blob)
    if magic != SUPERBLOB:
        raise Unsigned("Damaged code signature")
    for index in range(count):
        _, offset = struct.unpack_from(">II", blob, 12 + 8 * index)
        if struct.unpack_from(">I", blob, offset)[0] != CODE_DIRECTORY:
            continue
        directory = blob[offset:]
        (_, _, _, flags, hashes, _, _, slots, limit, width, kind, _,
         page) = struct.unpack_from(">IIIIIIIIIBBBB", directory)
        if kind != 2 or width != 32 or not flags & AD_HOC:
            raise Unsigned("Expected an ad hoc signature with SHA-256")
        if limit != start:
            raise Unsigned("The signature does not cover the whole file")
        for slot in range(slots):
            expected = directory[hashes + width * slot:hashes + width * (slot + 1)]
            chunk = data[slot << page:min((slot + 1) << page, limit)]
            if hashlib.sha256(chunk).digest() != expected:
                raise Unsigned(f"Page {slot} changed after it was signed")
        return slots
    raise Unsigned("No code directory")


def framework(name):
    return f"/System/Library/Frameworks/{name}.framework/Versions/{FRAMEWORKS[name]}/{name}"


def forget_executables(folder):
    """Make cargo link the tools with frameworks again: it does not notice that a library description changed."""
    names = "|".join(name.replace("-", "[-_]") for name in (*TOOLS["tc"], *TOOLS["core"]))
    for path in list(folder.glob("*-apple-darwin/**/*")):
        if re.fullmatch(rf"(?:{names})(?:-[0-9a-f]{{16}})?", path.name) and path.is_file():
            path.unlink()


def stubs(folder, target):
    """Cargo options that link the system frameworks by path and leave their symbols to the macOS loader."""
    paths = {f"{name}.framework/{name}.tbd": framework(name) for name in FRAMEWORKS}
    paths["libobjc.tbd"] = "/usr/lib/libobjc.A.dylib"
    texts = {folder / path: STUB % library for path, library in paths.items()}
    if any(not path.is_file() or path.read_text(encoding="ascii") != text for path, text in texts.items()):
        forget_executables(folder.parent)
        for path, text in texts.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="ascii", newline="\n")
    flags = [f"-L{folder.as_posix()}", f"-Clink-arg=-F{folder.as_posix()}", "-Clink-arg=-undefined",
             "-Clink-arg=dynamic_lookup"]
    return ["--config", f"target.{target}.rustflags={json.dumps(flags)}"]


def build(crate, target, profile, native):
    """Folder with the executables of one crate."""
    environment = {**os.environ, "MACOSX_DEPLOYMENT_TARGET": os.environ.get("MACOSX_DEPLOYMENT_TARGET", MINIMUM_MACOS)}
    folder = Path(environment.get("CARGO_TARGET_DIR") or REPOSITORY / crate / "target").resolve()
    # The crates of tools/ use no framework, and there a missing symbol must stop the linker.
    options = stubs(folder / "mac-stubs", target) if crate != "tools" and not native else []
    subprocess.run(["cargo", "build" if native else "zigbuild", "--locked", "--profile", profile,
                    "--manifest-path", REPOSITORY / crate / "Cargo.toml", "--target", target, *options,
                    *(part for name in TOOLS[crate] for part in ("--bin", name))], check=True, env=environment)
    return folder / target / profile


def finish(source, destination, native, target):
    shutil.copyfile(source, destination)
    destination.chmod(0o755)
    if native:
        # Stripping changes the pages, so sign last.
        subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", destination], check=True)
        subprocess.run(["/usr/bin/codesign", "--verify", "--strict", destination], check=True)
    data = destination.read_bytes()
    # Zig signs for Apple Silicon only, the one that refuses an unsigned program.
    if native or target == "macos-arm64":
        verify_signature(data)
    foreign = [name for name in libraries(data) if not name.startswith(("/usr/lib/", "/System/Library/"))]
    if foreign:
        raise ValueError(f"{destination.name} needs libraries that another Mac may not have: {', '.join(foreign)}")
    wrong = [name for name in libraries(data) if (last := name.rsplit("/", 1)[-1]) in FRAMEWORKS and name != framework(last)]
    if wrong:
        raise ValueError(f"{destination.name} would not start: macOS has no {', '.join(wrong)}")
    missing = [name for name in deferred(data) if not name.startswith(SYSTEM_SYMBOLS)]
    if missing:
        raise ValueError(f"{destination.name} would not start: nothing defines {', '.join(missing[:20])}")
    print(f"{hashlib.sha256(data).hexdigest()}  {destination.name}  {len(data)} bytes")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("output", type=Path, help="folder that receives the executables")
    parser.add_argument("--profile", default="release")
    parser.add_argument("--crate", action="append", choices=TOOLS, help="default: tc, tools and core")
    parser.add_argument("--target", choices=TARGETS, default="macos-x64" if platform.machine() == "x86_64"
                        and sys.platform == "darwin" else "macos-arm64")
    parser.add_argument("--notices", type=Path, help="reviewed THIRD-PARTY-NOTICES.txt; also writes OUTPUT/package")
    args = parser.parse_args(argv)
    native = sys.platform == "darwin"
    crates = args.crate or list(TOOLS)
    if args.notices and "tc" not in crates:
        parser.error("a package needs the tools of tc")
    if not native and not shutil.which("cargo-zigbuild"):
        parser.exit(1, "Install cargo-zigbuild and Zig, or run this on a Mac.\n")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    for crate in crates:
        folder = build(crate, TARGETS[args.target], args.profile, native)
        for name in TOOLS[crate]:
            finish(folder / name, output / name, native, args.target)
    if args.notices:
        sys.path.insert(0, str(REPOSITORY))
        from studioworkflow import __version__
        subprocess.run([sys.executable, REPOSITORY / "tests/prepare_prebuilt.py", "--version", __version__,
                        "--target", args.target, "--source", output, "--reviewed-license", REPOSITORY / "LICENSE",
                        "--reviewed-notices", args.notices.resolve(), "--output", output / "package"], check=True)


if __name__ == "__main__":
    main()

"""The signature and library checks of tc/mac/build.py, on a small Mach-O file made here."""

import hashlib
import importlib.util
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest import mock

SPEC = importlib.util.spec_from_file_location("mac_build", Path(__file__).resolve().parents[1] / "tc/mac/build.py")
build = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(build)

PAGE = 4096


def signature(body, flags):
    pages = [hashlib.sha256(body[at:at + PAGE]).digest() for at in range(0, len(body), PAGE)]
    name = b"tool\0"
    size = 40 + len(name) + 32 * len(pages)
    directory = struct.pack(">IIIIIIIIIBBBB", 0xFADE0C02, size, 0x20400, flags, 40 + len(name), 40, 0, len(pages),
                            len(body), 32, 2, 0, 12) + name + b"".join(pages)
    return struct.pack(">IIIII", 0xFADE0CC0, 20 + len(directory), 1, 0, 20) + directory


def executable(*, libraries=("/usr/lib/libSystem.B.dylib",), signed=True, flags=0x20002, symbols=()):
    """symbols: (name, library) as the loader binds them, in the second page. -2 is any library."""
    loads = []
    # Segment and a long offset, then per symbol: name, library, type and "bind", in the order Zig writes them.
    table = b"\x72\x90\x80\x04" + b"".join(
        b"\x40" + name.encode() + bytes([0, 0x30 | library & 15 if library < 0 else 0x10 | library, 0x51, 0x90])
        for name, library in symbols) + b"\0"
    loads.append(struct.pack("<II10I", 0x80000022, 48, 0, 0, 0, 0, 0, 0, PAGE, len(table), 0, 0))
    for name in libraries:
        text = name.encode() + b"\0"
        text += bytes(-(24 + len(text)) % 8)
        loads.append(struct.pack("<IIIIII", 0xC, 24 + len(text), 24, 0, 0, 0) + text)
    total = PAGE * 2 + 100
    size = len(signature(bytes(total), flags))
    if signed:
        loads.append(struct.pack("<IIII", 0x1D, 16, total, size))
    header = struct.pack("<IIIIIIII", 0xFEEDFACF, 0x0100000C, 0, 2, len(loads), sum(map(len, loads)), 0, 0)
    body = ((header + b"".join(loads)).ljust(PAGE, b"\x90") + table).ljust(total, b"\x90")
    return body + (signature(body, flags) if signed else b"")


class Signature(unittest.TestCase):
    def test_every_page_is_checked(self):
        data = executable()
        self.assertEqual(build.verify_signature(data), 3)
        for position in (200, PAGE + 1, PAGE * 2 + 99):
            changed = bytearray(data)
            changed[position] ^= 1
            with self.subTest(position=position), self.assertRaisesRegex(build.Unsigned, "changed after"):
                build.verify_signature(bytes(changed))

    def test_a_signature_of_only_the_first_page_is_refused(self):
        data, end = executable(), PAGE * 2 + 100
        with self.assertRaisesRegex(build.Unsigned, "whole file"):
            build.verify_signature(data[:end] + signature(data[:PAGE], 0x20002).ljust(len(data) - end, b"\0"))

    def test_missing_or_other_signatures_are_refused(self):
        for data in (executable(signed=False), executable(flags=0)):
            with self.assertRaises(build.Unsigned):
                build.verify_signature(data)
        with self.assertRaises(ValueError):
            build.verify_signature(b"MZ" + bytes(100))


class Stubs(unittest.TestCase):
    def test_frameworks_are_named_and_their_symbols_wait_for_macos(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        option, value = build.stubs(folder, "aarch64-apple-darwin")
        key, flags = value.split("=", 1)
        self.assertEqual((option, key), ("--config", "target.aarch64-apple-darwin.rustflags"))
        self.assertEqual(json.loads(flags)[-2:], ["-Clink-arg=-undefined", "-Clink-arg=dynamic_lookup"])
        metal = (folder / "Metal.framework/Metal.tbd").read_text()
        self.assertIn("install-name: '/System/Library/Frameworks/Metal.framework/Versions/A/Metal'\n", metal)
        self.assertNotIn("symbols", metal)

    def test_only_the_crates_with_frameworks_use_them_and_only_away_from_a_mac(self):
        with mock.patch.object(build.subprocess, "run") as run, mock.patch.object(build, "stubs", return_value=["STUBS"]):
            for crate, native, expected in (("tc", False, True), ("tc", True, False), ("core", False, True),
                                            ("core", True, False), ("tools", False, False)):
                build.build(crate, "aarch64-apple-darwin", "release", native)
                with self.subTest(crate=crate, native=native):
                    self.assertIs("STUBS" in run.call_args.args[0], expected)
                    self.assertEqual(run.call_args.args[0][1], "build" if native else "zigbuild")


class Finish(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch("builtins.print"))

    def finish(self, data, native=False, target="macos-arm64"):
        source = self.folder / "source"
        source.write_bytes(data)
        with mock.patch.object(build.subprocess, "run") as run:
            build.finish(source, self.folder / "tool", native, target)
        return [call.args[0][:4] for call in run.call_args_list]

    def test_only_system_libraries(self):
        self.finish(executable(libraries=("/usr/lib/libSystem.B.dylib",
                                          "/System/Library/Frameworks/Metal.framework/Versions/A/Metal")))
        for name in ("/opt/homebrew/lib/libssl.3.dylib", "@rpath/libc++.1.dylib"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "another Mac"):
                self.finish(executable(libraries=(name,)))

    def test_only_intel_runs_a_program_without_a_signature(self):
        self.finish(executable(signed=False), target="macos-x64")
        for native, target in ((True, "macos-x64"), (False, "macos-arm64")):
            with self.subTest(target=target), self.assertRaises(build.Unsigned):
                self.finish(executable(signed=False), native, target)

    def test_only_framework_symbols_may_wait_for_the_loader(self):
        fine = [("_FSEventStreamCreate", -2), ("_MTLCreateSystemDefaultDevice", -2), ("_malloc", 1), ("_objc_msgSend", -2),
                ("_sel_registerName", -2)]
        self.finish(executable(symbols=fine))
        self.assertEqual(build.deferred(executable(symbols=fine)),
                         ["_FSEventStreamCreate", "_MTLCreateSystemDefaultDevice", "_objc_msgSend", "_sel_registerName"])
        with self.assertRaisesRegex(ValueError, "nothing defines ___cxa_throw$"):
            self.finish(executable(symbols=[*fine, ("___cxa_throw", -2)]))

    def test_a_mac_signs_after_stripping_and_verifies(self):
        self.assertEqual(self.finish(executable(), native=True),
                         [["/usr/bin/codesign", "--force", "--sign", "-"],
                          ["/usr/bin/codesign", "--verify", "--strict", self.folder / "tool"]])


if __name__ == "__main__":
    unittest.main()

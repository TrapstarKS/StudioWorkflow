"""Prepare one offline release candidate from reviewed files. See docs/prebuilt.md."""

import argparse
import codecs
from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from studioworkflow import prebuilt

TARGETS = ("windows-x64", "macos-arm64", "macos-x64", "linux-x64")
LICENSE = "LICENSE"
NOTICES = "THIRD-PARTY-NOTICES.txt"


class Archive:
    """A non-seekable ZIP sink includes headers and the final directory in the limit."""

    def __init__(self, stream):
        self.stream = stream

    def write(self, data):
        if self.stream.tell() + len(data) > prebuilt.LIMIT:
            raise ValueError("ZIP exceeds the installer size limit")
        return self.stream.write(data)

    def flush(self):
        self.stream.flush()


def check_directory(path):
    if not path.is_absolute() or ".." in path.parts or path.drive.startswith("\\"):
        raise ValueError("Use absolute local paths without parent traversal")
    for directory in (*reversed(path.parents), path):
        if not stat.S_ISDIR(prebuilt._stat(directory).st_mode):
            raise ValueError("Expected a directory")


def fingerprint(info):
    attributes = getattr(info, "st_file_attributes", 0) or 0
    identity = (info.st_dev, info.st_ino, info.st_nlink, stat.S_IFMT(info.st_mode),
                attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT, info.st_size, info.st_mtime_ns)
    created = getattr(info, "st_birthtime_ns", None) if os.name == "nt" else None
    return identity, info.st_ctime_ns, created


def matches_descriptor(path_stamp, descriptor_stamp):
    if os.name != "nt":
        return path_stamp == descriptor_stamp
    # Windows lstat and fstat can give ctime different meanings. Compare it only within each source.
    path_key, _, path_created = path_stamp
    descriptor_key, _, descriptor_created = descriptor_stamp
    return path_key == descriptor_key and (
        path_created is None or descriptor_created is None or path_created == descriptor_created
    )


def add_member(bundle, path, expected, executable):
    entry = zipfile.ZipInfo(path.name, (1980, 1, 1, 0, 0, 0))
    entry.create_system = 3
    entry.external_attr = (stat.S_IFREG | (0o755 if executable else 0o644)) << 16
    entry.compress_type = zipfile.ZIP_DEFLATED
    remaining = expected.st_size
    digest = hashlib.sha256()
    decoder = None if executable else codecs.getincrementaldecoder("utf-8-sig")()
    has_text = False
    path_stamp = fingerprint(expected)
    if fingerprint(prebuilt._stat(path)) != path_stamp:
        raise ValueError(f"Changed input: {path.name}")
    with path.open("rb") as source, bundle.open(entry, "w") as dest:
        descriptor_stamp = fingerprint(os.fstat(source.fileno()))
        if not matches_descriptor(path_stamp, descriptor_stamp):
            raise ValueError(f"Changed input: {path.name}")
        while chunk := source.read(min(1024 * 1024, remaining + 1)):
            remaining -= len(chunk)
            if remaining < 0:
                raise ValueError(f"Growing input: {path.name}")
            if decoder:
                text = decoder.decode(chunk)
                if "\0" in text:
                    raise ValueError(f"Expected UTF-8 text in {path.name}")
                has_text |= bool(text.strip())
            digest.update(chunk)
            dest.write(chunk)
        if decoder:
            decoder.decode(b"", final=True)
            if not has_text:
                raise ValueError(f"Empty text in {path.name}")
        if (remaining or fingerprint(os.fstat(source.fileno())) != descriptor_stamp
                or fingerprint(prebuilt._stat(path)) != path_stamp):
            raise ValueError(f"Changed input: {path.name}")
    return digest.hexdigest()


def prepare(*, version, target, source, license_file, notices, output):
    with (ROOT / "pyproject.toml").open("rb") as project:
        if version != prebuilt.__version__ or version != tomllib.load(project)["project"]["version"]:
            raise ValueError("Version must match both the checkout and the Python package")
    if target not in TARGETS:
        raise ValueError("Unsupported package target")
    if license_file.name != LICENSE or notices.name != NOTICES:
        raise ValueError(f"Supply reviewed {LICENSE} and {NOTICES} files")
    for folder in (source, license_file.parent, notices.parent, output.parent):
        check_directory(folder)
    release = prebuilt.Manifest(version, target, "", None)
    required, optional = release.names, prebuilt.tool_names(target, prebuilt.OPTIONAL)
    # Opening by path alone would accept the wrong case on some filesystems.
    expected = {name.casefold() for name in (*required, *optional)}
    with os.scandir(source) as entries:
        found = {item.name for item in entries if item.name.casefold() in expected}
    if not set(required) <= found or not found <= {*required, *optional}:
        raise ValueError(f"Expected exactly these tool names at the source root: {', '.join(required)}, "
                         f"with or without {', '.join(optional)}")
    names = (*required, *(name for name in optional if name in found))

    inputs = {}
    total = 0
    for path in [*(source / name for name in names), license_file, notices]:
        info = prebuilt._stat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino:
            raise ValueError(f"Expected a regular file with one link and a file ID for {path.name}")
        total += info.st_size
        if not 0 < info.st_size <= prebuilt.MEMBER_LIMIT or total > prebuilt.TOTAL_LIMIT:
            raise ValueError("Empty input or uncompressed size limit exceeded")
        if path.name in names:
            prebuilt._check_header(path, target)
            if target != "windows-x64" and not os.access(path, os.X_OK):
                raise ValueError(f"Missing execute permission for {path.name}")
        inputs[path] = info

    output.mkdir(mode=0o700)
    staging = output / "INCOMPLETE"
    staging.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(dir=staging) as temp:
        partial = Path(temp) / "archive.partial"
        hashes = {}
        with partial.open("xb") as raw, zipfile.ZipFile(Archive(raw), "w") as bundle:
            for path, info in inputs.items():
                executable = path.name in names
                digest = add_member(bundle, path, info, executable)
                if executable:
                    hashes[path.name] = digest
        release = replace(release, sha256=prebuilt._file_hash(partial), files=hashes)
        prebuilt._check_files(release.files, release.names)
        manifest = (json.dumps(asdict(release), indent=2, sort_keys=True) + "\n").encode("utf-8")
        if len(manifest) > 8192:
            raise ValueError("Manifest exceeds 8 KiB")
        pin = hashlib.sha256(manifest).hexdigest()
        with (output / "manifest.json").open("xb") as stream:
            stream.write(manifest)
        with (output / "manifest.sha256").open("xb") as stream:
            stream.write(f"{pin}  manifest.json\n".encode("ascii"))
        # Expose the ZIP last. A POSIX rename could overwrite someone else's file.
        if os.name == "nt":
            partial.rename(output / release.asset)
        else:
            os.link(partial, output / release.asset)
    staging.rmdir()
    return pin


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--version", required=True)
    parser.add_argument("--target", required=True, choices=TARGETS)
    parser.add_argument("--source", required=True, type=Path,
                        help="directory with the four qualified tools and, where it ships, sw_core")
    parser.add_argument("--reviewed-license", dest="license_file", required=True, type=Path, help=LICENSE)
    parser.add_argument("--reviewed-notices", dest="notices", required=True, type=Path, help=NOTICES)
    parser.add_argument("--output", required=True, type=Path, help="new candidate directory")
    args = parser.parse_args(argv)
    try:
        pin = prepare(**vars(args))
    except FileExistsError:
        parser.exit(1, "Destination already exists. Use a new directory.\n")
    except (OSError, ValueError, zipfile.LargeZipFile) as error:
        parser.exit(1, f"Could not prepare candidate: {error}\n")
    print(f"{args.target} manifest SHA-256 for independent review: {pin}")


if __name__ == "__main__":
    main()

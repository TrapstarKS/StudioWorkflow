"""Build the files of a release from a commit that tests/local_ci.py --engine passed, and stop before any upload.

    python tests/package.py --legal DIR                         Windows only
    python tests/package.py --legal DIR --untested linux-x64    with a package that this machine built and could not run

DIR holds the reviewed LICENSE and THIRD-PARTY-NOTICES.txt. The first run writes the checksums of the new version into
studioworkflow/prebuilt.py: commit that, test the commit again and run this again. See docs/prebuilt.md."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import local_ci
import prepare_prebuilt
from studioworkflow import prebuilt

PINS = ROOT / "studioworkflow" / "prebuilt.py"
NATIVE = ("tc", "tools", "core")


class Refused(RuntimeError):
    pass


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def tested(commit):
    """The result of local_ci.py for exactly this commit."""
    path = local_ci.WORK / "results" / f"{commit}.json"
    command = "python tests/local_ci.py --engine"
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise Refused(f"{commit[:12]} was never tested here. Run {command}") from None
    if report["commit"] != commit or not report["passed"] or not all(step["passed"] for step in report["steps"]):
        raise Refused(f"The tests of {commit[:12]} did not pass. Fix them and run {command}")
    if not report["engine"]:
        raise Refused(f"{commit[:12]} was tested without tc/. Run {command}")
    missing = set(local_ci.PYTHONS) - set(report["python"])
    if missing:
        raise Refused(f"{commit[:12]} was not tested on Python {', '.join(sorted(missing))}. Run {command}")
    return report


def collect(files, folders, output):
    """Copy the executables named in `files`, and only the bytes that were tested or recorded."""
    output.mkdir(parents=True)
    for name, expected in files.items():
        found = [folder / name for folder in folders if (folder / name).is_file()]
        if len(found) != 1:
            raise Refused(f"Expected one {name}, found {len(found)}")
        shutil.copyfile(found[0], output / name)
        os.chmod(output / name, 0o755)
        if digest(output / name) != expected:
            raise Refused(f"{name} changed after its test. Run local_ci.py again")


def constant(manifest):
    system, _, machine = manifest.target.partition("-")
    suffix = "" if machine == "x64" and system != "macos" else f"_{machine.upper()}"
    return f"{system.upper()}{suffix}_{manifest.version.replace('.', '')}"


def pinned(text, manifests):
    """prebuilt.py with these manifests in it. Running it again replaces them."""
    marker = "# tests/package.py adds the manifests"
    for manifest in manifests:
        name = constant(manifest)
        text = re.sub(rf"(?ms)^{name} = Manifest\(.*?^ +\}}\)\n", "", text)
        indent = " " * (len(name) + len(" = Manifest("))
        files = "".join(f'{indent}    "{file}": "{value}",\n' for file, value in sorted(manifest.files.items()))
        block = (f'{name} = Manifest("{manifest.version}", "{manifest.target}",\n{indent}"{manifest.sha256}", {{\n'
                 f"{files}{indent}}})\n")
        if text.count(marker) != 1:
            raise Refused(f"{PINS.name} lost the line that says where new manifests go")
        text = text.replace(marker, block + marker)
        group = "_WINDOWS" if manifest.target == "windows-x64" else "_PORTABLE"
        listed = re.search(rf"(?ms)^{group} = \((.*?)\)\n", text)
        names = re.findall(r"\w+", listed[1])
        if name not in names:
            names.append(name)
        lines, line = [], f"{group} = ("
        for item in names:
            if len(line) + len(item) > 108:
                lines.append(line.rstrip())
                line = " " * len(f"{group} = (")
            line += f"{item}, "
        lines.append(line.removesuffix(" ") + ")" if len(names) == 1 else line.removesuffix(", ") + ")")
        text = text[:listed.start()] + "\n".join(lines) + "\n" + text[listed.end():]
    return text


def public_name(target):
    return "manifest.json" if target == "windows-x64" else f"manifest-{target}.json"


def build(report, legal, untested, core, output):
    """Everything under `output`: packages/TARGET for each archive and public/ with the files to upload."""
    release = local_ci.WORK / "target"
    chosen = {prebuilt.host_target(): (report["files"], [release / crate / "release" for crate in NATIVE])}
    for target in untested:
        if target not in report.get("cross", {}):
            raise Refused(f"local_ci.py did not build {target}. Add --cross {target} to it")
        chosen[target] = report["cross"][target], [local_ci.WORK / "cross" / target]
    manifests, public = [], output / "public"
    public.mkdir(parents=True)
    for target, (files, folders) in chosen.items():
        names = prebuilt.tool_names(target, prebuilt.TOOLS + (prebuilt.OPTIONAL if core else ()))
        wanted = {name: files[name] for name in names}
        collect(wanted, folders, output / "tools" / target)
        package = output / "packages" / target
        package.parent.mkdir(exist_ok=True)
        prepare_prebuilt.prepare(version=report["version"], target=target, source=output / "tools" / target,
                                 license_file=legal / prepare_prebuilt.LICENSE, notices=legal / prepare_prebuilt.NOTICES,
                                 output=package)
        manifest = prebuilt.Manifest(**json.loads((package / "manifest.json").read_text(encoding="utf-8")))
        manifests.append(manifest)
        shutil.copyfile(package / manifest.asset, public / manifest.asset)
        shutil.copyfile(package / "manifest.json", public / public_name(target))
    for name, expected in report["files"].items():
        if name.endswith((".whl", ".tar.gz")):
            shutil.copyfile(local_ci.WORK / "dist" / name, public / name)
            if digest(public / name) != expected:
                raise Refused(f"{name} changed after its test. Run local_ci.py again")
    return manifests


def check(output, public):
    """The release contracts on the final bytes, which the suite skips when there is no package."""
    env = dict(os.environ, STUDIOWORKFLOW_TEST_WHEEL=str(next(public.glob("*.whl"))),
               STUDIOWORKFLOW_TEST_SDIST=str(next(public.glob("*.tar.gz"))))
    windows = output / "packages" / "windows-x64"
    if windows.is_dir():
        env["STUDIOWORKFLOW_TEST_WINDOWS_RELEASE"] = str(windows)
    result = output / "contracts.json"
    subprocess.run([sys.executable, str(ROOT / "tests" / "run.py"), "test_release_130", "test_prepare_prebuilt",
                    "test_prebuilt", "--report", str(result), "--memory", str(output / "memory.json")],
                   cwd=ROOT, env=env, check=True)
    left_out = [name for name, (outcome, _) in json.loads(result.read_text(encoding="utf-8"))["tests"].items()
                if outcome == "skipped" and name.startswith("test_release_130")]
    if left_out:
        raise Refused(f"Release checks did not run: {', '.join(left_out)}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--legal", type=Path, required=True, help="folder with the reviewed LICENSE and notices")
    parser.add_argument("--untested", action="append", default=[], choices=prepare_prebuilt.TARGETS, metavar="TARGET",
                        help="include a package local_ci.py --cross built and nobody ran here, repeatable")
    parser.add_argument("--core", action="store_true", help="ship sw_core too")
    args = parser.parse_args(argv)
    try:
        if local_ci.git("status", "--porcelain"):
            raise Refused("Commit or remove the changes in this checkout first")
        commit = local_ci.git("rev-parse", "HEAD")
        report = tested(commit)
        output = ROOT / "build" / "release" / report["version"]
        shutil.rmtree(output, ignore_errors=True)
        manifests = build(report, args.legal.resolve(), args.untested, args.core, output)
        text = PINS.read_text(encoding="utf-8")
        new = pinned(text, manifests)
        if new != text and any(prebuilt.RELEASES.get((item.version, item.target)) != item for item in manifests):
            PINS.write_text(new, encoding="utf-8")
            print(f"Wrote the checksums of {report['version']} into {PINS.relative_to(ROOT)}.\n"
                  "Review and commit it, run python tests/local_ci.py --engine and then this command again.")
            return 3
        public = output / "public"
        check(output, public)
        lines = [f"{digest(path)}  {path.name}\n" for path in sorted(public.iterdir())]
        (public / "SHA256SUMS").write_text("".join(lines), encoding="ascii", newline="\n")
    except (Refused, OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"No package: {error}\n")
    print("".join(lines) + f"\n{report['version']} from {commit[:12]} is ready in {public}. Nothing was uploaded.")
    for target in args.untested:
        print(f"Built here and never run: {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

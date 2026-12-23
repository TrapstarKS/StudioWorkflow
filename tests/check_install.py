"""Fail unless the installed package is this checkout, file for file. Run it with `python -I` outside the checkout."""

from pathlib import Path
import sys
import tomllib

from studioworkflow import replication

source = Path(__file__).resolve().parents[1] / "studioworkflow"
installed = Path(replication.__file__).resolve().parent
if installed.samefile(source):
    sys.exit("Expected an installed wheel, found the checkout")
modules = {path.name for path in source.glob("*.py")}
if modules != {path.name for path in installed.glob("*.py")}:
    sys.exit("Installed Python modules differ from the checkout")
project = tomllib.loads((source.parent / "pyproject.toml").read_text(encoding="utf-8"))
resources = project["tool"]["setuptools"]["package-data"]["studioworkflow"]
for name in (*sorted(modules), *resources):
    if (installed / name).read_bytes() != (source / name).read_bytes():
        sys.exit(f"Wheel differs from the checkout: {name}")
print(f"The installed package matches the checkout ({len(modules)} modules, {len(resources)} resources)")

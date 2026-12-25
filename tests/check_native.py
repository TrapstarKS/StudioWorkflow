"""Run the Python tests of one public crate on its release build. All of them run, and any failure or skip fails.

    python -I tests/check_native.py tools"""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import edit_cycle
from studioworkflow import binaries, rbxl, syntax

LOOKUPS = {"rbx_query": rbxl.query_binary, "luau_check": syntax.checker_binary,
           "sw_core": lambda: binaries.core_binary()[0]}

names = [name for name, crate in binaries.CRATES.items() if crate == sys.argv[1]]
for name in names:
    expected = Path(os.environ["CARGO_TARGET_DIR"]) / "release" / binaries.file_name(name)
    built = binaries.built(name)
    if not expected.is_absolute() or not built or built[0] != expected or LOOKUPS[name]() != expected:
        sys.exit(f"Expected the release build of {name}")
    os.environ.update(dict.fromkeys(edit_cycle.variables(name), str(expected)))
suites = [suite for name in names for suite in edit_cycle.SUITES[name]]
with tempfile.TemporaryDirectory() as folder:
    report = Path(folder) / "report.json"
    run = subprocess.run([sys.executable, str(ROOT / "tests/run.py"), "-j", "4", "--slowest", "10", "--report",
                          str(report), *suites], cwd=ROOT)
    outcomes = {test: outcome for test, (outcome, _) in json.loads(report.read_bytes())["tests"].items()}
missing = [suite for suite in suites if not any(test.startswith(suite + ".") for test in outcomes)]
bad = [f"{outcome}: {test}" for test, outcome in outcomes.items() if outcome != "passed"]
if run.returncode or missing or bad:
    # Again at the end: the page of a run shows only the last lines of a stage.
    sys.exit("\n".join(["Incomplete or failed integration tests", *(f"no tests: {suite}" for suite in missing), *bad]))

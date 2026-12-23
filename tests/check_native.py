"""Run the Python tests of one public crate on its release build. All of them run, and any failure or skip fails.

    python -I tests/check_native.py tools"""

import os
from pathlib import Path
import sys
import unittest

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
incomplete, reasons = [], []
for suite in (suite for name in names for suite in edit_cycle.SUITES[name]):
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromName(suite))
    if not result.testsRun or result.skipped or not result.wasSuccessful():
        incomplete.append(suite)
    reasons += [f"SKIPPED: {test}: {reason}" for test, reason in result.skipped]
    reasons += [f"FAILED: {test}\n{trace.strip()[-1200:]}" for test, trace in result.failures + result.errors]
if incomplete:
    # Again at the end: the page of a run shows only the last lines of a stage.
    print("\n" + "\n\n".join(reasons), file=sys.stderr)
    sys.exit(f"Incomplete or failed integration tests in {', '.join(incomplete)}")

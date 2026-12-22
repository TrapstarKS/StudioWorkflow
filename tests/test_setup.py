"""Check the setup handoff without running a shell, pip or Studio."""

from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class SetupScriptsTest(unittest.TestCase):
    def test_native_tools_are_optional_and_verified_before_workspace_init(self):
        for script, python, root in (("setup.sh", ".venv/bin/python", '"$root" init "$@"'),
                                     ("setup.ps1", r".\.venv\Scripts\python.exe", "$Root init @Rest")):
            with self.subTest(script=script):
                source = (ROOT / script).read_text(encoding="utf-8")
                install = source.index(f"{python} -m pip install")
                skip = source.index("STUDIOWORKFLOW_SKIP_BINARIES", install)
                verify = source.index(f"{python} -I -m studioworkflow.prebuilt")
                init = source.index(f"{python} -I -m studioworkflow --root {root}")
                self.assertLess(install, skip)
                self.assertLess(skip, verify)
                self.assertLess(verify, init)
                self.assertNotIn("cargo", source.lower())
                if script == "setup.sh":
                    self.assertIn("set -e", source[:install])
                    self.assertIn('!= "1"', source[skip:verify])
                else:
                    self.assertIn('-ne "1"', source[skip:verify])
                    self.assertIn("exit $LASTEXITCODE", source[verify:init])

    def test_the_tools_of_this_checkout_are_verified_before_pip_replaces_the_old_version(self):
        for script, python, checkout, stop in (
                ("setup.sh", ".venv/bin/python", '"$PWD"', None),
                ("setup.ps1", r".\.venv\Scripts\python.exe", "$PSScriptRoot", "exit $LASTEXITCODE")):
            with self.subTest(script=script):
                source = (ROOT / script).read_text(encoding="utf-8")
                before = source[:source.index(f"{python} -m pip install")]
                skip = before.index("STUDIOWORKFLOW_SKIP_BINARIES")
                stage = before.index(f'{python} -I -c "import sys; sys.path.insert(0, sys.argv[1]); '
                                     f'from studioworkflow.prebuilt import main; main([])" {checkout}')
                self.assertLess(skip, stage)
                self.assertIn(stop or "set -e", before[stage:] if stop else before[:skip])

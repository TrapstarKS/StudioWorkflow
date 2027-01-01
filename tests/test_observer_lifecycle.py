from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET

from studioworkflow import installation


class ObserverLifecycleTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("lune"), "Lune is required to execute the full observer harness")
    def test_complete_observer_network_and_play_lifecycle(self):
        workflow = Path(__file__).resolve().parents[1]
        config = {"installation_id": "0123456789abcdef", "port": 12001, "places": {"main": {"place_id": 1}}}
        model = ET.fromstring(installation._plugin_xml(config, "fixture-only"))
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "installed.luau"
            source.write_text(model.findtext(".//ProtectedString[@name='Source']"), encoding="utf-8")
            result = subprocess.run(
                [shutil.which("lune"), "run", str(workflow / "tests/observer_lifecycle.luau"), str(source)],
                capture_output=True, text=True, timeout=55,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()

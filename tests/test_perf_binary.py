"""Exercise the binary's own preflight and the workspace reader with disposable places."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest

from studioworkflow import performance, playtest

if __package__:
    from .test_play_binary import native_play_binary
else:
    from test_play_binary import native_play_binary


class PerfBinaryTest(unittest.TestCase):
    def setUp(self):
        self.binary = native_play_binary()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.place = self.root / "blank.rbxlx"
        self.place.write_text(
            '<roblox version="4"><Item class="Workspace" referent="W"><Properties>'
            '<string name="Name">Workspace</string></Properties></Item>'
            '<Item class="Players" referent="P"><Properties><string name="Name">Players</string>'
            '</Properties></Item></roblox>', encoding="utf-8")
        self.game = SimpleNamespace(root=self.root, state=self.root / ".studio-workflow")

    def invoke(self, fields, *, exit_code=0):
        # Send raw JSON so the host cannot validate or normalize perf first.
        request = {"file": str(self.place), "seconds": 0.75, "allow_http": False, **fields}
        env = {key: value for key, value in os.environ.items()
               if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL"}}
        env.update(dict.fromkeys(("HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR"), str(self.root)))
        env.update(KIU_LOCAL_STORES="1", RAYON_NUM_THREADS="1")
        result = subprocess.run([str(self.binary)], cwd=self.root, env=env, input=json.dumps(request),
                                capture_output=True, text=True, encoding="utf-8", timeout=60,
                                creationflags=playtest.NO_WINDOW)
        self.assertEqual(result.returncode, exit_code)
        return request, json.loads(result.stdout)

    def finish(self, request, result):
        performance.require_report(request, result)
        self.assertNotIn("perf_id", result)
        job = SimpleNamespace(result=result, request=request, lock=threading.Lock(), cancelled=False, error=None)
        args = request.copy()
        if "profile_dir" in args:
            args["profile"] = Path(args.pop("profile_dir")).name
        performance.finish(performance.prepare(self.game, args), job)

    def test_absent_and_false_keep_plain_play(self):
        for fields in ({}, {"perf": False}):
            with self.subTest(fields=fields):
                _, result = self.invoke(fields)
                self.assertTrue(result["ok"])
                self.assertIn("played_seconds", result)
                self.assertNotIn("time", result)
                self.assertNotIn("perf", result)
        _, scripted = self.invoke({"perf": False, "steps": [{"wait": 0.1}]})
        self.assertIn("time", scripted)
        self.assertNotIn("perf", scripted)

    def test_invalid_perf_precedes_profile_creation_reset_and_seed(self):
        profile = self.root / "saves"
        saves = {"user": -1, "profile_dir": str(profile), "reset_profile": True,
                 "seed": [{"store": "fixture", "key": "one", "value": 1}]}
        _, result = self.invoke({**saves, "perf": None}, exit_code=1)
        self.assertIn("perf", result["error"])
        self.assertFalse(profile.exists())
        data = profile / "data"
        data.mkdir(parents=True)
        marker = data / "preserved"
        marker.write_bytes(b"fixture")
        for fields in ({"perf": 1}, {"perf": {"baseline": "perf-" + "a" * 32}},
                       {"perf": {"extra": True}}, {"perf": True, "mode": "edit"}):
            with self.subTest(fields=fields):
                _, result = self.invoke({**saves, **fields}, exit_code=1)
                self.assertIn("perf", result["error"])
                self.assertEqual(marker.read_bytes(), b"fixture")
                self.assertEqual(list(profile.iterdir()), [data])
                self.assertEqual(list(data.iterdir()), [marker])

    def test_short_profile_includes_warmup_and_excludes_yielding_probe(self):
        probe = Path(__file__).parent / "fixtures" / "api_parity" / "scheduler.luau"
        request, result = self.invoke({"perf": True, "probe": probe.read_text(encoding="utf-8")})
        self.assertTrue(result["ok"])
        self.assertEqual(result["time"]["played"], 0.75)
        self.assertIn("heartbeat", result["probe"]["value"]["order"])
        self.assertTrue(result["probe"]["finished"])
        self.assertNotIn("visual", result)
        self.assertNotIn("profile", result)
        self.assertNotIn("played_seconds", result)
        perf = result["perf"]
        self.assertEqual(perf["frames"], 45)
        self.assertEqual(perf["trends"]["frames"], [45])
        self.assertEqual(perf["metrics"]["virtual_seconds"], 0.75)
        self.assertGreaterEqual(perf["metrics"]["step_batches"], 2)
        self.finish(request, result)
        self.assertRegex(result["perf_id"], performance.REFERENCE)

    def test_full_report_is_independent_per_device_and_separate_from_saves(self):
        folder = self.root / "saves"
        request, result = self.invoke({
            "device": ["phone", "pc"], "steps": [{"wait": 0.5, "times": 2}], "seconds": 2,
            "user": -1, "profile_dir": str(folder),
            "report": "full", "mode": "play", "perf": {"top": 1, "samples": 4},
        })
        self.assertTrue(result["ok"])
        self.assertNotIn("perf", result)
        self.assertEqual(Path(result["profile"]["folder"]), folder)
        self.assertEqual(result["profile"]["mode"], "write")
        self.assertEqual(len(result["runs"]), 2)
        for label, run in zip(request["device"], result["runs"]):
            self.assertTrue(run["device"].startswith(label + " "))
            self.assertTrue(run["ok"])
            self.assertTrue(run["steps"][0]["ok"])
            self.assertIn("problems", run)
            self.assertIn("layout", run)
            self.assertIn("engine_gaps", run)
            self.assertIn("stopped", run)
            self.assertEqual(run["perf"]["frames"], 90)
            self.assertEqual(run["perf"]["trends"]["frames"], [60, 90])
            self.assertEqual(run["perf"]["metrics"]["observations"], 2)
            self.assertLessEqual(len(run["perf"]["scripts"]), 1)
            self.assertIn("engine_steps", run["perf"]["metrics"])
        self.finish(request, result)
        self.assertRegex(result["perf_id"], performance.REFERENCE)

    def test_failed_step_keeps_partial_measurements_and_cannot_be_a_baseline(self):
        request, result = self.invoke({
            "steps": [{"wait": 2}, {"wait": 1}], "strict_apis": True,
            "perf": {"scripts": False, "memory": False, "physics": False},
        })
        self.assertFalse(result["ok"])
        self.assertEqual(result["stopped"], "step 1 failed")
        self.assertEqual(result["steps_skipped"], 1)
        self.assertIn("cap", result["steps"][0]["why"])
        self.assertIn(result["api_diagnostics"]["status"], {"fail", "inconclusive"})
        self.assertEqual(result["perf"]["frames"], 45)
        self.assertNotIn("scripts", result["perf"])
        self.assertNotIn("physics", result["perf"])
        self.assertNotIn("suspects", result["perf"]["trends"])
        self.finish(request, result)
        self.assertNotIn("perf_id", result)
        self.assertEqual(result["perf_comparison"]["status"], "inconclusive")

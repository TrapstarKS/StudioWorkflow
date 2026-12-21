"""Standalone studio-save with a disposable index, a lost MCP reply and simulated cloud reads."""

from contextlib import nullcontext, redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from studioworkflow import __main__ as cli
from studioworkflow import bridge, studio, studio_lifecycle


SENT = 1_704_067_202


class StudioSaveGenerationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        config = dict(version=1, installation_id="0123456789abcdef", port=30900,
                      places={"main": {"place_id": 7}}, package_api_key_file="unused")
        (self.root / "studio-workflow.json").write_text(json.dumps(config), encoding="utf-8")
        with patch.object(bridge.secrets, "token_urlsafe", return_value="fixture"):
            self.ws = bridge.Workspace(self.root)
        self.addCleanup(self.ws.close)
        with self.ws.connect() as db:
            db.execute("""INSERT INTO sessions(place,session,epoch,mode,protocol_version,complete,
                          snapshot_id,last_snapshot,heartbeat,inventory_id)
                          VALUES('main','plugin',3,'Edit',3,1,'snapshot',?,?,?)""", (SENT - 3, SENT, "a" * 32))
            # Applied and observed in Edit, but newer than the last cloud version.
            db.execute("""INSERT INTO operations(id,place,session,epoch,path,instance_id,baseline,
                          source,state,observed,created,completed_at)
                          VALUES('edit','main','plugin',3,'Example.luau','one','old',
                                 'return 2','applied',1,?,?)""", (SENT - 2, SENT - 1))

        self.clock = self.enterContext(patch.object(time, "time", return_value=SENT))
        self.enterContext(patch.object(studio, "time", SimpleNamespace(
            time=self.clock, monotonic=self.clock, sleep=self.wait_for_version)))
        self.enterContext(patch.object(studio_lifecycle, "_owner_started", return_value=None))
        self.enterContext(patch.object(studio, "studio_mcp_command", return_value=["simulated"]))
        self.enterContext(patch.object(studio, "StudioMCP", side_effect=self.open_proxy))
        for fallback in ("_mac_save", "wait_for_autosave"):
            self.enterContext(patch.object(studio, fallback, side_effect=AssertionError(fallback)))
        self.enterContext(patch.object(studio.packages, "read_key", return_value="fixture"))
        self.enterContext(patch.object(studio.packages, "call", side_effect=self.cloud))
        self.sends = []
        self.versions = []
        self.available_at = None

    def open_proxy(self, command, *, timeout):
        self.proxy = SimpleNamespace(request=self.catalog, call_tool=self.tool, closed=False)
        return nullcontext(self.proxy)

    def catalog(self, method, params):
        self.assertEqual((method, params), ("tools/list", {}))
        return {"tools": [
            {"name": name, "inputSchema": {"properties": {} if name == "list_roblox_studios" else {"studio_id": {}}}}
            for name in ("list_roblox_studios", "get_studio_state", "save_place")]}

    def tool(self, name, arguments):
        if name == "list_roblox_studios":
            return {"studios": [{"id": "only", "placeId": 7, "name": "Example", "mode": "Edit"}]}
        if name == "get_studio_state":
            return {"playState": "Stopped", "availableDataModelTypes": ["Edit"]}
        self.assertEqual(name, "save_place")
        self.sends.append(arguments)
        self.assertEqual(self.versions[-1:], [8])
        self.proxy.closed = True
        self.swap("sent")
        raise TimeoutError("reply lost")

    def wait_for_version(self, seconds):
        self.assertTrue(self.sends)
        self.assertEqual(self.versions[-1:], [8])
        self.clock.return_value += seconds
        self.available_at = self.clock.return_value
        self.swap("waiting")

    def cloud(self, request, *, timeout):
        self.assertEqual(request.get_method(), "GET")
        version, created = 8, SENT - 2
        if self.available_at is not None:
            version, created = 9, self.available_at
            if 9 in self.versions:
                self.swap("reread")
        self.versions.append(version)
        return {"assetVersions": [{"path": f"assets/7/versions/{version}",
                                   "createTime": datetime.fromtimestamp(created, timezone.utc).isoformat()}]}

    def swap(self, point):
        if point == self.swap_at:
            with self.ws.connect() as db:
                changed = db.execute("UPDATE sessions SET inventory_id=? WHERE place='main' AND inventory_id=?",
                                     ("b" * 32, "a" * 32))
                self.assertEqual(changed.rowcount, 1)

    def session(self):
        with self.ws.connect() as db:
            return dict(db.execute("SELECT * FROM sessions WHERE place='main'").fetchone())

    def save(self, swap_at=None):
        self.swap_at = swap_at
        original = self.session()
        with redirect_stdout(io.StringIO()) as output:
            code = cli.main(["studio-save", "--root", str(self.root), "--place", "main", "--no-progress"])
        result = json.loads(output.getvalue())
        self.assertEqual(self.sends, [{"studio_id": "only"}])
        self.assertEqual(self.session(), dict(original, inventory_id="b" * 32) if swap_at else original)
        self.assertNotIn("inventory_id", output.getvalue())
        self.assertEqual(result["via"], "studio-mcp")
        self.assertIs(result.get("receipt_confirmed", False), False)
        self.assertIs(result.get("safe_to_close", False), False)
        self.assertIs(result["retryable"], False)
        status = studio_lifecycle.status(self.ws, "main")
        self.assertEqual(status["state"], result["state"])
        self.assertIs(status["unconfirmed_receipt"], True)
        self.assertEqual(status["receipt_via"], "studio-mcp")
        with self.assertRaisesRegex(ValueError, "unconfirmed"):
            with studio_lifecycle.operation(self.ws, "main", "close_place"):
                self.fail("native close authorized without a receipt")
        return code, result

    def assert_unconfirmed(self, point):
        code, result = self.save(point)
        self.assertEqual(result["state"], "unconfirmed")
        self.assertIsNone(result.get("version"))
        self.assertNotEqual(code, 0)

    def test_replacement_after_dispatch_cannot_confirm_the_lost_reply(self):
        self.assert_unconfirmed("sent")

    def test_replacement_while_waiting_cannot_confirm_the_next_version(self):
        self.assert_unconfirmed("waiting")

    def test_replacement_during_the_matching_cloud_reread_invalidates_the_proof(self):
        self.assert_unconfirmed("reread")

    def test_same_inventory_can_confirm_timing_but_cannot_authorize_close(self):
        code, result = self.save()
        self.assertEqual(code, 0)
        self.assertGreaterEqual(self.versions.count(9), 2)
        self.assertEqual((result["state"], result["previous_version"], result["version"]), ("saved", 8, 9))
        self.assertEqual(result["proof"], "cloud_version_after_script_edit")
        self.assertIs(result["receipt_confirmed"], False)
        self.assertIs(result["safe_to_close"], False)

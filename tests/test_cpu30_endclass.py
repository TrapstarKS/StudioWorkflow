import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from studioworkflow import bridge, edit_owner


class ObserverCollision(unittest.TestCase):
    def test_collision_has_a_different_remedy_from_connectivity(self):
        record = {"state": "live", "bridge_error": "script_path_collision"}
        self.assertEqual(edit_owner._unsettled(None, "main", record), "script_path_collision")
        record["bridge_error"] = "network"
        self.assertEqual(edit_owner._unsettled(None, "main", record), "bridge_unreachable")

    def test_collision_survives_exit_only_for_the_matching_session_and_epoch(self):
        record = dict(alias="main", place_id=1, pid=42, started=1, session="tc2a1234-s1", epoch=3,
                      state="live", lifetime_lock=True, bridge_error="script_path_collision")
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            path = state / "tc-main.json"
            path.write_text(json.dumps(record), encoding="utf-8")
            (state / "tc-main.observer.lock").touch()

            def diagnostics(**changes):
                return bridge._observer_diagnostics(state, "main", 1, dict(record, **changes))

            self.assertEqual(diagnostics(), {"bridge_error": "script_path_collision"})
            self.assertEqual(diagnostics(epoch=4), {})
            self.assertEqual(diagnostics(session="tc2a1234-s2"), {})
            with patch("studioworkflow.mcp.process_matches", return_value=False):
                bridge._record_unexpected_exit(state, "main", 1)
            self.assertEqual(diagnostics()["exit_reason"], "unrecorded")
            self.assertEqual(diagnostics()["bridge_error"], "script_path_collision")

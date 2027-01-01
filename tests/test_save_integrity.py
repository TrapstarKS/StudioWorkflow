"""Synthetic observer traffic crossing a save or the read that settles it."""

import json
import time
import unittest
from unittest.mock import patch

from studioworkflow import bridge, mcp, observer_save, studio, studio_lifecycle

if __package__:
    from . import test_observer_save as fixture
else:
    import test_observer_save as fixture


class SaveIntegrity(fixture.ObserverCase):
    def assert_lost(self):
        result = self.save()
        self.assertEqual(result["state"], "unconfirmed")
        self.assertNotIn("version", result)
        self.assertEqual(self.save()["code"], "previous_save_unconfirmed")
        self.transport.request.assert_called_once()

    def test_incremental_update_before_post_invalidates_the_content_check(self):
        stamp = observer_save._mirror_stamp

        def change(*args):
            answer = stamp(*args)
            if len(args) == 5:
                self.post("/changes", scripts=[self.script(self.after)], deleted=[])
            return answer

        with patch.object(observer_save, "_mirror_stamp", side_effect=change):
            self.assert_blocked(self.save())

    def test_incremental_update_after_post_cannot_confirm_an_earlier_inventory(self):
        def change():
            self.post("/changes", scripts=[self.script(self.after)], deleted=[])
            return self.reply()

        self.transport.getresponse.side_effect = change
        self.assert_lost()

    def test_health_cannot_certify_another_session_or_snapshot(self):
        status = self.health.return_value[0]["status"]["main"]
        for detail in ({"place_id": True}, {"session": "other"}, {"epoch": False}, {"mode": "Play"},
                       {"last_full_snapshot": 0}, {"plugin_version": "1.8.7"}, {"updating": {"scripts": 1}}):
            with self.subTest(detail=detail), patch.dict(status, detail):
                self.assert_blocked(self.save())
        self.assertEqual(self.save()["state"], "saved")

    def test_a_changed_script_count_after_post_keeps_the_receipt_open(self):
        def change():
            self.health.return_value[0]["status"]["main"]["scripts"] += 1
            return self.reply()

        self.transport.getresponse.side_effect = change
        self.assert_lost()

    def test_a_receipt_cannot_reuse_a_version_known_before_dispatch(self):
        observer_save.remember_version(self.ws, "main", fixture.RECEIPT["version"], time.time() - 10)
        self.assert_lost()

    def test_uncertainty_cannot_be_relabeled_as_a_definite_failure(self):
        self.transport.getresponse.side_effect = lambda: fixture.response(
            dict(self.envelope(), via="team-create", state="failed", code="no_response",
                 receipt_confirmed=False, retryable=False))
        self.assert_lost()

    def test_a_read_only_answer_cannot_be_a_receipt(self):
        result = observer_save._answer("main", "saved", version=17)
        for field in ({"read_only": True}, {"held": []}, {"pending": []}):
            with self.subTest(field=field):
                self.assertEqual(observer_save.answer("main", {**result, **field})["state"], "unconfirmed")

    def test_only_the_current_ticket_can_confirm_or_retry_settlement(self):
        def answer():
            ticket = json.loads(self.transport.request.call_args.args[2])
            ticket.pop("op")
            data = dict(ticket, state="settled", via="team-create", receipt_confirmed=False, retryable=False)
            raw = json.dumps({**data, **changes}).encode()
            return fixture.response(prefix + raw[1:], status=status)

        self.transport.getresponse.side_effect = answer
        for status, prefix, changes in ((500, b"{", {}), (200, b'{"state":"blocked",', {}),
                                        (200, b"{", {"place_id": True}), (200, b"{", {"epoch": False}),
                                        (200, b"{", {"receipt_confirmed": True}), (200, b"{", {"version": 17}),
                                        (200, b"{", {"state": "blocked", "code": "expired", "session": "old"})):
            self.transport.reset_mock()
            with self.subTest(status=status, changes=changes, prefix=prefix), patch.object(observer_save.time, "sleep"):
                result = observer_save._settle_observer(self.ws, "main", studio._observer_started)
                self.assertEqual(result, "restart_required")
                self.transport.request.assert_called_once()

    def test_settlement_rechecks_process_birth_before_sending_the_key(self):
        self.transport.connect.side_effect = lambda: setattr(self.process, "return_value", 1.5)
        result = observer_save._settle_observer(self.ws, "main", studio._observer_started)
        self.assertEqual(result, "restart_required")
        self.transport.request.assert_not_called()

    def test_unobserved_applied_edit_is_not_a_complete_inventory_for_recovery(self):
        with self.ws.connect() as db:
            db.execute("""INSERT INTO operations(id,place,session,path,instance_id,baseline,source,state,created)
                          VALUES('write','main',?,?,'one','','','applied',0)""", (fixture.SESSION, self.path))
        self.assertIsNone(observer_save.asked_scripts(self.ws, "main"))

    def test_current_inventory_can_change_while_the_version_downloads(self):
        self.transport.getresponse.side_effect = TimeoutError
        self.assertEqual(self.save()["state"], "unconfirmed")
        self.post("/changes", scripts=[self.script(self.after)], deleted=[])
        self.post("/heartbeat")
        asked = studio_lifecycle.status(self.ws, "main")["save_requested_at"]

        def read(*_):
            self.post("/changes", scripts=[self.script("return 3")], deleted=[])
            self.post("/heartbeat")
            return {self.path: bridge.digest(self.after)}

        with patch.object(observer_save, "_saved_versions", return_value=[observer_save._Version(18, asked + 4, asked + 5)]), \
                patch.object(observer_save, "_scripts_of", side_effect=read):
            result = mcp.call_tool(self.game, "studio", dict(action="resolve_save", place="main"))
        self.assertEqual(result.get("code"), "saved_scripts_differ")
        self.assertTrue(studio_lifecycle.status(self.ws, "main")["unconfirmed_receipt"])
        self.transport.request.assert_called_once()


class VersionEvidence(unittest.TestCase):
    def test_inconsistent_dates_cannot_authorize_a_second_save(self):
        created = "2026-12-25T02:19:59Z"
        date = "Fri, 25 Dec 2026 02:19:59 GMT"
        answer = {"clock": [[100.0, date, 101.0]], "versions": [{"version": 3, "created": created}]}
        for change in ({"clock": [[101.0, date, 100.0]]}, {"clock": [[True, date, 101.0]]},
                       {"clock": [[100.0, date, float("inf")]]},
                       {"versions": [{"version": 3, "created": created[:-1]}]},
                       {"versions": [{"version": 2**64, "created": created}]},
                       *({"versions": [*answer["versions"], {"version": n, "created": "2026-12-25T02:17:59Z"}]}
                         for n in (3, 4))):
            with self.subTest(change=change), patch.object(observer_save, "_ask_versions", return_value={**answer, **change}), \
                    patch.object(observer_save, "remember_version") as record, self.assertRaises(ValueError):
                observer_save._saved_versions(None, "main", 100)
            record.assert_not_called()

    def test_a_saved_inventory_cannot_hide_path_aliases(self):
        for extra in ("Workspace/../Main.luau", "workspace/Main.luau", "Workspace/maiN.luau"):
            data = {"version": 17, "scripts": {"Workspace/Main.luau": "1" * 64, extra: "2" * 64}}
            with self.subTest(extra=extra), patch.object(observer_save, "_ask_versions", return_value=data), \
                    self.assertRaises(ValueError):
                observer_save._scripts_of(None, "main", 17)

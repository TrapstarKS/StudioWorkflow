"""Synthetic Team Create saves. Sync diagnostics never authorize a retry or a close."""

import json
import unittest

from studioworkflow import observer_save, studio_lifecycle

if __package__:
    from . import test_observer_save as fixture
else:
    import test_observer_save as fixture


def pending(target, state="blocked", **extra):
    return dict(target, via="team-create", state=state, code="sync_pending",
                receipt_confirmed=False, retryable=False, **extra)


class SyncReceiptTests(unittest.TestCase):
    def test_only_requested_bounded_details_on_compatible_failures(self):
        target = dict(fixture.TARGET, request_id="a" * 32)
        sync = dict(reason="bridge_operations", dispatch="not_sent", count=3)
        valid = pending(target, sync=sync)

        def read(data, details=True):
            return observer_save._receipt("main", fixture.response(data), target, sync_details=details)

        self.assertEqual(read(valid)["sync"], sync)
        sent = dict(sync, dispatch="sent")
        received = read(pending(target, "unconfirmed", sync=sent))
        self.assertEqual(received["sync"], sent)
        self.assertIn("resolve_save", received["action"])
        self.assertNotIn("sync", read(pending(target), False))
        with self.assertRaises(ValueError):
            read(valid, False)
        for data in (dict(valid, code="busy"), dict(valid, state="unconfirmed"), dict(valid, state="failed"),
                     dict(valid, version=17), dict(valid, request_id="b" * 32),
                     dict(target, **fixture.RECEIPT, sync=sync)):
            with self.subTest(data=data), self.assertRaises(ValueError):
                read(data)
        for bad in (None, [], {}, dict(sync, reason="mirror_changes"), dict(sync, reason=["unsynced"]),
                    dict(sync, reason="private detail"), dict(sync, dispatch="sent"), dict(sync, extra=True),
                    *(dict(sync, count=value) for value in (True, -1, 0, 1.5, 2**64))):
            with self.subTest(sync=bad), self.assertRaises(ValueError):
                read(dict(valid, sync=bad))

    def test_bad_high_level_diagnostics_cannot_confirm_or_expose_free_text(self):
        saved = observer_save._answer("main", "saved", version=17)
        blocked = observer_save._answer("main", "blocked", "sync_pending")
        for receipt in (saved, blocked):
            invalid = dict(receipt, sync={"reason": "private detail", "dispatch": "not_sent"})
            result = observer_save.answer("main", invalid)
            self.assertEqual(result["state"], "unconfirmed")
            self.assertNotIn("private detail", str(result))
            self.assertNotIn("version", result)


class SyncPendingTests(fixture.ObserverCase):
    def reply_with(self, state, sync):
        self.write_status(sync_details=True)

        def respond():
            ticket = json.loads(self.transport.request.call_args.args[2])
            self.assertIs(ticket.pop("sync_details"), True)
            self.assertEqual(ticket.pop("op"), "save_version")
            return fixture.response(pending(ticket, state, sync=sync))

        self.transport.getresponse.side_effect = respond

    def test_unobserved_write_with_no_file_changes_blocks_before_post(self):
        with self.ws.connect() as db:
            db.execute("""INSERT INTO operations(id,place,session,path,instance_id,baseline,source,state,created)
                          VALUES('late','main',?,?,'one','','','applied',0)""", (fixture.SESSION, self.path))
        self.assertEqual(self.ws.changes("main")["changes"], [])
        result = self.save()
        self.assert_blocked(result)
        self.assertEqual(result["sync"], {"reason": "operation_unconfirmed", "dispatch": "not_sent"})
        self.assertIn("Do not resend", result["action"])

    def test_local_change_and_bridge_queue_are_distinct(self):
        status = self.health.return_value[0]["status"]["main"]
        status["sync_pending"] = 1
        queued = self.save()
        self.assert_blocked(queued)
        self.assertEqual(queued["sync"]["reason"], "bridge_pending")
        status["sync_pending"] = 0
        self.ws.work_file("main", self.path).write_text(self.after, encoding="utf-8")
        changed = self.save()
        self.assert_blocked(changed)
        self.assertEqual(changed["sync"]["reason"], "mirror_changes")

    def test_finish_keeps_a_blocked_observer_reason(self):
        sync = {"reason": "unscanned_version", "dispatch": "not_sent"}
        self.reply_with("blocked", sync)
        result = self.finish()
        self.assertEqual((result["verdict"], result["save"], result["sync"]), ("not_saved", "blocked", sync))
        self.assertIn("scan", result["next"])
        self.transport.request.assert_called_once()

    def test_uncertain_dispatch_keeps_the_save_barrier(self):
        sync = {"reason": "bridge_operations", "dispatch": "unknown", "count": 3}
        self.reply_with("unconfirmed", sync)
        result = self.save()
        self.assertEqual(result["sync"], sync)
        self.assertIn("resolve_save", result["action"])
        self.assertFalse(result["ok"] or result["retryable"] or result["safe_to_close"])
        self.assertTrue(studio_lifecycle.status(self.ws, "main")["unconfirmed_receipt"])
        self.assertEqual(self.save()["code"], "previous_save_unconfirmed")
        self.transport.request.assert_called_once()

    def test_malformed_diagnostic_after_post_cannot_clear_the_barrier(self):
        self.reply_with("blocked", {"reason": "unsynced", "dispatch": "sent"})
        result = self.save()
        self.assertEqual(result["state"], "unconfirmed")
        self.assertNotIn("sync", result)
        self.assertEqual(self.save()["code"], "previous_save_unconfirmed")
        self.transport.request.assert_called_once()

"""Cloning across the MCP, bridge and observer HTTP contracts with disposable editors."""

import re
import unittest
from unittest.mock import patch

from studioworkflow import mcp_plugin, mcp_route
from test_instance_integration import EditorCase, LIMIT, PATH


CLONE = {"path": PATH, "confirm": True}
COPY = {"path": "Workspace.Copy", "name": "Copy", "class": "Part", "cloned_from": PATH,
        "children": 0, "descendants": 0}


def observer_reply(request):
    identifier = re.search(r'local cloneId = "([0-9a-f]{16})"', request["code"])
    return {"ok": False, "local_ok": True, "server_confirmed": False, "save_confirmed": False,
            "delivery": {"status": "unconfirmed", "batches": [{"queued": 1, "left": 1}], "retry_safe": False},
            "changed_instances": 1, "undo": "luau " + request["code"].splitlines()[0],
            "value": dict(COPY, clone_id=identifier[1], path_segments=["Workspace", "Copy"],
                          cloned_from_segments=["Workspace", "Door"])}


class CloneIntegration(EditorCase):
    def test_two_clients_clone_once_each_and_receive_their_own_paths(self):
        self.snapshot(clone=True)
        session = self.connect("studio-plugin")
        params = {"isolated": True, "backend": "plugin", "expect": session, "confirm": True}
        first = self.start("instances", action="clone", path="Workspace/Door", parent="ReplicatedStorage/Doors",
                           name="Porta", **params)
        second = self.start("clone_instance", path=PATH, **params)

        self.assertIsNone(self.heartbeat(instance_clone=False))
        job = self.heartbeat()
        base = {**CLONE, "place_id": "1", "op": "clone", "writes": True}
        self.assertEqual(job["payload"], {**base, "path": ["Workspace", "Door"],
                                          "parent": ["ReplicatedStorage", "Doors"], "name": "Porta"})
        self.assertIsNone(self.heartbeat())
        moved = dict(COPY, path="ReplicatedStorage.Doors.Porta", name="Porta")
        self.finish(job, dict(moved, undo_step=True))
        other = self.heartbeat()
        self.assertNotEqual(job["id"], other["id"])
        self.assertEqual(other["payload"], base)
        sibling = dict(COPY, path="Workspace.Door~2", name="Door", cloned_from="Workspace.Door~1")
        self.finish(other, dict(sibling, undo_step=True))

        for future, request, result in ((first, job, moved), (second, other, sibling)):
            answer = self.answer(future.result(LIMIT))
            self.assertEqual((answer["source"], answer["instance_request_id"]), ("plugin", request["id"]))
            self.assertEqual((answer["path"], answer["cloned_from"]), (result["path"], result["cloned_from"]))
            self.assertEqual(answer["delivery"], {"status": "applied_in_studio", "retry_safe": False})
            self.assertIs(answer["server_confirmed"], False)
        self.assertEqual(len(self.requests), 2)
        self.assertIsNone(self.heartbeat())

    def test_invalid_clones_never_reach_the_plugin(self):
        self.snapshot(clone=True)
        invalid = ({"confirm": True}, {"path": PATH}, dict(CLONE, confirm=False), dict(CLONE, confirm=1),
                   dict(CLONE, parent=""), dict(CLONE, name=""), dict(CLONE, paths=[PATH]),
                   dict(CLONE, properties={"Anchored": True}), dict(CLONE, target="Server"),
                   dict(CLONE, target="Client"))
        with patch.object(mcp_plugin, "EDIT_SECONDS", 1):
            for tool, flags in (("clone_instance", {}), ("instances", {"action": "clone"})):
                for fields in invalid:
                    with self.subTest(tool=tool, fields=fields):
                        reply = self.call(tool, **flags, **fields)
                        self.assertTrue(reply.get("isError"), reply)
                        if not fields.get("confirm"):
                            self.refused(reply, "confirmation_required")
                        self.assertFalse(self.requests)
        self.refused(self.call("clone_instance", **CLONE, expect="observer"), "editor_differs")
        self.refused(self.call("clone_instance", **CLONE, backend="observer"), "studio_owns_edit")
        self.assertFalse(self.requests)

    def test_pinned_clone_needs_both_capabilities_in_the_current_inventory(self):
        self.snapshot(clone=True)
        report = self.answer(self.call("connect", rebuild=False))
        self.assertEqual(report["routes"]["operations"]["clone"]["backend"], "plugin")
        with patch.object(mcp_route, "studio_running", return_value=True):
            for capabilities in ({}, {"instances": False, "clone": True}):
                self.snapshot(**capabilities)
                reply = self.call("instances", action="clone", backend="plugin", **CLONE)
                self.refused(reply, "plugin_unavailable")
        self.assertFalse(self.requests)
        self.assertIsNone(self.heartbeat())

    def test_play_invalidates_the_edit_and_the_old_token_cannot_clone_afterwards(self):
        self.snapshot(clone=True)
        session = self.connect("studio-plugin")
        pending = self.start("clone_instance", expect=session, **CLONE)
        job = self.heartbeat()
        self.epoch += 1
        self.assertIsNone(self.heartbeat(mode="Play"))
        self.refused(pending.result(LIMIT), "delivery_unknown")
        self.refused(self.call("clone_instance", **CLONE), "play")
        self.epoch += 1
        self.snapshot(clone=True)
        self.refused(self.call("instances", action="clone", expect=session, **CLONE), "editor_differs")
        self.post("/instance/result", id=job["id"], epoch=job["epoch"], status=409,
                  reply={"ok": True, "result": COPY})
        self.assertEqual(len(self.requests), 1)
        self.assertIsNone(self.heartbeat())

    def test_a_lost_clone_reply_is_recovered_only_by_reading_the_receipt(self):
        self.snapshot(clone=True)
        self.drop = lambda path, answer: path == "/instance/status" and answer.get("state") == "completed"
        with patch.object(mcp_route, "studio_running", return_value=True):
            pending = self.start("instances", action="clone", name="Copy", **CLONE)
            job = self.heartbeat(request_id="clone-heartbeat")
            self.assertIsNone(self.heartbeat(request_id="clone-heartbeat"))
            self.finish(job, dict(COPY, undo_step=True))
            reply = pending.result(LIMIT)
        self.refused(reply, "delivery_unknown")
        self.assertEqual(reply["_meta"]["instance_request_id"], job["id"])
        receipt = self.answer(self.call("history", operation=job["id"]))
        self.assertEqual((receipt["operation"], receipt["outcome"]), ("clone", "applied_in_studio"))
        self.assertFalse(receipt["retry_safe"] or receipt["server_confirmed"] or receipt["save_confirmed"])
        self.assertEqual(len(self.requests), 1)
        self.assertIsNone(self.heartbeat())

    def test_a_clone_with_a_missing_or_wrong_origin_remains_unknown_in_history_too(self):
        missing = {key: value for key, value in COPY.items() if key != "cloned_from"}
        for result in (missing, dict(COPY, cloned_from="Workspace.Other")):
            with self.subTest(result=result):
                self.snapshot(clone=True)
                pending = self.start("clone_instance", **CLONE, name="Copy")
                job = self.heartbeat()
                self.finish(job, result)
                self.refused(pending.result(LIMIT), "delivery_unknown")
                receipt = self.answer(self.call("history", operation=job["id"]))
                self.assertEqual(receipt["outcome"], "unknown")
                self.assertIsNone(self.heartbeat())

    def test_observer_reports_local_delivery_only_and_rejects_other_backends(self):
        with self.observer(observer_reply) as observed:
            session = self.connect("team-create-observer")
            self.refused(self.call("clone_instance", backend="plugin", **CLONE), "observer_owns_edit")
            self.refused(self.call("clone_instance", expect="studio", **CLONE), "editor_differs")
            result = self.answer(self.call("instances", action="clone", backend="observer", **CLONE,
                                           expect=session, name="Copy"))
        request, = observed
        self.assertEqual((request["op"], request["read_only"]), ("run", False))
        self.assertEqual((result["source"], result["path"], result["cloned_from"]), ("observer", COPY["path"], PATH))
        self.assertEqual(result["delivery"]["status"], "sent")
        self.assertFalse(result["server_confirmed"] or result["delivery"]["retry_safe"])
        self.assertFalse(self.requests)

    def test_no_second_clone_when_the_observer_drops_its_reply(self):
        with self.observer(lambda request: None) as observed:
            self.refused(self.call("clone_instance", **CLONE), "delivery_unknown")
        self.assertEqual([request["op"] for request in observed], ["run"])
        self.assertFalse(self.requests)

    def test_a_valid_observer_reply_after_an_inventory_change_cannot_confirm_a_clone(self):
        def refreshed(request):
            self.snapshot(instances=False)
            return observer_reply(request)

        with self.observer(refreshed) as observed:
            session = self.connect("team-create-observer")
            result = self.call("clone_instance", expect=session, **CLONE, name="Copy")
            self.refused(result, "delivery_unknown")
        self.assertEqual([request["op"] for request in observed], ["run"])
        self.assertFalse(self.requests)


if __name__ == "__main__":
    unittest.main()

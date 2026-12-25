"""Whose edits undo takes back, on an observer that several agents and sessions share."""

import json
import unittest
from unittest import mock

from studioworkflow import mcp, mcp_batch, mcp_route, undo_steps
from test_mcp_batch import lost, sent, statuses
from test_mcp_route import RouteCase, refused


class History:
    """The one undo history of an observer. With `named` it keeps the call of each step and takes back only that one."""

    def __init__(self, named):
        self.named, self.undos, self.redos, self.requests = named, [], [], []
        self.session = "tc2a1234-s1"
        self.same, self.overwritten = set(), set()  # paths that have the value already, labels that a collaborator changed
        self.fault, self.hidden = None, []  # what a refused create left in an older observer

    def status(self, place):
        return {"state": "live", "session": self.session, "epoch": 1}

    def rejoin(self):
        self.session, self.undos, self.redos = "tc2a1234-s2", [], []

    def labels(self):
        return [label for label, _ in self.undos]

    def taken(self):
        return [operation for operation, _ in self.requests if operation in ("undo", "redo")]

    def live(self, place, operation, **fields):
        self.requests.append((operation, fields))
        if self.fault and (fault := self.fault(operation, fields)):
            raise fault
        if operation == "history":
            tops = {"undo": self.undos[-1:], "redo": self.redos[-1:]}
            return {**{name: top[0][0] if top else None for name, top in tops.items()},
                    **({f"{name}_id": top[0][1] if top else None for name, top in tops.items()} if self.named else {})}
        if operation in ("undo", "redo"):
            return self.step(operation, fields.get("call"))
        path = fields.get("path") or f"{fields['parent']}.{fields['name']}"
        recorded = path not in self.same
        if recorded:
            self.undos.append((f"{operation} {path}", fields.get("call")))
            self.redos.clear()
        key = "deleted" if operation == "delete" else "path"
        answer = sent(None, **{key: path}) if key == "deleted" else sent(path)
        if self.named:
            answer["undo_step"] = recorded
            if not recorded:
                answer.update(ok=True, delivery={"status": "not_needed"})
        return answer

    def step(self, operation, call):
        said = undo_steps.DONE[operation]
        source, other = (self.undos, self.redos) if operation == "undo" else (self.redos, self.undos)
        left = lambda: {"steps_left": sum(made == call for _, made in self.undos)} if self.named and call else {}
        if not source:
            raise refused(f"nothing to {operation}")
        if self.named and call and source[-1][1] != call:
            raise refused(f"the next step to {operation} is {source[-1][0]!r}, which another call made. Nothing was changed")
        if self.hidden:
            other.append(self.hidden.pop())
            return sent(None, **{said: other[-1][0], f"next_{operation}": source[-1][0]})
        while source and source[-1][0] in self.overwritten:
            label, _ = source.pop()
            if self.named:
                return {**sent(None, **{said: None, "skipped": label}), **left(), "delivery": {"status": "not_needed"}}
        other.append(source.pop())
        return sent(None, **{said: other[-1][0]}, **left())


class UndoCase(RouteCase):
    def setUp(self):
        super().setUp()
        for ledger in undo_steps.STEPS.values():
            self.enterContext(mock.patch.dict(ledger, clear=True))
        self.observer(True)

    def observer(self, named):
        self.history = History(named)
        self.game.live.side_effect = self.history.live
        self.game.observer_status = self.history.status

    def both(self):
        for named in (True, False):
            with self.subTest(named=named):
                self.observer(named)
                yield named

    def edit(self, *names):
        return self.call("set_properties", properties={"Anchored": True}, edits=[{"path": f"Workspace.{name}"} for name in names])

    def another_server(self, *names):
        """Edits of a session of its own on the same observer."""
        for name in names:
            self.history.live("main", "set", path=f"Workspace.{name}", call="0123abcd")

    def refused(self, said, /, **arguments):
        before = len(self.history.requests)
        steps = self.history.labels()
        with self.assertRaisesRegex(mcp.ToolError, f"{said}.*Nothing was (sent|changed)"):
            self.call("undo", **arguments)
        self.assertEqual(self.history.labels(), steps)
        if "id" not in arguments:  # the observer refuses the step of another call by itself
            self.assertNotIn("undo", [operation for operation, _ in self.history.requests[before:]])


class SharedHistoryTests(UndoCase):
    def test_a_call_takes_back_its_own_edits_and_never_those_of_another_agent(self):
        first, second = self.edit("A1", "A2"), self.edit("B1", "B2")
        self.assertEqual(first["undo"]["steps"], 2)
        self.assertIn(f"undo with id={first['undo']['id']} takes back the 2 steps of this call", first["note"])
        self.refused("is 'set Workspace.B2', which another call made", id=first["undo"]["id"])
        answer = self.call("undo", id=second["undo"]["id"])
        self.assertEqual((answer["undone"], answer["steps"]), (["set Workspace.B2", "set Workspace.B1"], 2))
        self.assertNotIn("stopped", answer)
        self.assertEqual(self.history.labels(), ["set Workspace.A1", "set Workspace.A2"])
        self.assertEqual(self.call("undo", id=first["undo"]["id"], steps=1)["undone"], ["set Workspace.A2"])
        self.assertEqual(self.call("undo", action="redo", id=first["undo"]["id"])["redone"], ["set Workspace.A2"])
        self.refused("another call made", id=second["undo"]["id"])

    def test_without_an_id_only_the_last_edit_of_this_server_goes(self):
        for named in self.both():
            one = self.call("set_properties", path="Workspace.Mine", properties={"Anchored": True})
            self.assertEqual("undo_id" in one, named)
            self.edit("Next")
            self.assertEqual(self.call("undo")["undone"], "set Workspace.Next")
            self.assertEqual(self.call("undo", action="redo")["redone"], "set Workspace.Next")
            self.another_server("Theirs")
            way = "id=0123abcd" if named else 'label="set Workspace.Theirs"'
            self.refused(f"is 'set Workspace.Theirs', and the last edit of this connection was 'set Workspace.Next'.*{way}")
            self.refused("is 'set Workspace.Theirs', not 'set Workspace.Mine'", label="set Workspace.Mine")
            self.assertEqual(self.call("undo", label="set Workspace.Theirs")["undone"], "set Workspace.Theirs")
            self.assertEqual([self.call("undo")["undone"] for _ in range(2)], ["set Workspace.Next", "set Workspace.Mine"])
            self.refused("nothing to undo")
            undo_steps.STEPS["undo"].clear()
            self.another_server("Theirs")
            self.refused("which this connection did not make")

    def test_an_edit_that_left_no_step_does_not_take_an_older_one_with_it(self):
        for named in self.both():
            self.call("create_instance", parent="Workspace", edits=[{"class": "Part", "name": name} for name in "PQR"])
            self.history.same = {"Workspace.P"}
            answer = self.edit("P", "Q", "R")
            self.assertEqual(answer["delivery"]["status"], "sent")
            if named:
                self.assertEqual((statuses(answer), answer["undo"]["steps"]), (["not_needed", "sent", "sent"], 2))
                self.assertIn("undo has no step for it", answer["note"])
                undone = self.call("undo", id=answer["undo"]["id"])["undone"]
                same = self.edit("P")
                self.assertEqual((same["delivery"]["status"], same["ok"], same["counts"]), ("not_needed", True, {"not_needed": 1}))
                self.assertNotIn("undo", same)
            else:
                undone = [self.call("undo")["undone"] for _ in range(2)]
                self.refused("is 'create Workspace.R', and the last edit of this connection was 'set Workspace.P'")
            self.assertEqual(undone, ["set Workspace.R", "set Workspace.Q"])
            self.assertEqual(self.history.labels(), ["create Workspace.P", "create Workspace.Q", "create Workspace.R"])

    def test_an_edit_of_another_session_inside_a_list_ends_its_undo(self):
        real = self.history.live

        def live(place, operation, **fields):
            if fields.get("path") == "Workspace.A2":
                self.another_server("B1")
            return real(place, operation, **fields)
        self.game.live.side_effect = live
        answer = self.call("undo", id=self.edit("A1", "A2")["undo"]["id"])
        self.assertEqual((answer["undone"], answer["steps"]), (["set Workspace.A2"], 1))
        self.assertIn("1 more of this call lie under a step that another call made", answer["stopped"])
        self.assertEqual(self.history.labels(), ["set Workspace.A1", "set Workspace.B1"])

    def test_an_older_observer_is_never_sent_an_id(self):
        # It would leave the id out and take back the step on top.
        self.observer(False)
        answer = self.edit("A", "B")
        self.assertNotIn("undo", answer)
        self.assertIn("whoever made them", answer["note"])
        self.refused("does not tell which call made a step", id="0123abcd")
        self.assertNotIn("undo", [operation for operation, _ in self.history.requests])

    def test_a_step_that_a_collaborator_changed_is_skipped(self):
        self.history.overwritten = {"set Workspace.A1", "set Workspace.A3"}
        answer = self.call("undo", id=self.edit("A1", "A2", "A3")["undo"]["id"])
        self.assertEqual((answer["undone"], answer["skipped"], answer["steps"]),
                         (["set Workspace.A2"], ["set Workspace.A3", "set Workspace.A1"], 1))
        self.assertEqual((answer["delivery"]["status"], answer["ok"]), ("sent", False))
        self.assertNotIn("stopped", answer)

    def test_an_older_observer_that_took_back_another_step_is_told(self):
        self.observer(False)
        self.another_server("Theirs")
        self.edit("Mine")
        self.history.overwritten = {"set Workspace.Mine"}
        answer = self.call("undo")
        self.assertEqual(answer["undone"], "set Workspace.Theirs")
        self.assertIn("took back 'set Workspace.Theirs', which was not asked for", answer["stopped"])
        self.assertEqual(self.call("undo", action="redo")["redone"], "set Workspace.Theirs")
        self.edit("Mine", "Other")
        self.history.hidden = [("edit", None)]  # what a refused create left there
        self.assertIn("took back 'edit', which was not asked for", self.call("undo")["stopped"])
        self.assertEqual(self.call("undo")["undone"], "set Workspace.Other")

    def test_a_new_session_has_no_step_of_the_old_one(self):
        for named in self.both():
            answer = self.edit("A")
            self.history.rejoin()
            self.another_server("A")
            if named:
                self.refused("another call made", id=answer["undo"]["id"])
                self.refused("which this connection did not make")
            self.assertEqual(self.history.labels(), ["set Workspace.A"])

    def test_a_list_does_not_offer_an_undo_that_is_gone(self):
        real = mcp_batch.kept
        for named in self.both():
            with mock.patch.object(mcp_batch, "kept", lambda *answer: self.history.rejoin() or real(*answer)):
                answer = self.edit("A")
            self.assertNotIn("undo", answer)
            self.assertIn("undo does not reach them", answer["note"])


class UndoAnswerTests(UndoCase):
    def test_it_ends_at_the_first_step_that_does_not_leave(self):
        call = self.edit("A", "B", "C")["undo"]["id"]
        gone = iter((None, lost()))
        self.history.fault = lambda operation, fields: next(gone) if operation == "undo" else None
        answer = self.call("undo", id=call)
        self.assertEqual((answer["steps"], answer["code"]), (1, "delivery_unknown"))
        self.assertEqual((answer["delivery"]["status"], "was sent" in answer["note"]), ("unknown", False))
        gone = iter((None, lost()))
        reply = mcp.handle(self.game, {"method": "tools/call", "params": {
            "name": "undo", "arguments": {"id": self.edit("D", "E")["undo"]["id"]}}})
        self.assertTrue(reply["isError"])
        self.history.fault = lambda operation, fields: lost() if operation == "undo" else None
        with self.assertRaisesRegex(mcp.ToolError, "unreachable") as raised:
            self.call("undo", label=self.history.labels()[-1])
        self.assertEqual(raised.exception.details["code"], "delivery_unknown")

    def test_a_long_one_says_that_there_is_more(self):
        answer = self.edit("A", "B")
        with mock.patch.object(mcp_route, "BATCH_SECONDS", 0):
            undone = self.call("undo", id=answer["undo"]["id"])
        self.assertEqual(undone["steps"], 1)
        self.assertIn("Call it again for the rest", undone["stopped"])
        self.assertEqual(self.call("undo", id=answer["undo"]["id"])["undone"], ["set Workspace.A"])

    def test_a_wrong_name_sends_nothing(self):
        for arguments, said in (({"steps": 2}, "need the id of their call"), ({"id": 3}, "Give one id"), ({"id": " "}, "Give one id"),
                                ({"id": "x", "label": "y"}, "Give one id"), ({"id": "x", "steps": 0}, "from 1 to 100"),
                                ({"id": "x", "steps": 1.5}, "from 1 to 100"), ({"id": "x", "steps": 101}, "from 1 to 100")):
            with self.subTest(arguments=arguments), self.assertRaisesRegex(mcp.ToolError, f"{said}.*Nothing was sent"):
                self.call("undo", **arguments)
        self.assertEqual(self.history.requests, [])

    def test_code_names_its_step_only_when_it_made_one(self):
        for changed, label in ((True, "luau workspace.Name = 'x'"), (False, "set Workspace.Theirs")):
            with self.subTest(changed=changed):
                self.game.live.side_effect = lambda place, operation, **fields: {
                    **sent(None), "undo": label, "undo_step": changed, "asked": fields}
                answer = self.call("live_luau", code="\n  workspace.Name = 'x'  \n", confirm=True)
                self.assertEqual(answer.get("undo_id"), answer["asked"]["call"] if changed else None)
        self.assertEqual([step.label for step in undo_steps.steps_of(self.game, "main", "undo")], ["luau workspace.Name = 'x'"])

    def test_an_edit_that_left_is_answered_when_the_observer_status_cannot_be_read(self):
        self.game.observer_status = mock.Mock(side_effect=mcp.ToolError("Cannot read observer status"))
        self.assertEqual(statuses(self.edit("A")), ["sent"])
        self.assertEqual(json.loads(json.dumps(self.call("set_properties", path="Workspace.B", properties={})))["path"],
                         "Workspace.B")


if __name__ == "__main__":
    unittest.main()

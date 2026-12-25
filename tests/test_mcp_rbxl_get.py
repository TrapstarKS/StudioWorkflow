"""rbxl_query get through the MCP server: the page of text and the typed attributes the offline reader gives. What
the catalog says, what is refused before the CLI and what comes back unchanged. Disposable folders and a mocked
reader process only."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from studioworkflow import mcp, rbxl


TARGET = {"file": "p.rbxl", "action": "get", "path": "Workspace.A"}
# Four characters in twelve bytes: a globe outside the basic plane, an accented letter and two ideographs.
EARTH = "\U0001F30Eé日本"


def page(start, count, total):
    """What the reader says about one text value: where the page starts, what it holds and what is left."""
    end = start + count
    return {"offset": start, "returned_chars": count, "total_chars": total, "truncated": end < total,
            "next_offset": end if end < total else None}


def described():
    return next(tool for tool in mcp.describe() if tool["name"] == "rbxl_query")


class RequestTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cli = mock.Mock(return_value={"properties": {}})
        self.game = SimpleNamespace(root=self.root, cli=self.cli)

    def get(self, **arguments):
        return mcp.tool_rbxl_query(self.game, {**TARGET, **arguments})

    def sent(self):
        """What followed the file, the action and the path in the one call made to the CLI."""
        self.cli.assert_called_once()
        arguments = self.cli.call_args.args
        self.assertEqual(arguments[:6], ("rbxl", "--file", str(self.root / "p.rbxl"), "--action", "get",
                                         "--path=Workspace.A"))
        self.cli.reset_mock()
        return arguments[6:]

    def test_the_schema_carries_the_limits_of_the_reader(self):
        self.assertEqual(mcp.PAGE_LIMITS, {"offset": (0, rbxl.MAX_OFFSET), "max_chars": (1, rbxl.MAX_CHARS)})
        self.assertEqual((mcp.PAGE_CHARS, rbxl.MAX_OFFSET, rbxl.MAX_CHARS), (rbxl.DEFAULT_CHARS, 2_147_483_647, 16_000))
        fields = described()["inputSchema"]["properties"]
        bounds = {name: {key: fields[name][key] for key in ("type", "minimum", "maximum")}
                  for name in ("offset", "max_chars")}
        self.assertEqual(bounds, {"offset": {"type": "integer", "minimum": 0, "maximum": 2_147_483_647},
                                  "max_chars": {"type": "integer", "minimum": 1, "maximum": 16_000}})
        self.assertEqual(fields["decode_attributes"]["type"], "boolean")
        for name, said, takes in (("offset", "(default 0)", "get, run"), ("max_chars", "(default 2000)", "get, run"),
                                  ("decode_attributes", "default false", "get only")):
            with self.subTest(field=name):
                self.assertIn(takes, fields[name]["description"])
                self.assertIn(said, fields[name]["description"])
                # A client that fills a default in would send it with tree or find, which refuse it.
                self.assertNotIn("default", fields[name])
        self.assertIn("Unicode characters", fields["offset"]["description"])
        self.assertIn("next_offset unchanged", fields["offset"]["description"])
        self.assertIn("Source comes only when listed here", fields["properties"]["description"])
        self.assertIn("place", fields)

    def test_the_catalog_says_what_a_page_is_and_what_an_attribute_status_means(self):
        said = described()["description"]
        for phrase in ("a script's Source comes only when properties lists it", "source_length gives its size",
                       "counted in characters, never bytes", "truncated maps each cut property to its total characters",
                       "offset, returned_chars, total_chars, truncated and next_offset",
                       "repeat with the same properties until next_offset is null",
                       "With offset or max_chars the answer always has pages and next_offset",
                       "A page is never the whole value", "{type, value} with attribute_status",
                       "partial (an entry has error in place of value)",
                       "limit_exceeded or invalid_or_unsupported (the attributes exist and were not read)",
                       "missing (the instance has none)", "not_selected (properties leaves Attributes out)",
                       "attribute_pages and attribute_next_offset page their strings",
                       "too old to page or decode is refused", "refused whole, never cut"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, said)

    def test_a_page_is_forwarded_at_both_ends_of_its_range(self):
        for offset, size in ((0, 1), (rbxl.MAX_OFFSET, rbxl.MAX_CHARS), (2000, rbxl.DEFAULT_CHARS)):
            with self.subTest(offset=offset, max_chars=size):
                self.get(properties=["Source"], offset=offset, max_chars=size)
                self.assertEqual(self.sent(), ("--property=Source", "--offset", offset, "--max-chars", size))
        self.get(offset=0)
        self.assertEqual(self.sent(), ("--offset", 0), "a first page is still a page: the reader must prove it")
        self.get(max_chars=1, decode_attributes=True, properties=["Attributes", "AttributesSerialize"])
        self.assertEqual(self.sent(), ("--property=Attributes", "--property=AttributesSerialize", "--max-chars", 1,
                                       "--decode-attributes"))

    def test_nothing_is_asked_that_the_caller_did_not_ask(self):
        for arguments in ({}, {"offset": None, "max_chars": None}, {"decode_attributes": False}, {"properties": []},
                          {"properties": None}):
            with self.subTest(arguments=arguments):
                self.get(**arguments)
                self.assertEqual(self.sent(), ())
        self.get(properties=["Name", "Source"])
        self.assertEqual(self.sent(), ("--property=Name", "--property=Source"))
        self.get(properties=["-Odd"])
        self.assertEqual(self.sent(), ("--property=-Odd",))

    def test_a_value_outside_the_range_of_the_reader_is_refused_before_the_cli(self):
        wrong = {"offset": (-1, rbxl.MAX_OFFSET + 1, True, False, 0.5, 1.0, "10", [0], {}),
                 "max_chars": (0, -1, rbxl.MAX_CHARS + 1, True, 1.0, "1", [2000], {})}
        for name, values in wrong.items():
            low, high = mcp.PAGE_LIMITS[name]
            for value in values:
                with self.subTest(field=name, value=value), \
                        self.assertRaisesRegex(mcp.ToolError, f"^{name} must be an integer from {low} to {high}$"):
                    self.get(**{name: value})
        for value in (0, 1, "true", "yes", None, {}, []):
            with self.subTest(decode_attributes=value), \
                    self.assertRaisesRegex(mcp.ToolError, "decode_attributes must be a boolean"):
                self.get(decode_attributes=value)
        self.cli.assert_not_called()

    def test_only_get_takes_a_page_or_decodes_attributes(self):
        options = ({"offset": 0}, {"max_chars": 2000}, {"decode_attributes": True}, {"offset": 5, "max_chars": 5})
        for action in ("tree", "find", "export", None):
            for arguments in options:
                request = {**TARGET, "action": action, **arguments}
                if action is None:
                    del request["action"]  # tree by default
                with self.subTest(action=action, arguments=arguments), \
                        self.assertRaisesRegex(mcp.ToolError, "only go with action=get"):
                    mcp.tool_rbxl_query(self.game, request)
        self.cli.assert_not_called()
        # Saying nothing is not asking for a page.
        mcp.tool_rbxl_query(self.game, {"file": "p.rbxl", "action": "tree", "offset": None, "decode_attributes": False})
        self.cli.assert_called_once_with("rbxl", "--file", str(self.root / "p.rbxl"), "--action", "tree")

    def test_the_properties_of_a_get_are_a_list_of_names(self):
        for wrong in ("Source", ["Source", 1], [""], {"Source": True}, [["Source"]], 5):
            with self.subTest(properties=wrong), self.assertRaisesRegex(mcp.ToolError, "list of property names"):
                self.get(properties=wrong)
        self.cli.assert_not_called()

    def test_a_refusal_reaches_the_client_as_an_error_that_names_the_argument(self):
        for arguments, said in (({"offset": -1}, "ToolError: offset must be an integer from 0 to 2147483647"),
                                ({"max_chars": 16001}, "ToolError: max_chars must be an integer from 1 to 16000"),
                                ({"decode_attributes": "yes"}, "ToolError: decode_attributes must be a boolean"),
                                ({"action": "find", "max_chars": 10}, "ToolError: offset, max_chars and "
                                                                       "decode_attributes only go with action=get")):
            with self.subTest(arguments=arguments):
                response = mcp.handle(self.game, {"method": "tools/call", "params": {
                    "name": "rbxl_query", "arguments": {**TARGET, **arguments}}})
                self.assertIs(response["isError"], True)
                self.assertTrue(response["content"][0]["text"].startswith(said), response["content"][0]["text"])
        self.cli.assert_not_called()


class AnswerTests(unittest.TestCase):
    """The request goes through the CLI and the host's own checks to a reader process that is mocked."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.game = SimpleNamespace(root=self.root, cli=lambda *arguments: mcp.run_cli(self.root, *arguments))
        self.enterContext(mock.patch.object(rbxl, "query_binary", return_value=self.root / "rbx_query"))
        self.enterContext(mock.patch.object(rbxl, "KEEP_OPEN", False))
        self.run = self.enterContext(mock.patch.object(rbxl.subprocess, "run"))

    def answer(self, reply, **arguments):
        self.run.return_value = subprocess.CompletedProcess([], 0, json.dumps(reply), "")
        return mcp.tool_rbxl_query(self.game, {**TARGET, **arguments})

    def reply_text(self, reply, **arguments):
        """The text a client receives, and whether it is an error."""
        self.run.return_value = subprocess.CompletedProcess([], 0, json.dumps(reply), "")
        response = mcp.handle(self.game, {"method": "tools/call", "params": {
            "name": "rbxl_query", "arguments": {**TARGET, **arguments}}})
        return response["content"][0]["text"], response.get("isError", False)

    def asked(self):
        return json.loads(self.run.call_args.kwargs["input"])

    def test_unicode_pages_continue_to_the_end_and_rebuild_the_text(self):
        text = EARTH + "\n" + "ã" * 5  # 10 characters, 23 bytes, one outside the basic plane
        self.assertEqual((len(text), len(text.encode())), (10, 23))
        size, offset, parts = 4, 0, []
        while offset is not None:
            piece = text[offset:offset + size]
            more = offset + len(piece) < len(text)
            reply = {"path": "Workspace.A", "class": "ModuleScript", "properties": {"Source": piece},
                     "source_length": len(text), "pages": {"Source": page(offset, len(piece), len(text))},
                     "next_offset": offset + size if more else None}
            if more:
                reply["truncated"] = {"Source": len(text)}
            result = self.answer(reply, properties=["Source"], offset=offset, max_chars=size)
            self.assertEqual(result, reply)
            asked = self.asked()
            self.assertEqual((asked["properties"], asked["offset"], asked["max_chars"]), (["Source"], offset, size))
            self.assertNotIn("decode_attributes", asked)
            self.assertEqual(result["pages"]["Source"]["next_offset"], result["next_offset"])
            parts.append(result["properties"]["Source"])
            offset = result["next_offset"]
        self.assertEqual((parts, "".join(parts)), ([EARTH, "\n" + "ã" * 3, "ã" * 2], text))

    def test_a_page_reaches_the_client_whole_and_unescaped(self):
        reply = {"properties": {"Source": EARTH}, "source_length": 10, "truncated": {"Source": 10},
                 "pages": {"Source": page(0, 4, 10)}, "next_offset": 4}
        text, failed = self.reply_text(reply, properties=["Source"], offset=0, max_chars=4)
        self.assertFalse(failed)
        self.assertIn(EARTH, text)
        self.assertEqual(json.loads(text), reply)

    def test_the_last_page_and_an_instance_without_text_say_there_is_no_more(self):
        beyond = {"properties": {"Source": ""}, "source_length": 10,
                  "pages": {"Source": page(rbxl.MAX_OFFSET, 0, 10)}, "next_offset": None}
        result = self.answer(beyond, properties=["Source"], offset=rbxl.MAX_OFFSET, max_chars=rbxl.MAX_CHARS)
        self.assertEqual(result, beyond)
        self.assertEqual((self.asked()["offset"], self.asked()["max_chars"]), (2_147_483_647, 16_000))
        plain = {"properties": {"Anchored": True}, "pages": {}, "next_offset": None}
        text, failed = self.reply_text(plain, offset=0)
        self.assertFalse(failed)
        self.assertEqual(json.loads(text), plain)
        self.assertIn('"next_offset":null', text)

    def test_typed_attributes_keep_their_types_status_and_cursor(self):
        limits = {"count": 64, "name_bytes": 256, "text_bytes": 1048576, "keypoints": 64, "output_bytes": 32768}
        selected = ["Attributes", "AttributesSerialize"]
        for offset, label, cursor in ((0, "\U0001F30Eá", 2), (2, "bc", None)):
            items = {"Label": {"type": "String", "value": label}, "Visible": {"type": "Bool", "value": False},
                     "Tint": {"type": "Color3", "value": [1.0, 0.5, 0.0]},
                     "Broken": {"type": "BinaryString", "error": "invalid_utf8"}}
            reply = {"properties": {"Attributes": items}, "stored_as": {"AttributesSerialize": "Attributes"},
                     "attribute_status": "partial", "attribute_count": 4, "attribute_limits": limits,
                     "attribute_pages": {"Label": page(offset, 2, 4)}, "attribute_next_offset": cursor, "pages": {},
                     "next_offset": cursor}
            with self.subTest(offset=offset):
                result = self.answer(reply, properties=selected, decode_attributes=True, offset=offset, max_chars=2)
                self.assertEqual(result, reply)
                asked = self.asked()
                self.assertIs(asked["decode_attributes"], True)
                self.assertEqual((asked["properties"], asked["offset"], asked["max_chars"]), (selected, offset, 2))
                text, failed = self.reply_text(reply, properties=selected, decode_attributes=True, offset=offset,
                                               max_chars=2)
                self.assertFalse(failed)
                self.assertEqual(json.loads(text), reply)

    def test_attributes_that_were_not_read_are_not_reported_as_absent(self):
        for status, properties in (("invalid_or_unsupported", {"Attributes": None}),
                                   ("limit_exceeded", {"Attributes": None}), ("missing", {}), ("not_selected", {})):
            with self.subTest(status=status):
                reply = {"properties": dict(properties), "attribute_status": status}
                self.assertEqual(self.answer(reply, decode_attributes=True), reply)
                text, failed = self.reply_text(reply, decode_attributes=True)
                self.assertFalse(failed)
                self.assertEqual(('"Attributes":null' in text, f'"attribute_status":"{status}"' in text),
                                 (bool(properties), True))

    def test_a_reader_that_ignores_the_page_is_refused_and_returns_nothing(self):
        old = {"properties": {"Source": "private text"}, "source_length": 12}
        for arguments in ({"offset": 0}, {"max_chars": 2000}, {"offset": 0, "max_chars": 16000}):
            with self.subTest(arguments=arguments):
                with self.assertRaisesRegex(RuntimeError, "Update the binary"):
                    self.answer(old, properties=["Source"], **arguments)
                text, failed = self.reply_text(old, properties=["Source"], **arguments)
                self.assertTrue(failed)
                self.assertEqual(text, f"ToolError: {rbxl.INVALID_PAGE}")
        clipped = {"properties": {"Source": "priv"}, "source_length": 12, "pages": {"Source": page(0, 4, 12)},
                   "truncated": {"Source": 12}, "next_offset": 4}
        for change in ({"next_offset": None}, {"truncated": {}}, {"pages": {"Source": page(0, 4, 4)}},
                       {"properties": {"Source": "private text"}}):
            with self.subTest(change=change):
                text, failed = self.reply_text({**clipped, **change}, properties=["Source"], offset=0, max_chars=4)
                self.assertEqual((text, failed), (f"ToolError: {rbxl.INVALID_PAGE}", True))
        text, failed = self.reply_text({"properties": {"Attributes": "blob"}}, decode_attributes=True)
        self.assertTrue(failed)
        self.assertIn("did not report attribute decoding status. Update the binary", text)
        self.assertNotIn("blob", text)

    def test_an_answer_too_large_for_one_reply_is_refused_whole(self):
        def reply(*names):
            return {"properties": {name: "x" * rbxl.MAX_CHARS for name in names}, "next_offset": None,
                    "pages": {name: page(0, rbxl.MAX_CHARS, rbxl.MAX_CHARS) for name in names}}

        self.assertEqual(self.answer(reply("A", "B"), max_chars=rbxl.MAX_CHARS), reply("A", "B"))
        large = reply("A", "B", "C", "D")
        self.assertGreater(len(mcp.compact_json(large)), mcp.MAX_OUTPUT)
        with self.assertRaisesRegex(mcp.ToolError, "lower max_chars or fewer properties"):
            self.answer(large, max_chars=rbxl.MAX_CHARS)
        text, failed = self.reply_text(large, max_chars=rbxl.MAX_CHARS)
        self.assertTrue(failed)
        self.assertLess(len(text), 400)
        self.assertNotIn("xxxx", text)
        self.assertNotIn("preview", text)


if __name__ == "__main__":
    unittest.main()

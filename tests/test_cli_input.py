"""The command line: what it reads as JSON, the tools it runs to the end and what it says about a wrong argument."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from studioworkflow import __main__ as cli
from studioworkflow import cli_input, installation, mcp, playtest

from test_cli_ux import unused_port

ROOT = Path(__file__).resolve().parents[1]
STEPS = [{"wait": 1}, {"capture": "a\u00e7\u00e3o"}]


def stdin(data):
    return mock.patch("sys.stdin", SimpleNamespace(buffer=io.BytesIO(data), isatty=lambda: False))


class Case(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.base / "game"
        self.enterContext(mock.patch.dict(os.environ, {"STUDIOWORKFLOW_WORKSPACE_MEMORY": str(self.base / "user.json")}))

    def configure(self):
        installation.configure(self.root, {"main": {"place_id": 5}}, port=unused_port(), plugins_dir=self.base / "plugins")

    def invoke(self, *arguments):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = cli.main(["--root", str(self.root), *map(str, arguments)])
            except SystemExit as error:
                code = error.code
        return code, json.loads(out.getvalue() or "null"), err.getvalue()


class JsonInputTests(Case):
    def test_every_way_a_shell_writes_a_file_gives_the_same_value(self):
        text = json.dumps(STEPS, ensure_ascii=False, indent=1)
        file = self.base / "steps.json"
        for data in (text.encode(), text.replace("\n", "\r\n").encode(), b"\xef\xbb\xbf" + text.encode(), text.encode("utf-16")):
            with self.subTest(data=data[:4]):
                with stdin(data):
                    self.assertEqual(cli_input.json_value("-", "--steps"), STEPS)
                file.write_bytes(data)
                self.assertEqual(cli_input.json_value(f"@{file}"), STEPS)
        self.assertEqual(cli_input.json_value("\ufeff[1]"), [1])

    def test_a_real_pipe_keeps_the_letters_of_every_language(self):
        code = "from studioworkflow.cli_input import json_value; print(ascii(json_value('-')))"
        environment = {**os.environ, "PYTHONUTF8": "0", "PYTHONIOENCODING": ""}
        run = subprocess.run([sys.executable, "-c", code], input=b"\xef\xbb\xbf" + json.dumps(STEPS, ensure_ascii=False).encode(),
                             cwd=ROOT, env=environment, capture_output=True, timeout=60)
        self.assertEqual(run.stdout.decode().strip(), ascii(STEPS), run.stderr[-500:])

    def test_text_in_another_code_page_is_refused_and_never_guessed(self):
        text = json.dumps({"value": "a\u00e7\u00e3o"}, ensure_ascii=False)
        file = self.base / "value.json"
        for data, byte in ((text.encode("cp850"), "0x87"), (text.encode("cp1252"), "0xe7"),
                           (text.encode().replace(b"value", b"val\x96ue"), "0x96"), (text.encode("utf-16")[:-1], "UTF-16")):
            file.write_bytes(data)
            for raw in ("-", f"@{file}"):
                with self.subTest(data=data, raw=raw), stdin(data), \
                        self.assertRaisesRegex(ValueError, f"{byte}.*Nothing was run. Send it as UTF-8"):
                    cli_input.json_value(raw)
        self.configure()
        environment = {**os.environ, "PYTHONUTF8": "0", "PYTHONIOENCODING": ""}
        run = subprocess.run([sys.executable, "-m", "studioworkflow", "--root", str(self.root), "call", "datastore", "--json", "-"],
                             input=text.encode("cp850"), cwd=ROOT, env=environment, capture_output=True, timeout=60)
        self.assertEqual(run.returncode, 1)
        self.assertIn("Nothing was run", json.loads(run.stderr)["error"])

    def test_a_script_in_another_code_page_never_reaches_the_place_or_the_cloud(self):
        self.configure()
        script = self.base / "a.luau"
        script.write_bytes("print('a\u00e7\u00e3o')\r\n".encode("cp850"))
        with mock.patch.object(mcp, "call_tool") as call, stdin(script.read_bytes()):
            code, _, error = self.invoke("live-luau", "--place", "main", "--stdin", "--confirm")
        self.assertEqual(code, 1)
        self.assertIn("Nothing was run", json.loads(error)["error"])
        call.assert_not_called()
        game = mock.Mock(spec=mcp.Game)
        with self.assertRaisesRegex(ValueError, "a.luau.*Nothing was run"):
            mcp.call_tool(game, "cloud_luau", {"file": str(script), "confirm": True})
        game.cloud.assert_not_called()
        script.write_bytes(b"\xef\xbb\xbfreturn 1\r\n")
        mcp.call_tool(game, "cloud_luau", {"file": str(script), "confirm": True})
        self.assertEqual(game.cloud.return_value.run_luau.call_args.args[2], "return 1\n")

    def test_a_bad_value_says_where_and_how_to_send_it(self):
        for raw, said in (("{place:main}", "near '{place:main}'"), ("", "Expecting value"), ('{"a":1,"a":2}', "'a'"),
                          ("@missing.json", "cannot read missing.json")):
            with self.subTest(raw=raw), self.assertRaises(ValueError) as refused:
                cli_input.json_value(raw)
            self.assertIn(said, str(refused.exception))
        with self.assertRaisesRegex(ValueError, "--steps - on standard input or --steps @FILE"):
            cli_input.json_value("[{wait:1}]", "--steps")
        for data in (b'"' + b"x" * 40 + b'"', b"x" * 200):
            with stdin(data), self.assertRaisesRegex(ValueError, "exceeds 20 bytes"):
                cli_input.json_value("-", limit=20)

    def test_the_steps_of_a_play_come_from_standard_input(self):
        self.root.mkdir()
        job = mock.Mock(error=None, result={"ok": True}, wait=lambda seconds: True)
        with mock.patch.object(mcp, "start_kiu_play", return_value=job) as start, stdin(json.dumps(STEPS).encode()):
            code, result, error = self.invoke("play-test", "--file", "a.rbxl", "--steps", "-", "--players", "2")
        self.assertEqual((code, result["ok"]), (0, True), error)
        self.assertEqual((start.call_args.args[1]["steps"], start.call_args.args[1]["players"]), (STEPS, 2))
        for arguments, said in ((("--steps", "-", "--watch", "-"), "Only one option"), (("--steps", "{}"), "JSON array of actions, such as"),
                                (("--watch", "[]"), "It is a list")):
            code, _, error = self.invoke("play-test", "--file", "a.rbxl", *arguments)
            self.assertEqual(code, 1)
            self.assertIn(said, json.loads(error)["error"])


class CallTests(Case):
    def setUp(self):
        super().setUp()
        self.configure()

    def test_the_arguments_can_follow_the_tool(self):
        with mock.patch.object(mcp, "call_tool", return_value={"ok": True}) as call:
            for arguments in (("--json", '{"place":"main"}'), ('{"place":"main"}',)):
                self.assertEqual(self.invoke("call", "connect", *arguments)[0], 0)
                self.assertEqual(call.call_args.args[1:], ("connect", {"place": "main"}))
            self.invoke("call", "sync", '{"paths":["A.luau"]}')  # a name of the short list
            self.assertEqual(call.call_args.args[1:], ("wait_synced", {"paths": ["A.luau"]}))
            call.reset_mock()
            for arguments in (("connect", "{}", "--json", "{}"), ("connect", ""), ("connect", "[]")):
                self.assertEqual(self.invoke("call", *arguments)[0], 1)
            call.assert_not_called()

    def test_a_wrong_tool_names_the_near_ones(self):
        code, _, error = self.invoke("call", "wait_sync")
        self.assertEqual(code, 1)
        self.assertIn("Did you mean wait_synced", json.loads(error)["error"])

    def test_play_test_runs_to_the_end_and_gives_the_whole_report(self):
        report = {"ok": True, "output": ["x" * 50]}
        text = json.dumps(report)
        answers = [{"running": True, "run_id": "run-1"}, {"running": True, "run_id": "run-1"},
                   {"truncated": True, "run_id": "run-1", "next_offset": 0, "ok": True},
                   {"report_json": text[:20], "next_offset": 20}, {"report_json": text[20:], "next_offset": None}]
        with mock.patch.object(mcp, "call_tool", side_effect=answers) as call:
            code, result, error = self.invoke("call", "play_test", "--json", '{"file":"a.rbxl","seconds":90}')
        self.assertEqual((code, result), (0, report), error)
        self.assertEqual([item.args[2] for item in call.call_args_list],
                         [{"file": "a.rbxl", "seconds": 90}, {"run_id": "run-1"}, {"run_id": "run-1"},
                          {"run_id": "run-1", "report_offset": 0}, {"run_id": "run-1", "report_offset": 20}])

    def test_a_large_report_of_either_tool_is_read_whole_by_the_real_server_code(self):
        real = mcp.call_tool
        for tool in ("play_test", "seed_assets"):
            report = {"ok": True, "output": ["x" * 500] * 200}
            with mock.patch.object(playtest, tool, return_value=dict(report)):
                job = (playtest.Job({"file": "a.rbxl"}) if tool == "play_test" else
                       playtest.Job({"file": "a.rbxl", "asset_auth": "studio"}, seed_only=True))
                self.assertTrue(job.done.wait(30))
            job.root, job.isolated, job.report_json = self.root, False, None

            def call(game, name, data, job=job):
                if "run_id" in data:
                    return real(game, name, data)
                mcp.PLAYS["run-1"] = job
                return {"running": True, "run_id": "run-1"}
            with self.subTest(tool=tool), mock.patch.dict(mcp.PLAYS, clear=True), mock.patch.object(mcp, "call_tool", side_effect=call):
                code, result, error = self.invoke("call", tool, '{"file":"a.rbxl"}')
                self.assertEqual(code, 0, error[-400:])
                self.assertTrue(result == report)

    def test_an_interrupted_play_is_cancelled(self):
        with mock.patch.object(mcp, "call_tool", side_effect=[{"running": True, "run_id": "run-1"}, KeyboardInterrupt, {}]) as call:
            self.assertEqual(self.invoke("call", "play_test", '{"file":"a.rbxl"}')[0], 130)
        self.assertEqual(call.call_args.args[2], {"run_id": "run-1", "cancel": True})

    def test_a_handle_of_another_process_is_refused_with_the_reason(self):
        with mock.patch.object(mcp, "call_tool") as call:
            for tool, arguments in (("play_test", '{"run_id":"last"}'), ("studio", '{"action":"wait","job_id":"x"}'),
                                    ("studio", '{"action":"open","background":true}')):
                code, _, error = self.invoke("call", tool, arguments)
                self.assertEqual(code, 1)
                self.assertIn("lives in the MCP server", json.loads(error)["error"])
        call.assert_not_called()

    def test_finish_is_a_command_with_the_fields_of_the_tool(self):
        with mock.patch.object(mcp, "call_tool", return_value={"ok": False}) as call:
            code, _, _ = self.invoke("finish", "--path", "A.luau", "--path", "B.luau", "--save", "--confirm")
        self.assertEqual(code, 1)
        self.assertEqual(call.call_args.args[1:], ("finish", {"save": True, "confirm": True, "paths": ["A.luau", "B.luau"]}))


class WrongArgumentTests(Case):
    def refused(self, *arguments):
        code, _, error = self.invoke(*arguments)
        self.assertEqual(code, 2)
        self.assertLess(len(error), 800)
        return error

    def test_the_message_says_what_to_type(self):
        for arguments, said in ((("studio", "saved"), "studio-save, studio-saved or studio-close"),
                                (("connect", "--place", "main"), "call connect --json"), (("pause",), "pause-outbound"),
                                (("mcp",), "python -m studioworkflow.mcp"), (("stat",), "status"),
                                (("verify", "main"), "--place main"), (("syntax", "A/B.luau"), "--path A/B.luau"),
                                (("changes", "--plce", "main"), "Did you mean --place?")):
            with self.subTest(arguments=arguments):
                self.assertIn(said, self.refused(*arguments))

    def test_one_place_goes_without_its_name_in_the_commands_of_one_script_or_studio(self):
        self.configure()
        with mock.patch("studioworkflow.studio.save_place", return_value={"state": "saved"}) as save:
            self.assertEqual(self.invoke("studio-save")[0], 0)
        self.assertEqual(save.call_args.args[1], "main")
        code, _, error = self.invoke("apply", "--path", "A.luau")
        self.assertNotIn("--place", json.loads(error)["error"])


class LoadingTests(Case):
    def test_a_command_that_needs_no_index_does_not_load_the_bridge(self):
        self.configure()
        (self.root / "studio" / "main" / "Files").mkdir(parents=True)
        code = ("import sys\nfrom studioworkflow.__main__ import main\nassert not main(sys.argv[1:])\n"
                "print(*sys.modules, sep='\\n')")
        run = subprocess.run([sys.executable, "-c", code, "--root", str(self.root), "syntax"], cwd=ROOT,
                             capture_output=True, text=True, timeout=60)
        loaded = set(run.stdout.split())
        self.assertIn("studioworkflow.syntax", loaded, run.stderr[-500:])
        self.assertFalse(loaded & {"studioworkflow.bridge", "studioworkflow.mcp", "http.client", "getpass"})


if __name__ == "__main__":
    unittest.main()

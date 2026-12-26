from contextlib import redirect_stderr, redirect_stdout
import http.client
import io
import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import __main__ as cli, bridge_ports, code_fingerprint, diagnostics, installation, studio
from studioworkflow.bridge import atomic_write, make_server


def unused_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class WorkspaceCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "game"

    def configure(self, port=None):
        workspace, _ = installation.configure(self.root, {"main": {"place_id": 5}}, port=port or unused_port(),
                                              plugins_dir=self.base / "plugins")
        return workspace

    def serve(self, workspace):
        server = make_server(workspace)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.enterContext(mock.patch.object(diagnostics, "HEALTH_TIMEOUT", 30))  # this one does answer

    def invoke(self, *arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(list(map(str, arguments)))
        return code, stdout.getvalue(), stderr.getvalue()


def check(result, name):
    return next(item for item in result["checks"] if item["name"] == name)


class DoctorTest(WorkspaceCase):
    def test_ready_place_does_not_hide_a_legacy_observer(self):
        workspace, _ = installation.configure(self.root, {"main": {"place_id": 5}, "other": {"place_id": 6}},
                                               port=unused_port(), plugins_dir=self.base / "plugins")
        places = {"main": {"state": "ready"}, "other": {"state": "offline"}}
        health = {"status": places, "code": {"fingerprint": code_fingerprint()}}
        record = workspace.state / "tc-other.json"
        with mock.patch.object(diagnostics, "probe_health", return_value=(health, 3.0, None)):
            self.assertFalse(any(c["name"] == "observer" for c in diagnostics.doctor(self.root)["checks"]))
            original = b'{"alias":"other","place_id":6,"state":"stopped","pid":17}'
            record.write_bytes(original)
            result = diagnostics.doctor(self.root)
        self.assertTrue(check(result, "studio")["ok"])
        self.assertFalse(result["ok"])
        invalid = check(result, "observer")
        self.assertEqual((invalid["place"], invalid["code"]), ("other", "observer_record_invalid"))
        self.assertIn("recover-observer --place other", invalid["fix"])
        self.assertEqual(record.read_bytes(), original)

    def test_doctor_reports_the_stale_reader_selected_by_this_python(self):
        self.configure()
        row = {"available": True, "stale": True, "source": "cargo", "reason": "older_release",
               "path": "tc/target/release/rbx_query", "python": sys.executable, "action": "Use the venv"}
        with mock.patch("studioworkflow.binaries.query_status", return_value=row):
            result = diagnostics.doctor(self.root)
        reader = check(result, "rbx_query")
        self.assertFalse(reader["ok"])
        self.assertEqual(reader["binary"], row)
        self.assertEqual(reader["fix"], row["action"])

    def test_missing_workspace_says_how_to_create_it(self):
        result = diagnostics.doctor(self.base)
        configuration = check(result, "configuration")
        self.assertFalse(configuration["ok"])
        self.assertEqual(configuration["fix"], diagnostics.command(self.base, "init", "--place", "NAME=PLACE_ID"))
        platform = check(result, "platform")
        if sys.platform in ("darwin", "win32", "linux"):
            self.assertNotIn("fix", platform)
            self.assertEqual(result["next"], configuration["fix"])
        else:
            # StudioWorkflow does not run here: the first step is moving to a computer where it does.
            self.assertEqual(result["next"], platform["fix"])

    def test_stopped_bridge_is_reported_without_a_refused_connection(self):
        self.configure()
        with mock.patch.object(http.client, "HTTPConnection") as opener:
            result = diagnostics.doctor(self.root)
        service = check(result, "service")
        self.assertFalse(service["ok"])
        self.assertIn("No bridge is listening", service["detail"])
        self.assertIn(diagnostics.command(self.root, "run"), service["fix"])
        if sys.platform == "linux":
            self.assertTrue(check(result, "studio")["ok"], "no Studio can open here")
        else:
            self.assertIn(diagnostics.command(self.root, "studio-open", "--place", "main"), check(result, "studio")["fix"])
        self.assertEqual(result["latency"], {"health_round_trip_ms": None, "heartbeat_age_seconds": {"main": None}})
        opener.assert_not_called()

    def test_running_bridge_reports_its_round_trip(self):
        workspace = self.configure()
        self.serve(workspace)
        result = diagnostics.doctor(self.root)
        service = check(result, "service")
        self.assertTrue(service["ok"], service)
        self.assertNotIn("fix", service)
        self.assertGreaterEqual(service["round_trip_ms"], 0)
        self.assertEqual(result["latency"]["health_round_trip_ms"], service["round_trip_ms"])
        self.assertEqual(check(result, "bridge_version"), {"name": "bridge_version", "ok": True,
                                                           "detail": "The bridge runs this copy of StudioWorkflow"})
        self.assertEqual(check(result, "plugin_version")["detail"], "The installed Studio plugin matches this StudioWorkflow")
        self.assertEqual(result["places"]["main"]["state"], "offline")

    def test_rejected_key_is_not_reported_as_a_stopped_bridge(self):
        workspace = self.configure()
        self.serve(workspace)
        atomic_write(workspace.state / "key", "another-key")
        service = check(diagnostics.doctor(self.root), "service")
        self.assertFalse(service["ok"])
        self.assertIn("HTTP 401", service["detail"])
        self.assertIn("--port", service["fix"])

    def test_unowned_silent_port_is_never_queried(self):
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen()  # accepts connections in the backlog but never answers
        workspace = self.configure(port=listener.getsockname()[1])
        with mock.patch.object(installation, "port_listening", return_value=True), \
                mock.patch.object(bridge_ports, "health_key") as key, \
                mock.patch.object(http.client, "HTTPConnection") as connect:
            service = check(diagnostics.doctor(self.root), "service")
            self.assertIsNone(installation.bridge_health(workspace))
            key.assert_not_called()
            connect.assert_not_called()
        self.assertFalse(service["ok"])
        self.assertEqual(service["problem"], "unverified_owner")
        self.assertIn("--port", service["fix"])
        listener.setblocking(False)
        with self.assertRaises(BlockingIOError):
            listener.accept()

    def owned_response_failure(self, error):
        workspace = self.configure()
        (workspace.state / "bridge.lock").touch()
        self.enterContext(mock.patch.object(installation, "port_listening", return_value=True))
        self.enterContext(mock.patch.object(bridge_ports, "bridge_locked", return_value=True))
        connection = self.enterContext(mock.patch.object(http.client, "HTTPConnection")).return_value
        connection.getresponse.side_effect = error
        service = check(diagnostics.doctor(self.root), "service")
        connection.getresponse.assert_called_once_with()
        connection.close.assert_called_once_with()
        self.assertIsNone(installation.bridge_health(workspace))
        self.assertEqual(connection.close.call_count, 2)
        return service

    def test_silent_owned_port_is_reported_as_a_timeout(self):
        with mock.patch.object(diagnostics, "HEALTH_TIMEOUT", 0.3):
            service = self.owned_response_failure(TimeoutError())
        self.assertFalse(service["ok"])
        self.assertIn("did not answer /health", service["detail"])
        self.assertIn(diagnostics.command(self.root, "update"), service["fix"])

    def test_listener_that_closes_without_answering_is_not_a_stopped_bridge(self):
        service = self.owned_response_failure(http.client.RemoteDisconnected())
        self.assertFalse(service["ok"])
        self.assertIn("closed the connection without answering", service["detail"])
        self.assertIn(diagnostics.command(self.root, "update"), service["fix"])
        self.assertNotIn(diagnostics.command(self.root, "run"), service["fix"])

    def test_program_that_does_not_speak_http_is_an_invalid_answer(self):
        service = self.owned_response_failure(http.client.BadStatusLine("SSH-2.0-OpenSSH_9.0\r\n"))
        self.assertFalse(service["ok"])
        self.assertIn("gave an invalid answer", service["detail"])
        self.assertNotIn("OpenSSH", json.dumps(service))

    def test_health_without_a_place_status_keeps_the_local_index(self):
        self.configure()
        health = {"ok": True, "status": None, "code": {"fingerprint": code_fingerprint()}}
        with mock.patch.object(diagnostics, "probe_health", return_value=(health, 3.0, None)):
            result = diagnostics.doctor(self.root)
        self.assertTrue(check(result, "service")["ok"])
        self.assertEqual(result["places"]["main"]["state"], "offline")
        self.assertEqual(result["latency"]["heartbeat_age_seconds"], {"main": None})

    def test_slow_bridge_and_heartbeat_are_warnings_not_failures(self):
        self.configure()
        places = {"main": {"state": "ready", "heartbeat_age_seconds": 17.0}}
        health = {"ok": True, "status": places, "code": {"fingerprint": code_fingerprint()}}
        with mock.patch.object(diagnostics, "probe_health", return_value=(health, 1500.0, None)):
            result = diagnostics.doctor(self.root)
        self.assertTrue(check(result, "service")["ok"])
        self.assertTrue(check(result, "studio")["ok"])
        self.assertEqual(result["latency"], {"health_round_trip_ms": 1500.0, "heartbeat_age_seconds": {"main": 17.0}})
        self.assertEqual(len(result["warnings"]), 2)
        self.assertIn("1500.0 ms", result["warnings"][0])
        self.assertIn("main: the last plugin heartbeat is 17.0 s old", result["warnings"][1])

    def test_heartbeat_pauses_the_plugin_makes_on_purpose_are_not_warnings(self):
        self.configure()
        # The plugin is silent for up to 15 s during an inventory pass or when the bridge asks it to back off.
        places = {"main": {"state": "ready", "heartbeat_age_seconds": 14.0}}
        health = {"ok": True, "status": places, "code": {"fingerprint": code_fingerprint()}}
        with mock.patch.object(diagnostics, "probe_health", return_value=(health, 4.0, None)):
            self.assertEqual(diagnostics.doctor(self.root)["warnings"], [])

    def test_studio_fix_follows_the_place_state(self):
        root = self.root
        self.assertIn(diagnostics.command(root, "wait-ready", "--place", "b"),
                      diagnostics.studio_fix(root, {"a": {"state": "offline"}, "b": {"state": "refreshing"}}))
        self.assertIn("reopen a", diagnostics.studio_fix(root, {"a": {"state": "restart_required"}}))
        self.assertIn("Play test", diagnostics.studio_fix(root, {"a": {"state": "play"}}))
        self.assertIn("studio-open --place a", diagnostics.studio_fix(root, {"a": {"state": "offline"}}))

    def test_command_runs_unchanged_in_a_posix_shell(self):
        # Git Bash, the usual shell of agents on Windows, drops unquoted backslashes from a native path.
        spaced = self.base / "My Games" / "game"
        for root in (self.root, spaced):
            text = diagnostics.command(root, "init", "--place", "NAME=PLACE_ID")
            if sys.platform == "win32":
                self.assertNotIn("\\", text)
            words = shlex.split(text)
            self.assertEqual(words[:2] + words[3:], ["studioworkflow", "--root", "init", "--place", "NAME=PLACE_ID"])
            self.assertEqual(Path(words[2]), root)
        self.assertIn('"' if sys.platform == "win32" else "'", diagnostics.command(spaced, "run"))


class CommandLineTest(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.configure()

    def test_root_is_accepted_after_the_command(self):
        code, stdout, stderr = self.invoke("status", "--root", self.root)
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("main", json.loads(stdout))
        code, stdout, _ = self.invoke("projects", "list", "--root", self.base)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)["total"], 0)

    def test_root_given_twice_must_name_one_directory(self):
        code, _, stderr = self.invoke("--root", self.root, "status", "--root", self.root / ".." / "game")
        self.assertEqual(code, 0, stderr)
        code, stdout, stderr = self.invoke("--root", self.root, "status", "--root", self.base)
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn("--root names two directories", json.loads(stderr)["error"])

    def test_default_root_is_the_current_directory_when_the_command_runs(self):
        self.assertIs(cli.parser(), cli.parser())
        previous = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        code, stdout, stderr = self.invoke("status")
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("main", json.loads(stdout))

    def test_unknown_place_lists_the_configured_places(self):
        code, stdout, stderr = self.invoke("--root", self.root, "status", "--place", "lobby")
        self.assertEqual((code, stdout), (1, ""))
        error = json.loads(stderr)
        self.assertEqual((error["type"], error["places"]), ("ValueError", ["main"]))
        self.assertIn("Unknown place alias 'lobby'; configured places: main", error["error"])


    def test_place_may_be_left_out_when_the_workspace_has_one(self):
        for command in ("console", "verify", "changes"):
            code, stdout, stderr = self.invoke("--root", self.root, command)
            self.assertEqual((code, stderr), (0, ""), command)
            self.assertNotEqual(json.loads(stdout), None)
        self.assertEqual(json.loads(self.invoke("--root", self.root, "console")[1])["place"], "main")
        code, _, stderr = self.invoke("--root", self.root, "syntax")  # nothing synced yet, so no Files folder
        self.assertEqual(code, 1)
        self.assertIn("No local files for main", json.loads(stderr)["error"])
        with self.assertRaises(SystemExit, msg="a command that changes Roblox still names its place"):
            self.invoke("--root", self.root, "publish", "--message", "x")

    def test_several_places_still_need_the_place_named(self):
        both = self.base / "both"
        installation.configure(both, {"main": {"place_id": 7}, "hub": {"place_id": 8}}, port=unused_port(),
                               plugins_dir=self.base / "plugins")
        code, stdout, stderr = self.invoke("--root", both, "syntax")
        self.assertEqual((code, stdout), (1, ""))
        error = json.loads(stderr)
        self.assertEqual((error["type"], error["places"]), ("ValueError", ["main", "hub"]))
        self.assertEqual(error["error"], "--place is required: this workspace has several places (main, hub)")
        code, _, stderr = self.invoke("--root", both, "console", "--place", "hub")
        self.assertEqual((code, stderr), (0, ""))


class UsualMistakesTest(WorkspaceCase):
    def refused(self, *arguments):
        said = io.StringIO()
        with redirect_stderr(said), self.assertRaises(SystemExit) as stopped:
            cli.parser().parse_args(list(arguments))
        self.assertEqual(stopped.exception.code, 2)
        return said.getvalue().splitlines()[-1]

    def test_a_tool_or_a_near_name_is_answered_with_the_command(self):
        self.assertIn("call connect --json '{...}'", self.refused("connect", "--place", "main"))
        self.assertIn("call cloud_luau --json", self.refused("cloud-luau"))
        self.assertIn("call play_test --json", self.refused("play_test"))
        self.assertIn("there is no command 'verfy'. Did you mean verify", self.refused("verfy"))
        self.assertIn("there is no command 'zzzz'. --help lists", self.refused("zzzz"))

    def test_call_takes_the_object_with_or_without_the_flag(self):
        self.configure()
        for given in (["--json", '{"limit": 3}'], ['{"limit": 3}'], []):
            with self.subTest(given=given), mock.patch("studioworkflow.mcp.call_tool", return_value={}) as called:
                cli.execute(cli.parser().parse_args(["--root", str(self.root), "call", "changes", *given]))
                self.assertEqual(called.call_args.args[1:], ("changes", {"limit": 3} if given else {}))
        with self.assertRaisesRegex(ValueError, "arguments once"):
            cli.execute(cli.parser().parse_args(["--root", str(self.root), "call", "changes", "{}", "--json", "{}"]))

    def test_the_only_place_of_a_saved_version_needs_no_name(self):
        self.configure()
        asked = cli.parser().parse_args(["--root", str(self.root), "studio-saved"])
        with mock.patch.object(cli, "saved_status", return_value={}) as status:
            cli.execute(asked)
        self.assertEqual(status.call_args.args[1], "main")
        installation.configure(self.root, {"other": {"place_id": 6}}, plugins_dir=self.base / "plugins")
        with self.assertRaisesRegex(ValueError, "several places"):
            cli.execute(cli.parser().parse_args(["--root", str(self.root), "studio-saved"]))


class PortListeningTest(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "reads the Windows TCP table")
    def test_reads_listeners_from_the_tcp_table(self):
        with socket.socket() as bound:
            bound.bind(("127.0.0.1", 0))
            port = bound.getsockname()[1]
            self.assertFalse(installation.port_listening(port))
            bound.listen()
            self.assertTrue(installation.port_listening(port))
        self.assertFalse(installation.port_listening(port))
        with socket.socket() as other:
            other.bind(("127.0.0.2", 0))
            other.listen()
            self.assertFalse(installation.port_listening(other.getsockname()[1]))

    def test_other_systems_connect_instead(self):
        with mock.patch.object(installation.os, "name", "posix"):
            self.assertIsNone(installation.port_listening(8647))

    @unittest.skipUnless(os.name == "nt", "reads the Windows TCP table")
    def test_bridge_health_does_not_connect_to_a_closed_port(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            (state / "key").write_text("key", encoding="utf-8")
            workspace = SimpleNamespace(state=state, config={"port": unused_port()})
            with mock.patch.object(http.client, "HTTPConnection", side_effect=AssertionError("connected")):
                self.assertIsNone(installation.bridge_health(workspace))


@unittest.skipUnless(os.name == "nt", "Win32 process API")
class WindowsProcessTest(unittest.TestCase):
    def test_alive_follows_a_real_process(self):
        self.assertTrue(studio.alive(os.getpid()))
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.assertTrue(studio.alive(child.pid))
        child.kill()
        child.wait()
        # Popen still holds the process handle, so the exited process object still exists.
        self.assertFalse(studio.alive(child.pid))
        self.assertFalse(studio.alive(0xFFFFFFF0))

    def test_reads_command_lines_without_subprocesses(self):
        marker = "studioworkflow-process-test-marker"
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", marker])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        processes = studio.windows_processes(Path(sys.executable).name.upper())
        self.assertIn(child.pid, processes)
        self.assertTrue(any(marker in command for command in processes.values()))
        self.assertIn(os.getpid(), processes)
        self.assertEqual(studio.windows_window_titles([]), {})
        self.assertIsInstance(studio.windows_window_titles([os.getpid()])[os.getpid()], list)
        with mock.patch.object(studio.subprocess, "run", side_effect=AssertionError("subprocess")), \
                mock.patch.object(studio.subprocess, "Popen", side_effect=AssertionError("subprocess")):
            self.assertEqual(studio.studio_pids(9007199254740991), [])


class PosixAliveTest(unittest.TestCase):
    def test_alive_asks_the_kernel_instead_of_running_ps(self):
        answers = {1: None, 2: ProcessLookupError(), 3: PermissionError()}

        def kill(pid, signal):
            self.assertEqual(signal, 0)
            if answers[pid]:
                raise answers[pid]

        # os.kill is mocked: on Windows signal 0 would send CTRL_C_EVENT.
        with mock.patch.object(studio.os, "name", "posix"), mock.patch.object(studio.os, "kill", side_effect=kill), \
                mock.patch.object(studio.subprocess, "run", side_effect=AssertionError("subprocess")):
            self.assertTrue(studio.alive(1))
            self.assertFalse(studio.alive(2))
            with self.assertRaises(PermissionError):
                studio.alive(3)


class KeyCheckRequestsTest(unittest.TestCase):
    def test_each_universe_is_looked_up_once(self):
        workspace = SimpleNamespace(config={"places": {"main": {"place_id": 1}, "test": {"place_id": 2}}})
        lookups = []
        scopes = [{"name": "asset", "operations": ["read", "write"]}, {"name": "universe-places", "operations": ["write"]},
                  {"name": "legacy-asset", "operations": ["manage"]}, {"name": "universe", "operations": ["write"]}]

        def call(request, **_):
            if request.full_url.endswith("/introspect"):
                return {"name": "k", "enabled": True, "expired": False, "scopes": scopes}
            if request.full_url.startswith("https://apis.roblox.com/universes/v1/places/"):
                lookups.append(request.full_url)
                return {"universeId": 9}
            if "/cloud/v2/universes/9/places/" in request.full_url:
                return {"displayName": "Game"}
            return {"assetVersions": [{"path": "assets/1/versions/3"}]}

        with mock.patch.object(studio.packages, "read_key", return_value="k"), \
                mock.patch.object(studio.packages, "call", side_effect=call):
            result = studio.key_check(workspace)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["places"], {"main": "ok", "test": "ok"})
        self.assertEqual(len(lookups), 2)


if __name__ == "__main__":
    unittest.main()

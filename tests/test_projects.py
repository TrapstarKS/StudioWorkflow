from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from http.client import HTTPException
import io
import json
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

from studioworkflow import supervisor
from studioworkflow.__main__ import main
from studioworkflow.bridge import Workspace, atomic_write, make_server
from studioworkflow.installation import module_environment
from studioworkflow.projects import Projects, project_status, run_projects, stop_projects, validate_group


class ProjectsTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp()).resolve()
        self.group_active = False
        self.addCleanup(self.cleanup_directory)
        self.catalog = Projects(self.directory / "collection")
        self.first = self.workspace("first", 1)
        self.second = self.workspace("second", 2)

    def cleanup_directory(self):
        # Keep stop requests in place if shutdown could not be confirmed.
        if not self.group_active:
            for status in self.directory.glob("*/studio/sync-status.json"):
                if status.resolve() == status:
                    status.chmod(0o600)  # Windows cannot unlink the read-only report.
            shutil.rmtree(self.directory)

    def workspace(self, name, number):
        root = self.directory / name
        root.mkdir()
        atomic_write(root / "studio-workflow.json", json.dumps({
            "version": 1, "installation_id": f"{number:016x}", "port": 12000 + number,
            "places": {"main": {"place_id": number}},
        }))
        return Workspace(root)

    def entries(self):
        self.catalog.add("first", self.first.root)
        self.catalog.add("second", self.second.root)
        return self.catalog.select([], all_projects=True)

    def invoke(self, *arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = main(["--root", str(self.catalog.root), "projects", *arguments])
        return result, stdout.getvalue(), stderr.getvalue()

    def test_add_is_idempotent_and_remove_preserves_workspace(self):
        before = (self.first.root / "studio-workflow.json").read_bytes()
        first = self.catalog.add("first", self.first.root)
        self.assertEqual(self.catalog.add("first", self.first.root), first)
        self.assertEqual(self.catalog.list()["total"], 1)
        self.catalog.remove("first")
        self.assertEqual(self.catalog.list()["total"], 0)
        self.assertEqual((self.first.root / "studio-workflow.json").read_bytes(), before)
        self.assertTrue(self.first.database.exists())
        self.assertFalse((self.first.state / "supervisor.stop").exists())

    def test_list_of_missing_collection_is_read_only(self):
        self.assertEqual(self.catalog.list()["projects"], [])
        self.assertFalse(self.catalog.root.exists())

    def test_copied_installation_identity_cannot_be_registered_as_another_game(self):
        self.catalog.add("first", self.first.root)
        before = self.catalog.path.read_bytes()
        config = dict(self.second.config, installation_id=self.first.config["installation_id"])
        atomic_write(self.second.root / "studio-workflow.json", json.dumps(config))
        with self.assertRaisesRegex(ValueError, "already registered as first"):
            self.catalog.add("copied", self.second.root)
        self.assertEqual(self.catalog.path.read_bytes(), before)

    def test_invalid_setup_does_not_create_collection(self):
        for name, root in (("../wrong", self.first.root), ("first", self.directory / "missing")):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.catalog.add(name, root)
        self.assertFalse(self.catalog.root.exists())

    def test_duplicate_name_and_canonical_workspace_are_rejected(self):
        self.catalog.add("first", self.first.root)
        for name, root in (("first", self.second.root), ("alias", self.first.root / ".." / "first")):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.catalog.add(name, root)
        self.assertEqual(self.catalog.list()["total"], 1)

    def test_large_catalog_paginates_without_opening_workspaces(self):
        self.catalog.root.mkdir()
        self.catalog.write({f"game-{index:04d}": {"root": str(self.directory / f"game-{index}"),
                                                "installation_id": f"{index:016x}"}
                            for index in range(1000)})
        with patch("studioworkflow.projects.Workspace", side_effect=AssertionError("opened inactive project")):
            page = self.catalog.list()
            self.assertEqual((page["total"], len(page["projects"]), page["next_offset"]), (1000, 50, 50))
            last = self.catalog.list(limit=100, offset=950)
            self.assertEqual(len(last["projects"]), 50)
            self.assertIsNone(last["next_offset"])
        for arguments in ((0, 0), (501, 0), (50, -1)):
            with self.assertRaises(ValueError):
                self.catalog.list(*arguments)

    def test_parallel_catalog_additions_are_not_lost(self):
        workspaces = [self.workspace(f"extra-{index}", index + 10) for index in range(8)]
        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(lambda pair: self.catalog.add(*pair),
                              [(f"extra-{index}", workspace.root) for index, workspace in enumerate(workspaces)]))
        self.assertEqual(self.catalog.list()["total"], 8)

    def test_selection_requires_names_or_explicit_all(self):
        self.entries()
        for names, all_projects in (([], False), (["first"], True), (["missing"], False)):
            with self.subTest(names=names), self.assertRaises(ValueError):
                self.catalog.select(names, all_projects)
        self.assertEqual(list(self.catalog.select(["first", "first"])), ["first"])

    def test_group_rejects_collisions_before_starting_supervisors(self):
        entries = self.entries()
        path = self.second.root / "studio-workflow.json"
        original = path.read_text()
        for field, value in (("port", self.first.config["port"]),
                             ("places", self.first.config["places"]),
                             ("installation_id", self.first.config["installation_id"])):
            config = json.loads(original)
            config[field] = value
            atomic_write(path, json.dumps(config))
            current = {name: dict(entry) for name, entry in entries.items()}
            current["second"]["installation_id"] = config["installation_id"]
            with self.subTest(field=field), patch("studioworkflow.projects.supervisor.run") as start:
                with self.assertRaisesRegex(ValueError, "share"):
                    run_projects(current)
                start.assert_not_called()
        atomic_write(path, original)
        duplicate = {"first": entries["first"], "alias": entries["first"]}
        with self.assertRaisesRegex(ValueError, "share workspace"):
            validate_group(duplicate)

    def test_reassigned_installation_is_not_started_or_stopped(self):
        entries = self.entries()
        path = self.second.root / "studio-workflow.json"
        config = json.loads(path.read_text())
        config["installation_id"] = "eeeeeeeeeeeeeeee"
        atomic_write(path, json.dumps(config))
        with patch.object(supervisor, "request_stop") as request:
            with self.assertRaisesRegex(ValueError, "another installation"):
                stop_projects(entries)
            request.assert_not_called()
        self.assertFalse((self.first.state / "supervisor.stop").exists())
        with patch("studioworkflow.projects.supervisor.run") as start:
            with self.assertRaises(ValueError):
                run_projects(entries)
            start.assert_not_called()

    def test_standalone_bridge_is_detected_before_starting_the_group(self):
        entries = self.entries()
        self.first.config["port"] = 0
        with make_server(self.first), patch("studioworkflow.projects.supervisor.run") as start:
            with self.assertRaisesRegex(ValueError, "already has a running supervisor or bridge"):
                run_projects(entries)
            start.assert_not_called()
        self.assertFalse((self.second.state / "supervisor.stop").exists())

    def test_status_uses_compact_observations_and_keeps_other_results_on_error(self):
        entries = self.entries()
        self.second.database.unlink()
        result = project_status(entries)
        self.assertFalse(result["ok"])
        self.assertEqual(result["projects"]["first"]["places"]["main"], {"state": "offline"})
        self.assertFalse(result["projects"]["second"]["ok"])
        self.assertFalse(self.second.database.exists())

    def test_stop_targets_only_selected_workspace(self):
        self.entries()
        with patch.object(supervisor, "request_stop", wraps=supervisor.request_stop) as request:
            result = stop_projects(self.catalog.select(["second"]))
        request.assert_called_once_with(self.second.state / "supervisor.stop", self.second.config["installation_id"])
        self.assertEqual(result["stop_requested"], ["second"])
        self.assertFalse((self.first.state / "supervisor.stop").exists())
        self.assertEqual((self.second.state / "supervisor.stop").read_text(), self.second.config["installation_id"])

    def test_stop_does_not_require_a_working_source_index(self):
        entries = self.entries()
        self.second.database.unlink()
        self.assertTrue(stop_projects(entries)["ok"])
        self.assertTrue((self.second.state / "supervisor.stop").is_file())
        self.assertFalse(self.second.database.exists())

    def test_run_starts_supervisors_concurrently_with_shared_shutdown(self):
        entries = self.entries()
        barrier = threading.Barrier(2)
        events = []

        def run(workspace, *, stopped):
            events.append(stopped)
            barrier.wait(timeout=3)
            return True

        with patch("studioworkflow.projects.supervisor.run", side_effect=run), redirect_stdout(io.StringIO()):
            result = run_projects(entries)
        self.assertEqual(result["stopped"], ["first", "second"])
        self.assertIs(events[0], events[1])
        self.assertTrue(events[0].is_set())

    def test_busy_supervisor_stops_only_the_other_new_runner(self):
        barrier = threading.Barrier(2)
        cleaned = threading.Event()

        def run(workspace, *, stopped):
            barrier.wait(timeout=3)
            if workspace.root == self.first.root:
                return False
            if stopped.wait(3):
                cleaned.set()
            return True

        with patch("studioworkflow.projects.supervisor.run", side_effect=run), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "already has a running supervisor"):
                run_projects(self.entries())
        self.assertTrue(cleaned.is_set())
        self.assertFalse((self.first.state / "supervisor.stop").exists())

    def test_partial_thread_start_failure_stops_started_runner(self):
        events = []
        real_submit = ThreadPoolExecutor.submit
        submissions = 0

        def submit(executor, function, *arguments, **keywords):
            nonlocal submissions
            submissions += 1
            if submissions == 2:
                raise RuntimeError("thread unavailable")
            return real_submit(executor, function, *arguments, **keywords)

        def run(workspace, *, stopped):
            events.append(stopped)
            self.assertTrue(stopped.wait(3))
            return True

        with patch("studioworkflow.projects.supervisor.run", side_effect=run), \
                patch.object(ThreadPoolExecutor, "submit", submit), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "thread unavailable"):
                run_projects(self.entries())
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0].is_set())

    def test_failed_selective_stop_reports_immediately_and_allows_later_stops(self):
        third = self.workspace("third", 3)
        self.catalog.add("third", third.root)
        entries = self.entries()
        first_report, second_report = threading.Event(), threading.Event()

        class Diagnostics(io.StringIO):
            def flush(self):
                super().flush()
                if self.getvalue().count("\n") >= 2:
                    second_report.set()
                elif self.getvalue():
                    first_report.set()

        def run(workspace, *, stopped):
            if workspace.root == self.first.root:
                raise supervisor.SelectiveStopError("private message") from PermissionError("private path")
            if workspace.root == third.root:
                return second_report.wait(3) and not stopped.is_set()
            if not first_report.wait(3) or stopped.is_set():
                return False
            stop_projects({"second": entries["second"]})
            raise supervisor.SelectiveStopError("private command") from TimeoutError()

        stdout, stderr = io.StringIO(), Diagnostics()
        with patch.object(supervisor, "run", side_effect=run), patch.object(supervisor, "request_stop") as request, \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--root", str(self.catalog.root), "projects", "run", "--all"])
        request.assert_called_once_with(self.second.state / "supervisor.stop", self.second.config["installation_id"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout.getvalue())["starting_projects"], ["first", "second", "third"])
        first, second, final = map(json.loads, stderr.getvalue().splitlines())
        self.assertEqual([first["project"], second["project"]], ["first", "second"])
        self.assertEqual(first["type"], "SelectiveStopError")
        self.assertIn("PermissionError", first["error"])
        self.assertIn("TimeoutError", second["error"])
        self.assertEqual(final["failures"], {"first": first["error"], "second": second["error"]})
        self.assertNotIn("private", stderr.getvalue())

    def test_fatal_supervisor_error_stops_peers_and_reports_their_failures(self):
        self.entries()

        def run(workspace, *, stopped):
            if workspace.root == self.first.root:
                raise OSError("private path")
            if stopped.wait(3):
                raise TimeoutError("private command")
            return True

        with patch.object(supervisor, "run", side_effect=run):
            code, output, error = self.invoke("run", "--all")
        self.assertEqual(code, 1)
        self.assertNotIn("stopped", json.loads(output))
        failures = json.loads(error)["failures"]
        self.assertIn("OSError", failures["first"])
        self.assertIn("TimeoutError", failures["second"])
        self.assertNotIn("private", error)

    def test_group_signal_stops_all_runners_and_restores_handlers(self):
        handlers = {signal.SIGINT: None, signal.SIGTERM: None}
        barrier = threading.Barrier(2)

        def install(signum, handler):
            previous = handlers[signum]
            handlers[signum] = handler
            return previous

        def run(workspace, *, stopped):
            barrier.wait(timeout=3)
            if workspace.root == self.first.root:
                handlers[signal.SIGINT](signal.SIGINT, None)
            return stopped.wait(3)

        with patch.object(signal, "signal", side_effect=install), patch.object(supervisor, "run", side_effect=run), \
                redirect_stdout(io.StringIO()):
            result = run_projects(self.entries())
        self.assertEqual(result, {"ok": True, "stopped": ["first", "second"]})
        self.assertEqual(handlers, {signal.SIGINT: None, signal.SIGTERM: None})

    def cleanup_group(self, process, entries):
        # Independent of the 12 s assertion. Allow a retry, a poll, both waits and the log reader.
        deadline = time.monotonic() + 2 * supervisor.POLL_INTERVAL + 8 + 8 + 2
        failures = {}
        issues = []
        while (code := process.poll()) is None:
            if time.monotonic() >= deadline:
                issues.append("Group process did not exit")
                break
            for name, entry in entries.items():
                # request_stop may wait up to one poll for the startup lock.
                if deadline - time.monotonic() < supervisor.POLL_INTERVAL:
                    break
                try:
                    if not (Path(entry["root"]) / ".studio-workflow/supervisor.stop").exists():
                        stop_projects({name: entry})
                    failures.pop(name, None)
                except (OSError, ValueError) as error:
                    failures[name] = str(error)
            remaining = max(0, deadline - time.monotonic())
            try:
                process.wait(timeout=min(remaining, supervisor.POLL_INTERVAL))
            except subprocess.TimeoutExpired:
                continue
        if code is not None:
            if code != 0:
                issues.append(f"Group exited with code {code}")
            # A dead parent alone does not prove the bridges released their locks.
            try:
                validate_group(entries)
            except (OSError, ValueError) as error:
                issues.append(f"Group shutdown unconfirmed ({error})")
        if issues:
            if failures:
                issues.append(f"Stop requests failed for {failures}")
            try:
                with (self.directory / "group.log").open("rb") as log:
                    size = log.seek(0, io.SEEK_END)
                    log.seek(max(0, size - 4096))
                    tail = log.read(4096).decode(errors="replace")
            except OSError as error:
                tail = f"Group log unavailable ({error})"
            self.fail(f"{'. '.join(issues)}. Retained {self.directory}.\n{tail}")
        self.group_active = False

    def test_cleanup_keeps_late_failure_diagnostics_and_stop_request(self):
        entries = self.entries()
        log = self.directory / "group.log"
        log.write_bytes(b"x" * 5000 + b"shutdown failed")
        process = Mock()
        process.poll.side_effect = [None, None, 1]
        process.wait.side_effect = [subprocess.TimeoutExpired("group", 0.5), 1]
        self.group_active = True
        try:
            with self.assertRaisesRegex(AssertionError, "Group exited with code 1") as failure:
                self.cleanup_group(process, entries)
            self.assertTrue(self.group_active)
            self.assertIn("shutdown failed", str(failure.exception))
            self.assertNotIn("x" * 4097, str(failure.exception))
            self.assertTrue(log.exists())
            self.assertTrue((self.first.state / "supervisor.stop").exists())
        finally:
            self.group_active = False  # Only a mock process was involved.

    def test_cleanup_keeps_directory_if_bridge_lock_is_still_held(self):
        entries = self.entries()
        (self.first.state / "bridge.lock").touch()
        process = Mock()
        process.poll.return_value = 0
        self.group_active = True
        try:
            with patch("studioworkflow.projects.lock_file", side_effect=BlockingIOError), \
                    self.assertRaisesRegex(AssertionError, "Group shutdown unconfirmed"):
                self.cleanup_group(process, entries)
            self.assertTrue(self.group_active)
        finally:
            self.group_active = False

    def test_cleanup_bounds_last_wait_without_killing_an_unconfirmed_group(self):
        entries = self.entries()
        process = Mock()
        process.poll.return_value = None
        process.wait.side_effect = subprocess.TimeoutExpired("group", 0.25)
        self.group_active = True
        try:
            with patch.object(sys.modules[__name__], "time") as clock, patch.object(supervisor, "request_stop") as stop:
                clock.monotonic.side_effect = [0, 18.75, 18.75, 18.75, 19]
                with self.assertRaisesRegex(AssertionError, "Group process did not exit"):
                    self.cleanup_group(process, entries)
            self.assertTrue(self.group_active)
            process.wait.assert_called_once_with(timeout=0.25)
            stop.assert_not_called()
            process.terminate.assert_not_called()
            process.kill.assert_not_called()
        finally:
            self.group_active = False

    def test_real_group_services_start_together_and_stop_independently(self):
        third = self.workspace("third", 3)
        self.catalog.add("third", third.root)
        workspaces = (self.first, self.second, third)
        reservations = []
        try:
            for workspace in workspaces:
                reservation = socket.socket()
                reservations.append(reservation)
                reservation.bind(("127.0.0.1", 0))
                workspace.config["port"] = reservation.getsockname()[1]
                atomic_write(workspace.root / "studio-workflow.json", json.dumps(workspace.config))
            entries = self.entries()
        finally:
            for reservation in reservations:
                reservation.close()
        client = build_opener(ProxyHandler({}))

        def healthy(workspace):
            request = Request(f"http://127.0.0.1:{workspace.config['port']}/health",
                              headers={"X-Studio-Workflow-Key": workspace.key})
            try:
                with client.open(request, timeout=0.3) as response:
                    return json.load(response).get("ok") is True
            except (URLError, HTTPException, OSError, ValueError):  # it can stop in the middle of an answer
                return False

        def still_serving(workspace):  # a service that stopped does not come back, and a busy computer answers late
            deadline = time.monotonic() + 30
            while not healthy(workspace):
                self.assertLess(time.monotonic(), deadline, "Another service stopped too")
                time.sleep(0.03)

        command = [sys.executable, "-m", "studioworkflow", "--root", str(self.catalog.root),
                   "projects", "run", "first", "second", "third"]
        # Popen.__exit__ waits without a timeout, even after a failed assertion.
        with (self.directory / "group.log").open("wb") as log:
            process = subprocess.Popen(command, cwd=self.directory, env=module_environment(),
                                       stdout=log, stderr=subprocess.STDOUT)
            self.group_active = True
            self.addCleanup(self.cleanup_group, process, entries)
            deadline = time.monotonic() + 60  # ends as soon as all three answer; macOS runners took over 10 s
            while not all(healthy(workspace) for workspace in workspaces):
                self.assertIsNone(process.poll(), "Group exited before services were ready")
                self.assertLess(time.monotonic(), deadline, "Group services did not become reachable")
                time.sleep(0.03)
            stop_projects({"second": entries["second"]})
            deadline = time.monotonic() + 30
            while healthy(self.second):
                self.assertLess(time.monotonic(), deadline, "Selected service did not stop")
                time.sleep(0.03)
            self.assertIsNone(process.poll())
            still_serving(self.first)
            still_serving(third)
            stop_projects({name: entries[name] for name in ("first", "third")})
            process.wait(timeout=30)
            for workspace in workspaces:
                self.assertFalse(healthy(workspace))

    def test_cli_json_and_explicit_selection_errors(self):
        self.assertEqual(self.invoke("add", "first", str(self.first.root))[0], 0)
        code, output, error = self.invoke("list", "--limit", "1")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["projects"][0]["name"], "first")
        code, output, error = self.invoke("run")
        self.assertEqual((code, output), (1, ""))
        self.assertIn("Select project names", json.loads(error)["error"])
        self.first.database.unlink()
        code, output, error = self.invoke("status", "--all")
        self.assertEqual((code, error), (1, ""))
        self.assertFalse(json.loads(output)["ok"])

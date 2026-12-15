from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

from studioworkflow.__main__ import main
from studioworkflow.bridge import Workspace, atomic_write, make_server
from studioworkflow.installation import module_environment
from studioworkflow.projects import Projects, project_status, run_projects, stop_projects, validate_group


class ProjectsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()
        self.catalog = Projects(self.directory / "collection")
        self.first = self.workspace("first", 1)
        self.second = self.workspace("second", 2)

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
        with self.assertRaisesRegex(ValueError, "another installation"):
            stop_projects(entries)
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
        result = stop_projects(self.catalog.select(["second"]))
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
            except (URLError, OSError, ValueError):
                return False

        command = [sys.executable, "-m", "studioworkflow", "--root", str(self.catalog.root),
                   "projects", "run", "first", "second", "third"]
        with subprocess.Popen(command, cwd=self.directory, env=module_environment(),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            try:
                deadline = time.monotonic() + 60  # ends as soon as all three answer; macOS runners took over 10 s
                while not all(healthy(workspace) for workspace in workspaces):
                    self.assertIsNone(process.poll(), "Group exited before services were ready")
                    self.assertLess(time.monotonic(), deadline, "Group services did not become reachable")
                    time.sleep(0.03)
                stop_projects({"second": entries["second"]})
                deadline = time.monotonic() + 5
                while healthy(self.second):
                    self.assertLess(time.monotonic(), deadline, "Selected service did not stop")
                    time.sleep(0.03)
                self.assertIsNone(process.poll())
                self.assertTrue(healthy(self.first))
                self.assertTrue(healthy(third))
                stop_projects({name: entries[name] for name in ("first", "third")})
                output, error = process.communicate(timeout=12)
                self.assertEqual(process.returncode, 0, output + error)
                for workspace in workspaces:
                    self.assertFalse(healthy(workspace))
            finally:
                if process.poll() is None:
                    stop_projects(entries)
                    try:
                        process.wait(timeout=12)
                    except subprocess.TimeoutExpired:
                        process.terminate()
                        process.wait(timeout=12)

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

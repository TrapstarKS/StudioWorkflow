import base64
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from studioworkflow import packages
from studioworkflow.bridge import Workspace, atomic_write
from studioworkflow.config import validate_config

PACKAGE = {"root": "ReplicatedStorage/Shared", "id": "555"}
MODEL = b"<roblox!" + bytes(range(256)) * 4


class PackageTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        key = self.root / "api_key.txt"
        key.write_text("secret-key\n")
        key.chmod(0o600)
        (self.root / "studio-workflow.json").write_text(json.dumps({
            "version": 1, "installation_id": "0123456789abcdef", "minimum_observer_protocol": 1, "port": 8647,
            "places": {"lobby": {"place_id": 1}, "arena": {"place_id": 2}},
            "package_owner": "lobby", "package_api_key_file": str(key)}))
        self.workspace = Workspace(self.root)
        self.path = "ReplicatedStorage/Shared/Colors.luau"

    def record(self, source="return 1\n", package=PACKAGE, path=None):
        metadata = {"instance_id": "identity-1"}
        if package:
            metadata["package"] = package
        return {"path": path or self.path, "source": source, "instance_path": "ReplicatedStorage.Shared.Colors",
                "metadata": metadata, "sync_status": "Bridge"}

    def post(self, route, place=1, **kwargs):
        return self.workspace.receive(route, {"place_id": place, "session": f"s{place}", "mode": "Edit", **kwargs})

    def snapshot(self, records, place=1):
        self.post("/snapshot/start", place, count=len(records))
        self.post("/snapshot/batch", place, scripts=records)
        self.post("/snapshot/finish", place)

    def plugin_exports(self, data=MODEL, chunks=2, error=None, base_version=3):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            exports = self.post("/heartbeat", package_exports=True)["package_exports"]
            if exports:
                break
            time.sleep(0.05)
        else:
            self.fail("No package export was delivered")
        request = exports[0]
        if error:
            self.post("/package/chunk", id=request["id"], error=error)
            return request
        text = base64.b64encode(data).decode()
        size = -(-len(text) // chunks)
        for position in range(1, chunks + 1):
            self.post("/package/chunk", id=request["id"], position=position, total=chunks, base_version=base_version,
                      text=text[(position - 1) * size:position * size])
        return request

    def publish_with_plugin(self, wait=5, **kwargs):
        outcome = {}

        def run():
            try:
                outcome["result"] = packages.publish(self.workspace, "lobby", "Shared", confirm=True, wait=wait)
            except Exception as error:
                outcome["error"] = error

        thread = threading.Thread(target=run)
        thread.start()
        try:
            self.plugin_exports(**kwargs)
        except ValueError as error:
            outcome["plugin_error"] = error
        thread.join(10)
        return outcome

    def test_owner_must_be_a_configured_place(self):
        config = json.loads((self.root / "studio-workflow.json").read_text())
        with self.assertRaisesRegex(ValueError, "package_owner"):
            validate_config({**config, "package_owner": "trade"})

    def test_packaged_script_is_read_only_outside_the_owner(self):
        self.snapshot([self.record()], place=2)
        atomic_write(self.workspace.work_file("arena", self.path), "return 2\n")
        with self.assertRaisesRegex(ValueError, "edit it in place 'lobby'"):
            self.workspace.queue_apply("arena", self.path)
        self.workspace.auto_sync(now=time.time() + 10)
        with self.workspace.connect() as connection:
            row = connection.execute("SELECT state,detail FROM autosync WHERE place='arena'").fetchone()
        self.assertEqual(row["state"], "blocked")
        self.assertIn("lobby", row["detail"])

    def test_owner_and_unpackaged_scripts_stay_editable(self):
        self.snapshot([self.record()])
        self.snapshot([self.record(package=None, path="ServerScriptService/Arena.luau")], place=2)
        atomic_write(self.workspace.work_file("lobby", self.path), "return 2\n")
        atomic_write(self.workspace.work_file("arena", "ServerScriptService/Arena.luau"), "return 3\n")
        self.assertEqual(self.workspace.queue_apply("lobby", self.path)["state"], "queued")
        self.assertEqual(self.workspace.queue_apply("arena", "ServerScriptService/Arena.luau")["state"], "queued")

    def test_search_across_places_skips_duplicate_package_copies(self):
        self.snapshot([self.record("return 'needle'\n")])
        self.snapshot([self.record("return 'needle'\n")], place=2)
        for observed in (False, True):
            places = [item["place"] for item in self.workspace.query("needle", None, 10, observed=observed)["results"]]
            self.assertEqual(places, ["lobby"])
        self.assertEqual(len(self.workspace.query("needle", "arena", 10)["results"]), 1)

    def test_list_groups_scripts_by_package(self):
        self.snapshot([self.record(), self.record(path="ReplicatedStorage/Shared/Sizes.luau"),
                       self.record(package=None, path="ServerScriptService/Main.server.luau")])
        listing = packages.list_packages(self.workspace, "lobby")["packages"]
        self.assertEqual(listing, [{"package_id": "555", "root": "ReplicatedStorage/Shared", "scripts": 2,
                                    "last_published_revision": None}])

    def test_dry_run_reports_scope_without_exporting(self):
        self.snapshot([self.record()])
        result = packages.publish(self.workspace, "lobby", "555")
        self.assertEqual(result["state"], "dry_run")
        self.assertIn("--confirm", result["next"])
        with self.workspace.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM package_exports").fetchone()[0], 0)

    def test_publish_from_non_owner_or_with_unsent_edits_is_refused(self):
        self.snapshot([self.record()])
        self.snapshot([self.record()], place=2)
        with self.assertRaisesRegex(ValueError, "owner place"):
            packages.publish(self.workspace, "arena", "555")
        atomic_write(self.workspace.work_file("lobby", self.path), "return 'unsent'\n")
        with self.assertRaisesRegex(ValueError, "not reached Studio"):
            packages.publish(self.workspace, "lobby", "555")

    def test_script_less_package_is_publishable_by_id_only(self):
        self.snapshot([self.record()])
        result = packages.publish(self.workspace, "lobby", "999")
        self.assertEqual((result["package_id"], result["scripts"], result["state"]), ("999", 0, "dry_run"))
        with self.assertRaisesRegex(ValueError, "Unknown or ambiguous"):
            packages.publish(self.workspace, "lobby", "Models")

    def test_export_upload_record_and_diff(self):
        self.snapshot([self.record()])
        with mock.patch.object(packages, "upload", return_value=7) as upload, \
                mock.patch.object(packages, "latest_version", return_value=3):
            outcome = self.publish_with_plugin()
        self.assertNotIn("error", outcome)
        self.assertEqual(outcome["result"]["state"], "published")
        self.assertEqual(outcome["result"]["revision"], 7)
        self.assertEqual(upload.call_args.args, ("secret-key", "555", MODEL))
        stored = list((self.root / ".studio-workflow/packages/555").glob("*.rbxm"))
        self.assertEqual([path.read_bytes() for path in stored], [MODEL])

        with mock.patch.object(packages, "upload") as upload:
            outcome = self.publish_with_plugin()
        self.assertEqual(outcome["result"]["state"], "unchanged")
        upload.assert_not_called()

        self.post("/changes", scripts=[self.record("return 2\n")])
        result = packages.publish(self.workspace, "lobby", "555")
        self.assertEqual((result["changed"], result["previous_revision"]), ([self.path], 7))

    def test_publish_refuses_a_newer_version_published_elsewhere(self):
        self.snapshot([self.record()])
        with mock.patch.object(packages, "upload") as upload, mock.patch.object(packages, "latest_version", return_value=5):
            outcome = self.publish_with_plugin(base_version=3)
        self.assertRegex(str(outcome["error"]), "version 5.*based on version 3")
        upload.assert_not_called()

    def test_own_previous_publish_is_not_a_conflict(self):
        self.snapshot([self.record()])
        with mock.patch.object(packages, "upload", return_value=4), mock.patch.object(packages, "latest_version", return_value=3):
            self.assertEqual(self.publish_with_plugin(base_version=3)["result"]["revision"], 4)
        self.post("/changes", scripts=[self.record("return 2\n")])
        atomic_write(self.workspace.work_file("lobby", self.path), "return 2\n")
        with mock.patch.object(packages, "upload", return_value=5) as upload, \
                mock.patch.object(packages, "latest_version", return_value=4):
            outcome = self.publish_with_plugin(data=MODEL + b"changed", base_version=3)
        self.assertEqual(outcome["result"]["revision"], 5)
        upload.assert_called_once()

    def test_missing_base_version_is_refused(self):
        self.snapshot([self.record()])
        with mock.patch.object(packages, "upload") as upload, mock.patch.object(packages, "latest_version", return_value=3):
            outcome = self.publish_with_plugin(base_version=None)
        self.assertRegex(str(outcome["error"]), "update the plugin")
        upload.assert_not_called()

    def test_locked_database_after_upload_still_records_the_revision(self):
        self.snapshot([self.record()])
        real_connect = self.workspace.connect
        failures = {"left": 2}

        def flaky_connect(**options):
            if failures["left"] and threading.current_thread() is not threading.main_thread():
                stack = "".join(__import__("traceback").format_stack())
                if "record_publish" in stack:
                    failures["left"] -= 1
                    raise packages.sqlite3.OperationalError("database is locked")
            return real_connect(**options)

        with mock.patch.object(packages, "upload", return_value=9), \
                mock.patch.object(packages, "latest_version", return_value=3), \
                mock.patch.object(packages.time, "sleep"), \
                mock.patch.object(self.workspace, "connect", side_effect=flaky_connect):
            outcome = self.publish_with_plugin()
        self.assertEqual(outcome["result"]["revision"], 9)
        self.assertEqual(failures["left"], 0)
        with self.workspace.connect() as connection:
            self.assertEqual(connection.execute("SELECT revision FROM package_publishes").fetchone()[0], 9)

    def enable_offline(self):
        config = json.loads((self.root / "studio-workflow.json").read_text())
        config["package_mode"] = "offline"
        (self.root / "studio-workflow.json").write_text(json.dumps(config))
        self.workspace = Workspace(self.root)

    def test_offline_mode_keeps_packaged_scripts_out_of_studio(self):
        self.enable_offline()
        self.snapshot([self.record()])
        atomic_write(self.workspace.work_file("lobby", self.path), "return 2\n")
        with self.assertRaisesRegex(ValueError, "package-publish --offline"):
            self.workspace.queue_apply("lobby", self.path)
        self.workspace.auto_sync(now=time.time() + 10)
        with self.workspace.connect() as connection:
            row = connection.execute("SELECT state FROM autosync WHERE place='lobby' AND path=?", (self.path,)).fetchone()
            self.assertEqual(connection.execute("SELECT count(*) FROM operations").fetchone()[0], 0)
        self.assertEqual(row["state"], "package")

    def test_offline_publish_needs_a_current_cached_base(self):
        self.enable_offline()
        self.snapshot([self.record()])
        with self.assertRaisesRegex(ValueError, "package-refresh"):
            packages.publish_offline(self.workspace, "lobby", "555")
        packages.store_cache(self.workspace, "555", 4, MODEL)
        with mock.patch.object(packages, "latest_version", return_value=5):
            with self.assertRaisesRegex(ValueError, "version 5 but the cached base is version 4"):
                packages.publish_offline(self.workspace, "lobby", "555")

    def test_offline_publish_uploads_the_rebuilt_package_and_moves_the_base(self):
        self.enable_offline()
        self.snapshot([self.record()])
        packages.store_cache(self.workspace, "555", 4, MODEL)
        atomic_write(self.workspace.work_file("lobby", self.path), "return 2\n")

        def fake_apply(workspace, rbxm, package, sources, output=None):
            self.assertEqual(sources, {self.path: "return 2\n"})
            if output:
                Path(output).write_bytes(MODEL + b"edited")
            return {"changed": [self.path], "ambiguous": [], "missing": [], "matched": 0}

        with mock.patch.object(packages, "apply_sources", side_effect=fake_apply), \
                mock.patch.object(packages, "latest_version", return_value=4), \
                mock.patch.object(packages, "upload", return_value=5) as upload:
            dry = packages.publish_offline(self.workspace, "lobby", "555")
            upload.assert_not_called()
            result = packages.publish_offline(self.workspace, "lobby", "555", confirm=True)
        self.assertEqual((dry["state"], dry["changed"]), ("dry_run", [self.path]))
        self.assertEqual((result["state"], result["revision"]), ("published", 5))
        self.assertEqual(upload.call_args.args, ("secret-key", "555", MODEL + b"edited"))
        cache = packages.cached_package(self.workspace, "555")
        self.assertEqual((cache["revision"], Path(cache["file"]).read_bytes()), (5, MODEL + b"edited"))

    def test_refresh_caches_the_published_version_and_rejects_old_plugins(self):
        self.snapshot([self.record()])
        outcome = {}

        def run():
            with mock.patch.object(packages, "latest_version", return_value=8):
                try:
                    outcome["result"] = packages.refresh(self.workspace, "lobby", "555", wait=5)
                except Exception as error:
                    outcome["error"] = error

        thread = threading.Thread(target=run)
        thread.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            exports = self.post("/heartbeat", package_exports=True)["package_exports"]
            if exports:
                break
            time.sleep(0.05)
        self.assertEqual(exports[0]["source"], "published")
        text = base64.b64encode(MODEL).decode()
        self.post("/package/chunk", id=exports[0]["id"], position=1, total=1, source="published", text=text)
        thread.join(10)
        self.assertEqual(outcome["result"]["revision"], 8)
        self.assertEqual(Path(packages.cached_package(self.workspace, "555")["file"]).read_bytes(), MODEL)

        thread = threading.Thread(target=run)
        thread.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            exports = self.post("/heartbeat", package_exports=True)["package_exports"]
            if exports:
                break
            time.sleep(0.05)
        self.post("/package/chunk", id=exports[0]["id"], position=1, total=1, text=text)
        thread.join(10)
        self.assertRegex(str(outcome["error"]), "plugin is outdated")

    def test_an_export_that_nobody_waits_for_is_not_left_for_studio(self):
        self.snapshot([self.record()])
        for calls, said in ((None, "did not export"), (mock.Mock(gave_up=lambda: True), "Cancelled. Nothing was sent")):
            with self.subTest(said=said), mock.patch.object(packages, "upload") as upload, \
                    self.assertRaisesRegex((ValueError, RuntimeError), said):
                packages.publish(self.workspace, "lobby", "555", confirm=True, wait=0, calls=calls)
            upload.assert_not_called()
        self.assertEqual(self.post("/heartbeat", package_exports=True)["package_exports"], [])

    def test_plugin_failure_and_bad_payloads_do_not_upload(self):
        self.snapshot([self.record()])
        with mock.patch.object(packages, "upload") as upload:
            outcome = self.publish_with_plugin(error="Nested packages are not supported")
        self.assertRegex(str(outcome["error"]), "Nested packages")
        upload.assert_not_called()

        with mock.patch.object(packages, "upload") as upload:
            outcome = self.publish_with_plugin(data=b"not a model", chunks=1, wait=1)
        self.assertRegex(str(outcome["plugin_error"]), "binary Roblox model")
        self.assertIn("error", outcome)
        upload.assert_not_called()

    @unittest.skipIf(os.name == "nt", "POSIX key-file permissions")
    def test_key_file_must_be_private(self):
        key = Path(self.workspace.config["package_api_key_file"])
        key.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "chmod 600"):
            packages.read_key(self.workspace)

    def test_upload_builds_multipart_request_and_waits_for_revision(self):
        responses = [{"operationId": "op-1", "done": False},
                     {"operationId": "op-1", "done": True, "response": {"revisionId": "12"}}]
        requests = []

        def fake_call(request, **_):
            requests.append(request)
            return responses[len(requests) - 1]

        with mock.patch.object(packages, "call", side_effect=fake_call), mock.patch.object(packages.time, "sleep"):
            self.assertEqual(packages.upload("secret-key", "555", MODEL), 12)
        patch, poll = requests
        self.assertEqual((patch.get_method(), patch.full_url), ("PATCH", packages.ASSETS_API + "/assets/555"))
        self.assertIn(MODEL, patch.data)
        self.assertIn(b'"assetId": "555"', patch.data)
        self.assertEqual(poll.full_url, packages.ASSETS_API + "/operations/op-1")
        self.assertEqual(patch.get_header("X-api-key"), "secret-key")

    def followed(self, *answers):
        """What an upload says when Roblox took it as op-1 and then gave these answers."""
        clock = iter(range(0, 1000, 40))
        with mock.patch.object(packages, "call", side_effect=[{"operationId": "op-1", "done": False}, *answers]) as call, \
                mock.patch.object(packages, "time", mock.Mock(monotonic=lambda: next(clock))), \
                self.assertRaises(RuntimeError) as failed:
            packages.upload("secret-key", "555", MODEL)
        self.assertEqual(sum(one.args[0].get_method() == "PATCH" for one in call.call_args_list), 1)
        return failed.exception

    def test_a_version_that_was_taken_is_never_called_a_failure(self):
        for answers in ([packages.CloudError(502)], [ValueError("not JSON")], [[]], [{"done": True}],
                        [{"done": True, "response": {}}], [{"done": True, "response": {"revisionId": "soon"}}],
                        [{"done": False}] * 4):
            with self.subTest(answers=answers):
                error = self.followed(*answers)
                self.assertIsInstance(error, packages.LostWrite)
                self.assertRegex(str(error), "operation op-1.*may be live")
                self.assertEqual(error.details["code"], "delivery_unknown")
        self.assertNotIsInstance(self.followed({"done": True, "error": {"message": "bad file"}}), packages.LostWrite)
        with mock.patch.object(packages, "call", return_value={}), self.assertRaisesRegex(packages.LostWrite, "without an ID"):
            packages.upload("secret-key", "555", MODEL)

    def test_a_version_of_our_own_is_not_blamed_on_somebody_else(self):
        self.snapshot([self.record()])
        with mock.patch.object(packages, "upload", side_effect=packages.LostWrite("503", packages.VERSION_LOST)), \
                mock.patch.object(packages, "latest_version", return_value=3):
            self.assertIn("may be live", str(self.publish_with_plugin(base_version=3)["error"]))
        with mock.patch.object(packages, "upload") as upload, mock.patch.object(packages, "latest_version", return_value=4):
            error = str(self.publish_with_plugin(base_version=3)["error"])
        upload.assert_not_called()
        self.assertIn("a publish from here", error)

    def test_a_package_that_is_live_is_told_when_its_copy_cannot_be_kept(self):
        model = self.root / "Thing.rbxm"
        model.write_bytes(MODEL)
        with mock.patch.object(packages, "submit", return_value={"assetId": "999", "revisionId": "1"}), \
                mock.patch.object(packages, "store_cache", side_effect=packages.sqlite3.OperationalError("database is locked")):
            result = packages.create(self.workspace, model, "Thing", group="77", confirm=True)
        self.assertEqual((result["state"], result["package_id"]), ("created", "999"))
        self.assertIn("database is locked", result["cache_error"])

    def test_create_posts_a_model_for_the_group_and_caches_the_first_version(self):
        model = self.root / "Thing.rbxm"
        model.write_bytes(MODEL)
        dry = packages.create(self.workspace, model, "Thing", group="77")
        self.assertEqual(dry["state"], "dry_run")
        responses = [{"path": "operations/op-2", "done": False},
                     {"done": True, "response": {"assetId": "999", "revisionId": "1"}}]
        requests = []

        def fake_call(request, **_):
            requests.append(request)
            return responses[len(requests) - 1]

        with mock.patch.object(packages, "call", side_effect=fake_call), mock.patch.object(packages.time, "sleep"):
            result = packages.create(self.workspace, model, "Thing", group="77", confirm=True)
        self.assertEqual((result["state"], result["package_id"], result["revision"]), ("created", "999", 1))
        post, poll = requests
        self.assertEqual((post.get_method(), post.full_url), ("POST", packages.ASSETS_API + "/assets"))
        self.assertIn(b'"assetType": "Model"', post.data)
        self.assertIn(b'"groupId": "77"', post.data)
        self.assertEqual(poll.full_url, packages.ASSETS_API + "/operations/op-2")
        self.assertEqual(packages.cached_package(self.workspace, "999")["revision"], 1)

    def test_create_rejects_bad_files_and_ambiguous_creators(self):
        text = self.root / "Thing.luau"
        text.write_text("return {}")
        with self.assertRaisesRegex(ValueError, ".rbxm"):
            packages.create(self.workspace, text, "Thing", group="77")
        model = self.root / "Thing.rbxm"
        model.write_bytes(MODEL)
        with self.assertRaisesRegex(ValueError, "exactly one"):
            packages.create(self.workspace, model, "Thing")


if __name__ == "__main__":
    unittest.main()

"""A reopened place sends hashes first and only the sources the bridge never saw. No Studio."""

import json
import unittest

import test_sw160_bridge as fixtures
from studioworkflow import bridge
from studioworkflow.bridge import digest


class Manifest(fixtures.PluginCase):
    def setUp(self):
        super().setUp()
        self.sources = {f"ReplicatedStorage/Module{index}.luau": f"return {index}\n" for index in range(4)}

    def script(self, path):
        record = self.record(self.sources[path], path=path)
        record["metadata"] = {"instance_id": f"{self.session}:{path}"}
        return record

    def entry(self, path):
        record = self.script(path)
        return dict(record, sha256=digest(record.pop("source")))

    def start(self, capabilities=("manifest",)):
        self.identifier = str(next(self.requests))
        return self.post("/snapshot/start", count=len(self.sources), snapshot_id=self.identifier,
                         capabilities=list(capabilities))

    def manifest(self, entries=None, **fields):
        entries = list(map(self.entry, self.sources)) if entries is None else entries
        return self.post("/snapshot/manifest", snapshot_id=self.identifier, entries=entries, **fields)["missing"]

    def send(self, *paths):
        self.post("/snapshot/batch", snapshot_id=self.identifier, scripts=list(map(self.script, paths)))

    def finish(self):
        return self.post("/snapshot/finish", snapshot_id=self.identifier)

    def reopen(self, session="plugin-b"):
        self.post("/disconnect")
        self.session = session

    def first(self):
        self.start()
        self.send(*self.manifest())
        self.finish()

    def observed(self):
        with self.ws.connect() as connection:
            return {row["path"]: (row["source"], row["hash"], json.loads(row["metadata"])["instance_id"])
                    for row in connection.execute("SELECT * FROM scripts WHERE place='main'")}

    def expected(self):
        return {path: (source, digest(source), f"{self.session}:{path}") for path, source in self.sources.items()}

    def test_the_first_time_everything_is_missing(self):
        self.assertEqual(self.start()["capabilities"], ["manifest"])
        self.assertEqual(self.manifest(), list(self.sources))
        self.send(*self.sources)
        self.assertEqual(self.finish()["scripts"], 4)
        self.assertEqual(self.observed(), self.expected())

    def test_reopening_asks_only_for_what_changed(self):
        self.first()
        self.reopen()
        paths = list(self.sources)
        self.sources[paths[1]] = "return 'changed in Studio'\n"
        self.sources["ReplicatedStorage/Renamed.luau"] = self.sources.pop(paths[2])
        self.start()
        self.assertEqual(self.manifest(), [paths[1]])
        self.send(paths[1])
        self.finish()
        self.assertEqual(self.observed(), self.expected())
        for path, source in self.sources.items():
            self.assertEqual(bridge.read_text(self.ws.work_file("main", path)), source)

    def test_a_missing_source_never_activates_the_snapshot(self):
        self.first()
        self.reopen()
        path = next(iter(self.sources))
        self.sources[path] = "return 'never sent'\n"
        self.start()
        self.assertEqual(self.manifest(), [path])
        with self.assertRaisesRegex(ValueError, "Incomplete snapshot"):
            self.finish()
        self.assertFalse(self.ws.status("main")["main"]["state"] == "ready")
        self.assertEqual(self.observed()[path][0], "return 0\n")
        self.send(path)
        self.finish()
        self.assertEqual(self.observed(), self.expected())

    def test_a_manifest_that_leaves_a_script_out_is_incomplete(self):
        self.start()
        self.manifest(list(map(self.entry, self.sources))[:3])
        with self.assertRaisesRegex(ValueError, "3 / 4"):
            self.finish()

    def test_a_local_edit_survives_and_a_studio_edit_conflicts_as_before(self):
        self.first()
        kept, changed = list(self.sources)[:2]
        for path in (kept, changed):
            bridge.atomic_write(self.ws.work_file("main", path), "return 'local'\n")
        self.reopen()
        self.sources[changed] = "return 'studio'\n"
        self.start()
        self.send(*self.manifest())
        self.finish()
        for path in (kept, changed):
            self.assertEqual(bridge.read_text(self.ws.work_file("main", path)), "return 'local'\n")
        self.assertEqual(self.ws.queue_apply("main", kept)["state"], "queued")
        with self.assertRaises(bridge.ApplyConflict):
            self.ws.queue_apply("main", changed)

    def test_the_agreement_and_every_entry_are_checked(self):
        self.start(capabilities=())
        with self.assertRaisesRegex(ValueError, "negotiated"):
            self.manifest()
        self.start()
        entry = self.entry(next(iter(self.sources)))
        for entries in ({}, [1], [dict(entry, sha256="AB" * 32)], [dict(entry, sha256=None)], [dict(entry, source="return 1\n")],
                        [dict(entry, path="../escape.luau")]):
            with self.subTest(entries=str(entries)[-60:]), self.assertRaises(ValueError):
                self.manifest(entries)
        with self.assertRaisesRegex(ValueError, "Stale snapshot"):
            self.post("/snapshot/manifest", snapshot_id="another", entries=[entry])
        with self.assertRaisesRegex(ValueError, "Edit mode"):
            self.manifest([entry], mode="Play")

    def test_a_lost_answer_is_repeated(self):
        self.first()
        self.start()
        entries = list(map(self.entry, self.sources))
        request = dict(snapshot_id=self.identifier, entries=entries, request_id="manifest")
        self.assertEqual(self.post("/snapshot/manifest", **request), self.post("/snapshot/manifest", **request))
        self.finish()
        self.assertEqual(self.manifest(), [])
        self.assertEqual(self.observed(), self.expected())

    def test_an_old_plugin_still_sends_everything(self):
        self.first()
        self.reopen()
        self.assertNotIn("capabilities", self.start(capabilities=()))
        self.send(*self.sources)
        self.finish()
        self.assertEqual(self.observed(), self.expected())


if __name__ == "__main__":
    unittest.main()

"""Incremental maintenance and chunk assembly against a disposable SQLite workspace."""

import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
from unittest.mock import patch

from test_bridge_performance import WorkspaceCase
import studioworkflow.bridge as bridge


def record_size(record):
    return len(json.dumps(record, ensure_ascii=False).encode("utf-8"))


@contextmanager
def returned_text(workspace):
    """Observe TEXT values crossing from SQLite into Python, independent of query shape."""
    values = []
    connect = workspace.connect

    def decode(data):
        value = data.decode()
        values.append(value)
        return value

    @contextmanager
    def instrumented(**kwargs):
        with connect(**kwargs) as connection:
            previous = connection.text_factory
            connection.text_factory = decode
            try:
                yield connection
            finally:
                connection.text_factory = previous

    with patch.object(workspace, "connect", instrumented):
        yield values


class IncrementalSyncTest(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.workspace.config.update(auto_sync=True, sync_debounce_seconds=1.5)

    def test_idle_and_sparse_scans_do_not_fetch_unrelated_bases(self):
        self.snapshot()
        with self.workspace.connect() as connection:
            connection.executemany("INSERT INTO file_bases VALUES('main',?,'')",
                                   ((f"Unrelated/{i}.luau",) for i in range(1200)))
        self.local("edição")
        now = time.time()
        with returned_text(self.workspace) as values:
            self.assertIsNone(self.workspace.auto_sync(now, only=set()))
            self.assertNotIn(self.path, values)
            self.assertEqual(self.workspace.auto_sync(now, only={("main", self.path)}), now + 1.5)
            self.assertEqual(self.workspace.auto_sync(now + 1, only=set()), now + 1.5)
        self.assertFalse(any(value.startswith("Unrelated/") for value in values))

    def test_full_reconciliation_reads_content_despite_matching_fingerprint(self):
        self.snapshot()
        self.local("edição")
        path = self.workspace.work_file("main", self.path)
        info = path.stat()
        fingerprints = {str(path): (info.st_mtime_ns, info.st_size)}
        changed = self.workspace.archive_local_changes(fingerprints)
        self.assertEqual(changed, set())
        now = time.time()
        self.assertIsNone(self.workspace.auto_sync(now, only=changed))
        self.assertEqual(self.workspace.auto_sync(now), now + 1.5)

    def test_large_selection_keeps_pairs_order_and_batch_boundaries(self):
        other = "Elsewhere/Example.luau"
        records = [self.record(), self.record(path=other)]
        self.snapshot(records)
        self.snapshot(records, place=2)
        wanted = [("main", other), ("hub", self.path)]
        missing = [("hub", f"Missing/{i}.luau") for i in range(1200)]
        with (patch.object(self.workspace, "work_file", wraps=self.workspace.work_file) as work_file,
              patch.object(bridge.time, "sleep") as pause):
            self.workspace.auto_sync(only=iter(wanted + missing + wanted))
        self.assertEqual([call.args for call in work_file.call_args_list], sorted(wanted))
        self.assertEqual(pause.call_count, 1)

    def test_next_write_batch_rechecks_a_removed_base(self):
        other = "A/First.luau"
        self.snapshot([self.record(), self.record(path=other)])
        self.local("edição")

        def remove_base(_):
            with self.workspace.connect() as connection:
                connection.execute("DELETE FROM file_bases WHERE place='main' AND path=?", (self.path,))

        with patch.object(bridge, "MAINTENANCE_BATCH_SIZE", 1), patch.object(bridge.time, "sleep", remove_base):
            self.assertIsNone(self.workspace.auto_sync(only={("main", other), ("main", self.path)}))
        with self.workspace.connect() as connection:
            self.assertIsNone(connection.execute("SELECT 1 FROM autosync").fetchone())

    def test_pending_operations_stay_active_without_autosync_rows(self):
        self.snapshot()
        self.local("edição")
        operation = self.workspace.queue_apply("main", self.path)
        now = time.time()
        for state, observed, expected in (("queued", 0, "pending"), ("delivered", 0, "pending"),
                                          ("uncertain", 0, "blocked"), ("applied", 0, "pending"),
                                          ("applied", 1, None)):
            with self.subTest(state=state, observed=observed):
                with self.workspace.connect() as connection:
                    connection.execute("DELETE FROM autosync")
                    connection.execute("UPDATE operations SET state=?, observed=?", (state, observed))
                self.workspace.auto_sync(now, only=set())
                with self.workspace.connect() as connection:
                    row = connection.execute("SELECT state,operation_id FROM autosync").fetchone()
                self.assertEqual(tuple(row) if row else None, (expected, operation["id"]) if expected else None)

    def test_failed_commit_does_not_hide_the_next_local_save(self):
        self.snapshot()
        fingerprints = {}
        self.workspace.archive_local_changes(fingerprints)
        before = fingerprints.copy()
        self.local("edição para arquivar")
        connect = self.workspace.connect

        @contextmanager
        def failing_commit():
            with connect() as connection:
                yield connection
                if connection.in_transaction:
                    raise sqlite3.OperationalError("commit failed")

        with patch.object(self.workspace, "connect", failing_commit), self.assertRaises(sqlite3.OperationalError):
            self.workspace.archive_local_changes(fingerprints)
        self.assertEqual(fingerprints, before)
        self.assertEqual(self.workspace.archive_local_changes(fingerprints), {("main", self.path)})
        self.assertEqual(self.workspace.archive_local_changes(fingerprints), set())
        with connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM events WHERE kind='local_saved'").fetchone()[0], 1)
            self.assertIsNotNone(connection.execute("SELECT 1 FROM history WHERE source=?", ("edição para arquivar",)).fetchone())

    def test_cache_forgets_removed_bases_and_files_missing_after_stat(self):
        self.snapshot()
        fingerprints = {}
        with patch.object(bridge, "read_text", return_value=None):
            self.workspace.archive_local_changes(fingerprints)
        self.assertEqual(fingerprints, {})
        self.assertEqual(self.workspace.archive_local_changes(fingerprints), {("main", self.path)})
        with self.workspace.connect() as connection:
            connection.execute("DELETE FROM file_bases")
        self.assertEqual(self.workspace.archive_local_changes(fingerprints), set())
        self.assertEqual(fingerprints, {})


class RecordChunkTest(WorkspaceCase):
    def chunk(self, position, text, total=2, endpoint="/changes", transfer="t", **kwargs):
        return self.post("/record/chunk", position=position, text=text, total=total,
                         endpoint=endpoint, transfer=transfer, **kwargs)

    def test_partial_snapshot_reads_no_payload_until_all_positions_arrive(self):
        self.post("/snapshot/start", count=1, snapshot_id="s")
        source = "á🎲漢" * 500
        encoded = json.dumps(self.record(source), ensure_ascii=False)
        pieces = [encoded[i:i + 200] for i in range(0, len(encoded), 200)]

        def send(index):
            return self.chunk(index + 1, pieces[index], len(pieces), "/snapshot/batch", snapshot_id="s")

        with returned_text(self.workspace) as values:
            for received, index in enumerate(reversed(range(1, len(pieces))), 1):
                self.assertEqual(send(index)["received"], received)
            self.assertEqual(send(1)["received"], len(pieces) - 1)
            self.assertFalse(any("🎲" in value for value in values))
            self.assertEqual(send(0)["received"], len(pieces))
            self.assertEqual(sum(value.count("🎲") for value in values), source.count("🎲"))
        file = self.workspace.work_file("main", self.path)
        self.assertFalse(file.exists())
        self.post("/snapshot/finish", snapshot_id="s")
        self.assertEqual(bridge.read_text(file), source)

    def test_change_rolls_back_invalid_tail_and_replays_final_receipt(self):
        self.snapshot()
        source = "café 🎲"
        encoded = json.dumps(self.record(source), ensure_ascii=False)
        self.assertEqual(self.chunk(1, "incomplete")["received"], 1)
        self.assertEqual(self.chunk(1, encoded[:-1])["received"], 1)
        with self.assertRaises(ValueError):
            self.chunk(1, "different", total=3)
        with self.assertRaises(json.JSONDecodeError):
            self.chunk(2, "!")
        with self.workspace.connect() as connection:
            self.assertEqual([r[0] for r in connection.execute("SELECT position FROM chunks")], [1])
            self.assertIsNone(connection.execute("SELECT 1 FROM history WHERE source=?", (source,)).fetchone())
        for _ in range(2):
            result = self.chunk(2, encoded[-1], request_id="last", protocol_version=3)
            self.assertEqual(result["received"], 2)
        self.assertEqual(bridge.read_text(self.workspace.work_file("main", self.path)), source)
        with self.workspace.connect() as connection:
            self.assertIsNone(connection.execute("SELECT 1 FROM chunks").fetchone())
            self.assertIsNone(connection.execute("SELECT 1 FROM staging").fetchone())
            self.assertIsNotNone(connection.execute("SELECT 1 FROM history WHERE source=?", (source,)).fetchone())

    def test_snapshot_and_changes_cannot_share_an_unfinished_transfer(self):
        self.snapshot([self.record("anterior")])
        self.post("/snapshot/start", count=0, snapshot_id="s")
        self.chunk(1, "a", endpoint="/snapshot/batch", snapshot_id="s")
        with self.assertRaisesRegex(ValueError, "Incomplete snapshot"):
            self.post("/snapshot/finish", snapshot_id="s")
        with self.assertRaisesRegex(ValueError, "Snapshot incomplete"):
            self.chunk(1, "b")
        self.assertTrue(self.post("/heartbeat")["snapshot_required"])
        for file in (self.workspace.work_file, self.workspace.source_file):
            self.assertEqual(bridge.read_text(file("main", self.path)), "anterior")
        self.post("/snapshot/start", count=0, snapshot_id="fresh")
        self.assertEqual(self.post("/snapshot/finish", snapshot_id="fresh")["scripts"], 0)
        with self.workspace.connect() as connection:
            self.assertIsNone(connection.execute("SELECT 1 FROM chunks").fetchone())
            self.assertIsNotNone(connection.execute("SELECT 1 FROM history WHERE source='anterior'").fetchone())

    def test_full_staging_count_still_waits_for_last_chunk_in_this_place(self):
        self.post("/snapshot/start", count=1, snapshot_id="s")
        self.post("/snapshot/batch", scripts=[self.record("provisório")], snapshot_id="s")
        encoded = json.dumps(self.record("final"))
        self.chunk(1, encoded[:-1], endpoint="/snapshot/batch", snapshot_id="s")
        self.assertEqual(self.snapshot(place=2)["scripts"], 1)
        with self.assertRaisesRegex(ValueError, "Incomplete snapshot"):
            self.post("/snapshot/finish", snapshot_id="s")
        self.assertFalse(self.workspace.work_file("main", self.path).exists())
        self.chunk(2, encoded[-1], endpoint="/snapshot/batch", snapshot_id="s")
        self.assertEqual(self.post("/snapshot/finish", snapshot_id="s")["scripts"], 1)
        self.assertEqual(bridge.read_text(self.workspace.work_file("main", self.path)), "final")
        self.chunk(1, encoded[:-1])
        self.assertTrue(self.post("/snapshot/finish", snapshot_id="s")["complete"])
        self.assertEqual(self.chunk(2, encoded[-1])["received"], 2)

    def test_epoch_change_discards_partial_snapshot(self):
        self.post("/snapshot/start", count=1, epoch=1, snapshot_id="s")
        self.chunk(1, "a", endpoint="/snapshot/batch", epoch=1, snapshot_id="s")
        self.assertTrue(self.post("/heartbeat", epoch=2, protocol_version=2)["snapshot_required"])
        with self.workspace.connect() as connection:
            self.assertIsNone(connection.execute("SELECT 1 FROM chunks").fetchone())
        with self.assertRaisesRegex(ValueError, "Stale observer epoch"):
            self.chunk(2, "b", endpoint="/snapshot/batch", epoch=1, snapshot_id="s")

    def test_session_epoch_snapshot_and_play_fences(self):
        self.post("/snapshot/start", count=1, epoch=3, snapshot_id="s")
        payload = dict(endpoint="/snapshot/batch", epoch=3, snapshot_id="s")
        self.chunk(1, "a", **payload)
        for invalid in (dict(session="other"), dict(epoch=2), dict(snapshot_id="old")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.chunk(1, "b", **(payload | invalid))
        with self.workspace.connect() as connection:
            self.assertEqual([row[0] for row in connection.execute("SELECT text FROM chunks")], ["a"])
        with self.assertRaisesRegex(ValueError, "Edit mode"):
            self.chunk(1, "b", mode="Play", **payload)
        with self.workspace.connect() as connection:
            self.assertIsNone(connection.execute("SELECT 1 FROM chunks").fetchone())

    def test_utf8_chunk_and_reserialized_record_limits(self):
        self.snapshot()
        with patch.object(bridge, "RECORD_CHUNK_BYTES", 4):
            self.assertEqual(self.chunk(1, "🎲", transfer="boundary")["received"], 1)
            with self.assertRaisesRegex(ValueError, "Invalid chunk"):
                self.chunk(2, "🎲a", transfer="boundary")
        encoded = json.dumps(self.workspace.normalize(self.record("á🎲")), ensure_ascii=False)
        size = len(encoded.encode())
        self.chunk(1, encoded[:-1])
        with patch.object(bridge, "MAX_RECORD_BYTES", size - 1), self.assertRaisesRegex(ValueError, "bridge limit"):
            self.chunk(2, encoded[-1])
        with patch.object(bridge, "MAX_RECORD_BYTES", size):
            self.assertEqual(self.chunk(2, encoded[-1])["received"], 2)

    def test_compact_json_must_still_fit_after_normalization(self):
        self.snapshot([self.record("anterior")])
        record = self.record("café")
        compact = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        before = len(json.dumps(record, ensure_ascii=False).encode())
        self.assertLess(len(compact.encode()), before)
        with patch.object(bridge, "MAX_RECORD_BYTES", before):
            with self.assertRaisesRegex(ValueError, "bridge limit"):
                self.post("/changes", scripts=[record])
            with self.assertRaisesRegex(ValueError, "bridge limit"):
                self.chunk(1, compact, total=1)
        self.assertEqual(bridge.read_text(self.workspace.work_file("main", self.path)), "anterior")

    def observer_boundary(self):
        exact = self.record("café 🎲", "Folder/B.luau")
        over = {**exact, "source": exact["source"] + "!"}
        self.assertNotIn("native_path", exact)
        self.assertEqual(exact["sync_status"], "Bridge")
        self.assertIn("metadata", exact)
        limit = record_size({**exact, "native_path": None})
        self.assertLessEqual(record_size(over), limit)
        self.assertEqual(record_size({**over, "native_path": None}), limit + 1)
        return exact, over, limit

    def inventory(self, paths):
        files = {(folder, path): bridge.read_text(self.root / "studio" / "main" / folder / path)
                 for folder in ("Files", "Source") for path in paths}
        with self.workspace.connect() as connection:
            tables = ("scripts", "history", "events", "file_bases", "file_identities", "operations", "autosync", "leases")
            rows = {table: [tuple(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                    for table in tables}
            rows["sessions"] = [tuple(row) for row in connection.execute(
                "SELECT place,session,epoch,mode,complete,expected,snapshot_id FROM sessions ORDER BY place")]
        return files, rows

    def generation(self):
        """What wakes the plugin. It moves when there is something new to fetch."""
        with self.workspace.connect() as connection:
            return self.workspace.work_generation(connection, "main")

    def test_outbound_observer_vector_fits_exactly_and_one_more_byte_preserves_checkout(self):
        self.path = "A.luau"
        source = "".join(map(chr, (
            0x0022, 0x005C, 0x002F, 0x0008, 0x0009, 0x000A, 0x000C,
            0x000D, 0x0000, 0x001F, 0x007F, 0x00E9, 0x1F3B2,
        )))
        raw = {"path": self.path, "instance_path": "A", "metadata": {"instance_id": "x"},
               "sync_status": "Bridge", "source": source}
        stored = {**raw, "native_path": None}
        # Shared observer vector: 34 bytes of escaped source, 113 of framing and fields.
        self.assertEqual(record_size(raw), 147)
        self.assertEqual(record_size(stored), 168)
        self.assertEqual(record_size({**stored, "source": source + "!"}), 169)
        self.snapshot([{**raw, "source": "initial"}])
        self.workspace.checkout("main", self.path)
        self.local(source + "!")
        before = self.inventory([self.path])
        generation = self.generation()
        with patch.object(bridge, "MAX_RECORD_BYTES", 168):
            with self.assertRaisesRegex(ValueError, "bridge limit.*[Rr]educe the local edit") as error:
                self.workspace.queue_apply("main", self.path)
            self.assertNotIn("Studio", str(error.exception))
            self.assertEqual(self.inventory([self.path]), before)
            self.assertEqual(self.generation(), generation)
            self.local(source)
            with patch.object(bridge.json, "dumps", wraps=json.dumps) as dumps:
                result = self.workspace.queue_apply("main", self.path)
            self.assertEqual(result["state"], "queued")
            self.assertGreater(self.generation(), generation)
            records = [call.args[0] for call in dumps.call_args_list
                       if isinstance(call.args[0], dict) and call.args[0].get("path") == self.path]
            self.assertEqual(records, [stored])

    def test_explicit_source_size_uses_target_metadata_status_and_native_path(self):
        target = {**self.record("initial"), "native_path": "Folder/Origínal.luau", "sync_status": "NotSynced",
                  "metadata": {"instance_id": "target", "label": "café 🎲"}}
        self.snapshot([target])
        candidate = "shared content"
        limit = record_size({**target, "source": candidate})
        before = self.inventory([self.path])
        with patch.object(bridge, "MAX_RECORD_BYTES", limit):
            with self.assertRaisesRegex(ValueError, "bridge limit"):
                self.workspace.queue_apply("main", self.path, source=candidate + "!", force=True)
            self.assertEqual(self.inventory([self.path]), before)
            result = self.workspace.queue_apply("main", self.path, source=candidate)
        self.assertEqual(result["state"], "queued")
        self.assertEqual(bridge.read_text(self.workspace.work_file("main", self.path)), "initial")

    def test_autosync_blocks_oversized_record_without_delivery_then_accepts_shorter_edit(self):
        self.workspace.config.update(auto_sync=True, sync_debounce_seconds=0)
        self.snapshot([self.record("initial")])
        candidate = "local edit"
        limit = record_size({**self.record(candidate), "native_path": None})
        only = {("main", self.path)}
        with patch.object(bridge, "MAX_RECORD_BYTES", limit):
            self.local(candidate + "!")
            self.workspace.auto_sync(only=only)
            with self.workspace.connect() as connection:
                row = connection.execute("SELECT state,detail,operation_id FROM autosync").fetchone()
                self.assertEqual(row["state"], "blocked")
                self.assertIn("local edit", row["detail"])
                self.assertIsNone(row["operation_id"])
                self.assertIsNone(connection.execute("SELECT 1 FROM operations").fetchone())
            self.assertEqual(self.post("/heartbeat")["operations"], [])
            self.local(candidate)
            self.workspace.auto_sync(only=only)
            jobs = self.post("/heartbeat")["operations"]
            self.assertEqual([job["source"] for job in jobs], [candidate])

    def test_oversized_second_change_preserves_files_history_pending_work_and_deletion(self):
        first, old = "Folder/A.luau", "Folder/Old.luau"
        self.snapshot([self.record("before", first), self.record("old", old), self.record("remote")])
        self.local("pending")
        self.workspace.queue_apply("main", self.path)
        update = self.record("after", first)
        exact, over, limit = self.observer_boundary()
        paths = [first, old, self.path, exact["path"]]
        before = self.inventory(paths)
        with patch.object(bridge, "MAX_RECORD_BYTES", limit):
            with self.assertRaisesRegex(ValueError, "bridge limit"):
                self.post("/changes", scripts=[update, over], deleted=[old])
            self.assertEqual(self.inventory(paths), before)
            self.post("/changes", scripts=[update, exact], deleted=[old])
        for file in (self.workspace.work_file, self.workspace.source_file):
            self.assertEqual(bridge.read_text(file("main", first)), "after")
            self.assertEqual(bridge.read_text(file("main", exact["path"])), exact["source"])
            self.assertFalse(file("main", old).exists())

    def test_observer_chunk_retries_corrected_tail_at_normalized_limit(self):
        self.snapshot([])
        exact, over, limit = self.observer_boundary()
        good = json.dumps(exact, ensure_ascii=False, separators=(",", ":"))
        bad = json.dumps(over, ensure_ascii=False, separators=(",", ":"))
        split = good.index(exact["source"])
        with patch.object(bridge, "MAX_RECORD_BYTES", limit):
            self.chunk(1, good[:split])
            with self.assertRaisesRegex(ValueError, "bridge limit"):
                self.chunk(2, bad[split:])
            self.assertFalse(self.workspace.work_file("main", exact["path"]).exists())
            self.assertEqual(self.chunk(2, good[split:])["received"], 2)
        self.assertEqual(bridge.read_text(self.workspace.source_file("main", exact["path"])), exact["source"])

    def test_snapshot_checks_staged_size_before_removing_old_paths_and_can_restart(self):
        self.snapshot([self.record("old")])
        first = self.record("after", "Folder/A.luau")
        exact, over, limit = self.observer_boundary()
        paths = [self.path, first["path"], exact["path"]]
        with patch.object(bridge, "MAX_RECORD_BYTES", limit):
            self.post("/snapshot/start", snapshot_id="bad", count=2)
            self.post("/snapshot/batch", snapshot_id="bad", scripts=[first])
            self.chunk(1, json.dumps(over, ensure_ascii=False), total=1, endpoint="/snapshot/batch", snapshot_id="bad")
            before = self.inventory(paths)
            with self.assertRaisesRegex(ValueError, "bridge limit"):
                self.post("/snapshot/finish", snapshot_id="bad")
            self.assertEqual(self.inventory(paths), before)
            self.post("/snapshot/start", snapshot_id="fresh", count=2)
            self.post("/snapshot/batch", snapshot_id="fresh", scripts=[first, exact])
            self.assertEqual(self.post("/snapshot/finish", snapshot_id="fresh")["scripts"], 2)
        self.assertEqual(bridge.read_text(self.workspace.work_file("main", exact["path"])), exact["source"])
        self.assertFalse(self.workspace.source_file("main", self.path).exists())

    def test_missing_explicit_and_unknown_fields_use_the_larger_actual_size(self):
        self.snapshot([])
        minimal = {"path": self.path, "instance_path": "Example", "source": "minimal"}
        defaults = {**minimal, "metadata": {}, "native_path": None, "sync_status": "NotSynced"}
        explicit = {**self.record("explicit"), "native_path": "Folder/Original.luau"}
        extra = {**explicit, "other": "🎲" * 12}
        for raw, stored in ((minimal, defaults), (explicit, explicit), (extra, explicit)):
            limit = max(record_size(raw), record_size(stored))
            with self.subTest(fields=tuple(raw)):
                with patch.object(bridge, "MAX_RECORD_BYTES", limit - 1), self.assertRaisesRegex(ValueError, "bridge limit"):
                    self.post("/changes", scripts=[raw])
                with patch.object(bridge, "MAX_RECORD_BYTES", limit):
                    self.post("/changes", scripts=[raw])
                self.assertEqual(bridge.read_text(self.workspace.work_file("main", self.path)), stored["source"])

    def test_standalone_apply_still_checks_size_and_batch_does_not_measure_a_third_time(self):
        self.snapshot([])
        exact, over, limit = self.observer_boundary()
        with patch.object(bridge, "MAX_RECORD_BYTES", limit):
            with self.assertRaisesRegex(ValueError, "bridge limit"), self.workspace.connect() as connection:
                self.workspace.apply_record(connection, "main", over)
            with patch.object(bridge.json, "dumps", wraps=json.dumps) as dumps:
                self.post("/changes", scripts=[exact])
        records = [call.args[0] for call in dumps.call_args_list
                   if isinstance(call.args[0], dict) and call.args[0].get("path") == exact["path"]]
        self.assertLessEqual(len(records), 2)

    def test_direct_and_chunked_unicode_aliases_fail_before_any_write(self):
        path = "Pasta/Módulo.luau"
        self.snapshot([self.record("original", path), self.record("preservado")])
        for alias in ("Pasta/MÓDULO.luau", "Pasta/Mo\u0301dulo.luau"):
            record = self.record("alias", alias)
            encoded = json.dumps(record, ensure_ascii=False)
            with self.subTest(alias=alias), patch.object(self.workspace, "apply_record") as apply:
                with self.assertRaisesRegex(ValueError, "collision"):
                    self.post("/changes", scripts=[self.record("primeiro"), record])
                self.chunk(1, encoded[:-1], transfer=alias)
                with self.assertRaisesRegex(ValueError, "collision"):
                    self.chunk(2, encoded[-1], transfer=alias)
                apply.assert_not_called()
                for file in (self.workspace.work_file, self.workspace.source_file):
                    self.assertEqual(bridge.read_text(file("main", path)), "original")
                    self.assertEqual(bridge.read_text(file("main", self.path)), "preservado")
                with self.workspace.connect() as connection:
                    history = {r[0] for r in connection.execute("SELECT source FROM history")}
                    self.assertEqual(history, {"original", "preservado"})

    def test_both_change_routes_preflight_both_destinations(self):
        self.snapshot([self.record("original")])
        record = self.record("editado")
        for destination in ("work_file", "source_file"):
            with self.subTest(destination=destination), patch.object(self.workspace, "apply_record") as apply:
                with patch.object(self.workspace, destination, side_effect=ValueError("unsafe destination")):
                    with self.assertRaisesRegex(ValueError, "unsafe destination"):
                        self.post("/changes", scripts=[record])
                    with self.assertRaisesRegex(ValueError, "unsafe destination"):
                        self.chunk(1, json.dumps(record), total=1)
                apply.assert_not_called()
                self.assertEqual(bridge.read_text(self.workspace.work_file("main", self.path)), "original")

    def test_unicode_changes_preserve_spelling_and_read_only_paths_of_other_scripts(self):
        path = "Pasta/Mo\u0301dulo.luau"
        self.snapshot([self.record("primeiro", path), self.record("alheio")])
        self.post("/changes", scripts=[self.record("segundo", path)])
        encoded = json.dumps(self.record("terceiro", path), ensure_ascii=False)
        with returned_text(self.workspace) as values:
            self.chunk(1, encoded[:-1])
            self.assertNotIn(self.path, values)
            self.chunk(2, encoded[-1])
            self.assertNotIn("alheio", values)
        for file in (self.workspace.work_file, self.workspace.source_file):
            self.assertEqual(bridge.read_text(file("main", path)), "terceiro")
        with self.workspace.connect() as connection:
            self.assertEqual(connection.execute("SELECT path FROM scripts WHERE source='terceiro'").fetchone()[0], path)
            history = {r[0] for r in connection.execute("SELECT source FROM history")}
            self.assertTrue({"primeiro", "segundo", "terceiro"} <= history)

    def test_snapshot_cannot_activate_canonical_aliases_or_silently_replace_spelling(self):
        old = self.record("original", "Café.luau")
        alias = self.record("novo", "Cafe\u0301.luau")
        self.snapshot([old, self.record("preservado")])
        for records in ([old, alias], [alias]):
            with self.subTest(count=len(records)), self.assertRaisesRegex(ValueError, "collision"):
                self.snapshot(records)
            for file in (self.workspace.work_file, self.workspace.source_file):
                self.assertEqual(bridge.read_text(file("main", old["path"])), "original")
                self.assertEqual(bridge.read_text(file("main", self.path)), "preservado")


class PackageChunkTest(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.workspace.pool_connections()
        self.addCleanup(self.workspace.close)
        self.snapshot([])
        with self.workspace.connect() as connection:
            connection.execute("""INSERT INTO package_exports(id,place,package_id,state,created)
                                  VALUES('export','main','7','requested',?)""", (time.time(),))
        exports = self.post("/heartbeat", package_exports=True)["package_exports"]
        self.assertEqual(exports[0]["id"], "export")

    def part(self, position, text, total=2, **kwargs):
        return self.post("/package/chunk", id="export", position=position, text=text, total=total,
                         base_version=9, **kwargs)

    def test_out_of_order_package_loads_payload_once_and_replays_final_receipt(self):
        model = b"<roblox!" + (bytes(range(256)) * 12)[8:]
        encoded = base64.b64encode(model).decode()
        pieces = [encoded[i:i + 64] for i in range(0, len(encoded), 64)]
        self.assertEqual(len(pieces), 64)
        with returned_text(self.workspace) as values:
            for received, position in enumerate(range(64, 1, -1), 1):
                self.assertEqual(self.part(position, pieces[position - 1], 64)["received"], received)
            self.assertEqual(self.part(2, pieces[1], 64)["received"], 63)
            self.assertFalse(any(value in pieces for value in values))
            for _ in range(2):
                self.assertEqual(self.part(1, pieces[0], 64, request_id="finish")["received"], 64)
            self.assertEqual(sum(len(value) for value in values if value in pieces), len(encoded))
        self.assertTrue(self.part(1, pieces[0], 64)["terminal"])
        with self.workspace.connect() as connection:
            export = connection.execute("SELECT * FROM package_exports WHERE id='export'").fetchone()
            self.assertIsNone(connection.execute("SELECT 1 FROM package_chunks").fetchone())
        self.assertEqual((export["state"], export["base_version"]), ("done", 9))
        self.assertEqual(export["sha256"], hashlib.sha256(model).hexdigest())
        file = Path(export["file"])
        self.assertEqual(file.read_bytes(), model)
        if os.name != "nt":
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)

    def test_package_errors_roll_back_the_last_position_and_allow_retry(self):
        encoded = base64.b64encode(b"<roblox!fixture").decode()
        self.part(1, encoded[:4])
        with self.assertRaisesRegex(ValueError, "Inconsistent package chunks"):
            self.part(1, "other", total=3)
        with self.assertRaisesRegex(ValueError, "base64"):
            self.part(2, "!")
        with self.assertRaisesRegex(ValueError, "binary Roblox model"):
            self.part(2, "YQ==")
        with self.workspace.connect() as connection:
            self.assertEqual([r[0] for r in connection.execute("SELECT position FROM package_chunks")], [1])
            self.assertEqual(connection.execute("SELECT state FROM package_exports").fetchone()[0], "delivered")
        self.assertFalse((self.workspace.state / "packages").exists())
        self.assertEqual(self.part(2, encoded[4:])["received"], 2)

    def test_package_limits_and_wrong_origin_do_not_produce_a_model(self):
        for position, total in ((True, 2), (0, 2), (3, 2), (1, 65)):
            with self.subTest(position=position, total=total), self.assertRaisesRegex(ValueError, "Invalid package chunk"):
                self.part(position, "AAAA", total)
        with patch.object(bridge, "PACKAGE_CHUNK_CHARACTERS", 4):
            with self.assertRaisesRegex(ValueError, "Invalid package chunk"):
                self.part(1, "AAAAA")
            self.part(1, "AAAA")
        self.assertTrue(self.part(2, "AAAA", source="published")["terminal"])
        with self.workspace.connect() as connection:
            self.assertEqual(connection.execute("SELECT state FROM package_exports").fetchone()[0], "failed")
            self.assertIsNone(connection.execute("SELECT 1 FROM package_chunks").fetchone())
        self.assertFalse((self.workspace.state / "packages").exists())

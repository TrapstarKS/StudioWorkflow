"""Observed script audits and private, workspace-local place publication records."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
import time

from .bridge import safe_relative


AUDIT_LIMITS = [
    "Compares the last complete observed script inventories, not editable Files.",
    "Publication sends the entire saved cloud place; observations do not prove which scripts that saved version contains.",
    "Does not audit terrain, other instances, unobserved properties, or changes made after the observations.",
]


def validate_places(workspace, place, source):
    unknown = sorted({name for name in (place, source) if name not in workspace.config["places"]})
    if unknown:
        raise ValueError(f"Unknown place: {', '.join(unknown)}")


def expected_paths(paths):
    """None means no guard; an empty list means no script may differ."""
    if paths is None:
        return None
    result = sorted({safe_relative(path) for path in paths})
    if any(not path.endswith(".luau") for path in result):
        raise ValueError("--only expects observed .luau paths from payload-diff")
    return result


def comparable_metadata(raw):
    metadata = json.loads(raw)
    # Observer GUIDs are local to one Studio session, not differences to publish.
    metadata.pop("instance_id", None)
    metadata.pop("ambiguous", None)
    for field in ("tags", "non_script_children"):
        if field in metadata:
            metadata[field] = sorted(metadata[field], key=lambda value: json.dumps(value, sort_keys=True))
    return metadata


def payload_diff(workspace, place, source):
    """Both inventories come from one SQLite snapshot. Never reads editable files or cloud assets."""
    validate_places(workspace, place, source)
    inventories, snapshots = {}, {}
    with workspace.connect() as connection:
        connection.execute("BEGIN")
        for name in dict.fromkeys((source, place)):
            status = workspace._status(connection, name, compact=True)[name]
            session = connection.execute("SELECT * FROM sessions WHERE place=?", (name,)).fetchone()
            rows = connection.execute("SELECT path,hash,metadata FROM scripts WHERE place=? ORDER BY path",
                                      (name,)).fetchall()
            inventory = {row["path"]: {"sha256": row["hash"], "metadata": comparable_metadata(row["metadata"])}
                         for row in rows}
            inventories[name] = inventory
            encoded = json.dumps(inventory, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            complete = bool(session and session["complete"])
            historical = bool(session and not complete and session["heartbeat"] == 0
                              and session["expected"] < 0 and session["last_snapshot"] > 0)
            snapshots[name] = {**status, "complete": complete, "scripts": len(rows),
                               "usable": complete or historical, "historical": historical,
                               "last_full_snapshot": session["last_snapshot"] if session else None,
                               "inventory_sha256": hashlib.sha256(encoded).hexdigest(),
                               "inventory_state": ("complete" if complete else "historical" if historical
                                                   else "never_observed" if session is None
                                                   else "invalidated" if session["expected"] < 0 else "partial"),
                               "ambiguous_paths": [row["path"] for row in rows
                                                   if json.loads(row["metadata"]).get("ambiguous")]}
    result = {"place": place, "source": source, "scope": "observed_scripts", "snapshots": snapshots,
              "covers_saved_payload": False, "limitations": list(AUDIT_LIMITS),
              "changed_files": None, "paths": [], "changes": [], "counts": None}
    if source == place:
        return {**result, "state": "unavailable", "reason": "same_place_has_no_published_script_baseline"}
    incomplete = [name for name, snapshot in snapshots.items() if not snapshot["usable"]]
    if incomplete:
        return {**result, "state": "unavailable", "reason": "complete_observed_inventories_required",
                "incomplete_places": incomplete}
    ambiguous = [name for name, snapshot in snapshots.items() if snapshot["ambiguous_paths"]]
    if ambiguous:
        return {**result, "state": "unavailable", "reason": "ambiguous_script_paths", "ambiguous_places": ambiguous}
    before, after = inventories[place], inventories[source]
    changes, counts = [], {"added": 0, "modified": 0, "removed": 0}
    for path in sorted(before.keys() | after.keys()):
        old, new = before.get(path), after.get(path)
        if old == new:
            continue
        kind = "added" if old is None else "removed" if new is None else "modified"
        counts[kind] += 1
        changes.append({"path": path, "change": kind, "source_sha256": new["sha256"] if new else None,
                        "destination_sha256": old["sha256"] if old else None,
                        "metadata_changed": bool(old and new and old["metadata"] != new["metadata"])})
    return {**result, "state": "available", "changed_files": len(changes), "counts": counts,
            "paths": [change["path"] for change in changes], "changes": changes}


def publication_guard(audit, paths):
    if paths is None:
        return {"state": "not_requested"}
    if audit["state"] != "available":
        return {"state": "unavailable", "expected_paths": paths, "reason": audit["reason"]}
    unexpected = sorted(set(audit["paths"]) - set(paths))
    return {"state": "blocked" if unexpected else "passed", "expected_paths": paths,
            "unexpected_paths": unexpected,
            "note": "--only is an observed-script allowlist; the entire saved place is still published."}


def audit_identity(audit):
    return {name: (snapshot["inventory_sha256"], snapshot["last_full_snapshot"], snapshot["usable"])
            for name, snapshot in audit["snapshots"].items()}


def timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")


@contextmanager
def publication_store(workspace, *, write=False):
    path = workspace.state / "publications.sqlite3"
    if not write and not path.is_file():
        yield None
        return
    if write:
        connection = sqlite3.connect(path, timeout=10)
        path.chmod(0o600)
    else:
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            if write:
                connection.executescript("""
                    CREATE TABLE IF NOT EXISTS publications (
                        id INTEGER PRIMARY KEY, place TEXT NOT NULL, place_id INTEGER NOT NULL,
                        version INTEGER NOT NULL, at REAL NOT NULL, record TEXT NOT NULL,
                        UNIQUE(place_id, version)
                    );
                    CREATE TABLE IF NOT EXISTS cloud_observations (
                        place TEXT PRIMARY KEY, place_id INTEGER NOT NULL,
                        version INTEGER, at REAL NOT NULL
                    );
                """)
            yield connection
    finally:
        connection.close()


def store_cloud_version(connection, place, place_id, version, at):
    # A slow concurrent read must not replace a newer known cloud version.
    connection.execute("""INSERT INTO cloud_observations VALUES(?,?,?,?)
        ON CONFLICT(place) DO UPDATE SET place_id=excluded.place_id,version=excluded.version,at=excluded.at
        WHERE (excluded.version IS NOT NULL AND
               (cloud_observations.version IS NULL OR excluded.version > cloud_observations.version OR
                (excluded.version = cloud_observations.version AND excluded.at > cloud_observations.at)))
           OR (excluded.version IS NULL AND cloud_observations.version IS NULL AND excluded.at > cloud_observations.at)
        """, (place, place_id, version, at))


def record_cloud_version(workspace, place, version):
    with publication_store(workspace, write=True) as connection:
        store_cloud_version(connection, place, workspace.config["places"][place]["place_id"], version, time.time())


def record_publication(workspace, result, data):
    now = time.time()
    record = {"place": result["place"], "place_id": result["place_id"], "version": result["published_version"],
              "bytes": len(data), "timestamp": timestamp(now), "source": result["source"],
              "source_place_id": result["source_place_id"], "source_version": result["source_version"],
              "previous_published_version": result["previous_published_version"],
              "payload_sha256": hashlib.sha256(data).hexdigest(), "payload_diff": result["payload_diff"]}
    with publication_store(workspace, write=True) as connection:
        # Retries must not replace the original evidence for an already recorded cloud version.
        connection.execute("INSERT OR IGNORE INTO publications(place,place_id,version,at,record) VALUES(?,?,?,?,?)",
                           (record["place"], record["place_id"], record["version"], now, json.dumps(record)))
        stored = connection.execute("SELECT record FROM publications WHERE place_id=? AND version=?",
                                    (record["place_id"], record["version"])).fetchone()
        store_cloud_version(connection, record["place"], record["place_id"], record["version"], now)
    return json.loads(stored["record"])


def publication_history(workspace, place=None, *, limit=50, offset=0):
    if place is not None:
        validate_places(workspace, place, place)
    if type(limit) is not int or not 1 <= limit <= 200 or type(offset) is not int or offset < 0:
        raise ValueError("Publication history requires --limit 1..200 and a non-negative --offset")
    names = [place] if place else list(workspace.config["places"])
    state = {name: {"last_publication": None, "last_known_cloud_version": None} for name in names}
    records, total = [], 0
    with publication_store(workspace) as connection:
        if connection is not None:
            for name in names:
                row = connection.execute("SELECT record FROM publications WHERE place=? ORDER BY id DESC LIMIT 1",
                                         (name,)).fetchone()
                state[name]["last_publication"] = json.loads(row["record"]) if row else None
                observed = connection.execute("SELECT * FROM cloud_observations WHERE place=?", (name,)).fetchone()
                if observed:
                    state[name]["last_known_cloud_version"] = {
                        "version": observed["version"], "observed_at": timestamp(observed["at"]),
                        "live": False,
                    }
            where, arguments = (" WHERE place=?", (place,)) if place else ("", ())
            total = connection.execute("SELECT count(*) FROM publications" + where, arguments).fetchone()[0]
            rows = connection.execute("SELECT record FROM publications" + where + " ORDER BY id DESC LIMIT ? OFFSET ?",
                                      (*arguments, limit, offset)).fetchall()
            records = [json.loads(row["record"]) for row in rows]
    return {"publications": records, "total": total, "limit": limit, "offset": offset, "places": state,
            "network": False, "note": "Cloud versions are cached observations, not a live check for later publications."}

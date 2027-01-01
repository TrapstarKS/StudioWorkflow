"""Disposable protocol 3 inventory. Run with python tests/turn.py -- python tests/measure_bridge.py."""

import argparse
from contextlib import closing
import itertools
import json
import math
from pathlib import Path
import platform
import sqlite3
import statistics
import sys
import tempfile
import time


def measure(call, rounds=1):
    wall, cpu = [], []
    for _ in range(rounds):
        process = time.process_time_ns()
        start = time.perf_counter_ns()
        call()
        wall.append((time.perf_counter_ns() - start) / 1e6)
        cpu.append((time.process_time_ns() - process) / 1e6)

    def summary(times):
        if rounds == 1:
            return round(times[0], 3)
        return {"median": round(statistics.median(times), 3),
                "p95": round(sorted(times)[math.ceil(rounds * .95) - 1], 3)}

    return summary(wall), summary(cpu)


def exercise(ws, count, rounds, settle_ns):
    ws.pool_connections()
    calls = itertools.count()

    def post(endpoint, **body):
        result = ws.receive(endpoint, dict(place_id=1, session="plugin-test", epoch=1, mode="Edit",
                                           protocol_version=3, request_id=str(next(calls)), **body))
        if result.get("ok") is not True:
            raise RuntimeError(endpoint)
        return result

    def record(i):
        name = f"ReplicatedStorage/Folder{i % 64:02d}/Module{i:05d}"
        word = "uniqueNeedle" if i == count - 1 else "commonName"
        return {"path": name + ".luau", "instance_path": name.replace("/", "."),
                "metadata": {"instance_id": str(i + 1), "class": "ModuleScript"},
                "source": "-- " + "x" * 1000 + f"\nlocal {word} = {i}\nreturn {word}\n"}

    records = [record(i) for i in range(count)]

    def snapshot():
        key = str(next(calls))
        post("/snapshot/start", snapshot_id=key, count=count)
        for i in range(0, count, 64):
            post("/snapshot/batch", snapshot_id=key, scripts=records[i:i + 64])
        if post("/snapshot/finish", snapshot_id=key)["scripts"] != count:
            raise RuntimeError("Incomplete inventory")

    fingerprints = {}
    target = records[-1]["path"]

    def search():
        if [row["path"] for row in ws.query("uniqueNeedle", "main", 5)["results"]] != [target]:
            raise RuntimeError("Wrong search result")

    def wait():
        reply = ws.wait_probe({"place": "main", "paths": [target], "others": True, "flush": False})
        if reply["counts"]["synced"] != 1 or reply["others"].get("count") != 0:
            raise RuntimeError("Unproven delivery or incomplete comparison")

    def verify():
        reply = ws.verify("main")
        if not reply["in_sync"] or reply["matching"] != count:
            raise RuntimeError("Verification failed")

    def quiet():
        if ws.archive_local_changes(fingerprints):
            raise RuntimeError("Unexpected edit")

    def change():
        post("/changes", scripts=[dict(records[0], source=f"return {next(calls)}\n")])

    elapsed = {"first_snapshot": measure(snapshot), "repeat_snapshot": measure(snapshot)}
    # Use the normal clock and normal file safety interval. The wait stays outside the samples.
    time.sleep(settle_ns / 1e9 + .1)
    post("/heartbeat")
    elapsed["first_scan"] = measure(lambda: ws.archive_local_changes(fingerprints))
    for name, call in (("search", search), ("wait_with_others", wait), ("verify", verify), ("idle_scan", quiet)):
        elapsed["first_" + name] = measure(call)
        elapsed[name] = measure(call, rounds)
    elapsed["single_change"] = measure(change, rounds)
    verify()
    search()
    return elapsed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scripts", type=int, default=3000)
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--checkout", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    if args.scripts < 2 or args.rounds < 2:
        parser.error("Choose at least two scripts and two rounds")
    if not (args.checkout / "studioworkflow/bridge.py").is_file():
        parser.error("Choose a StudioWorkflow checkout")
    sys.path.insert(0, str(args.checkout.resolve()))
    from studioworkflow import bridge, bridge_files
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        (root / "studio-workflow.json").write_text(json.dumps({
            "version": 1, "installation_id": "0" * 16, "port": 47999, "heartbeat_timeout_seconds": 300,
            "places": {"main": {"place_id": 1}}}), encoding="utf-8")
        with closing(bridge.Workspace(root)) as ws:
            elapsed = exercise(ws, args.scripts, args.rounds, bridge_files.RACY_NS)
    print(json.dumps({"python": platform.python_version(), "system": platform.system(), "cpu": platform.machine(),
                      "sqlite": sqlite3.sqlite_version, "scripts": args.scripts, "rounds": args.rounds,
                      "watch": False, "ms": {name: pair[0] for name, pair in elapsed.items()},
                      "cpu_ms": {name: pair[1] for name, pair in elapsed.items()}}, indent=2))


if __name__ == "__main__":
    main()

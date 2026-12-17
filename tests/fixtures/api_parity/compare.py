"""Compare small, typed observations without starting Studio or reading a game."""

import argparse
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
FIELDS = {
    "scheduler": {"order": str},
    "deferred": {"synchronous": int, "order": str},
    "can_query": {"before": str, "after": str},
    "input": {"back": int, "front": int},
    "memory_store": {"present": bool, "expired": bool},
    "streaming": {"enabled": bool, "accepted": bool},
}
DEFAULT_CASES = tuple(FIELDS)
ACTION_FIELDS = {"capture", "click_3d", "click", "prompt", "fire", "key", "action", "text", "wait", "run", "layout"}
# File stem, client number (0 for server), observation key.
MULTIPLAYER = {
    "remote_event": (
        ("remote_event", 0, None), ("remote_event", 1, None), ("remote_event", 2, None),
        ("event_send", 1, None), ("event_result", 0, "server"),
        ("event_result", 2, "client2"), ("event_result", 1, "client1"),
    ),
    "remote_function": (
        ("remote_function", 0, None), ("function_invoke", 2, "client2"), ("function_result", 0, "server"),
    ),
    "visibility": (
        ("visibility", 0, None), ("visibility_read", 1, "before1"), ("visibility_read", 2, "before2"),
        ("visibility_write", 1, None), ("visibility_read", 1, "client1"),
        ("visibility_read", 0, "server"), ("visibility_read", 2, "client2"),
    ),
}
FIELDS.update({
    "remote_event": {"server": str, "client1": str, "client2": str},
    "remote_function": {"server": str, "client2": bool},
    "visibility": {key: {"marker": str, "child": bool}
                   for key in ("before1", "before2", "client1", "server", "client2")},
    "lifecycle": {"copied": bool, "skipped": bool, "detached": bool, "locked": bool, "survived": bool},
})
PLACE = """<roblox version="4">
  <Item class="Workspace" referent="W"><Properties>
    <string name="Name">Workspace</string>
    <token name="SignalBehavior">2</token>
    <bool name="StreamingEnabled">true</bool>
  </Properties></Item>
  <Item class="Players" referent="P"><Properties><string name="Name">Players</string></Properties></Item>
</roblox>
"""


def steps(case):
    def run(name, side):
        return {"run": (HERE / (name + ".luau")).read_text(encoding="utf-8"), "on": side}

    if case not in FIELDS:
        raise ValueError("unknown parity case")
    if case in MULTIPLAYER:
        actions = []
        for name, actor, _ in MULTIPLAYER[case]:
            action = run(name, "client" if actor else "server")
            # The server and client 2 can return the same trace. Guard the actual VM as well as the step index.
            if actor:
                action["as"] = actor
                guard = (f'assert(p{actor} and player == p{actor})\n'
                         'assert(game:GetService("RunService"):IsClient() and not game:GetService("RunService"):IsServer())')
            else:
                guard = 'assert(game:GetService("RunService"):IsServer())'
            action["run"] = guard + "\n" + action["run"]
            action["timeout"] = 4
            actions.append(action)
        return actions
    if case == "input":
        return [run("input", "client"), {"click": [120, 120]}, run("input_result", "client")]
    return [run(case, "server")]


def interrupted(data):
    if "log_incomplete" in data:
        return True
    if "probe" not in data:
        return False
    probe = data["probe"]
    return (not isinstance(probe, dict) or probe.get("finished") is not True
            or "value" not in probe or "error" in probe)


def integer_is(value, expected):
    return type(value) is int and value == expected


def clean_diagnostics(api):
    # The full single-run verdict uses counters even when displayed items are limited.
    fired = api.get("fired_names")
    return (api.get("coverage") == "partial" and "reason" not in api
            and type(fired) is int and 0 <= fired < 2**64
            and all(integer_is(api.get(key), 0) for key in ("failures", "uncertain", "invalid_rows")))


def matches_step(index, action, entry):
    if (not isinstance(entry, dict) or not integer_is(entry.get("i"), index)
            or entry.get("ok") is not True or interrupted(entry) or "error" in entry or "why" in entry
            or not integer_is(entry.get("errors", 0), 0)
            or not integer_is(entry.get("times", 1), 1) or not integer_is(entry.get("done", 1), 1)
            or not integer_is(entry.get("as", 1), action.get("as", 1))):
        return False
    if "run" in action:
        # Action::label uses clip(text, 80) even in a full report. It does not echo the VM side.
        code = action["run"]
        label = code if len(code) <= 80 else code[:79] + "…"
        return ACTION_FIELDS.intersection(entry) == {"run"} and entry["run"] == label
    point = entry.get("click")
    return ("click" in action and ACTION_FIELDS.intersection(entry) == {"click"} and isinstance(point, list)
            and point == action["click"] and all(type(n) in (int, float) for n in point))


def observation(case, actions, report):
    if not isinstance(report, dict):
        return "execution_error", None
    api = report.get("api_diagnostics")
    if not isinstance(api, dict):
        api = {}
    status = api.get("status")
    failure = "fail" if status == "fail" else "execution_error"
    entries = report.get("steps")
    problems = report.get("problems")
    if (interrupted(report) or "runs" in report or api.get("complete") is not True
            or report.get("stopped") != "steps done" or "failed_step" in report
            or not integer_is(report.get("steps_skipped", 0), 0) or report.get("kicked")
            or "error" in report or report.get("errors") or report.get("cancelled")
            or not isinstance(problems, dict) or not integer_is(problems.get("errors"), 0)
            or type(report.get("ok")) is not bool
            or (status == "pass" and (not report["ok"] or not clean_diagnostics(api)))
            or not isinstance(entries, list) or not entries or len(entries) != len(actions)
            or any(not matches_step(i, action, entry)
                   for i, (action, entry) in enumerate(zip(actions, entries), 1))):
        return failure, None
    if case in MULTIPLAYER:
        players = report.get("players")
        if (not isinstance(players, list) or len(players) != 2
                or not all(isinstance(name, str) and name.strip() for name in players) or players[0] == players[1]
                or len(entries) != len(MULTIPLAYER[case])):
            return failure, None
        value = {}
        for (_, _, key), entry in zip(MULTIPLAYER[case], entries):
            if key:
                value[key] = entry.get("value")
            elif "value" in entry:
                return failure, None
    else:
        if ("players" in report or len(entries) != (3 if case == "input" else 1)
                or any("value" in entry for entry in entries[:-1])):
            return failure, None
        value = entries[-1].get("value")
    if not valid(case, value):
        return ("fail" if status == "fail" else "invalid_observation"), None
    return (status if status in ("pass", "fail", "inconclusive") else "unavailable"), value


def build_label(version):
    return isinstance(version, str) and version.strip().upper() not in ("", "BUILD", "REPLACE_WITH_STUDIO_BUILD")


def record(play, version, cases):
    if not build_label(version):
        raise ValueError("replace BUILD with the local play_test build label")
    result = {"source": "play_test", "version": version, "cases": {}, "diagnostics": {}}
    for case in cases:
        actions = steps(case)
        with TemporaryDirectory() as folder:
            place = Path(folder) / "blank.rbxlx"
            place.write_text(PLACE, encoding="utf-8")
            request = {"file": str(place), "steps": actions, "strict_apis": True,
                       "report": "full", "seconds": 8, "real_seconds": 30, "allow_http": False}
            if case in MULTIPLAYER:
                request["players"] = 2
            try:
                report = play(request)
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                report = None
        status, value = observation(case, actions, report)
        result["diagnostics"][case] = status
        if value is not None:
            result["cases"][case] = value
    return result


def valid(case, value):
    def matches(fields, item):
        if not isinstance(fields, dict):
            return type(item) is fields
        return (isinstance(item, dict) and item.keys() == fields.keys()
                and all(matches(kind, item[key]) for key, kind in fields.items()))

    if case not in FIELDS or not matches(FIELDS[case], value):
        return False
    if case == "input":
        return min(value.values()) >= 0
    if case == "scheduler":
        labels = value["order"].split(",")
        # These three writes run in the fixture body even if neither callback fires.
        return (labels[0] == "start" and labels[-1] == "heartbeat" and labels.count("return") == 1
                and set(labels[1:-1]) <= {"spawn", "defer", "return"})
    if case == "deferred":
        labels = value["order"].split(",") if value["order"] else []
        return 0 <= value["synchronous"] <= len(labels) and set(labels) <= {"disconnect", "destroy"}
    if case == "can_query":
        return all(hit in ("Near", "Far", "miss") for hit in value.values())
    if case == "remote_event":
        return all(1 <= len(trace) <= 4 and "E" in trace and set(trace) <= set("ABE?")
                   for trace in value.values())
    if case == "remote_function":
        return value["server"] in ("request", "wrong_sender", "wrong_arguments", "duplicate")
    if case == "visibility":
        return all(sample["marker"] in ("server", "client1") for sample in value.values())
    return True


def has_controls(case, expected):
    # Validate the independent run against the stimulus. Never fill in a missing observation.
    if case == "input":
        return expected["front"] + expected["back"] == 1
    if case == "scheduler":
        labels = expected["order"].split(",")
        return labels.count("spawn") == labels.count("defer") == 1
    if case == "deferred":
        labels = expected["order"].split(",")
        return expected["synchronous"] == 0 and len(set(labels)) == len(labels)
    if case == "can_query":
        return expected == {"before": "Near", "after": "Far"}
    if case == "streaming":
        return expected["enabled"]
    if case == "remote_event":
        return expected == {"server": "ABE", "client1": "E", "client2": "ABE"}
    if case == "remote_function":
        return expected["server"] == "request" and expected["client2"]
    if case == "visibility":
        return (expected["client1"] == {"marker": "client1", "child": True}
                and all(expected[key] == {"marker": "server", "child": False}
                        for key in ("before1", "before2", "server", "client2")))
    if case == "lifecycle":
        return all(expected.values())
    return True


def compare(reference, candidate, cases):
    for data, source in ((reference, "studio"), (candidate, "play_test")):
        if (not isinstance(data, dict) or data.get("source") != source
                or not build_label(data.get("version"))
                or not isinstance(data.get("cases"), dict)):
            raise ValueError(f"expected a versioned {source} recording with a cases object")
    diagnostics = candidate.get("diagnostics", {})
    if not isinstance(diagnostics, dict):
        raise ValueError("play_test diagnostics must be an object")
    rows = {}
    for case in cases:
        expected = reference["cases"].get(case)
        actual = candidate["cases"].get(case)
        status = diagnostics.get(case)
        if case == "memory_store":
            # A documented expiry contract, never an observation attributed to Studio.
            expected = {"present": True, "expired": True}
        row = {"reference": "contract" if case == "memory_store" else "studio"}
        if case in MULTIPLAYER:
            row["scope"] = "shared_data_model" if case == "visibility" else "routing_only"
        if interrupted(candidate) or interrupted(reference):
            row.update(status="inconclusive", reason="incomplete_execution")
        elif not valid(case, actual) or not valid(case, expected):
            row.update(status="inconclusive", reason="missing_or_invalid_observation")
        elif not has_controls(case, expected):
            row.update(status="inconclusive", reason="invalid_reference_controls")
        else:
            differences = {key: {"expected": expected[key], "actual": actual[key]}
                           for key in sorted(expected) if expected[key] != actual[key]}
            if differences:
                row.update(status="fail", differences=differences)
            elif case == "streaming":
                row.update(status="inconclusive", reason="delivery_not_observed")
            elif case == "visibility":
                row.update(status="inconclusive", reason="shared_data_model")
            else:
                row["status"] = "pass"
        if status != "pass":
            row["diagnostics"] = status if isinstance(status, str) and status else "unavailable"
            row["status"] = "fail" if status == "fail" or row["status"] == "fail" else "inconclusive"
        rows[case] = row
    states = {row["status"] for row in rows.values()}
    status = "fail" if "fail" in states else "pass" if states == {"pass"} else "inconclusive"
    return {"status": status, "studio": reference["version"], "play_test": candidate["version"], "cases": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", action="append", choices=FIELDS)
    parser.add_argument("--record", metavar="BUILD", help="run the local play_test binary on disposable fixtures")
    parser.add_argument("files", nargs="*", type=Path)
    args = parser.parse_args()
    cases = sorted(set(args.case or DEFAULT_CASES))
    if args.record is not None and not args.files:
        if not build_label(args.record):
            parser.error("replace BUILD with the local play_test build label")
        sys.path.insert(0, str(HERE.parents[2]))
        from studioworkflow.playtest import play_test

        data = record(play_test, args.record, cases)
        code = 0 if all(value == "pass" for value in data["diagnostics"].values()) else 2
    elif args.record is None and len(args.files) == 2:
        reference, candidate = (json.loads(path.read_bytes()) for path in args.files)
        try:
            data = compare(reference, candidate, cases)
        except ValueError as error:
            parser.error(str(error))
        code = {"pass": 0, "fail": 1, "inconclusive": 2}[data["status"]]
    else:
        parser.error("use --record BUILD or supply studio.json play_test.json")
    print(json.dumps(data, sort_keys=True, allow_nan=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())

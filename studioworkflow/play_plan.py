"""Plan explicit Play scenarios. Groups describe requirements and never share game state."""

import hashlib
import json
from types import SimpleNamespace

from .cli_input import json_value


def register(commands):
    plan = commands.add_parser("play-plan", allow_abbrev=False,
                               help="validate and group named Play cases without launching them")
    plan.add_argument("plan", metavar="PLAN.json", help="JSON object with cases and optional defaults, or - for stdin")
    plan.add_argument("--run", action="store_true", help="run local file cases with mode=check in order, stop on failure")


def _requests(document):
    if not isinstance(document, dict) or document.keys() - {"defaults", "cases"}:
        raise ValueError("A Play plan needs cases and optional defaults")
    defaults, cases = document.get("defaults", {}), document.get("cases")
    if not isinstance(defaults, dict) or "name" in defaults:
        raise ValueError("defaults must be an object of play_test options without name")
    if not isinstance(cases, list) or not 1 <= len(cases) <= 128:
        raise ValueError("cases must contain 1 to 128 named Play cases")
    requests = {}
    for index, case in enumerate(cases, 1):
        name = case.get("name") if isinstance(case, dict) else None
        if (not isinstance(name, str) or not 1 <= len(name) <= 96 or not name.isprintable()
                or name != name.strip()):
            raise ValueError(f"Case {index} needs a printable name of 1 to 96 characters without outer whitespace")
        if name in requests:
            raise ValueError(f"Duplicate Play case name {name!r}")
        request = {**defaults, **case}
        del request["name"]
        requests[name] = request
    return requests


def _group(groups, name, request, mode, summaries):
    from . import playtest
    request = playtest.asset_options(request)
    fields = ("file", "source", "place", "profile", "user", "players", "device", "replication",
              "script_root", "local_scripts", "create_folders", "allow_http", "asset_auth",
              "seed_from_real", "reset_profile", "task")
    requirements = {}
    # Cases keep shared defaults alive, so their object IDs stay valid throughout the plan.
    for field in fields:
        if field not in request:
            continue
        value = request[field]
        token = id(value)
        if token not in summaries:
            encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")
            summaries[token] = value if len(encoded) <= 512 else {
                "omitted": True, "sha256": hashlib.sha256(encoded).hexdigest()}
        requirements[field] = summaries[token]
    requirements["mode"] = mode
    if request.get("worker", "auto") != "auto":
        requirements["worker"] = request["worker"]
    if request.get("perf", False) is not False:
        requirements["perf"] = True
    key = json.dumps(requirements, sort_keys=True)
    groups.setdefault(key, {"requirements": requirements, "cases": []})["cases"].append(name)


def _run(game, request):
    from . import mcp
    job = mcp.start_kiu_play(game, {**request, "report": "verdict"})
    try:
        while not job.wait(0.25):
            pass
    except KeyboardInterrupt:
        job.cancel()
        job.wait(5)
        raise
    if job.error:
        raise RuntimeError(str(job.error)) from job.error
    if not isinstance(job.result, dict):
        raise RuntimeError("Play returned no verdict")
    return job.result


def execute(args):
    from . import mcp
    try:
        document = json_value("-" if args.plan == "-" else "@" + str(args.plan), "PLAN.json")
        requests = _requests(document)
    except RecursionError:
        raise ValueError("Play plan JSON is nested too deeply") from None

    root = args.root.resolve()
    local = SimpleNamespace(root=root, state=root / ".studio-workflow")
    configured = None
    groups, cases, ready, summaries = {}, [], [], {}
    shared_steps = document.get("defaults", {}).get("steps")
    step_cache = {} if shared_steps and len(requests) > 1 else None
    valid = True
    for name, request in requests.items():
        row = {"name": name, "status": "planned"}
        cases.append(row)
        try:
            controls = request.keys() & {"cancel", "run_id", "report_offset", "wait", "validate_only"}
            if controls:
                raise ValueError(f"Play cases cannot use {min(controls)}")
            game = local
            if "place" in request or "source" in request or "file" not in request or request.get("seed_from_real"):
                if configured is None:
                    configured = mcp.Game(root)
                game = configured
            cache = step_cache if request.get("steps") is shared_steps else None
            check = mcp.validate_play(game, request, step_cache=cache)
            if check.get("ok") is not True:
                raise ValueError("Play validation failed")
            _group(groups, name, request, check["mode"], summaries)
            eligible = (check["mode"] == request.get("mode") == "check"
                        and bool(request.get("file")) and "source" not in request)
            row["runnable"] = eligible
            if eligible:
                ready.append((row, game, request))
            else:
                row["reason"] = "Only explicit mode=check with a local file can run in a plan"
                if args.run:
                    row["status"] = "skipped"
        except (mcp.ToolError, ValueError, RuntimeError, OSError) as error:
            valid = False
            row.update(status="invalid", error=str(error)[:512])

    if args.run:
        stop = None if valid else "Plan validation failed"
        for row, game, request in ready:
            if stop:
                row.update(status="skipped", reason=stop)
                continue
            try:
                verdict = _run(game, request)
                row["verdict"] = verdict
                row["status"] = "passed" if verdict.get("ok") is True else "failed"
            except (mcp.ToolError, ValueError, RuntimeError, OSError) as error:
                row.update(status="failed", error=str(error)[:512])
            if row["status"] == "failed":
                stop = f"Earlier case failed: {row['name']}"
    ok = valid and (not args.run or all(row["status"] == "passed" for row in cases))
    return {"ok": ok, "dry_run": not args.run, "groups": list(groups.values()), "cases": cases}

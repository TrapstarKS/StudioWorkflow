"""Manual, single-child final validation. See docs/measure-play.md."""

import ast
import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time


PAIRS = {("base-plain", "candidate-plain"), ("base-scripted", "candidate-scripted"),
         ("candidate-scripted", "candidate-perf")}
SLOTS = {slot for pair in PAIRS for slot in pair}
PERF = {"top": 5, "samples": 4, "scripts": True, "physics": True, "memory": True}
SAMPLE_SCHEMA = 4
CHILD_LIMITS = {"RAYON_NUM_THREADS": "1", "CARGO_BUILD_JOBS": "1"}
GAP_LIMIT = 30
TIMEOUT = 15
POLL = 0.01
STDOUT = 256 * 1024
STDERR = 16 * 1024
COMMON = {"wall_ms", "user_ms", "system_ms"}
NATIVE = {"darwin": {"peak_rss_bytes", "block_in_ops", "block_out_ops"},
          "win32": {"peak_working_set_observed_bytes", "read_transfer_bytes", "write_transfer_bytes"}}
cancelled = False


class Invalid(Exception):
    pass


def require(condition, reason="invalid play_test result"):
    if not condition:
        raise Invalid(reason)


def interrupt(*_):
    # Defer cancellation across spawn and wait4 so we never lose the child's identity.
    global cancelled
    cancelled = True


def check_cancelled():
    if cancelled:
        raise KeyboardInterrupt


def encoded(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def is_hash(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def literal_place():
    source = Path(__file__).with_name("test_playtest.py")
    require(not source.is_symlink(), "unexpected fixture location")
    tree = ast.parse(source.read_text(encoding="utf-8"))
    matches = [node.value for node in tree.body if isinstance(node, ast.Assign) and len(node.targets) == 1
               and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "SCRIPTED_PLACE"]
    require(len(matches) == 1 and isinstance(matches[0], ast.Constant)
            and isinstance(matches[0].value, str), "missing literal fixture")
    data = matches[0].value.encode("utf-8")
    require(data.startswith(b'<roblox version="4">') and len(data) <= 16384, "unexpected fixture")
    return data


def fixture():
    data = literal_place()
    players = b'<Item class="Players" referent="P"><Properties>'
    require(data.count(players) == 1 and b'CharacterAutoLoads' not in data, "unexpected player settings")
    # Avatar asset loading can fail offline and is unrelated to the two GUI clicks.
    return data.replace(players, players + b'<bool name="CharacterAutoLoads">false</bool>')


def options(slot):
    require(slot in SLOTS, "invalid measurement slot")
    if slot.endswith("-plain"):
        return {"seconds": 1, "allow_http": False}
    result = {"mode": "play", "seconds": 5, "real_seconds": 8, "allow_http": False,
              "report": "full", "steps": [{"click": "Reroll", "times": 2}],
              "on": "server", "watch": {"rolls": "player:GetAttribute('Rolls')"}}
    if slot == "candidate-perf":
        result["perf"] = PERF.copy()
    return result


def reported_options(request):
    keys = ("mode", "seconds", "real_seconds", "allow_http", "report", "on", "perf")
    summary = {k: request[k] for k in keys if k in request}
    if "steps" in request:
        summary.update(clicks=request["steps"][0]["times"], watches=len(request["watch"]))
    return summary


def verified(path, expected):
    name = "play_test.exe" if sys.platform == "win32" else "play_test"
    require(path.is_absolute() and path.name == name and not str(path).startswith(("//", "\\\\"))
            and is_hash(expected), "expected an absolute play_test path and lowercase SHA-256")
    require(not path.is_symlink() and path.is_file() and os.access(path, os.X_OK), "missing local executable")
    with path.open("rb") as stream:
        header = stream.read(4)
        require(header.startswith(b"MZ") if sys.platform == "win32"
                else header.hex() in {"cffaedfe", "feedfacf", "cafebabe", "cafebabf"}, "unexpected native format")
        stream.seek(0)
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    require(actual == expected, "binary SHA-256 mismatch")
    return actual


def host(series):
    require(sys.platform in NATIVE and sys.implementation.name == "cpython", "use native CPython on Windows or macOS")
    require(re.fullmatch("[0-9a-f]{32}", series), "expected a 32-character hex series token")
    if sys.platform == "darwin":
        identity = os.uname()
        machine, arch, release = identity.nodename, identity.machine, identity.release
    else:
        machine = os.environ["COMPUTERNAME"]
        arch = os.environ["PROCESSOR_ARCHITECTURE"]
        release = ".".join(map(str, sys.getwindowsversion()[:3]))
    require(machine and arch.lower() in {"amd64", "arm64", "x86_64"}, "unsupported host")
    return {"platform": sys.platform, "arch": arch.lower(), "release": release, "python": sys.version.split()[0],
            "series_sha256": digest(encoded([series, machine]))}


def environment(folder):
    env = {key: str(folder) for key in ("TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "APPDATA",
                                       "LOCALAPPDATA", "XDG_CACHE_HOME", "KIUSTUDIO_STUDIO_DIR")}
    env["KIU_LOCAL_STORES"] = "1"
    env.update(CHILD_LIMITS)
    if sys.platform == "win32":
        env["SystemRoot"] = os.environ["SystemRoot"]
    return env


def number(value):
    return type(value) in (int, float) and 0 <= value < 2**64 and math.isfinite(value)


def count(value):
    return type(value) is int and 0 <= value < 2**64


def duration(slot, played):
    if not number(played) or played != round(played, 2):
        return False
    if slot.endswith("-plain"):
        return 1 <= played <= 1.15
    # 30 warm-up frames, then at least 3 input and 30 settling frames per click.
    frames = round(played * 60)
    return 96 <= frames < 300 and round(frames / 60, 2) == played


def validate_collection(data, played):
    require(isinstance(data, dict) and data.keys() == {
        "frames", "step_wall_ms", "script_resumes", "observation_frames", "physics_frames"
    }, "invalid collection")
    frames, samples, physics = data["frames"], data["observation_frames"], data["physics_frames"]
    require(count(frames) and frames == round(played * 60)
            and number(data["step_wall_ms"]) and data["step_wall_ms"] > 0
            and count(data["script_resumes"]) and data["script_resumes"] > 0, "incomplete perf collection")
    require(isinstance(samples, list) and 2 <= len(samples) <= PERF["samples"] and all(map(count, samples))
            and samples[0] >= 60 and samples[-1] == frames and samples[-2] < frames
            and all(b - a >= 60 for a, b in zip(samples, samples[1:-1])),
            "incomplete observations")
    require(physics is None or (count(physics) and 0 < physics <= frames), "invalid physics window")


def collection(perf, played):
    require(isinstance(perf, dict) and type(perf.get("schema")) is int and perf["schema"] == 1)
    require("scripts_unavailable" not in perf and "log_incomplete" not in perf, "incomplete profiler report")
    metrics, trends = perf.get("metrics"), perf.get("trends")
    require(isinstance(metrics, dict) and all(map(number, metrics.values())) and isinstance(trends, dict))
    for key in ("estimated", "not_measured"):
        require(isinstance(perf.get(key), list) and all(isinstance(s, str) for s in perf[key]))
    require(all(name in metrics and name.endswith("_estimated") for name in perf["estimated"]))
    samples = trends.get("frames")
    data = {"frames": perf.get("frames"), "step_wall_ms": metrics.get("step_wall_ms"),
            "script_resumes": metrics.get("script_resumes"), "observation_frames": samples,
            "physics_frames": metrics.get("physics_frames")}
    validate_collection(data, played)
    require(number(metrics.get("virtual_seconds")) and abs(metrics["virtual_seconds"] - data["frames"] / 60) < 1e-6
            and count(metrics.get("step_batches")) and metrics["step_batches"] >= len(samples)
            and count(metrics.get("observations")) and metrics["observations"] == len(samples),
            "inconsistent perf timing")

    scripts, sites = perf.get("scripts"), metrics.get("script_sites")
    require(number(metrics.get("script_wall_ms")) and count(sites) and sites > 0
            and isinstance(scripts, list) and len(scripts) == min(sites, PERF["top"])
            and all(isinstance(row, dict) and isinstance(row.get("site"), str) and row["site"]
                    and number(row.get("wall_ms")) and count(row.get("calls")) for row in scripts),
            "incomplete script timing")
    shown = sum(row["calls"] for row in scripts)
    require(len({row["site"] for row in scripts}) == len(scripts)
            and shown <= data["script_resumes"] and (sites > len(scripts) or shown == data["script_resumes"]),
            "inconsistent script counts")
    if "remote_messages_to_server" in metrics:
        deliveries = metrics["remote_messages_to_server"]
        require(count(deliveries) and deliveries >= 2, "too few server-bound deliveries")

    # Instances are also available with memory off. Require VM reads at every observation.
    series = trends.get("series")
    require(isinstance(trends.get("suspects"), list) and isinstance(series, dict), "missing memory collection")
    for vm in ("server", "client"):
        covered = [False] * len(samples)
        for suffix in ("heap_bytes", "tasks", "connections"):
            key = f"{vm}_{suffix}"
            if key not in series:
                continue
            row = series[key]
            values = row.get("values") if isinstance(row, dict) else None
            require(isinstance(values, list) and len(values) == len(samples)
                    and all(v is None or count(v) for v in values), "invalid memory series")
            for i, value in enumerate(values):
                covered[i] |= value is not None
        require(all(covered), "incomplete VM reads")

    # A world can have final counts without a usable interval for timing.
    if data["physics_frames"] is None:
        physics = perf.get("physics", {})
        counters = any(k.startswith("physics_") and k.endswith("_last") and count(v) for k, v in metrics.items())
        rankings = isinstance(physics, dict) and any(
            isinstance(physics.get(key), list)
            and any(isinstance(row, dict) and isinstance(row.get(label), str) for row in physics[key])
            for key, label in (("awake_by_model", "name"), ("top_awake", "part")))
        require("physics_ms" not in metrics and "physics_avg_ms" not in metrics
                and (counters or rankings), "missing physics collection")
    else:
        require(number(metrics.get("physics_ms")), "missing physics timing")
    return data


def gap_signature(gaps, perf=None):
    rows = gaps.get("items")
    require(gaps.keys() == {"total", "items"} and count(gaps["total"])
            and isinstance(rows, list) and len(rows) == gaps["total"] <= GAP_LIMIT, "incomplete gap coverage")
    # Only the profiled slot hashes the full list in Rust. That hash is build-specific.
    if perf is not None:
        require(isinstance(perf, dict), "invalid profiler report")
        signature = perf.get("gap_signature")
        if rows:
            require(isinstance(signature, str) and re.fullmatch("[0-9a-f]{16}", signature),
                    "missing gap signature")
        else:
            require("gap_signature" not in perf, "inconsistent gap signature")
    keys = []
    for row in rows:
        require(isinstance(row, dict) and all(isinstance(row.get(k), str) and row[k].strip()
                                             for k in ("class", "member", "kind"))
                and count(row.get("count")) and row["count"] > 0, "invalid gap coverage")
        keys.append((row["class"], row["member"], row["kind"], row["count"]))
    return digest(encoded(sorted(keys)))


def verify_rolls(watch, changed):
    require(isinstance(changed, dict) and changed.keys() == {"rolls"}
            and count(changed["rolls"]) and changed["rolls"] == 2, "missing step changes")
    require(isinstance(watch, dict) and watch.keys() == {"rolls"}, "missing server watch")
    item = watch["rolls"]
    require(isinstance(item, dict) and item.keys() == {"from", "to", "changes", "values"}
            and count(item["changes"]) and item["changes"] == 2
            and number(item["from"]) and item["from"] == 0 and number(item["to"]) and item["to"] == 2
            and item["values"] == [0, 1, 2] and all(map(number, item["values"])), "unexpected server effect")


def workload(slot, result):
    require(slot in SLOTS and isinstance(result, dict) and result.get("ok") is True)
    require("log_incomplete" not in result and "scripts_unavailable" not in result, "incomplete run")
    require(not result.keys() & {"error", "kicked", "cancelled", "visual", "runs", "profile", "probe",
                                 "players", "device", "local_scripts", "profile_note", "layout",
                                 "failed_step", "steps_skipped", "http_refused", "http_off", "errors", "errors_more"})
    require(all(isinstance(result.get(k), dict) for k in ("datastores", "player", "problems", "engine_gaps")))
    require(result.get("http") == "off")
    if slot.startswith("base-"):
        require(result["datastores"].get("mode") == "local")
    else:
        require(result["datastores"] == {"mode": "memory"})
    player = result["player"]
    require(player.get("from") == "default" and type(player.get("user_id")) is int and player["user_id"] == -1)
    problems = result["problems"]
    groups = problems.get("groups", [])
    require(result.get("seeded") == [] and type(result.get("assets_failed")) is int and result["assets_failed"] == 0
            and type(problems.get("errors")) is int and problems["errors"] == 0
            and problems.get("distinct_is_lower_bound", False) is False
            and isinstance(groups, list) and all(isinstance(g, dict) and g.get("level") != "error" for g in groups))
    played = result.get("played_seconds")
    warnings, gaps = problems.get("warnings"), result["engine_gaps"].get("total")
    require(duration(slot, played) and count(warnings) and count(gaps))
    require(("perf" in result) == (slot == "candidate-perf"), "missing or unexpected perf collection")
    work = {"played_s": played, "warning_count": warnings, "gap_count": gaps,
            "gaps_sha256": gap_signature(result["engine_gaps"], result.get("perf"))}
    if slot.endswith("-plain"):
        require(not result.keys() & {"steps", "stopped", "time", "watch"} and number(result.get("real_seconds")))
    else:
        require(result.get("stopped") == "steps done" and "real_seconds" not in result
                and isinstance(result.get("time"), dict) and "speed" not in result["time"]
                and result["time"].get("played") == played and number(result["time"].get("real")))
        steps = result.get("steps")
        require(isinstance(steps, list) and len(steps) == 1)
        step = steps[0]
        require(isinstance(step, dict) and type(step.get("i")) is int and step["i"] == 1
                and step.get("ok") is True and step.get("click") == "Reroll"
                and step.get("target") == "Hud.RerollButton" and type(step.get("times")) is int
                and step["times"] == 2 and step.get("t") == played
                and not step.keys() & {"done", "errors", "why", "optional", "as"}, "scripted work incomplete")
        verify_rolls(result.get("watch"), step.get("changed"))
        work["server_effect_verified"] = True
    if slot == "candidate-perf":
        work["collection"] = collection(result["perf"], played)
    return work


class Darwin:
    def setup(self, process):
        for pipe in (process.stdout, process.stderr):
            os.set_blocking(pipe.fileno(), False)

    def read(self, pipe, size):
        return pipe.read(size)

    def poll(self, process):
        # wait4 must be the first reaper to get this child's usage.
        pid, status, usage = os.wait4(process.pid, os.WNOHANG)
        if not pid:
            return None
        process.returncode = os.waitstatus_to_exitcode(status)
        stats = {"user_ms": usage.ru_utime * 1000, "system_ms": usage.ru_stime * 1000}
        if usage.ru_maxrss > 0:
            stats["peak_rss_bytes"] = usage.ru_maxrss
        if usage.ru_inblock or usage.ru_oublock:
            stats.update(block_in_ops=usage.ru_inblock, block_out_ops=usage.ru_oublock)
        return stats


class Windows:
    class Memory(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("faults", ctypes.c_uint32),
                    ("peak", ctypes.c_size_t), ("rest", ctypes.c_size_t * 7)]

    def __init__(self):
        import msvcrt
        self.handle = msvcrt.get_osfhandle
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        pointer, uint = ctypes.c_void_p, ctypes.c_uint32
        self.api.PeekNamedPipe.argtypes = [pointer, pointer, uint, pointer, pointer, pointer]
        self.api.GetProcessTimes.argtypes = [pointer] * 5
        self.api.GetProcessIoCounters.argtypes = [pointer, pointer]
        self.api.K32GetProcessMemoryInfo.argtypes = [pointer, pointer, uint]

    def setup(self, process):
        self.child = int(process._handle)  # CPython keeps the original handle until Popen is released.
        self.memory = self.Memory()
        self.memory.size = ctypes.sizeof(self.memory)
        self.peak = 0

    def read(self, pipe, size):
        available = ctypes.c_uint32()
        if not self.api.PeekNamedPipe(self.handle(pipe.fileno()), None, 0, None, ctypes.byref(available), None):
            require(ctypes.get_last_error() == 109, "pipe read failed")
            return None
        return pipe.read(min(size, available.value)) if available.value else None

    def poll(self, process):
        if self.api.K32GetProcessMemoryInfo(self.child, ctypes.byref(self.memory), self.memory.size):
            self.peak = max(self.peak, self.memory.peak)
        if process.poll() is None:
            return None
        stats = {}
        if self.peak:
            stats["peak_working_set_observed_bytes"] = self.peak
        times = [ctypes.c_uint64() for _ in range(4)]
        if self.api.GetProcessTimes(self.child, *map(ctypes.byref, times)):
            stats.update(user_ms=times[3].value / 10000, system_ms=times[2].value / 10000)
        io = (ctypes.c_uint64 * 6)()
        if self.api.GetProcessIoCounters(self.child, io):
            stats.update(read_transfer_bytes=io[3], write_transfer_bytes=io[4])
        return stats


def drain(meter, pipe, data, limit, deadline):
    while chunk := meter.read(pipe, min(16384, limit + 1 - len(data))):
        check_cancelled()
        require(time.monotonic() <= deadline, "child timeout")
        require(len(data) + len(chunk) <= limit, "child output limit exceeded")
        data.extend(chunk)


def invoke(binary, folder, request, meter):
    stdout, stderr = bytearray(), bytearray()
    with tempfile.TemporaryFile(dir=folder) as source:
        source.write(encoded(request))
        source.seek(0)
        env = environment(folder)
        limits = {key: env.get(key) for key in CHILD_LIMITS}
        require(limits == CHILD_LIMITS, "unexpected child limits")
        check_cancelled()
        start = time.monotonic()
        child = subprocess.Popen([str(binary)], cwd=folder, env=env, shell=False, close_fds=True,
                                 stdin=source, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            meter.setup(child)
            while True:
                check_cancelled()
                stats = meter.poll(child)
                elapsed = time.monotonic() - start
                require(elapsed <= TIMEOUT, "child timeout")
                previous = len(stdout) + len(stderr)
                drain(meter, child.stdout, stdout, STDOUT, start + TIMEOUT)
                drain(meter, child.stderr, stderr, STDERR, start + TIMEOUT)
                if stats is not None:
                    require(child.returncode == 0, "play_test failed")
                    stats["wall_ms"] = elapsed * 1000
                    return json.loads(stdout), stats, limits
                if previous == len(stdout) + len(stderr):
                    time.sleep(POLL)
        finally:
            try:
                if child.returncode is None:
                    try:
                        child.kill()
                    finally:
                        child.wait(timeout=2)
            finally:
                child.stdout.close()
                child.stderr.close()


def missing(platform, stats):
    unobserved = {"cpu_utilization_pct", "thread_count", "gpu", "physical_disk_bytes"}
    return sorted((COMMON | NATIVE[platform] | unobserved) - stats.keys())


def sample(slot, binary, expected, series):
    system = host(series)
    request = options(slot)
    binary_hash = verified(binary, expected)
    place = fixture()
    meter = Darwin() if sys.platform == "darwin" else Windows()
    with tempfile.TemporaryDirectory(prefix="SW Play ç ") as scratch:
        folder = Path(scratch).resolve()
        file = folder / "fixture.rbxlx"
        file.write_bytes(place)
        raw, stats, limits = invoke(binary, folder, {**request, "file": str(file)}, meter)
        work = workload(slot, raw)
        require(raw.get("file") == str(file), "fixture mismatch")
    workload_options = {k: v for k, v in request.items() if k != "perf"}
    scenario = digest(place + b"\0" + encoded({"request": workload_options, "child_limits": limits}))
    evidence = work.pop("collection", None)
    report = {"schema": SAMPLE_SCHEMA, "slot": slot, "binary_sha256": binary_hash, "scenario_sha256": scenario,
              "host": system, "child_limits": limits, "options": reported_options(request), "work": work, "stats": stats,
              "not_measured": missing(system["platform"], stats)}
    if evidence is not None:
        report["collection"] = evidence
    validate(report)
    return report


def validate(record):
    require(isinstance(record, dict) and type(record.get("schema")) is int and record["schema"] == SAMPLE_SCHEMA
            and isinstance(record.get("slot"), str) and record["slot"] in SLOTS,
            "invalid or obsolete sample")
    fields = {"schema", "slot", "binary_sha256", "scenario_sha256", "host", "child_limits",
              "options", "work", "stats", "not_measured"}
    if record["slot"] == "candidate-perf":
        fields.add("collection")
    require(record.keys() == fields and all(isinstance(record[k], dict) for k in ("host", "stats", "work")),
            "invalid sample fields")
    slot, system, stats, work = (record[k] for k in ("slot", "host", "stats", "work"))
    require(record["child_limits"] == CHILD_LIMITS, "unexpected child limits")
    require(is_hash(record["binary_sha256"]) and is_hash(record["scenario_sha256"]), "invalid digest")
    require(encoded(record["options"]) == encoded(reported_options(options(slot))), "unexpected options")
    platform = system["platform"]
    require(platform in NATIVE and is_hash(system["series_sha256"])
            and all(isinstance(system[k], str) and system[k] for k in ("arch", "release", "python")), "invalid host")
    require(stats.keys() <= COMMON | NATIVE[platform] and all(number(n) for n in stats.values())
            and 0 < stats.get("wall_ms", 0) <= TIMEOUT * 1000
            and record["not_measured"] == missing(platform, stats), "invalid resource counters")
    counters = {"played_s", "warning_count", "gap_count", "gaps_sha256"}
    if not slot.endswith("-plain"):
        counters.add("server_effect_verified")
        require(work.get("server_effect_verified") is True, "unverified server effect")
    require(work.keys() == counters and is_hash(work["gaps_sha256"]) and count(work["warning_count"])
            and count(work["gap_count"]) and work["gap_count"] <= GAP_LIMIT
            and duration(slot, work["played_s"]), "invalid work counters")
    if "collection" in record:
        validate_collection(record["collection"], work["played_s"])


def compare(before, after):
    for record in (before, after):
        validate(record)
    pair = before["slot"], after["slot"]
    require(pair in PAIRS, "incompatible slots")
    require(all(before[k] == after[k] for k in ("host", "child_limits", "work", "scenario_sha256")),
            "host or workload mismatch")
    require((before["binary_sha256"] == after["binary_sha256"]) == (pair[1] == "candidate-perf"),
            "unexpected binary pairing")
    first, last = before["stats"], after["stats"]
    changes = {}
    for key in sorted(first.keys() & last.keys()):
        delta = last[key] - first[key]
        changes[key] = {"before": first[key], "after": last[key], "delta": delta}
        if first[key]:
            changes[key]["pct"] = round(100 * delta / first[key], 3)
    return {"pair": pair, "changes": changes,
            "not_compared": sorted(set(before["not_measured"] + after["not_measured"]))}


def load_record(path):
    require(not str(path).startswith(("//", "\\\\")) and not path.is_symlink() and path.is_file(),
            "expected a local sample file")
    with path.open("rb") as stream:
        data = stream.read(8193)
    require(len(data) <= 8192, "sample file too large")
    return json.loads(data)


def main(args):
    if len(args) == 5 and args[0] == "sample":
        result = sample(args[1], Path(args[2]), args[3], args[4])
    elif len(args) == 3 and args[0] == "compare":
        result = compare(load_record(Path(args[1])), load_record(Path(args[2])))
    else:
        raise Invalid("see docs/measure-play.md for sample and compare arguments")
    check_cancelled()
    print(encoded(result).decode("ascii"))


if __name__ == "__main__":
    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGTERM, interrupt)
    try:
        main(sys.argv[1:])
    except Invalid as error:
        sys.exit(str(error))
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception:
        sys.exit("Measurement unavailable. Check the inputs, permissions and local protocol.")

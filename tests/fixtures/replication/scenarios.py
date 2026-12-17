"""Small isolated-Play scenarios and the checks that read their evidence. Nothing here starts a process.

The expectations are the documented client-server boundary and the replication_v1 contract. None of them
is a recording of Roblox Studio.
"""

import json
from pathlib import Path
from typing import Callable, NamedTuple, Optional


HERE = Path(__file__).resolve().parent
SERVER = 0
STEP_SECONDS = 6
LATENCY = 12
LONG_LATENCY = 120
# Remote messages from wire_fire.luau: three to one client and two for both, one per recipient.
FIRED = 3 + 2 * 2
# A delivery may land on either side of a frame boundary, once per trip.
TRIP_SLACK = 2
INTERRUPTED = {"error", "failed_step", "log_incomplete", "runs"}

# Without the floor every character falls, dies after about 2.5 s and respawns 5 s later, inside the longer
# cases. It is also the spawn, so they start on it, apart from each other. Duration 0 leaves out the ForceField.
PLACE = """<roblox version="4">
  <Item class="Workspace" referent="W"><Properties>
    <string name="Name">Workspace</string>
    <bool name="StreamingEnabled">false</bool>
  </Properties>
    <Item class="SpawnLocation" referent="W1"><Properties>
      <string name="Name">Floor</string>
      <bool name="Anchored">true</bool>
      <int name="Duration">0</int>
      <Vector3 name="size"><X>64</X><Y>1</Y><Z>64</Z></Vector3>
    </Properties></Item>
  </Item>
  <Item class="Players" referent="P"><Properties><string name="Name">Players</string></Properties></Item>
  <Item class="ReplicatedStorage" referent="R"><Properties><string name="Name">ReplicatedStorage</string></Properties>
    <Item class="IntValue" referent="R1"><Properties><string name="Name">Barrier</string><int64 name="Value">0</int64></Properties></Item>
    <Item class="Folder" referent="R2"><Properties><string name="Name">LocalBoard</string></Properties></Item>
    <Item class="Folder" referent="R3"><Properties><string name="Name">Board</string></Properties>
      <Item class="StringValue" referent="R4"><Properties><string name="Name">Marker</string><string name="Value">place</string></Properties></Item>
      <Item class="Folder" referent="R5"><Properties><string name="Name">Doomed</string></Properties></Item>
    </Item>
  </Item>
  <Item class="ServerStorage" referent="T"><Properties><string name="Name">ServerStorage</string></Properties>
    <Item class="StringValue" referent="T1"><Properties><string name="Name">PlaceSecret</string><string name="Value">secret</string></Properties></Item>
  </Item>
  <Item class="ServerScriptService" referent="S"><Properties><string name="Name">ServerScriptService</string></Properties>
    <Item class="Script" referent="S1"><Properties><string name="Name">PlaceServer</string><ProtectedString name="Source"><![CDATA[@SERVER@]]></ProtectedString></Properties></Item>
  </Item>
  <Item class="StarterPlayer" referent="SP"><Properties><string name="Name">StarterPlayer</string></Properties>
    <Item class="StarterPlayerScripts" referent="SPS"><Properties><string name="Name">StarterPlayerScripts</string></Properties>
      <Item class="LocalScript" referent="L1"><Properties><string name="Name">PlaceClient</string><ProtectedString name="Source"><![CDATA[@CLIENT@]]></ProtectedString></Properties></Item>
    </Item>
  </Item>
</roblox>
"""

# Every observation carries the step and the VM that produced it. `after` waits for a server delta, so an
# absence is only read once later server state has arrived. `publish` is the last write of a server step.
# The server also counts the characters above the floor: one that fell would respawn inside a later step.
WRAPPER = """-- @TITLE@
local args = @ARGS@
local function scenario()
@BODY@
end
local Players = game:GetService("Players")
local RunService = game:GetService("RunService")
local localPlayer = Players.LocalPlayer
local function countStanding()
    local standing = 0
    for _, member in Players:GetPlayers() do
        local root = member.Character and member.Character:FindFirstChild("HumanoidRootPart")
        if root and root.Position.Y > 0 then
            standing += 1
        end
    end
    return standing
end
local barrier = assert(game:GetService("ReplicatedStorage"):WaitForChild("Barrier", 4), "no Barrier")
if args.after then
    for _ = 1, 240 do
        if barrier.Value >= args.after then
            break
        end
        task.wait()
    end
    assert(barrier.Value >= args.after, "the server delta did not arrive")
end
local value = scenario()
if args.publish then
    barrier.Value = args.publish
end
return {
    step = @STEP@,
    side = (if RunService:IsServer() then "server" else "") .. (if RunService:IsClient() then "client" else ""),
    user = if localPlayer then localPlayer.UserId else 0,
    standing = if RunService:IsServer() then countStanding() else nil,
    value = value,
}"""


class Rejected(ValueError):
    """The report does not prove the scenario."""


class Act(NamedTuple):
    actor: int
    fixture: str
    key: str
    args: dict


class Pause(NamedTuple):
    seconds: int


class Case(NamedTuple):
    clients: int
    latency: Optional[int]  # None leaves latency_frames out of the request.
    acts: tuple
    expect: Callable
    scripts: tuple = ("place_server", "place_client")  # of the disposable place


def act(actor, fixture, key, **args):
    return Act(actor, fixture, key, args)


# --- scenarios ---

def roster_acts(clients):
    everyone = range(1, clients + 1)
    return (act(SERVER, "roster", "server"), *(act(n, "roster", f"client{n}") for n in everyone),
            # The server reads last, after every LocalScript had time to write in the wrong world.
            *(act(n, "boots", f"boots{n}") for n in everyone), act(SERVER, "boots", "boots_server"))


def roster_expect(users):
    ids = sorted(users.values())
    seats = [users.get(n, 0) for n in (1, 2, 3)]
    expected = {"server": {"ids": ids, "seats": seats, "isLocal": False},
                "boots_server": {"server": 1, "client": 0, "owner": 0}}
    for n, user in users.items():
        expected[f"client{n}"] = {"ids": ids, "seats": seats, "isLocal": True}
        expected[f"boots{n}"] = {"server": 1, "client": 1, "owner": user}
    return expected


CONTAINERS = tuple(step for tick, phase in enumerate(("hide", "reveal", "withdraw"), 1) for step in (
    act(SERVER, "containers", f"{phase}_server", action=phase, publish=tick),
    act(1, "containers", f"{phase}1", after=tick), act(2, "containers", f"{phase}2", after=tick)))


def containers_expect(_):
    expected = {}
    for phase, known, shared in (("hide", 4, "none"), ("reveal", 3, "revealed"), ("withdraw", 4, "none")):
        expected[f"{phase}_server"] = {"known": known, "shared": shared}
        for n in (1, 2):
            expected[f"{phase}{n}"] = {"known": 0, "visible": 0, "shared": shared}
    return expected


CRATE = tuple(step for tick, phase in enumerate(("create", "change", "destroy"), 1) for step in (
    act(SERVER, "crate", f"{phase}_server", action=phase, publish=tick),
    act(1, "crate", f"{phase}1", after=tick, tag=phase == "create"),
    act(2, "crate", f"{phase}2", after=tick, tag=phase == "create")))


def crate_expect(users):
    expected = {}
    for phase, state, old, new in (("create", "created", True, False), ("change", "changed", False, True),
                                   ("destroy", "none", False, False)):
        crates = int(phase != "destroy")
        for name, tag in (("_server", 0), ("1", users[1]), ("2", users[2])):
            expected[phase + name] = {"crates": crates, "state": state, "old": old, "new": new,
                                      "tag": tag if crates else 0}
    return expected


LOCAL_CHANGES = (
    act(SERVER, "board", "start_server", marker="server-1", publish=1),
    act(1, "board", "start1", after=1),
    act(2, "board", "start2", after=1),
    act(1, "board", "write1", marker="client1", child=True, destroy=True),
    act(SERVER, "board", "written_server"),
    act(2, "board", "written2"),
    act(SERVER, "board", "delta_server", delta="delta-2", publish=2),
    act(2, "board", "delta2", after=2),
    act(1, "board", "delta1", after=2),
    act(2, "board", "write2", marker="client2"),
    act(1, "board", "kept1"),
    act(SERVER, "board", "kept_server"),
    act(SERVER, "board", "final_server", marker="server-3", publish=3),
    act(1, "board", "final1", after=3),
    act(2, "board", "final2", after=3),
)


def local_changes_expect(_):
    def view(marker, delta="none", mine=False):
        return {"marker": marker, "child": mine, "doomed": not mine, "delta": delta}

    return {
        **dict.fromkeys(("start_server", "start1", "start2", "written_server", "written2"), view("server-1")),
        "write1": view("client1", mine=True),
        **dict.fromkeys(("delta_server", "delta2", "kept_server"), view("server-1", "delta-2")),
        **dict.fromkeys(("delta1", "kept1"), view("client1", "delta-2", True)),
        "write2": view("client2", "delta-2"),
        **dict.fromkeys(("final_server", "final2"), view("server-3", "delta-2")),
        "final1": view("server-3", "delta-2", True),
    }


LISTEN = (act(SERVER, "wire_server", "setup"), act(1, "wire_listen", "listen1"), act(2, "wire_listen", "listen2"))
REMOTE_EVENT = (
    *LISTEN,
    act(1, "wire_send", "send1"), act(2, "wire_send", "send2"), Pause(1),
    act(SERVER, "trace_read", "server"),
    act(SERVER, "wire_fire", "fire"),
    act(1, "trace_read", "client1", last="end/5;"), act(2, "trace_read", "client2", last="end/5;"),
)
ROUTED = {1: "all/2;first/3;end/5;", 2: "second/1;all/2;second/4;end/5;"}


def listen_expect(_):
    return {key: {"ready": True} for key in ("setup", "listen1", "listen2", "fire")}


def remote_event_expect(users):
    sent = "".join(f"{users[n]}/{sequence}/{users[3 - n]}/2;" for n in (1, 2) for sequence in range(1, 5))
    return {**listen_expect(users), "send1": {"claimed": users[2]}, "send2": {"claimed": users[1]},
            "server": {"trace": sent}, "client1": {"trace": ROUTED[1]}, "client2": {"trace": ROUTED[2]}}


# Client 1 waits a second for its answer while client 2 asks and is answered.
REMOTE_FUNCTION = (
    act(SERVER, "query_server", "setup"),
    act(1, "query_start", "start1", token="alpha", seconds=1),
    act(2, "query_call", "client2", token="beta"),
    act(1, "trace_read", "client1", last="alpha;"),
    act(2, "trace_read", "other2"),
    act(SERVER, "trace_read", "server"),
    act(1, "query_call", "trip", token="gamma"),
)


def remote_function_expect(users):
    one, two = users[1], users[2]
    return {"setup": {"ready": True}, "start1": {"trace": ""}, "client2": {"owner": two, "token": "beta"},
            "client1": {"trace": f"true/{one}/alpha;"}, "other2": {"trace": "missing"},
            "server": {"trace": f"start/alpha/{one};start/beta/{two};finish/beta/{two};finish/alpha/{one};"},
            "trip": {"owner": one, "token": "gamma"}}


# Each step leaves at most half a second before the next, so both early reads fall inside LONG_LATENCY.
IN_FLIGHT = (*LISTEN, act(SERVER, "wire_fire", "fire"))
ARRIVED = (*IN_FLIGHT, act(1, "trace_read", "early1"), act(2, "trace_read", "early2"), Pause(3),
           act(1, "trace_read", "late1"), act(2, "trace_read", "late2"))


def arrived_expect(users):
    return {**listen_expect(users), **{f"early{n}": {"trace": ""} for n in (1, 2)},
            **{f"late{n}": {"trace": ROUTED[n]} for n in (1, 2)}}


INSTANCES = (act(SERVER, "carry_server", "setup"), act(1, "carry_client", "client1", marker="client1"),
             act(2, "carry_client", "client2", marker="client2"))


def instances_expect(_):
    received = {"serverSame": True, "serverMarker": "place", "serverHidden": "nil", "serverTail": "end",
                "clientSame": True, "clientSecret": "nil", "clientTail": "end"}
    return {"setup": {"ready": True}, **{f"client{n}": {**received, "clientMarker": f"client{n}"} for n in (1, 2)}}


# The contract's upper bound. The place's own scripts write and listen in every client, so each client
# needs a single step. Nine worlds are too dear for a default run.
EIGHT = 8
CROWD = (act(SERVER, "crowd_fire", "fire", publish=1),
         *(act(n, "crowd_read", f"client{n}", after=1) for n in range(1, EIGHT + 1)),
         act(SERVER, "crowd_read", "server"))
# Two directed calls, two for everybody, and one answer from each client.
CROWD_MESSAGES = 2 + 2 * EIGHT + EIGHT


def crowd_expect(users):
    known = {"delta": "delta-1", "players": EIGHT, "first": users[1], "last": users[EIGHT]}
    expected = {"fire": {"ready": True}, "server": {
        **known, "marker": "place", "mine": [], "isLocal": False,
        "calls": sorted(f"{user}/2/{user}/2" for user in users.values())}}
    for n, user in users.items():
        calls = ["last/1"] * (n == EIGHT) + ["all/2"] + ["first/3"] * (n == 1) + ["end/4"]
        expected[f"client{n}"] = {**known, "marker": str(user), "mine": [f"Only{user}"], "isLocal": True,
                                  "calls": calls}
    return expected


CASES = {
    "roster_one": Case(1, None, roster_acts(1), roster_expect),
    "roster": Case(2, 0, roster_acts(2), roster_expect),
    "roster_three": Case(3, 0, roster_acts(3), roster_expect),
    "containers": Case(2, 0, CONTAINERS, containers_expect),
    "crate": Case(2, 0, CRATE, crate_expect),
    "local_changes": Case(2, 0, LOCAL_CHANGES, local_changes_expect),
    "remote_event": Case(2, 0, REMOTE_EVENT, remote_event_expect),
    "remote_function": Case(2, 0, REMOTE_FUNCTION, remote_function_expect),
    "remote_function_delayed": Case(2, LATENCY, REMOTE_FUNCTION, remote_function_expect),
    "in_flight": Case(2, LONG_LATENCY, IN_FLIGHT, listen_expect),
    "arrived": Case(2, LONG_LATENCY, ARRIVED, arrived_expect),
    "instances": Case(2, 0, INSTANCES, instances_expect),
    "eight_clients": Case(EIGHT, 0, CROWD, crowd_expect, ("wire_server", "crowd_client")),
}


# --- requests ---

def place(name="roster"):
    server, client = ((HERE / f"{script}.luau").read_text(encoding="utf-8") for script in CASES[name].scripts)
    return PLACE.replace("@SERVER@", server).replace("@CLIENT@", client)


def luau(value):
    if type(value) is bool:
        return "true" if value else "false"
    return json.dumps(value)


def source(name, index, item):
    actor = f"client{item.actor}" if item.actor else "server"
    args = ", ".join(f"{key} = {luau(value)}" for key, value in item.args.items())
    body = (HERE / f"{item.fixture}.luau").read_text(encoding="utf-8").strip()
    return (WRAPPER.replace("@TITLE@", f"{name} {index} {actor} {item.fixture}")
            .replace("@ARGS@", f"{{ {args} }}" if args else "{}").replace("@STEP@", str(index))
            .replace("@BODY@", body))


def steps(name):
    result = []
    for index, item in enumerate(CASES[name].acts, 1):
        if isinstance(item, Pause):
            result.append({"wait": item.seconds})
            continue
        step = {"run": source(name, index, item), "on": "client" if item.actor else "server",
                "timeout": STEP_SECONDS}
        if item.actor:
            step["as"] = item.actor
        result.append(step)
    return result


def request(name, file):
    case = CASES[name]
    replication = {"mode": "isolated", "clients": case.clients}
    if case.latency is not None:
        replication["latency_frames"] = case.latency
    return {"file": str(file), "replication": replication, "steps": steps(name)}


def envelope(logical):
    # An older play_test finds no file here and stops before it loads a place.
    return {"replication_v1": logical}


def support(code, text):
    """How a binary answered the envelope: isolated, older, refused, shared or invalid."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return "invalid"
    if not isinstance(data, dict):
        return "invalid"
    if code == 1 and data.keys() == {"error"} and isinstance(data["error"], str) and data["error"].strip():
        return "older" if data["error"] == "file is required" else "refused"
    if code != 0 or "error" in data:
        return "invalid"
    return "isolated" if isinstance(data.get("replication"), dict) else "shared"


# --- evidence ---

def need(condition, reason):
    if not condition:
        raise Rejected(reason)


def integer(value, low=None):
    return type(value) is int and (low is None or value >= low)


def same(left, right):
    # JSON text keeps true, 1 and 1.0 apart.
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def evidence(name, report):
    """Observations by key and user ids by client. Says nothing about what the observations mean."""
    case = CASES[name]
    need(isinstance(report, dict), "report is not an object")
    need(not INTERRUPTED & report.keys() and report.get("ok") is True and report.get("stopped") == "steps done"
         and not any(report.get(key) for key in ("kicked", "cancelled", "steps_skipped", "errors")),
         "the run did not complete cleanly")
    problems = report.get("problems", {"errors": 0})
    need(isinstance(problems, dict) and same(problems.get("errors"), 0), "the run reported script errors")

    proof = report.get("replication")
    need(isinstance(proof, dict), "replication is missing")
    for key, value in (("version", 1), ("mode", "isolated"), ("clients", case.clients),
                       ("latency_frames", case.latency or 0), ("worlds", case.clients + 1)):
        need(same(proof.get(key), value), f"replication.{key} is {proof.get(key)!r}")
    for key, low in (("frames", 1), ("delivered", 0), ("pending", 0)):
        need(integer(proof.get(key), low), f"replication.{key} is {proof.get(key)!r}")

    entries = report.get("steps")
    need(isinstance(entries, list) and len(entries) == len(case.acts), "steps are missing")
    values, users = {}, {}
    for index, (item, entry) in enumerate(zip(case.acts, entries), 1):
        where = f"step {index}"
        need(isinstance(entry, dict) and same(entry.get("i"), index) and entry.get("ok") is True
             and not entry.keys() & {"why", "error", "optional", "log_incomplete"} and not entry.get("errors")
             and same(entry.get("times", 1), 1) and same(entry.get("done", 1), 1), f"{where} did not pass")
        if isinstance(item, Pause):
            need(entry.get("wait") == item.seconds and "value" not in entry, f"{where} is not the pause")
            continue
        side = "client" if item.actor else "server"
        need(entry.get("on", side) == side and "wait" not in entry
             and (same(entry.get("as", 1), item.actor) if item.actor else "as" not in entry),
             f"{where} names another actor")
        # A compact report turns a value it cut into text, which fails here too.
        seen = entry.get("value")
        stamps = {"step", "side", "user", "value"} | (set() if item.actor else {"standing"})
        need(isinstance(seen, dict) and seen.keys() == stamps
             and same(seen["step"], index) and isinstance(seen["value"], dict), f"{where} has no observation of its own")
        need(seen["side"] == side, f"{where} ran on {seen['side']!r}")
        if item.actor:
            need(integer(seen["user"]) and seen["user"] != 0
                 and users.setdefault(item.actor, seen["user"]) == seen["user"], f"{where} changed identity")
        else:
            need(same(seen["user"], 0), f"{where} has a local player on the server")
            need(same(seen["standing"], case.clients), f"{where} has {seen['standing']!r} of {case.clients} characters standing")
        values[item.key] = seen["value"]
    need(users.keys() == set(range(1, case.clients + 1)) and len(set(users.values())) == case.clients,
         "clients are missing or share an identity")
    return values, users


def verify(name, report):
    """Return the observations of a run that proves the scenario, or raise Rejected."""
    values, users = evidence(name, report)
    for key, expected in CASES[name].expect(users).items():
        for field, value in expected.items():
            seen = values[key].get(field)
            need(same(seen, value), f"{name}: {key}.{field} is {seen!r}, expected {value!r}")
    return values


def trip(values):
    frames = values["trip"].get("frames")
    need(integer(frames, 0), "the round trip was not timed")
    return frames


def verify_delay(immediate, delayed, latency):
    """Two round trips counted in client frames. The delay applies once in each direction."""
    need(delayed >= 2 * latency - TRIP_SLACK, f"the answer took {delayed} frames for two trips of {latency}")
    need(abs(delayed - immediate - 2 * latency) <= TRIP_SLACK,
         f"latency added {delayed - immediate} frames to two trips of {latency}")


def verify_in_flight(stopped, arrived):
    """The same calls, once with the run ending before they are due and once after."""
    verify_messages(stopped, 0, FIRED)
    verify_messages(arrived, FIRED)
    stopped, arrived = stopped["replication"], arrived["replication"]
    # The new RemoteEvent reached the clients, so the counts above are free of scene changes.
    need(integer(arrived.get("changes_delivered"), 1), "scene changes are not counted apart")
    # Pause(3) alone adds 180 frames.
    need(arrived["frames"] - stopped["frames"] >= 178, "frames do not follow game time")


def verify_messages(report, delivered, pending=0):
    """Remote messages only, one per recipient, with none dropped. Scene changes belong to changes_*."""
    proof = report["replication"]
    seen, expected = [proof["delivered"], proof["pending"], proof.get("dropped", 0)], [delivered, pending, 0]
    need(same(seen, expected), f"delivered, pending and dropped are {seen}, expected {expected}")

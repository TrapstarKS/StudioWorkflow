"""Isolated Play seen from outside: what a server and its clients can prove about each other.

EvidenceTest feeds invented reports to the checks and SelectionTest invents the binary. IsolatedPlayTest runs
play_test on disposable places, from the installed package, a local build or PATH, in that order. A missing
binary skips it. One that cannot isolate clients fails it.

EightClientPlayTest starts nine worlds, so it only runs when asked for, and then a missing binary fails it.
Set SW_TEST_EIGHT_CLIENTS=1 and run:
python -m unittest discover -s tests -p test_replication_multiplayer.py -k EightClientPlayTest -v

To qualify one build, set STUDIOWORKFLOW_PLAY_TEST to its absolute path. That file is used or the run fails.
An empty value counts as unset. unittest still exits with 0 after a skip, so set both variables and require
every scenario as the tools job in .github/workflows/test.yml does:
python -c "import sys, unittest as u; s = u.defaultTestLoader.discover('tests', 'test_replication_multiplayer.py'); r = u.TextTestRunner(verbosity=2).run(s); sys.exit(not r.testsRun or bool(r.skipped) or not r.wasSuccessful())"
"""

from copy import deepcopy
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from xml.etree import ElementTree

from studioworkflow import binaries, playtest, replication


FOLDER = Path(__file__).parent / "fixtures" / "replication"
SPEC = importlib.util.spec_from_file_location("replication_scenarios", FOLDER / "scenarios.py")
scenarios = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scenarios)

OVERRIDE = binaries.OVERRIDES["play_test"]
INCOMPATIBLE = {
    "older": "does not know replication_v1",
    "refused": "refused the isolated run",
    "shared": "answered without isolation evidence",
    "invalid": "returned no valid report",
}


def selected_binary():
    """The play_test to verify. Its absence only skips when no override names a candidate."""
    candidate = os.environ.get(OVERRIDE)
    try:
        binary = Path(playtest.play_binary())
    except RuntimeError as error:
        # A damaged package or a bad override is a fault to show, not a missing binary.
        if candidate or "is not built" not in str(error):
            raise
        raise unittest.SkipTest("play_test is not built") from None
    # The lookup returns an override without looking at the file.
    if candidate and (binary != Path(candidate) or not binary.is_file() or not os.access(binary, os.X_OK)):
        raise AssertionError(f"{OVERRIDE} was not selected or is not an executable file: {candidate}")
    return binary.resolve()


def isolated_report(code, text):
    answer = scenarios.support(code, text)
    if answer != "isolated":
        detail = f": {json.loads(text)['error']}" if answer == "refused" else ""
        raise AssertionError(f"This play_test {INCOMPATIBLE[answer]}{detail}. Nothing was verified.")
    return json.loads(text)


def passing(name):
    """An invented report that satisfies the contract. It is not an observation of any engine."""
    case = scenarios.CASES[name]
    users = {n: -n for n in range(1, case.clients + 1)}
    values = deepcopy(case.expect(users))
    for key, frames in (("client2", 1), ("trip", 1 + 2 * (case.latency or 0))):
        if name.startswith("remote_function"):
            values[key]["frames"] = frames
    entries = []
    for index, item in enumerate(case.acts, 1):
        if isinstance(item, scenarios.Pause):
            entries.append({"i": index, "wait": float(item.seconds), "ok": True})
            continue
        entry = {"i": index, "run": "…", "on": "client" if item.actor else "server", "ok": True,
                 "value": {"step": index, "side": "client" if item.actor else "server",
                           "user": users.get(item.actor, 0), "value": deepcopy(values[item.key])}}
        if item.actor:
            entry["as"] = item.actor
        else:
            entry["value"]["standing"] = case.clients
        entries.append(entry)
    return {"ok": True, "stopped": "steps done", "steps": entries,
            "replication": {"version": 1, "mode": "isolated", "clients": case.clients,
                            "latency_frames": case.latency or 0, "worlds": case.clients + 1,
                            "frames": 600, "delivered": 10, "pending": 0, "dropped": 0,
                            "changes_delivered": 300, "changes_pending": 4}}


def observed(name, report, key):
    index = next(i for i, item in enumerate(scenarios.CASES[name].acts) if getattr(item, "key", None) == key)
    return report["steps"][index]["value"]["value"]


class EvidenceTest(unittest.TestCase):
    def reject(self, name, reason, change):
        report = passing(name)
        change(report)
        with self.assertRaisesRegex(scenarios.Rejected, reason):
            scenarios.verify(name, report)

    def reject_seen(self, name, changes):
        """Each change replaces observed fields and must be reported against the first wrong one."""
        for key, fields in changes:
            with self.subTest(case=name, key=key, fields=fields):
                self.reject(name, rf"^{name}: {key}\.",
                            lambda report: observed(name, report, key).update(fields))

    def test_invented_passing_reports_are_accepted(self):
        for name in scenarios.CASES:
            with self.subTest(case=name):
                scenarios.verify(name, json.loads(json.dumps(passing(name))))
                # The ordinary step report leaves out the side and client 1.
                report = passing(name)
                for entry in report["steps"]:
                    entry.pop("on", None)
                    if entry.get("as") == 1:
                        del entry["as"]
                scenarios.verify(name, report)

    def test_host_contract_accepts_every_scenario(self):
        used = set()
        for name, case in scenarios.CASES.items():
            with self.subTest(case=name):
                used.update(case.scripts)
                logical = scenarios.request(name, "/disposable/place.rbxlx")
                sealed = scenarios.envelope(deepcopy(logical))
                sealed["replication_v1"]["replication"].setdefault("latency_frames", 0)
                self.assertEqual(replication.envelope(logical), sealed)
                self.assertEqual(sealed.keys(), {"replication_v1"})
                for step in logical["steps"]:
                    self.assertNotRegex(step.get("run", ""), r"@[A-Z]+@")
                used.update(item.fixture for item in case.acts if isinstance(item, scenarios.Act))
        self.assertEqual(used, {path.stem for path in FOLDER.glob("*.luau")})

    def test_place_keeps_secrets_and_scripts_in_their_containers(self):
        services = {item.get("class"): item for item in ElementTree.fromstring(scenarios.place())}
        names = {service: [node.text for node in item.iterfind(".//Item/Properties/string[@name='Name']")]
                 for service, item in services.items()}
        self.assertEqual(names["ServerStorage"], ["PlaceSecret"])
        self.assertEqual(names["ServerScriptService"], ["PlaceServer"])
        self.assertEqual(names["ReplicatedStorage"], ["Barrier", "LocalBoard", "Board", "Marker", "Doomed"])
        for name, case in scenarios.CASES.items():
            with self.subTest(case=name):
                sources = [node.text for node in ElementTree.fromstring(scenarios.place(name)).iterfind(
                    ".//ProtectedString[@name='Source']")]
                self.assertEqual(sources, [(FOLDER / f"{script}.luau").read_text(encoding="utf-8")
                                           for script in case.scripts])

    def test_characters_need_a_floor_under_them_for_the_whole_run(self):
        for name in scenarios.CASES:
            with self.subTest(case=name):
                parts = ElementTree.fromstring(scenarios.place(name)).findall("Item[@class='Workspace']/Item")
                self.assertEqual([part.get("class") for part in parts], ["SpawnLocation"])
                self.assertEqual(parts[0].findtext("Properties/bool[@name='Anchored']"), "true")
                size = parts[0].find("Properties/Vector3[@name='size']")
                self.assertGreaterEqual(min(float(size.findtext(axis)) for axis in "XZ"), 64)
        # One of them fell, all did, and one appeared twice. Only the server can tell.
        for standing in (1, 0, 3, None, True, 2.0):
            with self.subTest(standing=standing):
                self.reject("local_changes", "step 5 has .* of 2 characters standing",
                            lambda r: r["steps"][4]["value"].update(standing=standing))
        self.reject("local_changes", "step 5 has no observation of its own",
                    lambda r: r["steps"][4]["value"].pop("standing"))
        self.reject("local_changes", "step 2 has no observation of its own",
                    lambda r: r["steps"][1]["value"].update(standing=2))

    def test_incomplete_runs_prove_nothing(self):
        def step(**fields):
            return lambda report: report["steps"][1].update(fields)

        for change in (lambda r: r.update(ok=False), lambda r: r.update(ok=1), lambda r: r.pop("ok"),
                       lambda r: r.update(stopped="time cap"), lambda r: r.pop("stopped"),
                       lambda r: r.update(error="lost"), lambda r: r.update(log_incomplete={}),
                       lambda r: r.update(failed_step=2), lambda r: r.update(steps_skipped=1),
                       lambda r: r.update(kicked=[{}]), lambda r: r.update(runs=[]),
                       lambda r: r.update(errors=[{"message": "x"}]), lambda r: r.update(problems={"errors": 1}),
                       lambda r: r.update(problems={})):
            self.reject("local_changes", "complete cleanly|script errors", change)
        for change in (lambda r: r["steps"].pop(), lambda r: r["steps"].clear(), lambda r: r.pop("steps"),
                       lambda r: r["steps"].append(deepcopy(r["steps"][-1]))):
            self.reject("local_changes", "steps are missing", change)
        for change in (step(ok=False), step(ok=None), step(optional=True), step(why="late"), step(errors=1),
                       step(i=True), step(i=3), step(times=2, done=1), step(log_incomplete={})):
            self.reject("local_changes", "step 2 did not pass", change)
        self.reject("remote_event", "step 6 is not the pause", lambda r: r["steps"][5].update(wait=0))

    def test_each_observation_belongs_to_its_step_and_its_client(self):
        def value(**fields):
            return lambda report: report["steps"][1]["value"].update(fields)

        for change in (lambda r: r["steps"][1].pop("value"), value(step=1), value(step=True), value(value=None),
                       lambda r: r["steps"][1].update(value='{"step":2,… [90 more characters]'),
                       lambda r: r["steps"][1]["value"].pop("side"),
                       # A cached answer from another step.
                       lambda r: r["steps"][1].update(value=deepcopy(r["steps"][0]["value"]))):
            self.reject("roster", "step 2 has no observation of its own", change)
        for side in ("server", "serverclient", ""):
            self.reject("roster", "step 2 ran on", value(side=side))
        self.reject("roster", "step 2 names another actor", lambda r: r["steps"][1].update({"as": 2}))
        self.reject("roster", "step 2 names another actor", lambda r: r["steps"][1].update(on="server"))
        self.reject("roster", "step 1 names another actor", lambda r: r["steps"][0].update({"as": 1}))
        self.reject("roster", "step 1 has a local player", lambda r: r["steps"][0]["value"].update(user=-1))
        for user in (0, None, "-1", True):
            self.reject("roster", "step 2 changed identity", value(user=user))
        self.reject("roster", "step 4 changed identity", lambda r: r["steps"][3]["value"].update(user=-2))

        def one_player(report):
            for entry in report["steps"]:
                if entry["on"] == "client":
                    entry["value"]["user"] = -1
        self.reject("roster", "share an identity", one_player)

    def test_counters_must_be_present_exact_and_integer(self):
        self.reject("roster", "replication is missing", lambda r: r.pop("replication"))
        self.reject("roster", "replication is missing", lambda r: r.update(replication=True))
        for key, values in (
                ("version", (None, 2, True, 1.0, "1")), ("mode", (None, "shared", True)),
                ("clients", (None, 1, 2.0, "2")), ("latency_frames", (None, 1, False, 0.0)),
                # One world for everybody, or one per client with the server inside.
                ("worlds", (None, 1, 2, 3.0, "3")), ("frames", (None, 0, -1, True, 600.0)),
                ("delivered", (None, -1, False, 1.5)), ("pending", (None, -1, False, "0"))):
            for value in values:
                with self.subTest(key=key, value=value):
                    self.reject("roster", rf"replication\.{key} is", lambda r: r["replication"].update({key: value}))

    def test_one_shared_world_cannot_pass_by_relabelling_its_counters(self):
        leaked = {"marker": "client1", "child": True, "doomed": False}
        self.reject_seen("local_changes", (
            ("written_server", leaked), ("written2", leaked), ("delta_server", leaked), ("delta2", leaked),
            ("kept1", {"marker": "client2"}), ("kept_server", {"marker": "client2"}), ("final2", {"child": True})))
        self.reject_seen("roster", (("boots_server", {"client": 2, "owner": -2}), ("boots1", {"client": 2}),
                                    ("boots1", {"owner": -2}), ("client2", {"isLocal": False}),
                                    ("client1", {"ids": [-1]}), ("client2", {"seats": [-2, -1, 0]})))
        self.reject_seen("instances", (("client1", {"serverMarker": "client1"}), ("client1", {"serverHidden": "Instance"}),
                                       ("client2", {"clientSecret": "Instance"}), ("client2", {"clientSame": False})))

    def test_server_containers_must_be_empty_for_clients_and_full_for_the_server(self):
        self.reject_seen("containers", (
            ("hide1", {"known": 1}), ("hide2", {"visible": 1}), ("hide1", {"visible": False}),
            # Without the server seeing them, an empty client proves nothing.
            ("hide_server", {"known": 0}), ("reveal2", {"shared": "none"}), ("withdraw1", {"shared": "revealed"})))

    def test_old_or_missing_server_changes_are_not_accepted(self):
        self.reject_seen("local_changes", (
            ("delta1", {"delta": "none"}), ("delta2", {"delta": "none"}), ("final1", {"marker": "client1"}),
            ("final2", {"marker": "server-1"}),
            # A second snapshot would undo what only client 1 changed.
            ("delta1", {"marker": "server-1"}), ("delta1", {"child": False}), ("delta1", {"doomed": True}),
            # The write itself must have happened, or nobody else could have seen it.
            ("write1", {"marker": "server-1"}), ("write1", {"child": False})))
        self.reject_seen("crate", (
            ("create2", {"crates": 0, "state": "none"}), ("change1", {"state": "created"}), ("change1", {"old": True}),
            ("change2", {"crates": 2}), ("change2", {"tag": 0}), ("change_server", {"tag": -1}),
            ("change2", {"tag": -1}), ("destroy1", {"crates": 1, "state": "changed"})))

    def test_events_need_the_real_sender_the_right_client_and_order(self):
        first, second = scenarios.ROUTED[1], scenarios.ROUTED[2]
        self.reject_seen("remote_event", (
            ("client1", {"trace": second}), ("client2", {"trace": first}), ("client1", {"trace": ""}),
            ("client1", {"trace": "all/2;end/5;"}), ("client1", {"trace": "second/1;" + first}),
            ("client2", {"trace": "all/2;second/1;second/4;end/5;"}), ("client2", {"trace": second + "end/5;"})))
        sent = observed("remote_event", passing("remote_event"), "server")["trace"]
        calls = sent.split(";")[:-1]
        for trace in ("", ";".join(calls[:-1]) + ";", sent + calls[-1] + ";",
                      ";".join([calls[1], calls[0], *calls[2:]]) + ";",
                      # The forged payload taken for the sender, and one sender for everything.
                      re.sub(r"(-\d)/(\d)/(-\d)/", r"\3/\2/\1/", sent), sent.replace("-2/1/-1", "-1/1/-1")):
            self.reject_seen("remote_event", (("server", {"trace": trace}),))

    def test_function_answers_cannot_be_shared_or_swapped(self):
        self.reject_seen("remote_function", (
            ("client2", {"owner": -1, "token": "alpha"}), ("client2", {"owner": -1}), ("client2", {"token": "alpha"}),
            ("client1", {"trace": "true/-2/beta;"}), ("client1", {"trace": ""}),
            ("client1", {"trace": "true/-1/alpha;true/-1/alpha;"}), ("client1", {"trace": "false/lost/nil;"}),
            ("other2", {"trace": "true/-1/alpha;"}),
            # Answers one after the other never had a chance to cross.
            ("server", {"trace": "start/alpha/-1;finish/alpha/-1;start/beta/-2;finish/beta/-2;"})))

    def test_latency_applies_once_in_each_direction(self):
        for frames in (None, True, -1, 25.0):
            with self.subTest(frames=frames), self.assertRaisesRegex(scenarios.Rejected, "not timed"):
                scenarios.trip({"trip": {"frames": frames}})
        for immediate, delayed in ((1, 25), (0, 24), (2, 24), (0, 26)):
            scenarios.verify_delay(immediate, delayed, 12)
        # Ignored, applied in one direction, applied twice, and a slow run without any latency.
        for immediate, delayed in ((1, 1), (1, 13), (1, 49), (25, 25)):
            with self.subTest(immediate=immediate, delayed=delayed), self.assertRaises(scenarios.Rejected):
                scenarios.verify_delay(immediate, delayed, 12)

    def test_queued_messages_are_not_deliveries(self):
        def counters(delivered, pending, frames, dropped=0, changes=300):
            return {"replication": {"delivered": delivered, "pending": pending, "dropped": dropped, "frames": frames,
                                    "changes_delivered": changes, "changes_pending": 40}}

        early, arrived = counters(0, 7, 300), counters(7, 0, 600)
        self.assertEqual(scenarios.FIRED, 7)
        # The scene may have any number of changes on the way.
        scenarios.verify_in_flight(early, arrived)
        for stopped, late, reason in (
                # Counted when sent, counted once per call, counted twice, or lost.
                (counters(7, 0, 300), arrived, "expected .0, 7, 0"), (counters(0, 5, 300), arrived, "expected .0, 7, 0"),
                (counters(7, 7, 300), arrived, "expected .0, 7, 0"), (counters(0, 6, 300, 1), arrived, "expected .0, 7, 0"),
                (early, counters(7, 7, 600), "expected .7, 0, 0"), (early, counters(6, 0, 600, 1), "expected .7, 0, 0"),
                # Scene changes taken for messages, in the queue and after it.
                (counters(0, 47, 300), arrived, "expected .0, 7, 0"), (early, counters(307, 0, 600), "expected .7, 0, 0"),
                (early, counters(7, 40, 600), "expected .7, 0, 0"),
                (early, counters(7, 0, 600, changes=0), "not counted apart"),
                (early, counters(7, 0, 600, changes=None), "not counted apart"),
                (counters(0, 7, 600), arrived, "game time")):
            with self.subTest(stopped=stopped, late=late), self.assertRaisesRegex(scenarios.Rejected, reason):
                scenarios.verify_in_flight(stopped, late)
        self.reject_seen("arrived", (("early1", {"trace": scenarios.ROUTED[1]}), ("late2", {"trace": ""}),
                                     ("late1", {"trace": scenarios.ROUTED[2]})))

    def test_eight_clients_need_both_ends_apart_and_every_call_accounted_for(self):
        name = "eight_clients"
        first, last, other = (observed(name, passing(name), f"client{n}")["calls"] for n in (1, 8, 4))
        self.assertEqual((first, last, other),
                         (["all/2", "first/3", "end/4"], ["last/1", "all/2", "end/4"], ["all/2", "end/4"]))
        answers = observed(name, passing(name), "server")["calls"]
        self.assertEqual(len(answers), 8)
        self.reject_seen(name, (
            # The ends of the range taken for a neighbour, or cut off by a smaller limit.
            ("client1", {"first": -2}), ("client8", {"last": -7}), ("client8", {"last": 0}),
            ("client8", {"isLocal": False}), ("server", {"players": 7}), ("client4", {"players": 1}),
            # The last local write seen by everybody, by a neighbour and by the server.
            ("client1", {"marker": "-8"}), ("client5", {"mine": ["Only-4", "Only-5"]}),
            ("server", {"marker": "-8"}), ("server", {"mine": ["Only-1"]}),
            # No local write, or no server change: the absence of a leak would mean nothing.
            ("client8", {"marker": "place"}), ("client8", {"mine": []}), ("client3", {"delta": "none"}),
            # A directed call sent to all, to the neighbour, to nobody, twice or out of order.
            ("client2", {"calls": last}), ("client7", {"calls": last}), ("client2", {"calls": first}),
            ("client1", {"calls": other}), ("client8", {"calls": other}), ("client8", {"calls": last[:1] + last}),
            ("client8", {"calls": [last[1], last[0], last[2]]}), ("client1", {"calls": ["missing"]}),
            # An answer lost, repeated, or credited to another client.
            ("server", {"calls": answers[:-1]}), ("server", {"calls": sorted(answers + answers[-1:])}),
            ("server", {"calls": ["-1/2/-8/2", *answers[1:]]}), ("server", {"calls": answers[:1] * 8})))
        self.reject(name, "step 9 changed identity|share an identity",
                    lambda r: r["steps"][8]["value"].update(user=-7))
        self.reject(name, "step 9 names another actor", lambda r: r["steps"][8].update({"as": 7}))
        self.reject(name, r"replication\.worlds is 8", lambda r: r["replication"].update(worlds=8))
        self.reject(name, r"replication\.clients is 7", lambda r: r["replication"].update(clients=7))

    def test_every_message_is_accounted_for(self):
        def counters(*values):
            return {"replication": dict(zip(("delivered", "pending", "dropped"), values))}

        total = scenarios.CROWD_MESSAGES
        self.assertEqual(total, 26)
        for report in (counters(total, 0, 0), counters(total, 0)):
            scenarios.verify_messages(report, total)
        for values in ((total - 1, 1, 0), (total - 1, 0, 1), (total + 1, 0, 0), (total, 1, 0), (total, 0, 1),
                       (total, 0, None)):
            with self.subTest(values=values), self.assertRaisesRegex(scenarios.Rejected, "delivered, pending"):
                scenarios.verify_messages(counters(*values), total)

    def test_an_incompatible_binary_is_not_a_missing_one(self):
        for error, expected in ((RuntimeError("play_test is not built; run: cargo build"), unittest.SkipTest),
                                (RuntimeError("Cannot verify play_test: Installed SHA-256 mismatch"), RuntimeError),
                                (RuntimeError("Set STUDIOWORKFLOW_PLAY_TEST to an absolute path"), RuntimeError)):
            with self.subTest(error=str(error)), mock.patch.object(playtest, "play_binary", side_effect=error), \
                    mock.patch.dict(os.environ, {OVERRIDE: ""}), self.assertRaises(expected):
                selected_binary()
        answers = (
            (1, '{"error":"file is required"}', "older"), (1, '{"error":"replication_v1 is unavailable"}', "refused"),
            (0, '{"ok":true,"stopped":"steps done","steps":[]}', "shared"), (0, '{"ok":true,"replication":true}', "shared"),
            (0, "", "invalid"), (1, "", "invalid"), (0, "[]", "invalid"), (0, '{"error":"file is required"}', "invalid"),
            (1, '{"error":""}', "invalid"), (3, json.dumps(passing("roster")), "invalid"))
        for code, text, answer in answers:
            with self.subTest(code=code, text=text[:40]):
                self.assertEqual(scenarios.support(code, text), answer)
                with self.assertRaisesRegex(AssertionError, INCOMPATIBLE[answer]):
                    isolated_report(code, text)
        self.assertEqual(isolated_report(0, json.dumps(passing("roster"))), passing("roster"))


class NativePlay(unittest.TestCase):
    first = None

    @classmethod
    def setUpClass(cls):
        cls.binary = selected_binary()
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        cls.place = cls.root / "replication.rbxlx"
        cls.place.write_text(scenarios.place(cls.first), encoding="utf-8")
        cls.reports = {}
        # One clear failure here instead of one per scenario.
        cls.report(cls.first)

    @classmethod
    def invoke(cls, payload):
        env = {key: value for key, value in os.environ.items()
               if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL"}}
        env.update(dict.fromkeys(("HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR"), str(cls.root)))
        env.update(KIU_LOCAL_STORES="1", RAYON_NUM_THREADS="1")
        result = subprocess.run([str(cls.binary)], cwd=cls.root, env=env, input=json.dumps(payload),
                                capture_output=True, text=True, encoding="utf-8", timeout=120,
                                creationflags=playtest.NO_WINDOW)
        return result.returncode, result.stdout

    @classmethod
    def report(cls, name):
        if name not in cls.reports:
            logical = scenarios.request(name, cls.place)
            cls.reports[name] = isolated_report(*cls.invoke(scenarios.envelope(logical)))
        return cls.reports[name]

    def verify(self, name):
        report = self.report(name)
        steps = report.get("steps")
        failed = [entry for entry in steps if entry.get("ok") is not True] if isinstance(steps, list) else steps
        self.assertEqual(failed, [], name)
        return scenarios.verify(name, report)


class IsolatedPlayTest(NativePlay):
    first = "roster_one"

    def test_host_accepts_the_real_reports(self):
        for name in ("roster_one", "remote_event"):
            with self.subTest(case=name):
                report = self.report(name)
                self.assertTrue(report["ok"])
                replication.require_report(scenarios.request(name, self.place), report)

    def test_each_client_has_its_own_identity_and_scripts(self):
        for name in ("roster_one", "roster", "roster_three"):
            with self.subTest(case=name):
                self.verify(name)

    def test_server_containers_never_reach_a_client(self):
        self.verify("containers")

    def test_server_creation_change_and_removal_reach_every_client(self):
        self.verify("crate")

    def test_local_changes_stay_in_one_client_across_server_changes(self):
        self.verify("local_changes")

    def test_events_keep_order_recipient_and_real_sender(self):
        self.verify("remote_event")

    def test_overlapping_functions_answer_their_own_caller(self):
        self.verify("remote_function")

    def test_function_latency_is_paid_in_both_directions(self):
        immediate, delayed = self.verify("remote_function"), self.verify("remote_function_delayed")
        scenarios.verify_delay(scenarios.trip(immediate), scenarios.trip(delayed), scenarios.LATENCY)

    def test_messages_in_flight_are_pending_until_they_arrive(self):
        self.verify("in_flight")
        self.verify("arrived")
        scenarios.verify_in_flight(self.report("in_flight"), self.report("arrived"))

    def test_instances_resolve_in_the_receiving_world(self):
        self.verify("instances")

    def test_a_real_shared_play_fails_the_same_scenario(self):
        name = "local_changes"
        code, text = self.invoke({"file": str(self.place), "players": 2, "allow_http": False,
                                  "steps": scenarios.steps(name)})
        self.assertEqual(code, 0)
        self.assertEqual(scenarios.support(code, text), "shared")
        report = json.loads(text)
        self.assertTrue(report["ok"])
        # The control is only useful while the leak is real.
        self.assertEqual(observed(name, report, "written2")["marker"], "client1")
        with self.assertRaisesRegex(scenarios.Rejected, "replication is missing"):
            scenarios.verify(name, report)
        report["replication"] = passing(name)["replication"]
        with self.assertRaises(scenarios.Rejected):
            scenarios.verify(name, report)

    def test_invalid_or_ambiguous_requests_are_refused(self):
        valid = scenarios.request("roster", self.place)
        saves = self.root / "saves"
        run = valid["steps"][0]["run"]

        def logical(**fields):
            return scenarios.envelope({**valid, **fields})

        def spec(**fields):
            merged = {**valid["replication"], **fields}
            return logical(replication={key: value for key, value in merged.items() if value is not ...})

        refused = {
            "envelope": ({"replication_v1": None}, {"replication_v1": {}}, {"replication_v1": [valid]}),
            "outer field": ({**logical(), "file": str(self.place)}, {**logical(), "players": 2}),
            "file": (logical(file=None), logical(file=str(self.root / "missing.rbxlx"))),
            "mode": (spec(mode="shared"), spec(mode=...), spec(mode=True)),
            "clients": tuple(spec(clients=value) for value in (..., 0, 9, -1, True, 1.5, "2")),
            "latency": tuple(spec(latency_frames=value) for value in (-1, 121, True, 0.5, "1")),
            "unknown option": (spec(players=2),),
            "other modes": (logical(players=2), logical(profile_dir=str(saves)), logical(allow_http=True),
                            logical(device="pc"), logical(replication_v1=valid)),
            "steps": (logical(steps=[]), logical(steps=[{"capture": True}]),
                      *(logical(steps=[{"run": run, "on": "client", "as": value}]) for value in (0, 3, True, 1.5))),
        }
        for label, payloads in refused.items():
            for index, payload in enumerate(payloads):
                with self.subTest(label, index=index):
                    code, text = self.invoke(payload)
                    # setUpClass ruled out an older binary, so "file is required" is a refusal here too.
                    self.assertIn(scenarios.support(code, text), ("refused", "older"), text[:300])
        self.assertFalse(saves.exists())


@unittest.skipUnless(os.environ.get("SW_TEST_EIGHT_CLIENTS") == "1", "set SW_TEST_EIGHT_CLIENTS=1 to start nine worlds")
class EightClientPlayTest(NativePlay):
    first = "eight_clients"

    @classmethod
    def setUpClass(cls):
        try:
            super().setUpClass()
        except unittest.SkipTest as reason:
            raise AssertionError(f"Eight clients were asked for and not verified: {reason}") from None

    def test_first_and_last_client_stay_apart_from_the_rest(self):
        self.verify(self.first)
        report = self.report(self.first)
        scenarios.verify_messages(report, scenarios.CROWD_MESSAGES)
        replication.require_report(scenarios.request(self.first, self.place), report)


class SelectionTest(unittest.TestCase):
    """Which play_test the native classes take and what they do without it. Starts no process."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.packaged = self.executable("package")
        self.installed = self.enterContext(mock.patch("studioworkflow.prebuilt.installed", return_value=self.packaged))
        self.process = self.enterContext(mock.patch.object(subprocess, "run"))
        self.answer(1, '{"error":"file is required"}')

    def executable(self, folder):
        path = self.root / folder / binaries.file_name("play_test")
        path.parent.mkdir()
        path.write_bytes(b"")
        path.chmod(0o700)
        return path

    def answer(self, code, text):
        self.process.return_value = SimpleNamespace(returncode=code, stdout=text)

    def attempt(self, base, override=""):
        """What unittest reports for a native class. A subclass keeps the outcome away from the real run."""
        case = type("Attempt", (base,), {"__module__": __name__, "__unittest_skip__": False})
        result = unittest.TestResult()
        with mock.patch.dict(os.environ, {OVERRIDE: str(override)}):
            unittest.defaultTestLoader.loadTestsFromTestCase(case).run(result)
        return result

    def assert_failed(self, result, reason):
        self.assertEqual((result.testsRun, result.skipped, len(result.errors)), (0, [], 1))
        self.assertRegex(result.errors[0][1], reason)

    def test_only_an_optional_run_skips_without_a_binary(self):
        error = RuntimeError("play_test is not built; run: cargo build")
        with mock.patch.object(playtest, "play_binary", side_effect=error):
            optional = self.attempt(IsolatedPlayTest)
            self.assertEqual((len(optional.skipped), optional.errors), (1, []))
            self.assert_failed(self.attempt(EightClientPlayTest), "Eight clients were asked for")
            for base in (IsolatedPlayTest, EightClientPlayTest):
                with self.subTest(base=base.__name__):
                    self.assert_failed(self.attempt(base, self.root / "candidate"), "play_test is not built")
        self.process.assert_not_called()

    def test_without_an_override_the_verified_package_is_the_one_tested(self):
        self.assert_failed(self.attempt(IsolatedPlayTest), INCOMPATIBLE["older"])
        self.assertEqual(self.process.call_args.args[0], [str(self.packaged)])
        self.process.reset_mock()
        self.installed.side_effect = RuntimeError("Cannot verify play_test: Installed SHA-256 mismatch")
        self.assert_failed(self.attempt(IsolatedPlayTest), "SHA-256 mismatch")
        self.process.assert_not_called()

    def test_an_unusable_candidate_fails_before_anything_starts(self):
        refused = [(self.root / "absent" / "play_test", "not an executable file"), (self.root, "not an executable file"),
                   ("play_test", "absolute path"), (os.path.join(".", "play_test"), "absolute path"), (" ", "absolute path")]
        if os.name != "nt":
            denied = self.executable("denied")
            denied.chmod(0o600)
            refused.append((denied, "not an executable file"))
        for base in (IsolatedPlayTest, EightClientPlayTest):
            for override, reason in refused:
                with self.subTest(base=base.__name__, override=str(override)):
                    self.assert_failed(self.attempt(base, override), reason)
            # A lookup that prefers the package would verify the wrong file.
            with self.subTest(base=base.__name__), \
                    mock.patch.object(playtest, "play_binary", return_value=self.packaged):
                self.assert_failed(self.attempt(base, self.executable(base.__name__)), "was not selected")
        self.installed.assert_not_called()
        self.process.assert_not_called()

    def test_a_candidate_without_evidence_fails_and_never_falls_back(self):
        candidate = self.executable("candidate")
        answers = (("older", 1, '{"error":"file is required"}'), ("refused", 1, '{"error":"replication_v1 is unavailable"}'),
                   ("shared", 0, '{"ok":true,"stopped":"steps done","steps":[]}'), ("invalid", 0, ""))
        for base in (IsolatedPlayTest, EightClientPlayTest):
            for answer, code, text in answers:
                with self.subTest(base=base.__name__, answer=answer):
                    self.answer(code, text)
                    self.assert_failed(self.attempt(base, candidate), INCOMPATIBLE[answer])
            with self.subTest(base=base.__name__, answer="not started"):
                self.process.side_effect = OSError("not a native executable")
                self.assert_failed(self.attempt(base, candidate), "not a native executable")
            self.process.side_effect = None
        self.assertEqual({tuple(call.args[0]) for call in self.process.call_args_list}, {(str(candidate),)})
        self.installed.assert_not_called()

    def test_a_candidate_with_evidence_runs_every_eight_client_check(self):
        candidate, name = self.executable("candidate"), "eight_clients"
        report = passing(name)
        report["replication"]["delivered"] = scenarios.CROWD_MESSAGES
        for entry, step in zip(report["steps"], scenarios.steps(name)):
            entry["run"] = step["run"][:79] + "…"
        self.answer(0, json.dumps(report))
        result = self.attempt(EightClientPlayTest, candidate)
        self.assertEqual((result.testsRun, result.skipped, result.errors, result.failures), (1, [], [], []))
        self.process.assert_called_once()
        self.assertEqual(self.process.call_args.args[0], [str(candidate)])


if __name__ == "__main__":
    unittest.main()

"""What counts as synced, the order of automatic deliveries and a busy index, without a Studio."""
from contextlib import contextmanager
import sqlite3
import time
import unittest
from unittest.mock import patch

import test_workflow as fixtures
from studioworkflow import bridge, sync_requires
from studioworkflow.bridge import ApplyConflict, WorkspaceUnavailable, atomic_write, digest, read_text

CONNECT = sqlite3.connect
SHARED = "ReplicatedStorage/Shared/"
RULES = SHARED + "Rules.luau"
CONTRACTS = SHARED + "Contracts.luau"
USES_RULES = "local Rules = require(script.Parent.Rules)\nreturn Rules{}\n"


def impatient(*args, **kwargs):
    kwargs["timeout"] = 0.05  # seconds; the bridge waits 10 for the write lock
    return CONNECT(*args, **kwargs)


class SyncCase(unittest.TestCase):
    post = fixtures.WorkflowTest.post

    def setUp(self):
        fixtures.WorkflowTest.setUp(self)
        self.workspace.config.update(auto_sync=True, sync_debounce_seconds=0)
        self.now = time.time()

    def script(self, path, source="return {}\n"):
        return {"path": path, "source": source, "instance_path": path.split(".")[0].replace("/", "."),
                "metadata": {"instance_id": "id-" + path}, "sync_status": "Bridge"}

    def place(self, *scripts):
        """A complete inventory of a place holding these scripts."""
        self.post("/snapshot/start", count=len(scripts))
        self.post("/snapshot/batch", scripts=list(scripts))
        self.post("/snapshot/finish")

    def save(self, path, source):
        atomic_write(self.workspace.work_file("main", path), source)

    def tick(self):
        self.now += 1
        return self.workspace.auto_sync(self.now)

    def queued(self):
        with self.workspace.connect() as connection:
            return [row["path"] for row in connection.execute(
                "SELECT path FROM operations WHERE state IN ('queued','delivered') ORDER BY created")]

    def sync(self, path):
        with self.workspace.connect() as connection:
            row = connection.execute("SELECT state,detail FROM autosync WHERE place='main' AND path=?", (path,)).fetchone()
        return tuple(row) if row else None

    def deliver(self):
        """The observer applies the queued operation and reports the source it now holds."""
        job = self.post("/heartbeat")["operations"][0]
        self.post("/changes", scripts=[self.script(job["path"], job["source"])])
        self.post("/operation/result", id=job["id"], outcome="applied")
        return job["path"]

    def count(self, table):
        with self.workspace.connect() as connection:
            return connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def refuse(self, path, code, module, **options):
        """An explicit apply that is refused whole: no operation, event, hold or status row changes."""
        tables = ("operations", "events", "leases", "autosync", "file_bases")
        before = [self.count(table) for table in tables]
        with self.assertRaises(ApplyConflict) as caught:
            self.workspace.queue_apply("main", path, **options)
        self.assertEqual([self.count(table) for table in tables], before)
        details = caught.exception.details
        self.assertEqual((details["code"], details["module"], details["place"], details["path"]),
                         (code, module, "main", path))
        return str(caught.exception), details

    def changes(self):
        result = self.workspace.changes("main")
        return {change["path"]: change for change in result["changes"]}, result["inventory"]

    @contextmanager
    def other_process(self):
        """Holds the index write lock as a second StudioWorkflow process does."""
        connection = CONNECT(self.workspace.database, timeout=0.05, isolation_level=None)
        try:
            connection.execute("BEGIN IMMEDIATE")
            with patch("studioworkflow.bridge.sqlite3.connect", impatient):
                yield
        finally:
            connection.close()


class RequireTargetsTest(unittest.TestCase):
    def test_chains_from_script_game_and_locals_bound_once(self):
        source = """
            local ReplicatedStorage = game:GetService("ReplicatedStorage")
            local Shared = ReplicatedStorage:WaitForChild("Shared")
            local Rules = require(Shared.TierListRules)
            local Contracts = require(ReplicatedStorage.Shared:WaitForChild("Contracts", 5))
            local Profiles = require(game.ServerStorage["Data Store"].Profiles)
            local Map = require(workspace.Map:FindFirstChild("Config"))
            local Sibling = require(script.Parent.Sibling)
            local Child = require(script.Child)
            local Up = require(script.Parent.Parent.Config)
            if Rules == Contracts then return require(script.Parent["Late-Bound"]) end
        """
        self.assertEqual(sync_requires.targets("ReplicatedStorage/Shared/Host.luau", source), [
            "ReplicatedStorage/Config.luau",
            "ReplicatedStorage/Shared/Contracts.luau",
            "ReplicatedStorage/Shared/Host/Child.luau",
            "ReplicatedStorage/Shared/Late-Bound.luau",
            "ReplicatedStorage/Shared/Sibling.luau",
            "ReplicatedStorage/Shared/TierListRules.luau",
            "ServerStorage/Data Store/Profiles.luau",
            "Workspace/Map/Config.luau",
        ])

    def test_the_script_kind_and_escaped_names_keep_the_plugin_spelling(self):
        for path, source, expected in (
            ("ServerScriptService/Main.server.luau", "require(script.Parent.Lib)", ["ServerScriptService/Lib.luau"]),
            ("StarterGui/Hud.local.luau", "require(script.Widgets)", ["StarterGui/Hud/Widgets.luau"]),
            ("ReplicatedStorage/Lib/Sub.luau", "require(script.Parent)", ["ReplicatedStorage/Lib.luau"]),
            ("ReplicatedStorage/My%2EPkg/Init.luau", "require(script.Parent.Rules)",
             ["ReplicatedStorage/My%2EPkg/Rules.luau"]),
            ("ReplicatedStorage/A~2/B.luau", "require(script.Parent.C)", ["ReplicatedStorage/A~2/C.luau"]),
        ):
            with self.subTest(path=path):
                self.assertEqual(sync_requires.targets(path, source), expected)

    def test_comments_and_strings_are_not_code(self):
        source = "\n".join((
            "-- require(script.Parent.One)",
            "--[[ require(script.Parent.Two) ]]",
            "--[==[ require(script.Parent.Three) ]] ]==]",
            'local text = "require(script.Parent.Four)"',
            "local long = [[ require(script.Parent.Five) ]]",
            "local template = `require(script.Parent.Six)`",
            "local quoted = 'it\\'s require(script.Parent.Seven)'",
            "return require(script.Parent.Real) -- require(script.Parent.Eight)",
        ))
        self.assertEqual(sync_requires.targets(CONTRACTS, source), [SHARED + "Real.luau"])

    def test_what_cannot_be_read_statically_is_left_out(self):
        for source in (
            "require(script.Parent[name])",
            "require(script.Parent:FindFirstChild('Rules', true))",
            "require(script.Parent:WaitForChild(name))",
            "require(script.Parent.Rules :: any)",
            "require(Modules.Rules)",
            "local function load(Shared) return require(Shared.Rules) end",
            "require(12345)",
            "require('./Rules')",
            "require(script)",
            "require(game)",
            "require(game.ReplicatedStorage)",
            "require(game.Parent.Rules)",
            "require(script.Parent['a.b'])",
            "require(script.Parent['with\\\\escape'])",
            "require(script.Parent.CON)",
            "require(script.Parent['trailing '])",
            "loader.require(script.Parent.Rules)",
            "loader:require(script.Parent.Rules)",
            "local function require(module) return module end",
            "require(script.Parent.Rules, extra)",
            "local Shared = script.Parent\nShared = script.Parent.Parent\nrequire(Shared.Rules)",
            "local Shared = script.Parent or script\nrequire(Shared.Rules)",
            "local Shared = script.Parent :: Folder\nrequire(Shared.Rules)",
            "local Shared = script.Parent\nlocal Shared = script\nrequire(Shared.Rules)",
            "local Shared = script.Parent\nlocal function load(Shared) return require(Shared.Rules) end",
            "local Shared = script.Parent\nlocal load = function<T>(Shared: T) return require(Shared.Rules) end",
            "local Shared = script.Parent\nfor _, Shared in list do require(Shared.Rules) end",
            "local Shared = script.Parent\nShared, other = other, Shared\nrequire(Shared.Rules)",
            "local Shared: Folder = script.Parent\nrequire(Shared.Rules)",
            "local Shared = game:GetService(name)\nrequire(Shared.Rules)",
            "local Shared = script:GetService('ReplicatedStorage')\nrequire(Shared.Rules)",
            "",
        ):
            with self.subTest(source=source):
                self.assertEqual(sync_requires.targets(CONTRACTS, source), [])

    def test_broken_source_is_read_as_far_as_it_goes(self):
        source = "--[[ never closed\nlocal a = 'open\nrequire(script.Parent.A)\nrequire(script.Parent.\n"
        self.assertEqual(sync_requires.targets(CONTRACTS, source), [SHARED + "A.luau"])


class ChangesTest(SyncCase):
    def test_a_file_equal_to_the_place_is_not_listed(self):
        self.place(self.script(RULES))
        changes, inventory = self.changes()
        self.assertEqual(changes, {})
        self.assertEqual(inventory["state"], "current")
        self.assertLess(inventory["age_seconds"], 20)

    def test_every_listed_file_says_why_it_is_not_the_place(self):
        held = SHARED + "Held.luau"
        gone = SHARED + "Gone.luau"
        stub = SHARED + "Stub.luau"
        new = SHARED + "New.luau"
        self.place(self.script(RULES), self.script(held), self.script(gone))
        self.save(RULES, "return { edited = true }\n")
        self.workspace.checkout("main", held)
        self.workspace.checkout("main", gone)
        self.save(stub, "return { complete = true }\n")
        self.save(new, "return { new = true }\n")
        self.post("/changes", scripts=[self.script(held, "return { studio = true }\n"), self.script(stub, "return nil\n")],
                  deleted=[gone])
        self.post("/heartbeat")
        changes, inventory = self.changes()
        self.assertEqual(inventory["state"], "current")
        self.assertEqual({path: change["state"] for path, change in changes.items()}, {
            RULES: "modified", held: "place_ahead", gone: "deleted_in_studio", stub: "unbased", new: "local_only"})
        self.assertEqual(changes[RULES], {
            "path": RULES, "state": "modified", "local_hash": digest("return { edited = true }\n"),
            "baseline_hash": digest("return {}\n"), "studio_changed": False})
        self.assertTrue(changes[held]["studio_changed"])
        self.assertEqual(changes[held]["local_hash"], changes[held]["baseline_hash"])
        self.assertEqual(changes[stub], {
            "path": stub, "state": "unbased", "local_hash": digest("return { complete = true }\n"),
            "studio_hash": digest("return nil\n")})
        self.assertEqual(changes[new], {"path": new, "state": "local_only", "local_hash": digest("return { new = true }\n")})
        # Nothing was overwritten on either side while telling them apart.
        self.assertEqual(read_text(self.workspace.work_file("main", stub)), "return { complete = true }\n")
        self.assertEqual(read_text(self.workspace.work_file("main", held)), "return {}\n")
        with self.assertRaisesRegex(ValueError, "unbased"):
            self.workspace.queue_apply("main", stub)

    def test_a_stub_equal_to_the_local_file_becomes_its_base(self):
        new = SHARED + "New.luau"
        self.place(self.script(RULES))
        self.save(new, "return { new = true }\n")
        self.assertEqual(self.changes()[0][new]["state"], "local_only")
        self.post("/changes", scripts=[self.script(new, "return { new = true }\n")])
        self.assertEqual(self.changes()[0], {})

    def test_a_script_made_from_a_file_with_other_line_endings_gets_a_base(self):
        """The text of a script made through a long string of Luau has LF, whatever its file has."""
        new, held = SHARED + "New.luau", SHARED + "Held.luau"
        self.place(self.script(RULES))
        self.save(new, "local a = 1\r\nreturn a\r\n")
        self.post("/changes", scripts=[self.script(new, "local a = 1\nreturn a\n")])
        self.assertEqual(read_text(self.workspace.work_file("main", new)), "local a = 1\nreturn a\n")
        self.assertEqual(self.changes()[0], {})
        self.tick()
        self.assertEqual(self.queued(), [], "Line endings are not sent by themselves")
        self.save(new, "local a = 2\r\nreturn a\r\n")
        self.tick()
        self.assertEqual(self.deliver(), new)
        self.save(held, "return 1\r\n")
        with self.workspace.connect() as connection:
            connection.execute("INSERT INTO leases VALUES('main',?,0)", (held,))
        self.post("/changes", scripts=[self.script(held, "return 1\n")])
        self.assertEqual(read_text(self.workspace.work_file("main", held)), "return 1\r\n")
        self.assertTrue(self.changes()[0][held]["line_endings_only"])
        self.assertEqual(self.workspace.changes("main")["line_endings_only"], 1)
        self.workspace.release("main", held)
        self.assertEqual(self.changes()[0], {})

    def test_a_stale_inventory_is_dated_and_its_place_side_is_unknown(self):
        self.place(self.script(RULES))
        self.save(RULES, "return { edited = true }\n")
        with self.workspace.connect() as connection:
            connection.execute("UPDATE sessions SET heartbeat=?", (time.time() - 57910,))
        changes, inventory = self.changes()
        self.assertEqual(inventory["state"], "stale")
        self.assertAlmostEqual(inventory["age_seconds"], 57910, delta=5)
        self.assertEqual((changes[RULES]["state"], changes[RULES]["studio_changed"]), ("modified", "unknown"))
        verified = self.workspace.verify("main")
        self.assertFalse(verified["in_sync"])
        self.assertEqual(verified["inventory"], inventory | {"age_seconds": verified["inventory"]["age_seconds"]})

    def test_a_disconnect_or_a_refresh_leaves_the_last_inventory_marked_stale(self):
        self.place(self.script(RULES))
        self.post("/disconnect")
        inventory = self.changes()[1]
        self.assertEqual(inventory["state"], "stale")
        self.assertLess(inventory["age_seconds"], 20)
        self.post("/snapshot/start", count=1)
        inventory = self.changes()[1]
        self.assertEqual((inventory["state"], inventory["age_seconds"], inventory["updating"]["of"]), ("stale", None, 1))

    def test_without_any_inventory_a_local_file_is_unknown_not_local_only(self):
        self.save(RULES, "return {}\n")
        changes, inventory = self.changes()
        self.assertEqual(inventory, {"state": "absent", "age_seconds": None})
        self.assertEqual(changes[RULES]["state"], "unknown")

    def test_verify_names_unbased_files_and_never_calls_them_in_sync(self):
        stub = SHARED + "Stub.luau"
        self.place(self.script(RULES))
        self.save(stub, "return { complete = true }\n")
        self.save(RULES, "return { edited = true }\n")
        self.post("/changes", scripts=[self.script(stub, "return nil\n")])
        self.post("/heartbeat")
        verified = self.workspace.verify("main")
        self.assertFalse(verified["in_sync"])
        self.assertEqual({item["path"]: item["sync"] for item in verified["differing"]},
                         {RULES: "not_scanned", stub: "unbased"})
        self.assertEqual(verified["inventory"]["state"], "current")
        self.tick()
        self.assertEqual(self.queued(), [RULES])
        self.assertEqual(self.workspace.verify("main")["differing"][1]["sync"], "unbased")


class RequireOrderTest(SyncCase):
    def test_a_module_reaches_the_place_before_the_script_that_requires_it(self):
        self.place(self.script(RULES), self.script(CONTRACTS, USES_RULES))
        self.save(RULES, "return { tier = 1 }\n")
        self.save(CONTRACTS, USES_RULES + "-- uses tier\n")
        self.tick()
        self.assertEqual(self.queued(), [RULES])
        self.assertEqual(self.sync(CONTRACTS),
                         ("waiting", f"Waiting for {RULES}, which this file requires, to reach the place first"))
        self.tick()
        self.assertEqual(self.queued(), [RULES])
        self.assertEqual(self.deliver(), RULES)
        self.tick()
        self.assertEqual(self.queued(), [CONTRACTS])
        self.assertEqual(self.deliver(), CONTRACTS)
        self.tick()
        self.assertEqual((self.queued(), self.changes()[0]), ([], {}))

    def test_a_script_is_not_sent_while_its_module_is_only_a_local_file(self):
        self.place(self.script(CONTRACTS, USES_RULES))
        self.save(RULES, "return { tier = 1 }\n")
        self.save(CONTRACTS, USES_RULES + "-- uses tier\n")
        self.tick()
        self.assertEqual(self.queued(), [])
        state, detail = self.sync(CONTRACTS)
        self.assertEqual(state, "blocked")
        self.assertTrue(detail.startswith(f"Requires {RULES}, which exists only as a local file. "), detail)
        self.assertIn(CONTRACTS, [issue["path"] for issue in self.workspace.status("main")["main"]["sync_issues"]])
        self.tick()
        self.assertEqual((self.queued(), self.sync(CONTRACTS)[0]), ([], "blocked"))
        # The module is created in the place with the local source: only then does the dependent go.
        self.post("/changes", scripts=[self.script(RULES, "return { tier = 1 }\n")])
        self.tick()
        self.assertEqual(self.queued(), [CONTRACTS])

    def test_the_automatic_delivery_checks_again_when_it_queues(self):
        self.place(self.script(RULES), self.script(CONTRACTS, USES_RULES))
        self.save(RULES, "return { tier = 1 }\n")
        self.save(CONTRACTS, USES_RULES + "-- uses tier\n")
        held = self.workspace.queue_apply("main", CONTRACTS, automatic=True,
                                          expected_hash=digest(USES_RULES + "-- uses tier\n"))
        self.assertEqual(held, {"state": "held", "module": RULES})
        self.assertEqual(self.count("operations"), 0)
        # As if the module had been saved after the scan looked at it.
        with patch.object(self.workspace, "_required_holds", return_value={}):
            self.tick()
        self.assertEqual(self.queued(), [RULES])
        with self.assertRaisesRegex(ValueError, "Automatic delivery cannot override"):
            self.workspace.queue_apply("main", CONTRACTS, automatic=True, ignore_requires=True)

    def test_a_held_module_holds_its_dependents_until_it_is_released(self):
        self.place(self.script(RULES), self.script(CONTRACTS, USES_RULES))
        self.workspace.checkout("main", RULES)
        self.save(RULES, "return { tier = 1 }\n")
        self.save(CONTRACTS, USES_RULES + "-- uses tier\n")
        self.tick()
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.sync(RULES)[0], "held")
        state, detail = self.sync(CONTRACTS)
        self.assertEqual(state, "blocked")
        self.assertIn(f"Requires {RULES}, which is held (", detail)
        self.workspace.release("main", RULES)
        self.tick()
        self.assertEqual(self.queued(), [RULES])
        self.assertEqual(self.sync(CONTRACTS)[0], "waiting")

    def test_a_conflicting_module_holds_its_dependents(self):
        self.place(self.script(RULES), self.script(CONTRACTS, USES_RULES))
        self.save(RULES, "return { tier = 1 }\n")
        self.save(CONTRACTS, USES_RULES + "-- uses tier\n")
        self.post("/changes", scripts=[self.script(RULES, "return { studio = true }\n")])
        self.tick()
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.sync(RULES)[0], "blocked")
        state, detail = self.sync(CONTRACTS)
        self.assertEqual(state, "blocked")
        self.assertIn(f"Requires {RULES}, which is blocked (", detail)
        self.assertEqual(read_text(self.workspace.work_file("main", RULES)), "return { tier = 1 }\n")

    def test_a_module_that_only_the_place_changed_holds_nothing(self):
        self.place(self.script(RULES), self.script(CONTRACTS, USES_RULES))
        self.workspace.checkout("main", RULES)
        self.post("/changes", scripts=[self.script(RULES, "return { studio = true }\n")])
        self.save(CONTRACTS, USES_RULES + "-- unrelated\n")
        self.tick()
        self.assertEqual(self.queued(), [CONTRACTS])

    def test_the_cause_is_followed_through_modules_on_their_way(self):
        middle = SHARED + "Middle.luau"
        top = SHARED + "A.luau"
        self.place(self.script(top, "return require(script.Parent.Middle)\n"),
                   self.script(middle, "return require(script.Parent.Rules)\n"))
        self.save(RULES, "return { tier = 1 }\n")
        self.save(middle, "return require(script.Parent.Rules).tier\n")
        self.save(top, "return require(script.Parent.Middle) + 1\n")
        for _ in range(2):
            self.tick()
            self.assertEqual(self.queued(), [])
            self.assertEqual(self.sync(middle)[0], "blocked")
            state, detail = self.sync(top)
            self.assertEqual(state, "blocked")
            self.assertTrue(detail.startswith(
                f"Requires {middle}, which requires {RULES}, which exists only as a local file. "), detail)

    def test_a_require_cycle_is_sent_in_path_order_instead_of_waiting_forever(self):
        first, second = SHARED + "A.luau", SHARED + "B.luau"
        self.place(self.script(first, "return function() return require(script.Parent.B) end\n"),
                   self.script(second, "return function() return require(script.Parent.A) end\n"))
        self.save(first, "return function() return require(script.Parent.B), 1 end\n")
        self.save(second, "return function() return require(script.Parent.A), 2 end\n")
        self.tick()
        self.assertEqual(self.queued(), [first])
        self.assertEqual(self.sync(second)[0], "waiting")
        self.assertEqual(self.deliver(), first)
        self.tick()
        self.assertEqual(self.queued(), [second])

    def test_a_require_that_cannot_be_checked_holds_nothing(self):
        for source in ("return require(script.Parent[name])\n",
                       "return require(script.Parent.rules)\n",  # another spelling is another instance
                       "return require(script.Parent.Missing)\n",
                       "-- require(script.Parent.Rules)\nreturn 1\n"):
            with self.subTest(source=source):
                fixtures.WorkflowTest.setUp(self)
                self.workspace.config.update(auto_sync=True, sync_debounce_seconds=0)
                self.place(self.script(RULES), self.script(CONTRACTS, "return 0\n"))
                self.save(RULES, "return { tier = 1 }\n")
                self.save(CONTRACTS, source)
                self.tick()
                self.assertEqual(self.queued(), [CONTRACTS])

    def test_the_hold_can_be_turned_off(self):
        self.workspace.config["sync_hold_dependents"] = False
        self.place(self.script(RULES), self.script(CONTRACTS, USES_RULES))
        self.save(RULES, "return { tier = 1 }\n")
        self.save(CONTRACTS, USES_RULES + "-- uses tier\n")
        self.tick()
        self.assertEqual(self.queued(), [CONTRACTS])


class ManualApplyTest(SyncCase):
    def test_a_module_that_is_only_a_local_file_refuses_the_dependent(self):
        self.place(self.script(CONTRACTS, USES_RULES))
        self.save(RULES, "return { tier = 1 }\n")
        self.save(CONTRACTS, USES_RULES + "-- uses tier\n")
        message, details = self.refuse(CONTRACTS, "required_module_blocked", RULES)
        self.assertTrue(message.startswith(f"Not sent. Requires {RULES}, which exists only as a local file. "), message)
        self.assertIn(f"settle {RULES} first, then apply this file again", message)
        self.assertIn("Nothing was queued and no other file was sent", message)
        self.assertEqual(details["hint"], "changes --place main")
        self.assertEqual(read_text(self.workspace.work_file("main", CONTRACTS)), USES_RULES + "-- uses tier\n")
        # force settles a source conflict of the file itself, never this.
        self.refuse(CONTRACTS, "required_module_blocked", RULES, force=True)
        self.assertEqual(self.workspace.queue_apply("main", CONTRACTS, ignore_requires=True)["state"], "queued")
        self.assertEqual(self.queued(), [CONTRACTS])

    def test_a_module_not_yet_confirmed_refuses_the_dependent_until_it_is(self):
        self.place(self.script(RULES), self.script(CONTRACTS, USES_RULES))
        self.save(RULES, "return { tier = 1 }\n")
        self.save(CONTRACTS, USES_RULES + "-- uses tier\n")
        message, details = self.refuse(CONTRACTS, "required_module_pending", RULES)
        self.assertIn(f"requires {RULES}, whose local edit has not reached the place yet", message)
        self.assertEqual(details["hint"], f"apply --place main --path {RULES}")
        self.assertEqual(self.workspace.queue_apply("main", RULES)["state"], "queued")
        # Queued is not confirmed: the dependent still waits and the delivery in flight is left alone.
        self.refuse(CONTRACTS, "required_module_pending", RULES)
        self.assertEqual(self.queued(), [RULES])
        self.assertEqual(self.deliver(), RULES)
        self.assertEqual(self.workspace.queue_apply("main", CONTRACTS)["state"], "queued")
        self.assertEqual(self.queued(), [CONTRACTS])

    def test_a_held_or_conflicting_module_refuses_the_dependent(self):
        self.place(self.script(RULES), self.script(CONTRACTS, USES_RULES))
        self.workspace.checkout("main", RULES)
        self.save(RULES, "return { tier = 1 }\n")
        self.save(CONTRACTS, USES_RULES + "-- uses tier\n")
        self.tick()
        message, _ = self.refuse(CONTRACTS, "required_module_blocked", RULES)
        self.assertIn(f"Requires {RULES}, which is held (", message)
        self.workspace.release("main", RULES)
        self.post("/changes", scripts=[self.script(RULES, "return { studio = true }\n")])
        self.tick()
        message, _ = self.refuse(CONTRACTS, "required_module_blocked", RULES)
        self.assertIn(f"Requires {RULES}, which is blocked (", message)
        self.assertEqual(read_text(self.workspace.work_file("main", RULES)), "return { tier = 1 }\n")
        self.assertEqual(self.queued(), [])

    def test_the_refusal_follows_modules_that_are_on_their_way(self):
        middle, top = SHARED + "Middle.luau", SHARED + "A.luau"
        self.place(self.script(top, "return require(script.Parent.Middle)\n"),
                   self.script(middle, "return require(script.Parent.Rules)\n"))
        self.save(RULES, "return { tier = 1 }\n")
        self.save(middle, "return require(script.Parent.Rules).tier\n")
        self.save(top, "return require(script.Parent.Middle) + 1\n")
        message, _ = self.refuse(top, "required_module_blocked", middle)
        self.assertIn(f"Requires {middle}, which requires {RULES}, which exists only as a local file. ", message)
        self.refuse(middle, "required_module_blocked", RULES)

    def test_in_a_require_cycle_only_the_first_path_may_go_first(self):
        first, second = SHARED + "A.luau", SHARED + "B.luau"
        self.place(self.script(first, "return function() return require(script.Parent.B) end\n"),
                   self.script(second, "return function() return require(script.Parent.A) end\n"))
        self.save(first, "return function() return require(script.Parent.B), 1 end\n")
        self.save(second, "return function() return require(script.Parent.A), 2 end\n")
        self.refuse(second, "required_module_pending", first)
        self.assertEqual(self.workspace.queue_apply("main", first)["state"], "queued")
        self.assertEqual(self.deliver(), first)
        self.assertEqual(self.workspace.queue_apply("main", second)["state"], "queued")

    def test_a_source_sent_in_place_of_the_file_is_the_one_checked(self):
        self.place(self.script(RULES), self.script(CONTRACTS, "return 0\n"))
        self.save(RULES, "return { tier = 1 }\n")
        self.refuse(CONTRACTS, "required_module_pending", RULES, source=USES_RULES)
        self.assertEqual(read_text(self.workspace.work_file("main", CONTRACTS)), "return 0\n")
        self.assertEqual(self.workspace.queue_apply("main", CONTRACTS, source="return 1\n")["state"], "queued")

    def test_a_module_that_only_the_place_changed_does_not_refuse(self):
        self.place(self.script(RULES), self.script(CONTRACTS, USES_RULES))
        self.workspace.checkout("main", RULES)
        self.post("/changes", scripts=[self.script(RULES, "return { studio = true }\n")])
        self.save(CONTRACTS, USES_RULES + "-- unrelated\n")
        self.assertEqual(self.workspace.queue_apply("main", CONTRACTS)["state"], "queued")

    def test_a_require_that_cannot_be_checked_does_not_refuse(self):
        for source in ("return require(script.Parent[name])\n",
                       "return require(script.Parent.rules)\n",  # another spelling is another instance
                       "return require(script.Parent.Missing)\n",
                       "-- require(script.Parent.Rules)\nreturn 1\n",
                       "return require('./Rules')\n",
                       "return loader:require(script.Parent.Rules)\n",
                       "local Shared = script.Parent\nlocal function load(Shared) return require(Shared.Rules) end\n"
                       "return load\n"):
            with self.subTest(source=source):
                fixtures.WorkflowTest.setUp(self)
                self.place(self.script(RULES), self.script(CONTRACTS, "return 0\n"))
                self.save(RULES, "return { tier = 1 }\n")
                self.save(CONTRACTS, source)
                self.assertEqual(self.workspace.queue_apply("main", CONTRACTS)["state"], "queued")

    def test_the_check_can_be_turned_off_for_the_workspace(self):
        self.workspace.config["sync_hold_dependents"] = False
        self.place(self.script(CONTRACTS, USES_RULES))
        self.save(RULES, "return { tier = 1 }\n")
        self.save(CONTRACTS, USES_RULES + "-- uses tier\n")
        self.assertEqual(self.workspace.queue_apply("main", CONTRACTS)["state"], "queued")

    def test_another_file_of_the_place_is_still_sent(self):
        other = SHARED + "Other.luau"
        self.place(self.script(CONTRACTS, USES_RULES), self.script(other))
        self.save(RULES, "return { tier = 1 }\n")
        self.save(CONTRACTS, USES_RULES + "-- uses tier\n")
        self.save(other, "return { other = true }\n")
        self.refuse(CONTRACTS, "required_module_blocked", RULES)
        self.assertEqual(self.workspace.queue_apply("main", other)["state"], "queued")
        self.assertEqual(self.queued(), [other])


class IndexLockTest(SyncCase):
    def test_an_idle_scan_needs_no_write_lock(self):
        self.place(*(self.script(f"{SHARED}Module{index}.luau") for index in range(40)))
        with self.other_process():
            self.assertIsNone(self.tick())
        self.assertEqual(self.count("autosync"), 0)

    def test_a_saved_file_waits_for_the_lock_and_is_queued_once(self):
        self.place(self.script(RULES))
        self.save(RULES, "return { tier = 1 }\n")
        with self.other_process():
            with self.assertRaises(sqlite3.OperationalError):
                self.tick()
        self.assertEqual(self.count("operations"), 0)
        self.tick()
        self.tick()
        self.assertEqual(self.queued(), [RULES])
        self.assertEqual(self.count("operations"), 1)

    def test_a_busy_index_refuses_the_whole_command_and_changes_nothing(self):
        self.place(self.script(RULES))
        self.save(RULES, "return { tier = 1 }\n")
        commands = {
            "checkout": lambda: self.workspace.checkout("main", RULES),
            "release": lambda: self.workspace.release("main", RULES),
            "rebase": lambda: self.workspace.rebase("main", RULES, keep="studio"),
            "apply": lambda: self.workspace.queue_apply("main", RULES),
        }
        with self.other_process():
            for name, command in commands.items():
                with self.subTest(command=name):
                    with self.assertRaisesRegex(WorkspaceUnavailable, "local index is busy.*Nothing was changed") as caught:
                        command()
                    self.assertEqual(caught.exception.details, {"code": "index_busy", "retry_after_seconds": 2})
                    self.assertIsInstance(caught.exception.__cause__, sqlite3.OperationalError)
        self.assertEqual((self.count("leases"), self.count("operations"), self.count("autosync")), (0, 0, 0))
        self.assertEqual(read_text(self.workspace.work_file("main", RULES)), "return { tier = 1 }\n")
        self.assertEqual(self.workspace.queue_apply("main", RULES)["state"], "queued")
        self.assertEqual(self.count("operations"), 1)

    def test_other_index_errors_are_not_reported_as_busy(self):
        with self.workspace.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(sqlite3.OperationalError, "within a transaction") as caught:
                bridge.Workspace._begin(connection)
        self.assertNotIsInstance(caught.exception, WorkspaceUnavailable)


if __name__ == "__main__":
    unittest.main()

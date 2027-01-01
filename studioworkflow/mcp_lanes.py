"""Which tool calls may run side by side. Reads wait for nobody, writes to one place keep their arrival order and
each game's StudioMCP connection answers one call at a time."""

from __future__ import annotations

from dataclasses import dataclass, replace
import threading


# Beyond this many unfinished calls the request loop stops taking new ones.
MAX_LIVE = 128
NONE = frozenset()


@dataclass(frozen=True)
class Plan:
    """after: keys whose earlier holders must finish first. A barrier waits for every earlier call of its project
    and holds back every later one. project None overlaps all of them. route is the (project, alias, aliases) that
    the keys were made for: the call must run there and nowhere else."""
    after: frozenset = NONE
    holds: frozenset = NONE
    barrier: bool = False
    project: str | None = None
    route: tuple | None = None

    def waits_for(self, earlier):
        if self.after & earlier.holds:
            return True
        return ((self.barrier or earlier.barrier)
                and (self.project is None or earlier.project is None or self.project == earlier.project))


# The place of this call could not be resolved, so it has no place in line and must not run.
LOST = Plan()


class Ticket:
    """One call's place in line. set() ends it, as Calls.yield_turn does once a call only waits for a report."""

    def __init__(self, lanes, plan, blockers):
        self.lanes, self.plan = lanes, plan
        self.blockers = blockers
        self.free = not blockers  # nothing was ahead of it on arrival
        self.done = threading.Event()

    def turn(self, gave_up):
        """Waits for the calls ahead. False when the client gave up first, so the call must not start."""
        with self.lanes.changed:
            self.lanes.changed.wait_for(lambda: gave_up() or all(b.done.is_set() for b in self.blockers))
            self.blockers = ()
        return not gave_up()

    def wake(self):
        with self.lanes.changed:
            self.lanes.changed.notify_all()

    def set(self):
        with self.lanes.changed:
            if self.done.is_set():
                return
            self.done.set()
            self.lanes.live.remove(self)
            self.lanes.changed.notify_all()


class Lanes:
    """Blockers are fixed on arrival and always earlier, so two calls can never wait for each other."""

    def __init__(self, limit=MAX_LIVE):
        self.changed = threading.Condition()
        self.live = []
        self.limit = limit

    def admit(self, plan):
        with self.changed:
            self.changed.wait_for(lambda: len(self.live) < self.limit)
            ticket = Ticket(self, plan, [earlier for earlier in self.live if plan.waits_for(earlier.plan)])
            self.live.append(ticket)
            return ticket

    def drain(self):
        """Waits for every call that has not handed its turn back."""
        with self.changed:
            self.changed.wait_for(lambda: not self.live)


READS = {"status", "search", "read_script", "read", "place_diff", "changes", "verify_sync", "console", "check_syntax",
         "history"}
OBSERVER_READS = {"explorer", "get_instance", "find_instances"}
PLACE_WRITES = {"apply", "hold", "change", "connect", "pause_sync", "set_properties", "create_instance",
                "clone_instance", "delete_instance"}
# Any other action of these tools is a write. The first name is the default action.
CLOUD_READS = {"game_passes": ("list", "get"), "developer_products": ("list", "get"),
               "datastore": ("list_stores", "list", "get"), "bans": ("list", "get"),
               "experience": ("info", "publish_history", "key_check"), "packages": ("list",)}
STUDIO_READS = {"list_roblox_studios", "get_studio_state", "get_console_output", "script_read", "script_search",
                "script_grep", "inspect_instance", "search_game_tree", "screen_capture", "capture_plugin_gui",
                "list_plugin_actions", "list_plugin_guis", "list_roblox_skills", "get_roblox_skill",
                "get_best_practices", "search_asset", "http_get", "list_place", "get_permissions"}


def plan(name, arguments, locate):
    """The order one tool call keeps. locate(place, studio=False) returns (project, alias or None, aliases) and may
    raise, which gives LOST. Plans that change nothing leave the route to the call."""
    a = arguments if isinstance(arguments, dict) else {}
    place = a.get("place")
    # Reads name their project only when the route already does: looking it up would cost each of them a disk read.
    named = place.split("/", 1)[0] if isinstance(place, str) and "/" in place else None
    if (name in READS or name == "rbxl_query" and not a.get("out")
            or name == "play_test" and a.get("validate_only") is True):
        return Plan(project=named)
    if name in ("play_test", "seed_assets") and (
            "run_id" in a or a.get("file") and not a.get("local_scripts")):
        return Plan(project=named)
    if name == "studio" and a.get("action") in ("wait", "saved"):
        return Plan(project=named)
    if name in CLOUD_READS and a.get("action", CLOUD_READS[name][0]) in CLOUD_READS[name]:
        return Plan(project=named)
    if name == "cloud_luau" and a.get("task"):
        return Plan(project=named)
    if name == "setup":
        return Plan(barrier=True)
    try:
        project, alias, aliases = locate(place, studio=name in ("studio_call", "studio_tools"))
    except Exception:
        return LOST
    return replace(ordered(name, a, project, aliases), route=(project, alias, frozenset(aliases)))


def ordered(name, a, project, aliases):
    if name == "update":
        return Plan(barrier=True, project=project)

    def keys(kind):
        return frozenset((kind, project, alias) for alias in aliases)

    # Every write but connect can change what a saved version or an earlier export holds.
    saves = keys("saves")
    write, synced, live = keys("write") | saves, keys("sync"), keys("live")
    window, cloud = frozenset({("studio", project)}), frozenset({("cloud", project)})
    if name == "wait_synced" or name == "finish" and a.get("save", False) is False:
        return Plan(holds=synced, project=project)
    if name in OBSERVER_READS or name == "undo" and a.get("action") == "history" or (
            name == "live_luau" and a.get("read_only") is True):
        return Plan(holds=live, project=project)
    if name in ("play_test", "seed_assets"):
        saved = a.get("source") in ("saved", "last") and not a.get("local_scripts")
        return Plan(after=saves if saved else write | synced, project=project)
    if name == "rbxl_query":
        exports = frozenset({("export", project)})
        return Plan(after=exports, holds=exports, project=project)
    if name == "studio_tools" or name == "studio_call" and a.get("tool") in STUDIO_READS:
        return Plan(after=window, holds=window, project=project)
    if name in ("studio", "studio_call", "finish"):
        return Plan(after=write | synced | window, holds=write | window, project=project)
    if name == "disconnect":
        return Plan(after=write | synced | live, holds=write, project=project)
    if name == "change" and a.get("save"):
        return Plan(after=write | window, holds=write | window, project=project)
    if name == "connect":
        return Plan(after=write, holds=keys("write"), project=project)
    if name in PLACE_WRITES or name == "undo":
        return Plan(after=write, holds=write, project=project)
    if name in ("live_luau", "checkpoint"):
        return Plan(after=write | synced, holds=write, project=project)
    if name == "packages" or name == "experience" and a.get("action") == "publish":
        return Plan(after=write | synced | cloud, holds=write | cloud, project=project)
    if name in CLOUD_READS or name in ("cloud_luau", "badges", "publish_message"):
        return Plan(after=cloud, holds=cloud, project=project)
    # An unlisted tool keeps the order of everything that changes this project.
    return Plan(after=write | synced | window | cloud, holds=write | window | cloud, project=project)

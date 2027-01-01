"""Instance routing and local diagnostics. A candidate still needs the transport's own checks at dispatch."""

from dataclasses import dataclass

from . import edit_owner


BACKENDS = ("auto", "observer", "plugin", "studio", "saved")
TARGETS = ("Edit", "Server", "Client")
READS = ("tree", "find", "get")
EDITS = ("set", "create", "delete", "clone")


@dataclass(frozen=True)
class Plan:
    routes: tuple[str, ...] = ()
    code: str = ""
    reason: str = ""
    next: str = ""

    def require(self, kind=ValueError):
        if self.routes:
            return self.routes
        error = kind(f"{self.reason} [{self.code}]. Nothing was sent. Next: {self.next}")
        error.details = {"code": self.code, "action": self.next}
        raise error


def _unsupported(reason, step="Check status for the operations supported by this session."):
    return Plan(code="backend_unsupported", reason=reason, next=step)


NO_PLUGIN = Plan(code="plugin_unavailable", reason="No ready Edit plugin negotiated instance access",
                 next="Check the plugin, the bridge and the current Edit inventory in status.")
NO_CLONE = Plan(code="plugin_unavailable", reason="The Edit plugin did not negotiate instance_clone",
                next="Check routes.operations.clone in status and the plugin and bridge versions.")


def plan(view, operation, *, backend="auto", read_only=False, target="Edit", studio_id=None, conditional=False):
    """Reads may have alternatives. A write has at most one destination, even when two transports reach Edit."""
    if backend not in BACKENDS:
        return Plan(code="invalid_backend", reason="Unknown backend", next="Choose one of " + ", ".join(BACKENDS) + ".")
    if target not in TARGETS:
        return Plan(code="invalid_target", reason="Unknown DataModel", next="Choose Edit, Server or Client.")
    if operation not in (*READS, *EDITS, "run") or conditional and operation != "set":
        return _unsupported("Unsupported instance operation")
    if type(read_only) is not bool:
        return _unsupported("read_only requires a boolean")
    if read_only and operation in EDITS:
        return _unsupported("An instance edit cannot be requested as read_only")
    if target != "Edit":
        if operation not in READS or backend not in ("auto", "studio"):
            return _unsupported("A Server or Client target accepts only instance reads through Studio MCP",
                                "Check get_studio_state for the intended Studio window and target.")
        return Plan(("studio",))
    if studio_id is not None:
        if backend not in ("auto", "studio"):
            return _unsupported("studio_id pins Studio MCP and cannot address another backend")
        backend = "studio"
    studio_owner = view and view.ready and view.source == edit_owner.PLUGIN
    plugin = studio_owner and view.instances is True
    if backend == "plugin" and operation == "run":
        return _unsupported("The Studio plugin does not run arbitrary Luau")
    if operation in READS:
        if backend == "plugin" and not plugin:
            return NO_PLUGIN
        if backend == "observer" and studio_owner:
            return Plan(**view.lacks("studio_owns_edit"))
        if backend != "auto":
            return Plan((backend,))
        if studio_owner:
            return Plan(("plugin", "studio", "saved") if plugin else ("studio", "saved"))
        # The observer verifies its own session. Its local reads may still work without a bridge heartbeat.
        return Plan(("observer", "studio", "saved"))
    if backend == "saved":
        return _unsupported("Saved copies only support instance reads")
    if operation == "run" and read_only is True:
        if studio_owner or backend not in ("auto", "observer"):
            return _unsupported("read_only needs the observer's scratch copy")
        return Plan(("observer",))
    if view is None:
        return Plan(**edit_owner.View("unverified").lacks())
    if conditional and (backend == "observer" or view.ready and view.source == edit_owner.OBSERVER):
        return _unsupported("The observer cannot check if_properties atomically")
    if view.ready and view.read_only:
        return Plan(**view.lacks("observer_read_only"))
    if view.ready and view.source == edit_owner.OBSERVER:
        if backend not in ("auto", "observer"):
            return Plan(**view.lacks("observer_owns_edit"))
        if view.paused:
            return Plan(**view.lacks("outbound_paused"))
        return Plan(("observer",))
    if not view.studio_candidate:
        return Plan(**view.lacks())
    if backend == "observer":
        return Plan(**view.lacks("studio_owns_edit" if view.ready else None))
    if backend == "plugin" and not plugin:
        return NO_PLUGIN
    if plugin and operation == "clone" and view.instance_clone is not True:
        return NO_CLONE if backend == "plugin" else Plan(("studio",))
    if plugin and operation in EDITS and backend != "studio":
        if view.paused:
            return Plan(**view.lacks("outbound_paused"))
        return Plan(("plugin",))
    return Plan(("studio",))


def _studio(studio):
    """Only a fresh, place-scoped discovery can name targets. A cached listing never does."""
    if studio.get("launcher") is False:
        return "launcher_missing", ()
    if studio.get("ambiguous"):
        return "studio_unverified", ()
    if (not studio.get("studio_id") or "cached_at" in studio or type(studio.get("playing")) is not bool
            or not isinstance(studio.get("targets"), list)):
        return "check_session", ()
    offered = studio["targets"]
    targets = tuple(target for target in TARGETS if offered.count(target) == 1)
    if (not targets or any(target not in TARGETS for target in offered)
            or not studio["playing"] and offered != ["Edit"]):
        return "studio_unverified", ()
    return "available", targets


def _guard(lifecycle):
    if lifecycle.get("code") in ("lifecycle_invalid", "lifecycle_unavailable"):
        return lifecycle["code"]
    if lifecycle.get("unconfirmed_receipt"):
        return "receipt_unconfirmed"
    if lifecycle.get("active") or lifecycle.get("pending"):
        return "studio_operation"
    return ""


def _changed(view, info):
    """The local index and the bridge reply can straddle a new inventory."""
    if not view.ready or not info or info.get("state") != "ready":
        return False
    if ("last_full_snapshot" in info and len(view.identity) > 3
            and info["last_full_snapshot"] != view.identity[3]):
        return True
    if "capabilities" not in info:
        return False
    offered = info["capabilities"]
    return (not isinstance(offered, list) or ("instances" in offered) != view.instances
            or ("instance_clone" in offered) != view.instance_clone)


def _blocked(code):
    return {"backend": None, "code": code}


def _select(request, backends, targets, *, runtime=False):
    if not request.routes:
        return _blocked(request.code)
    routes, failure = [], "no_read_source"
    for route in request.routes:
        state = backends[route]
        if route == "studio" and state == "available":
            offered = any(t != "Edit" for t in targets) if runtime else "Edit" in targets
            if not offered:
                state = "target_unavailable"
        if state in ("ready", "available", "check_session", "check_copy", "read_only", "local_reads"):
            routes.append(route)
        elif len(request.routes) == 1:
            failure = route + "_unavailable" if state == "unavailable" else state
    if not routes:
        return _blocked(failure)
    selected = {"backend": routes[0]}
    if len(routes) > 1:
        selected["fallback"] = routes[1:]
    if backends[routes[0]] in ("check_session", "check_copy"):
        selected["check"] = backends[routes[0]]
    if runtime and targets:
        selected["targets"] = [t for t in targets if t != "Edit"]
    return selected


def describe(view, *, info=None, observer=None, port=None, studio=None, binaries=None, lifecycle=None):
    """A status snapshot for one place. Never start an editor, join a session, fetch a copy or run a tool."""
    observer, studio, binaries = observer or {}, studio or {}, binaries or {}
    window, targets = _studio(studio)
    # A fresh Play report still excludes edits when the available runtime targets are ambiguous.
    playing = "cached_at" not in studio and studio.get("playing") is True
    changed = _changed(view, info)
    synced = (view.ready and not playing and not changed and (info is None or info.get("state") == "ready")
              and (view.source != edit_owner.OBSERVER or observer.get("bridge_error") is None))
    info = info or {}
    plugin = synced and view.source == edit_owner.PLUGIN
    team = synced and view.source == edit_owner.OBSERVER
    # Even a structured read uses execute_luau, which requires the observer to have stopped.
    if team or observer.get("state") in ("live", *edit_owner.JOINING):
        window = "observer_in_use"
    elif observer.get("state") == "unknown":
        window = "observer_record_invalid"
    api = type(port) is int and 1 <= port <= 65535 and observer.get("state") == "live"
    local = (api and observer.get("bridge_error") is not None and observer.get("offline_reads") is True
             and view.source != edit_owner.PLUGIN)
    tools = studio.get("tools") if isinstance(studio.get("tools"), list) else []
    reader = binaries.get("rbx_query", {}).get("available")
    play = binaries.get("play_test", {}).get("available")
    backends = {
        "observer": ("local_reads" if local else "unavailable" if not team else "api_unavailable" if not api
                     else "read_only" if view.read_only else "ready"),
        "plugin": "unavailable" if not plugin else "ready" if view.instances is True else "sync_only",
        "studio": "execute_luau_unavailable" if window == "available" and "execute_luau" not in tools else window,
        "saved": "reader_missing" if reader is False else "check_copy",
        "play_test": "installed" if play is True else "missing" if play is False else "unknown",
    }
    authority = "plugin" if plugin else "observer" if team else None
    guard = _guard(lifecycle or {})
    if info.get("state") == "play" or playing:
        guard = guard or "play"
    if changed:
        guard = guard or "edit_owner_changed"
    if view.ready and not synced:
        guard = guard or "bridge_unreachable"

    paused = "outbound_paused" if view.paused or info.get("outbound_paused") else ""
    unsettled = "instance_unsettled" if info.get("instance_unsettled") else ""

    def operation(op, *, scratch=False, runtime=False):
        request = plan(view, op, read_only=scratch, target="Server" if runtime else "Edit")
        if op not in READS and not scratch:
            if guard:
                return _blocked(guard)
            if paused and request.routes in (("observer",), ("plugin",)):
                return _blocked(paused)
            if unsettled and request.routes == ("studio",):
                return _blocked(unsettled)
        return _select(request, backends, targets, runtime=runtime)

    write = operation("set")
    if write["backend"]:
        write["if_properties"] = write["backend"] in ("plugin", "studio")

    sync = guard or paused
    if not view.ready:
        sync = sync or view.lacks()["code"]
    elif view.read_only:
        sync = sync or "observer_read_only"
    elif not authority:
        sync = sync or "edit_owner_changed"
    save = (guard or paused) if view.state == "idle" else sync
    save = save or unsettled
    export = "observer_unavailable"
    if team:
        export = "" if api else "api_unavailable"
        if not api or observer.get("save_version") is not True:
            save = save or "observer_update_required"
    elif window == "available":
        if targets != ("Edit",) or "save_place" not in tools:
            save = save or "save_unavailable"
    elif window != "check_session":
        save = save or window
    if info.get("sync_pending") or info.get("sync_issues") or info.get("sync_issue_count"):
        save = save or "sync_pending"
    undo = (sync or export) if team else "observer_unavailable"
    return {
        "authority": authority,
        "backends": backends,
        "operations": {
            "read": operation("get"),
            "write": write,
            "clone": operation("clone"),
            "live_luau": operation("run"),
            "scratch": operation("run", scratch=True),
            "runtime_read": operation("get", runtime=True),
            "undo": _blocked(undo) if undo else {"backend": "observer", "check": "history"},
            "live_export": _blocked(export) if export else {"backend": "observer", "check": "heartbeat"},
            "sync": _blocked(sync) if sync else {"backend": authority},
            "save": _blocked(save) if save else {"backend": "observer" if team else "studio",
                                                 "check": "sync" if team else "check_session"},
        },
        "verify": {"read": "source, target and age_seconds", "write": "get_instance in the same Edit session",
                   "clone": "get_instance at path_segments and cloned_from_segments in the same Edit session",
                   "sync": "wait_synced with paths", "save": "studio saved with version and paths or targets"},
    }

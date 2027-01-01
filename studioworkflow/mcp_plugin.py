"""One instance request to the Edit plugin. After submission, only its status may be requested again."""

import json
import secrets
import time

from . import bridge, edit_owner, mcp_bridge


READ_SECONDS = 10
EDIT_SECONDS = 20
POLL_SECONDS = 2  # maximum wait for one HTTP reply from the local bridge


class Unavailable(Exception):
    """The plugin never received this request."""


class Unknown(Exception):
    """The plugin may have received it."""


def current(host, game, place, view, payload):
    try:
        if host.read_config(game.root) != game.config:
            return "workspace_changed"
    except (ValueError, OSError):
        return "workspace_changed"
    latest = edit_owner.read(game, place)
    if latest != view or not latest.instances or payload["op"] == "clone" and not latest.instance_clone:
        return "edit_owner_changed"


def exchange(host, game, place, view, payload, *, request_id=None):
    """An authenticated reply to this ID in this inventory, including the plugin's refusals."""
    writing = payload["writes"]
    seconds = EDIT_SECONDS if writing else READ_SECONDS
    if not view.ready or view.source != edit_owner.PLUGIN or not view.instances or len(view.identity) != 5:
        raise Unavailable("No complete Edit inventory with plugin instance access")
    if payload["op"] == "clone" and not view.instance_clone:
        raise Unavailable("This Edit plugin did not negotiate instance_clone")
    session, epoch, _, _, inventory = view.identity
    key = {"place": place, "session": session, "epoch": epoch, "inventory_id": inventory,
           "id": request_id or secrets.token_hex(16)}
    body = {**key, "payload": payload, "timeout_seconds": seconds}
    if len(json.dumps(body, allow_nan=False)) > bridge.MAX_BODY:
        raise Unavailable("The request exceeds the bridge body limit. Split it into smaller calls")
    if host.CALLS.gave_up():
        raise edit_owner.refusal(None, host.ToolError, code="cancelled", note="Nothing was sent.")
    if "instances" not in mcp_bridge.routes(game):
        raise Unavailable("The current bridge did not advertise its instance route")
    if writing:
        host.refuse_while_closing(game, place)
        host.refuse_unsettled_save(game, place)
    if code := current(host, game, place, view, payload) or ("cancelled" if host.CALLS.gave_up() else None):
        raise edit_owner.refusal(None, host.ToolError, code=code, note="Nothing was sent.")

    try:
        return submit(host, game, view, key, body)
    except (OSError, ValueError, RuntimeError, TypeError) as error:
        raise Unknown("The bridge did not return a valid receipt") from error


def submit(host, game, view, key, body):
    """Even if the initial acknowledgement was lost, only status calls can follow this POST."""
    writing = body["payload"]["writes"]
    deadline = time.monotonic() + body["timeout_seconds"]
    delays = host.backoff(0.4)
    delivered, cancel, missing = False, False, 0
    answer = mcp_bridge.request(game, "POST", "/instance/request", body, timeout=POLL_SECONDS,
                                on_open=host.CALLS.on_give_up)
    while True:
        if answer is None:
            missing += 1
            if missing >= 3:
                raise Unknown("The bridge stopped answering")
        else:
            missing = 0
            if not isinstance(answer, dict) or answer.get("ok") is not True or answer.get("id") != key["id"]:
                raise Unknown("The bridge did not identify this request")
            state = answer.get("state")
            if state == "completed" and "error" in answer or state != "completed" and "reply" in answer:
                raise Unknown("The bridge returned a contradictory receipt")
            if state == "completed":
                reply = answer.get("reply")
                if not writing and isinstance(reply, dict) and reply.get("ok") is False:
                    return reply
                if current(host, game, key["place"], view, body["payload"]):
                    raise Unknown("The Edit session changed during the request")
                return reply
            if state == "refused" and not delivered:
                raise Unavailable(answer.get("error") or "The request did not reach the plugin")
            if state not in ("queued", "delivered") or delivered and state != "delivered":
                raise Unknown(answer.get("error") or "The bridge could not verify delivery")
            delivered = state == "delivered"

        if cancel and not delivered:
            raise Unknown("The bridge could not verify cancellation")
        if delivered and (time.monotonic() >= deadline or host.CALLS.gave_up() and not writing):
            raise Unknown("The plugin did not answer in time")
        if delivered or not host.CALLS.gave_up():
            host.pause(delays, deadline)
        cancel = not delivered and (host.CALLS.gave_up() or time.monotonic() >= deadline or missing >= 2)
        answer = mcp_bridge.request(game, "POST", "/instance/status", {**key, "cancel": cancel}, timeout=POLL_SECONDS)

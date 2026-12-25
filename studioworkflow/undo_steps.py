"""Whose the undo steps of the observer are. Every agent and session of a place shares one observer and one history. It
keeps beside each step the call that made it, so an undo names a call, or is about the last edit of this server. Another
step on top is refused before anything changes."""

from __future__ import annotations

import contextlib
import json
import time
from typing import NamedTuple

from . import mcp_route
from .new_scripts import outcome


EDITS = ("set", "create", "delete", "run")
DONE = {"undo": "undone", "redo": "redone"}
MAX_STEPS = 100
KEPT = 1000  # steps of a place that this server remembers
OVER = " The Team Create session of these edits is over, so undo does not reach them."
OLDER = (" This observer is older and tells its steps apart only by their labels, whoever made them, so undo takes back one at "
         "a time: compare action=history with the paths here first.")


class Step(NamedTuple):
    session: tuple | None
    call: str | None  # None for a script that apply made, and for any step of an observer that keeps no calls
    label: str


# {(workspace root, place): [Step]}, the newest last: the edits of this server, and what it took back since the last one.
STEPS = {"undo": {}, "redo": {}}


def steps_of(game, place, action):
    return STEPS[action].setdefault((str(getattr(game, "root", "")), place), [])


def observer(game, place):
    """(its status, its Team Create session)."""
    status = game.observer_status(place)
    status = status if isinstance(status, dict) else {}
    return status, (status.get("session"), status.get("epoch"))


# --- edits ---

def name_of(game, operation, fields):
    """The call that the observer keeps beside the step of this edit, or None."""
    call = getattr(game, "call", None)
    return call if operation in EDITS and fields.get("read_only") is not True and isinstance(call, str) else None


def label_of(operation, fields, result):
    """The label that the observer gives this edit."""
    if operation == "run":
        lines = (line.strip() for line in str(fields.get("code")).split("\n"))
        label = f"luau {next(filter(None, lines), '')[:60]}"
        return label if result.get("undo") == label else None  # any other one is of an older step
    path = result.get("deleted" if operation == "delete" else "path")
    return f"{operation} {path}" if path else None


def record(game, place, operation, fields, result):
    """The id that undo takes for this edit, or None. The observer says undo_step=false when it kept no step, and an older
    one says nothing."""
    delivery = result.get("delivery")
    status = delivery.get("status") if isinstance(delivery, dict) else None
    label = label_of(operation, fields, result) if operation in EDITS else None
    if label is None or result.get("undo_step", status not in ("not_needed", "failed")) is not True:
        return None
    pinned, session = getattr(game, "pinned", None), None
    with contextlib.suppress(Exception):  # the edit left: nothing here may say otherwise
        session = pinned[0] if isinstance(pinned, list) and pinned else observer(game, place)[1]
    call = fields.get("call") if "undo_step" in result else None
    mine = steps_of(game, place, "undo")
    mine.append(Step(session, call, label))
    del mine[:-KEPT]
    steps_of(game, place, "redo").clear()  # as in the observer
    return call


def offer(host, game, place, results):
    """({id, steps} or None, what the note says of undo) for the answer of a list."""
    if not any(result["status"] in ("sent", "partial", "unconfirmed", "session_ended") for result in results):
        return None, ""
    mine, call = steps_of(game, place, "undo"), getattr(game, "call", None)
    try:
        status, session = observer(game, place)
        gone = (status.get("state") in {*host.LIVE_STATES, *host.STOPPED_STATES} - {"live"}
                or any(step.session != session for step in mine[-1:]))
    except Exception:  # the edits left, and their results matter more
        gone = True
    if gone or any(result["status"] == "session_ended" for result in results):
        return None, OVER
    count = sum(call is not None and step.call == call for step in mine)
    if not count:
        return None, OLDER
    which = "the step" if count == 1 else f"the {count} steps"
    return {"id": call, "steps": count}, (f" undo with id={call} takes back {which} of this call, the last one first, and stops "
                                          "at a step that another call made.")


# --- undo and redo ---

def asked(host, a):
    """The checked fields of undo and redo."""
    call, label, steps = a.get("id"), a.get("label"), a.get("steps")
    steps = int(steps) if isinstance(steps, float) and steps.is_integer() else steps
    said = None
    if any(value is not None and not (isinstance(value, str) and value.strip()) for value in (call, label)) or call and label:
        said = "Give one id, the undo_id or undo.id in the answer of an edit, or one label from action=history."
    elif steps is not None and (type(steps) is not int or not 1 <= steps <= MAX_STEPS):
        said = f"steps must be an integer from 1 to {MAX_STEPS}."
    elif steps not in (None, 1) and not call:
        said = "Several steps need the id of their call: the history is shared, so the newest ones can be of another agent."
    if said:
        raise host.ToolError(f"{said} {mcp_route.NOT_SENT}")
    return {"steps": steps, "call": call, "label": label}


def take_back(host, game, place, action, steps=None, call=None, label=None):
    """The steps of `call`, all of them or the newest `steps`. Without it one step: the one on top when it has this label,
    or the last edit of this server. It ends at the first one that did not leave whole."""
    def refuse(message):
        raise host.ToolError(f"{message} {mcp_route.NOT_SENT}")

    status, session = observer(game, place)
    if status.get("bridge_error") is not None:
        raise host.no_bridge(status)
    if isinstance(getattr(game, "pinned", None), list):
        game.pinned[:] = [session]
    mine, undone = steps_of(game, place, action), steps_of(game, place, "redo" if action == "undo" else "undo")
    mine[:] = [step for step in mine if step.session == session]
    history = game.live(place, "history")
    named = "undo_id" in history
    if call and not named:
        # It would leave the id out and take back the step on top, whoever made it.
        refuse("This observer is older and does not tell which call made a step. Compare action=history and undo one step at "
               "a time, without id or with its label.")
    top = None
    if not call:
        if history.get(action) is None:
            refuse(f"There is nothing to {action}.")
        top = on_top(mine, session, history[action], history.get(f"{action}_id"), named)
        if not (top.label == label if label else mine and top is mine[-1]):
            refuse(another(action, mine, top, label))
    sent = {"call": call or top.call} if call or named and top.call else {}
    done, skipped, stopped, last, until = [], [], None, {}, time.monotonic() + mcp_route.BATCH_SECONDS
    for _ in range((steps or MAX_STEPS) if call else 1):
        if last and time.monotonic() >= until:
            stopped = f"This call had {mcp_route.BATCH_SECONDS} s. Call it again for the rest."
            break
        try:
            last = host.live_write(game, place, action, **sent)
        except host.ToolError as error:
            if not last:
                raise
            proof = outcome(error, host)
            if proof == "refused":  # the next step is not of this call
                if left := last.get("steps_left", sum(step.call == call for step in mine)):
                    stopped = f"{left} more of this call lie under a step that another call made, which stays."
                break
            stopped = mcp_route.short(error) + "."
            if proof == "unknown":  # what the one before it said is not said of this one
                last = {"ok": False, "delivery": {"status": "unknown", "retry_safe": False}, "server_confirmed": False,
                        "note": f"The {action} after the ones in {DONE[action]} left and its result is unknown. Call it with "
                                "action=history and read the instances back before any other edit.", **mcp_route.UNKNOWN_DETAILS}
            break
        took, passed = last.get(DONE[action]), last.get("skipped")
        step = on_top(mine, session, passed or took, call or (top and top.call), named)
        forget(mine, step)
        if passed:
            skipped.append(passed)
            continue
        done.append(took)
        undone.append(step)
        if top and took not in (None, top.label):
            # An older observer goes on to the step below one that a collaborator changed since, whoever made it.
            stopped = (f"The observer took back {took!r}, which was not asked for. Call undo with "
                       f"action={'redo' if action == 'undo' else 'undo'} if it must stay.")
        elif (last.get("delivery") or {}).get("status") in ("partial", "failed", "session_ended"):
            stopped = "The last one did not leave whole: see warnings and delivery."
            break
    if done and last.get("skipped"):  # what the last one said is only of that one
        last = {**last, "ok": False, "delivery": {"status": "sent", "retry_safe": False},
                "note": f"{len(done)} left. A collaborator changed all of the ones in skipped since, so those stay as they are."}
    if call:
        last = {**last, DONE[action]: done, "steps": len(done), **({"skipped": skipped} if skipped else {})}
    return {**last, **({"stopped": stopped} if stopped else {}), "source": mcp_route.OBSERVER}


def on_top(mine, session, label, call, named):
    """The step with this label, which is this server's own when it knows it."""
    for step in reversed(mine):
        if step.label == label and (not named or step.call == call):
            return step
    return Step(session, call, label)


def forget(mine, step):
    """This step and every newer one: they were not on top of it, so they are gone."""
    for index in range(len(mine) - 1, -1, -1):
        if mine[index] is step:
            del mine[index:]
            break


def another(action, mine, top, label):
    """Why the step on top is not taken, and how to name it."""
    text = f"The next step to {action} is {top.label!r}"
    if label:
        return f"{text}, not {label!r}."
    name = f"id={top.call}" if top.call else f"label={json.dumps(top.label, ensure_ascii=False)}"
    return (f"{text}, " + (f"and the last edit of this connection was {mine[-1].label!r}. " if mine else
                           "which this connection did not make. ")
            + "Every agent and session of this place shares one history, so it can be the work of another. "
              f"Name it with {name} only if it is the one to {action}.")

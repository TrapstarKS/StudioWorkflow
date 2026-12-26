"""Summarize capture evidence independently of the strict Play verdict."""

import json
import re

from . import play_assets


GROUPS = ("visible", "background", "unknown")
MAX_FRAMES = 2048
MAX_SAMPLES = 32
_IMAGE_ID = re.compile(r"(?:rbxassetid://)?([0-9]{1,20})")


def _rows(value):
    return value if isinstance(value, list) else []


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _count(value):
    return value if type(value) is int and 0 <= value < 2**32 else 0


def _sample(row, item=None):
    if item is None:
        item = {}
        if play_assets.positive_id(row.get("id")):
            item["id"] = row["id"]
    if row.get("kind") in play_assets.KINDS:
        item["kind"] = row["kind"]
    reason = row.get("reason")
    if isinstance(reason, str) and len(reason) <= 48 and (
            reason in play_assets.ACCESS_REASONS or reason in play_assets.UI_REASONS
            or play_assets.FAILURE_REASON.fullmatch(reason)):
        item["reason"] = reason
    where = row.get("where")
    if isinstance(where, str) and where != item.get("where") and 0 < len(where) <= 512 and where.isprintable():
        if play_assets._public_path(where.replace("/", ".")) and "//" not in where:
            item["where"] = where
    return item


def _visible(visible, asset, row=None):
    # Keep overflow IDs so a visible failure never falls into the background sample.
    if asset not in visible:
        visible[asset] = {"id": asset} if len(visible) < MAX_SAMPLES else None
    item = visible[asset]
    if row is not None and item is not None:
        _sample(row, item)
    return item


def _frame(shot, number, visible, sources):
    missing = _mapping(shot.get("missing"))
    ui = _rows(shot.get("missing_ui"))
    gaps = {}
    for key in ("assets_pending", "ui_pending", "viewport_frames_not_rendered",
                "missing_visible_omitted", "missing_ui_omitted"):
        if count := _count(shot.get(key)):
            gaps[key] = count
    for key in ("fonts_pending", "sky_missing", "wait_timed_out"):
        if shot.get(key):
            gaps[key] = True
    if ui:
        gaps["missing_ui"] = len(ui)
        for row in ui:
            row = _mapping(row)
            asked = row.get("asked")
            if row.get("kind") == "font":
                key = "font_substitutions" if "drawn" in row else "missing_text"
            elif isinstance(asked, str) and asked.startswith("rbxthumb://"):
                key = "missing_thumbnails"
            else:
                if row.get("kind") == "image" and isinstance(asked, str):
                    match = _IMAGE_ID.fullmatch(asked)
                    if match and play_assets.positive_id(asset := int(match[1])):
                        _visible(visible, asset, row)
                continue
            gaps[key] = gaps.get(key, 0) + 1

    world = _rows(missing.get("visible"))
    hud = _rows(shot.get("missing_visible"))
    if world or hud:
        gaps["missing_visible"] = len(world) + len(hud)
    for rows in (world, hud):
        for row in rows:
            if play_assets.positive_id(row):
                _visible(visible, row)
            elif isinstance(row, dict) and play_assets.positive_id(row.get("id")):
                _visible(visible, row["id"], row)

    # Video frames can reuse an earlier asset list. Process each list only once.
    groups = _mapping(missing.get("assets"))
    if groups:
        sources.add(number)
        for kind, reasons in groups.items():
            for reason, ids in _mapping(reasons).items():
                detail = _sample({"kind": kind, "reason": reason})
                for asset in _rows(ids):
                    if play_assets.positive_id(asset) and (item := _visible(visible, asset)) is not None:
                        for key, value in detail.items():
                            item.setdefault(key, value)
    if groups or missing.get("assets_from_frame"):
        gaps["missing_assets"] = True
    for key in ("meshes", "textures", "pending", "loading", "plain_materials", "fitting",
                "saved_assets", "avatar", "tracking_limit", "lost"):
        if total := _count(missing.get(f"{key}_total")):
            gaps[key] = total
        elif missing.get(key):
            gaps[key] = len(missing[key]) if isinstance(missing[key], list) else _count(missing[key]) or True

    details = {"frame": number, "captured": True, **gaps}
    if "complete" in shot and type(shot["complete"]) is bool:
        details["renderer_complete"] = shot["complete"]
    if (gaps.get("missing_ui_omitted") or gaps.get("missing_visible_omitted")
            or missing.get("tracking_limit") or missing.get("assets_omitted")
            or any(missing.get(f"{key}_truncated") for key in ("meshes", "textures", "pending", "loading"))
            or "assets_from_frame" in missing and _count(missing["assets_from_frame"]) not in sources
            or "missing_ui_as_frame" in shot or "missing_visible_as_frame" in shot
            or _count(shot.get("video_index")) > 1 and "missing_ui" not in shot):
        details["limited"] = True
    if gaps or shot.get("complete") is False:
        details["status"] = "issues"
    elif details.get("limited") or shot.get("complete") is not True or not isinstance(shot.get("missing"), dict):
        details["status"] = "unknown"
    else:
        details["status"] = "no_issues_reported"
    return details


def _assets(report, visible, limited):
    assets = _mapping(report.get("asset_report"))
    groups = {name: [] for name in GROUPS}
    coverage = _rows(_mapping(report.get("visual")).get("captures")) and not limited
    truncated = bool(limited or assets.get("failed_truncated") or report.get("asset_failures_truncated")
                     or report.get("assets_failed_no_id_omitted") or report.get("assets_failed_why_dropped"))
    failures = {}
    # The complete retry list and additional instance details stay private.
    for row in _rows(assets.get("failed")):
        if isinstance(row, dict) and play_assets.positive_id(row.get("id")):
            failures.setdefault(row["id"], row)
        else:
            truncated = True
    for asset, item in visible.items():
        if item is None:
            truncated = True
            break
        if asset in failures:
            _sample(failures[asset], item)
        groups["visible"].append(item)
    for asset, row in failures.items():
        if asset in visible:
            continue
        # Lazy is a scheduling tier. It cannot establish that an image never appeared.
        if _rows(row.get("visible_in_captures")):
            name = "visible"
        elif row.get("kind") == "sound" or (coverage and row.get("visible_in_captures") == []):
            name = "background"
        else:
            name = "unknown"
        if len(groups[name]) < MAX_SAMPLES:
            groups[name].append(_sample(row))
        else:
            truncated = True
    anonymous = _rows(report.get("assets_failed_no_id"))
    for row in anonymous:
        if len(groups["unknown"]) == MAX_SAMPLES:
            truncated = True
            break
        groups["unknown"].append(_sample(_mapping(row)))
    named = max(_count(report.get("asset_failure_count")),
                _count(_mapping(report.get("asset_access")).get("failed")))
    total = max(named, _count(report.get("assets_failed")) - len(anonymous))
    if total > len(failures):
        truncated = True
        if len(groups["unknown"]) < MAX_SAMPLES:
            groups["unknown"].append({"unattributed": total - len(failures)})
    return dict(groups, truncated=truncated)


def describe(report):
    """Summarize a full, validated report before the capture list is shortened."""
    visual = _mapping(report.get("visual"))
    shots = _rows(visual.get("captures"))
    expected = _count(visual.get("frames"))
    omitted = _count(visual.get("captures_omitted")) + max(0, len(shots) - MAX_FRAMES)
    limited = bool(report.get("partial") or omitted or expected > MAX_FRAMES or visual.get("frames_at_last_step")
                   or expected and not isinstance(visual.get("captures"), list))
    frames, visible, sources = {}, {}, set()
    for index, shot in enumerate(shots[:MAX_FRAMES], 1):
        if not isinstance(shot, dict):
            limited = True
            continue
        number = _count(shot.get("frame", index))
        if not 1 <= number <= MAX_FRAMES or number in frames:
            limited = True
            continue
        frames[number] = _frame(shot, number, visible, sources)
    if not limited:
        for number in range(1, expected + 1):
            if number not in frames:
                frames[number] = {"frame": number, "captured": False, "status": "not_captured"}
    rows = [frames[n] for n in sorted(frames)]
    limited = limited or any(row.get("limited") or row["status"] in ("unknown", "not_captured") for row in rows)
    if not shots and not limited:
        status = "not_captured"
    elif any(row["status"] in ("issues", "not_captured") for row in rows):
        status = "issues"
    elif limited:
        status = "unknown"
    else:
        status = "no_issues_reported"
    result = {"status": status, "frames": rows, "assets": _assets(report, visible, limited)}
    if omitted:
        result["frames_omitted"] = omitted
    return result


def compact(quality):
    """Retain a bounded sample for verdict and MCP previews."""
    frames = _rows(quality.get("frames"))
    assets = _mapping(quality.get("assets"))
    groups = {key: _rows(assets.get(key))[:2] for key in GROUPS}
    groups["truncated"] = bool(assets.get("truncated") or any(len(_rows(assets.get(k))) > 2 for k in GROUPS))
    sample = {"status": quality.get("status"), "frames": frames[:3], "assets": groups}
    omitted = _count(quality.get("frames_omitted")) + max(0, len(frames) - 3)
    if omitted:
        sample["frames_omitted"] = omitted
    if len(json.dumps(sample, separators=(",", ":"))) > 1500:
        for key in GROUPS:
            groups[key] = [{k: row[k] for k in ("id", "kind", "reason", "unattributed") if k in _mapping(row)}
                           for row in groups[key]]
        groups["truncated"] = True
        sample["frames"] = [{k: row[k] for k in ("frame", "status") if k in _mapping(row)} for row in frames[:3]]
    return sample

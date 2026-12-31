"""Bounded private failure records. A retry is always filtered against the newly authorized source."""

from collections import Counter
import contextlib
import hmac
import json
import os
from pathlib import Path
import re

from . import play_recovery


MAX_ASSETS = 16_384
DEFAULT_BYTES = 256 * 1024 * 1024
MAX_BYTES = 2**31
DEFAULT_TIMEOUT = 270
MAX_TIMEOUT = 900
OPTIONS = ("asset_paths", "asset_rest", "asset_bytes", "asset_timeout", "asset_cache", "asset_scope",
           "follow_requires", "preload_ui")
MAX_ID = 2**63 - 1
# Room for two lists of up to MAX_ASSETS instance names (160 Unicode characters each).
MAX_LOG = 28 * 1024 * 1024
KEEP_LOGS = 64
KEEP_BYTES = 32 * 1024 * 1024
MAX_SCAN = 4096
MAX_PRUNE = 16
RUN = re.compile(r"run-[0-9a-f]{24}")
KINDS = ("union", "texture_pack", "font_family", "font_face",
         "mesh", "texture", "decal", "sound", "animation", "image", "clothing", "sky", "script", "unknown")
ACCESS_REASONS = {"http_401", "http_403", "http_404", "http_429", "empty", "invalid", "redirect", "network", "cache_busy"}
ACCESS_REASONS.update(("outside", "not_selected", "byte_limit", "time_limit", "timeout", "pending"))
RETRYABLE = {"time_limit", "byte_limit", "timeout", "pending", "network", "cache_busy", "request_failed",
             "http_408", "http_429", "http_500", "http_502", "http_503", "http_504"}
FAILURE_REASON = re.compile(r"(?:cached: )?(?:HTTP [45][0-9]{2}|request failed|forbidden|timeout|empty|unknown)"
                            r"|(?:cached_)?(?:http_[45][0-9]{2}|request_failed|forbidden|timeout|unknown|other)")
_FAILURE_KEYS = {"id", "reason"}
_VISIBLE_KEYS = _FAILURE_KEYS | {"where"}
_SAMPLE_KEYS = _VISIBLE_KEYS | {"kind", "visible_in_captures", "tier", "related_id"}
_SAMPLE_PATH = re.compile(r"[\w .~/\[\]#?+\-…]+")
_UI_KEYS = {"kind", "asked", "screen", "where", "reason", "drawn", "others"}
UI_REASONS = {"no such font family", "still loading", "no connection", "blocked by Roblox", "in review",
              "no such thumbnail", "not a thumbnail type", "not a file of this Studio", "not the address of an image",
              "not an image", "not a font", "no fonts of Studio were found", "made by a script", "videos are not played"}
_THUMB = (r"(?:type=(?:Asset|Avatar|AvatarBust|AvatarHeadShot|BadgeIcon|BundleThumbnail|FontFamily|GameIcon|GamePass"
          r"|GameThumbnail|GroupIcon|Look|Outfit)|id=[0-9]{1,20}|[wh]=[0-9]{1,5}|filters=circular)")
UI_ASKED = re.compile(
    rf"(?:[0-9]{{1,20}}|rbxassetid://[0-9]{{1,20}}|rbxthumb://{_THUMB}(?:&{_THUMB}){{0,7}}"
    r"|rbxasset://(?:[A-Za-z0-9_@ -][A-Za-z0-9_@. -]*/)*[A-Za-z0-9_@ -][A-Za-z0-9_@. -]*"
    r"\.(?i:json|ttf|otf|png|jpe?g|bmp|tga|dds|gif|mesh)"
    r"|a web address|an EditableImage|\(redacted\))(?: \(other text omitted\))?(?: [0-9]{1,4}(?: italic)?)?")
UI_DRAWN = re.compile(r"its public thumbnail|a plain bar|rbxassetid://[0-9]{1,20}(?: \(other text omitted\))?"
                      r"|[A-Za-z0-9_-]{1,64}|\(redacted\)")
UI_PATH = re.compile(r"(?:[^\x00-\x7f]|[A-Za-z0-9 ._+!(),'\[\]-])*")
# Check for a digit once per run, even in long names made entirely of letters.
UI_KEY = re.compile(r"(?<![A-Za-z0-9_+-])(?=[A-Za-z_+-]*[0-9])[A-Za-z0-9_+-]{32,}")
UI_SECRETS = ("roblosecurity", "bearer", "cookie", "apikey", "api_key", "api-key", "api key", "token", "signature",
              "secret", "password", "credential", "authorization")
_SAMPLE_SECRET = re.compile(r"(?i)https?[/ ]|//|api\.key|" + "|".join(map(re.escape, UI_SECRETS)))


def positive_id(value):
    return type(value) is int and 0 < value <= MAX_ID


def public_error(message):
    # Only native, fixed diagnostics may accompany the final account check.
    if message in ("seed_assets: cannot read saved place",
                   "seed_assets: none of the ids is a static asset of the saved place",
                   "seed_assets requires a saved file in a .studio-workflow workspace or beside it",
                   "seed_assets needs asset_cache use or refresh",
                   "seed_assets requires only file and asset_auth studio"):
        return message
    if isinstance(message, str) and message.startswith("asset_paths:"):
        return "asset_paths: saved instance not found. Check the paths in the saved place."
    if isinstance(message, str) and message.startswith("asset_auth: "):
        detail = message.removeprefix("asset_auth: ")
        if detail in (
                "Studio account could not be verified", "Studio account verification got no answer",
                "Studio account changed or signed out", "Studio session unavailable or unverified",
                "HTTP 401, Studio session no longer verified", "HTTP 403, Studio account verification denied",
                "HTTP 429, asset rate limit reached", "Studio asset time limit reached", "no active Studio account",
                "private asset cache unavailable", "unsafe workspace cache path", "cannot start asset preparation",
                "cannot open the local asset channel", "saved asset list changed between devices",
        ) or re.fullmatch(r"saved place exceeds asset_limit of [0-9]{1,5} distinct static assets", detail):
            return message
        code = re.match(r"HTTP ([45][0-9]{2})\b", detail)
        if code:
            return "asset_auth: " + code[0]
    return "asset_auth: asset access failed. Check Studio access and the local cache."


def validate(options, *, seed=False):
    limit = options.get("asset_limit", MAX_ASSETS)
    if type(limit) is not int or not 1 <= limit <= MAX_ASSETS:
        raise ValueError("asset_limit must be an integer from 1 to 16384")
    for field in ("asset_limit", *OPTIONS):
        if field in options and options.get("asset_auth") != "studio":
            raise ValueError(f'{field} requires asset_auth="studio"')
    for field, low, high in (("asset_bytes", 1, MAX_BYTES), ("asset_timeout", 1, MAX_TIMEOUT),
                             ("follow_requires", 0, 1)):
        value = options.get(field, low)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{field} must be an integer from {low} to {high}")
    for field, choices in (("asset_rest", ("lazy", "skip", "all")), ("asset_cache", ("use", "refresh", "off")),
                           ("asset_scope", ("saved_static", "place"))):
        if field in options and options[field] not in choices:
            raise ValueError(f"{field} must be one of {', '.join(choices)}")
    if type(options.get("preload_ui", False)) is not bool:
        raise ValueError("preload_ui must be a boolean")
    if "asset_paths" in options:
        paths = options["asset_paths"]
        if not isinstance(paths, list) or not 1 <= len(paths) <= 128:
            raise ValueError("asset_paths needs 1 to 128 saved instance paths")
        seen = set()
        for path in paths:
            if (not isinstance(path, str) or len(path) > 512 or re.search(r"[\x00-\x1f\x7f\\\ud800-\udfff]", path)
                    or len(path.encode("utf-8")) > 512 or "." in path and "/" in path):
                raise ValueError("asset_paths needs . or / paths of at most 512 UTF-8 bytes each")
            parts = tuple(re.split(r"[./]", path))
            if any(not part or part.strip() != part for part in parts) or parts in seen:
                raise ValueError("asset_paths cannot contain empty or padded segments or duplicate paths")
            seen.add(parts)
    elif options.get("asset_rest") == "skip":
        raise ValueError("asset_rest=skip requires asset_paths")
    if type(options.get("reset_failed_assets", False)) is not bool:
        raise ValueError("reset_failed_assets must be a boolean")
    if not seed:
        return
    if options.get("asset_cache") == "off":
        raise ValueError("seed_assets needs asset_cache use or refresh")
    if "ids" in options:
        ids = options["ids"]
        if not isinstance(ids, list) or not 1 <= len(ids) <= limit or not all(map(positive_id, ids)):
            raise ValueError("ids must be a nonempty JSON array of positive integer asset IDs within asset_limit")
        if "from_run" in options:
            raise ValueError("Give either ids or from_run")
    if "from_run" in options:
        run = options["from_run"]
        if not isinstance(run, str) or not RUN.fullmatch(run):
            raise ValueError("from_run requires an exact asset_failure_run from this workspace")


def wire(request, job):
    place = getattr(job, "saved_asset_place_id", None)
    if place is not None and request.get("asset_auth") == "studio":
        if not positive_id(place):
            raise ValueError("Invalid saved place identity")
        request["asset_place_id"] = place


def _valid_failure(asset_id, reason):
    return (positive_id(asset_id) and isinstance(reason, str) and len(reason) <= 48
            and (reason in ACCESS_REASONS or FAILURE_REASON.fullmatch(reason) is not None))


def _validate_rows(rows, truncated, *, tries=False):
    if not isinstance(rows, list) or len(rows) > MAX_ASSETS or type(truncated) is not bool:
        raise ValueError("Invalid asset failure list")
    for row in rows:
        if (not isinstance(row, dict) or row.keys() - ({"tries"} if tries else set()) != _FAILURE_KEYS
                or not _valid_failure(row["id"], row["reason"]) or not positive_id(row.get("tries", 1))):
            raise ValueError("Invalid asset failure entry")


def _sample(row, *, visible=False):
    keys = _VISIBLE_KEYS if visible else _SAMPLE_KEYS
    if not isinstance(row, dict) or not row.keys() <= keys:
        raise ValueError("Invalid asset sample")
    if not _valid_failure(row.get("id"), row.get("reason")):
        raise ValueError("Invalid asset failure entry")
    where = row.get("where", None if visible else "")
    if not isinstance(where, str) or len(where) > 512 or not where.isprintable():
        raise ValueError("Invalid asset sample details")
    if not visible:
        frames = row.get("visible_in_captures", [])
        if (not positive_id(row.get("related_id", 1))
                or row.get("kind", "unknown") not in KINDS
                or row.get("tier", "lazy") not in ("paths", "visible", "lazy")
                or not isinstance(frames, list) or len(frames) > 2048
                or any(not positive_id(i) or i > 2048 for i in frames)):
            raise ValueError("Invalid asset sample details")
    if where and (not _SAMPLE_PATH.fullmatch(where) or _SAMPLE_SECRET.search(where) or UI_KEY.search(where)):
        row["where"] = "(redacted)"


def _public_path(path):
    # Its names come joined, and a name can have dots of its own: the path is public whole or not at all.
    if not UI_PATH.fullmatch(path) or UI_KEY.search(path):
        return False
    lower = path.lower()
    return not any(word in lower for word in UI_SECRETS)


def _ui_row(row, paths=None):
    if (not isinstance(row, dict) or not row.keys() <= _UI_KEYS
            or row.get("kind") not in ("image", "font", "video")
            or type(row.get("others", 0)) is not int or not 0 <= row.get("others", 0) <= 2**32 - 1):
        raise ValueError("Invalid missing_ui row")
    if paths is None:
        paths = {}
    for key in ("asked", "screen", "where", "reason", "drawn"):
        text = row.get(key, "" if key == "drawn" else None)
        if not isinstance(text, str) or len(text) > 256 or not text.isprintable():
            raise ValueError("Invalid missing_ui row details")
        if key not in row:
            continue
        if key in ("screen", "where"):
            if text not in paths:
                paths[text] = _public_path(text)
            if not paths[text]:
                row[key] = "(redacted)"
        elif key == "reason":
            if text not in UI_REASONS and text not in ACCESS_REASONS and not FAILURE_REASON.fullmatch(text):
                row[key] = "unknown"
        elif not (UI_ASKED if key == "asked" else UI_DRAWN).fullmatch(text) or UI_KEY.search(text):
            row[key] = "(redacted)"


def failures_without_id(report):
    """Check and redact the rows of what failed under an address that names no asset id. Returns how many there are."""
    rows, omitted = report.get("assets_failed_no_id"), report.get("assets_failed_no_id_omitted", 0)
    if rows is None and not omitted:
        return 0
    if not isinstance(rows, list) or not 1 <= len(rows) <= 32 or type(omitted) is not int or not 0 <= omitted < 2**32:
        raise ValueError("Invalid assets_failed_no_id")
    for row in rows:
        if (not isinstance(row, dict) or row.keys() != {"kind", "asked", "where", "reason"}
                or row["kind"] not in ("image", "mesh")
                or any(not isinstance(row[key], str) or len(row[key]) > 256 or not row[key].isprintable()
                       for key in ("asked", "where", "reason"))):
            raise ValueError("Invalid assets_failed_no_id row")
        if not UI_ASKED.fullmatch(row["asked"]) or UI_KEY.search(row["asked"]):
            row["asked"] = "(redacted)"
        if not _public_path(row["where"]):
            row["where"] = "(redacted)"
        if row["reason"] not in ACCESS_REASONS and not FAILURE_REASON.fullmatch(row["reason"]):
            row["reason"] = "unknown"
    return len(rows) + omitted


def validate_report(result, budget):
    report = result["asset_report"]
    access = result["asset_access"]
    invalid = "Invalid asset_report from play_test"

    def count(value, high=MAX_ASSETS):
        return type(value) is int and 0 <= value <= high

    if not isinstance(report, dict):
        raise ValueError(invalid)
    tiers, failed = report.get("by_tier"), report.get("failed")
    if (type(report.get("budget_bytes")) is not int or report["budget_bytes"] != budget
            or not count(report.get("used_bytes"), budget) or report["used_bytes"] != access["bytes"]
            or not count(report.get("cache_hits")) or report["cache_hits"] != access["cache_hits"]
            or not count(report.get("pending", 0), MAX_ASSETS - access["total"])
            or not isinstance(tiers, dict) or tiers.keys() - {"paths", "visible", "lazy", "skipped"}
            or not count(tiers.get("skipped", 0))
            or not isinstance(failed, list) or len(failed) > 32
            or type(report.get("failed_truncated", False)) is not bool
            or report.get("cache", "use") not in ("off", "refresh", "use")):
        raise ValueError(invalid)
    groups = tiers.keys() - {"skipped"}
    for key in groups:
        stats = tiers[key]
        if (not isinstance(stats, dict) or stats.keys() - {"asked", "loaded", "bytes", "failed", "cache_hits"}
                or not all(count(stats.get(k)) for k in ("asked", "loaded", "failed"))
                or stats["asked"] != stats["loaded"] + stats["failed"]
                or not count(stats.get("cache_hits", 0), stats["loaded"]) or not count(stats.get("bytes"), budget)):
            raise ValueError(invalid)
    for field, total in (("asked", "total"), ("failed", "failed"), ("loaded", "authorized"),
                         ("cache_hits", "cache_hits")):
        if (all(field in tiers[key] for key in groups)
                and sum(tiers[key][field] for key in groups) != access.get(total)):
            raise ValueError(invalid)
    if (len(failed) > access["failed"]
            or report.get("failed_truncated", False) != (len(failed) < access["failed"])):
        raise ValueError(invalid)
    for key, high in (("reserve_bytes", budget), ("cache_bytes", 2**53 - 1), ("cache_evicted", 2**32 - 1)):
        if key in report and not count(report[key], high):
            raise ValueError(invalid)
    for key, fields in (("place_context", {"asked", "authorized"}),
                        ("broker", {"grant_requests", "grant_hits", "http_429"}),
                        ("selection", {"instances", "scripts", "followed_modules"})):
        if key not in report:
            continue
        block = report[key]
        if (not isinstance(block, dict) or block.keys() != fields
                or not all(count(value, 2**32 - 1) for value in block.values())
                or key == "place_context" and block["authorized"] > block["asked"]
                or key == "selection" and block["followed_modules"] > 512):
            raise ValueError(invalid)
    for row in failed:
        _sample(row)
        if row["reason"] not in access["reasons"] or row.get("tier", "lazy") not in groups:
            raise ValueError(invalid)
    if "additional_failures" in report:
        more = report["additional_failures"]
        if not isinstance(more, list) or len(more) > MAX_ASSETS * 2:
            raise ValueError(invalid)
        seen = {row["id"] for row in failed}
        for row in more:
            _sample(row)
            if row["id"] in seen or not row.get("where"):
                raise ValueError(invalid)
            seen.add(row["id"])
            if row["reason"] not in ("not_selected", "outside") and (
                    row["reason"] not in access["reasons"] or row.get("tier") not in groups):
                raise ValueError(invalid)
    fields = ("budget_bytes", "used_bytes", "reserve_bytes", "cache_hits", "cache_bytes", "cache", "cache_evicted",
              "by_tier", "failed", "failed_truncated", "additional_failures", "place_context", "selection", "broker",
              "pending")
    result["asset_report"] = {key: report[key] for key in fields if key in report}


def _valid_count(value):
    return type(value) is int and 0 <= value < 2**32


def _reason_key(reason):
    return reason.removeprefix("cached: ").removeprefix("cached_").lower().replace(" ", "_")


def _reason_counts(raw):
    reasons = Counter()
    if isinstance(raw, dict):
        for reason, count in raw.items():
            if not _valid_count(count) or not count:
                continue
            if (not isinstance(reason, str) or len(reason) > 48
                    or reason not in ACCESS_REASONS and not FAILURE_REASON.fullmatch(reason)):
                reason = "unknown"
            reasons[_reason_key(reason)] += count
    return reasons


def _row_reasons(rows):
    if not isinstance(rows, list):
        return Counter()
    return _reason_counts(Counter(row["reason"] for row in rows if isinstance(row, dict)
                                  and isinstance(row.get("reason"), str)))


def _legacy_counts(result):
    # Old guests can report the same loss in the log, retry rows and every frame.
    reasons = _reason_counts(result.get("assets_failed_why"))
    reasons |= _row_reasons(result.get("asset_failures"))
    visual = result.get("visual")
    shots = visual.get("captures") if isinstance(visual, dict) else None
    frame = shots[-1] if isinstance(shots, list) and shots else visual
    pending = 0
    if isinstance(frame, dict):
        if _valid_count(frame.get("assets_pending")):
            pending = frame["assets_pending"]
        missing = frame.get("missing")
        if isinstance(missing, dict):
            reasons |= _reason_counts(missing.get("reasons"))
        reasons |= _row_reasons(frame.get("missing_visible"))
    pending = max(pending, reasons.pop("pending", 0))
    failed = result.get("assets_failed")
    refused = max(failed if _valid_count(failed) else 0, sum(reasons.values()))
    return pending, refused, reasons


def add_summary(result, *, capture=False):
    """Prefer final counts over frame samples. Never reproduce arbitrary error text."""
    result.pop("asset_summary", None)
    counts = result.pop("asset_counts", None)
    access = result.get("asset_access")
    if access is not None and "total" in access:
        report = result.get("asset_report", {})
        ready = access["authorized"]
        reasons = _reason_counts({key: detail["count"] for key, detail in access["reasons"].items()})
        for key, count in (("outside", result.get("asset_scope", {}).get("outside", 0)),
                           ("not_selected", report.get("by_tier", {}).get("skipped", 0))):
            if count:
                reasons[key] = max(count, reasons[key])
        pending = report.get("pending", 0) + reasons.pop("pending", 0)
        refused = sum(reasons.values())
        requested = ready + pending + refused
    elif counts is not None and access is None:
        keys = ("requested", "ready", "pending", "refused")
        if not isinstance(counts, dict) or not all(_valid_count(counts.get(k)) for k in keys):
            raise ValueError("Invalid asset_counts from play_test")
        requested, ready, pending, refused = (counts[k] for k in keys)
        reasons = _reason_counts(counts.get("reasons"))
        if requested != ready + pending + refused or sum(reasons.values()) > refused:
            raise ValueError("Inconsistent asset_counts from play_test")
        result["asset_counts"] = {key: counts[key] for key in keys}
        result["asset_counts"]["reasons"] = dict(reasons)
    else:
        runs = result.get("runs")
        devices = [run for run in runs if isinstance(run, dict)] if isinstance(runs, list) else []
        if not (capture or access or any(report.get(k) for report in [result, *devices]
                                         for k in ("visual", "assets_failed", "assets_failed_why", "asset_failures"))):
            return
        pending, refused, reasons = _legacy_counts(result)
        if devices:
            totals = [_legacy_counts(run) for run in devices]
            pending = max(pending, sum(row[0] for row in totals))
            refused = max(refused, sum(row[1] for row in totals))
            reasons |= sum((row[2] for row in totals), Counter())
        ready = access["authorized"] if access else "?"
        requested = ready + pending + refused if access else "?"
    # Raw reports count unsuccessful attempts. The headline separates recoverable
    # items from refusals, without changing the evidence used by retry_assets.
    retryable = min(refused, sum(reasons[key] for key in RETRYABLE))
    pending += retryable
    refused -= retryable
    main = min(reasons, key=lambda key: (-reasons[key], key)) if reasons else (
        "unknown" if refused else "pending" if pending else "none")
    label = main.replace("_", " ").replace("http ", "HTTP ")
    line = (f"Assets · {requested} requested · {ready} ready · {pending} pending · {refused} refused"
            f" · main reason {label}.")
    if access is None and reasons.keys() & {"http_401", "http_403", "forbidden"}:
        line += ' Use asset_auth="studio" with an authorized Studio account.'
    result["asset_summary"] = line


def short_report(report, limit=8):
    if "additional_failures" in report:
        report = dict(report)
        del report["additional_failures"]
    if len(report["failed"]) <= limit:
        return report
    return dict(report, failed=report["failed"][:limit], failed_truncated=True)


IMAGE_GAP = "ContentProvider:GetAssetFetchStatus and ImageLabel.IsLoaded may disagree with rendered images."


def _viewport_gap(count):
    noun = "ViewportFrame" if count == 1 else "ViewportFrames"
    return f"The most affected capture omitted 3D content for {count} visible {noun}."


def _viewport_count(rows):
    if isinstance(rows, list) and len(rows) == 1:
        row = rows[0]
        if isinstance(row, dict) and row.keys() == {"class", "visible"} and row["class"] == "ViewportFrame":
            count = row["visible"]
            if type(count) is int and 1 <= count <= 2**32 - 1:
                return count
    return None


def short_gaps(gaps):
    """Only project bounded diagnostics. Rendering omissions do not count as API calls."""
    result = {}
    total = gaps.get("total")
    if type(total) is int and 0 <= total < 2**64:
        result["total"] = total
    count = _viewport_count(gaps.get("not_rendered"))
    if count is not None:
        result["not_rendered"] = [{"class": "ViewportFrame", "visible": count}]
    notes = gaps.get("capture")
    if isinstance(notes, list):
        allowed = (_viewport_gap(count), IMAGE_GAP) if count else (IMAGE_GAP,)
        safe = [note for note in allowed if note in notes[:2]]
        if safe:
            result["capture"] = safe
    return result


def _first_frame(visual):
    shots = visual.get("captures")
    if not isinstance(shots, list) or not shots:
        return {}
    if "video_requested" in visual:
        return next((shot for shot in shots if isinstance(shot, dict)
                     and type(shot.get("video_index")) is int and shot["video_index"] == 1), {})
    return shots[0] if isinstance(shots[0], dict) else {}


def text_not_drawn(frame):
    """A font row that names nothing in its place: the text is not in the picture at all."""
    rows = frame.get("missing_ui") if isinstance(frame, dict) else None
    return isinstance(rows, list) and any(
        isinstance(row, dict) and row.get("kind") == "font" and "drawn" not in row for row in rows)


def waited_for_assets(visual):
    first = _first_frame(visual)
    return visual.get("wait_assets_requested") is True or any(
        (type(frame.get("waited_ms")) is int and 0 <= frame["waited_ms"] < 2**32)
        or type(frame.get("wait_timed_out")) is bool
        for frame in (visual, first))


def capture_details(report, visual, request):
    engine = report.get("engine_gaps")
    declared = None
    if isinstance(engine, dict) and "not_rendered" in engine:
        declared = _viewport_count(engine["not_rendered"])
        if declared is None:
            raise ValueError("Invalid engine_gaps.not_rendered")
    if not isinstance(visual, dict):
        return
    shots = visual.get("captures", [])
    if not isinstance(shots, list):
        return
    specs = (step["capture"] for step in request.get("steps") or [] if isinstance(step, dict) and "capture" in step)
    if "video_requested" in visual:
        spec = next((s for s in specs if isinstance(s, dict) and s.get("video") is True), None)
    else:
        spec = next(specs, None)
    if isinstance(spec, dict) and spec.get("wait_assets"):
        visual["wait_assets_requested"] = True
    visible = {}
    viewports = None
    textless = False
    for frame in [visual, *shots]:
        if not isinstance(frame, dict):
            continue
        count = frame.get("viewport_frames_not_rendered", 0)
        drawn = frame.get("viewport_frames", 0)
        wait = frame.get("waited_ms", 0)
        rows = frame.get("missing_visible", [])
        ui = frame.get("missing_ui", [])
        if (type(count) is not int or not 0 <= count <= 2**32 - 1
                or type(drawn) is not int or not 0 <= drawn <= 2**32 - 1
                or type(wait) is not int or not 0 <= wait <= 2**32 - 1
                or type(frame.get("wait_timed_out", False)) is not bool
                or type(frame.get("missing_visible_omitted", 0)) is not int
                or not 0 <= frame.get("missing_visible_omitted", 0) <= 2**32 - 1
                or not isinstance(rows, list) or len(rows) > MAX_ASSETS
                or not isinstance(ui, list) or len(ui) > 32
                or type(frame.get("missing_ui_omitted", 0)) is not int
                or not 0 <= frame.get("missing_ui_omitted", 0) <= 2**32 - 1):
            raise ValueError("Invalid capture asset diagnostics")
        # A missing font without a fallback leaves the text undrawn.
        if ui:
            paths = {}
            for row in ui:
                _ui_row(row, paths)
            if text_not_drawn(frame):
                textless = True
                if "complete" in frame:
                    frame["complete"] = False
        if "viewport_frames_not_rendered" in frame:
            viewports = max(viewports or 0, count)
        for row in rows:
            _sample(row, visible=True)
            if len(visible) < 3:
                visible.setdefault(row["id"], row["reason"])
        if len(rows) > 32:
            frame["missing_visible"] = rows[:32]
            frame["missing_visible_omitted"] = frame.get("missing_visible_omitted", 0) + len(rows) - 32
    first = _first_frame(visual)
    if text_not_drawn(first):
        visual["first_frame_complete"] = False
    if textless:
        report["asset_note"] = ("Interface text is missing from the picture: no font for it was found. See missing_ui. "
                                + report.get("asset_note", "")).strip()
        visual["render_incomplete"] = True
    for key in ("waited_ms", "wait_timed_out"):
        if key in first:
            visual[key] = first[key]
    if declared is not None and viewports is not None and declared != viewports:
        raise ValueError("Inconsistent engine_gaps.not_rendered")
    viewports = declared or viewports
    gaps = []
    if viewports:
        visual["viewport_frames_not_rendered"] = viewports
        gaps.append(_viewport_gap(viewports))
    if visible:
        sample = ", ".join(f"{key} ({reason})" for key, reason in visible.items())
        report["asset_note"] = (f"Missing visible images: {sample}. A placeholder may be blank in Roblox. "
                                + report.get("asset_note", "")).strip()
        visual["render_incomplete"] = True
    if visible or request.get("preload_ui") or shots and (
            request.get("asset_auth") == "studio" or any(
                isinstance(shot, dict) and "missing_visible" in shot for shot in shots)):
        gaps.append(IMAGE_GAP)
    if gaps:
        if not isinstance(report.get("engine_gaps"), dict):
            report["engine_gaps"] = {}
        if viewports:
            report["engine_gaps"]["not_rendered"] = [{"class": "ViewportFrame", "visible": viewports}]
        report["engine_gaps"]["capture"] = gaps


def _read(area, path, maximum):
    from .playtest import _pin_windows, _plain
    with area.directory(path.parent) as parent, contextlib.ExitStack() as stack:
        if os.name == "nt":
            _pin_windows(path, stack)
        info = _plain(path)
        if info.st_size > maximum:
            raise ValueError("Oversized asset log")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path if parent is None else path.name, flags, dir_fd=parent), "rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise ValueError("Asset log changed")
            data = stream.read(info.st_size + 1)
            current = os.fstat(stream.fileno())
            if (len(data) != info.st_size or current.st_size != info.st_size or current.st_nlink != 1
                    or current.st_mtime_ns != info.st_mtime_ns or not os.path.samestat(info, _plain(path))):
                raise ValueError("Asset log changed")
            return data


def _tag(area, folder, run, data):
    key = _read(area, folder / ".key", 32)
    if len(key) != 32:
        raise ValueError("Invalid asset log key")
    prefix = os.fsencode(os.path.normcase(str(area.root))) + b"\0" + run.encode("ascii") + b"\0"
    mac = hmac.new(key, prefix, "sha256")
    mac.update(data)
    return mac.hexdigest()


def _location(root):
    from .playtest import CaptureArea
    state = Path(root) / ".studio-workflow"
    return CaptureArea(state / "captures"), state / "asset-failures"


def _record_bytes(record):
    return json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _save(root, run, rows, truncated, job, details):
    area, folder = _location(root)
    with area.directory(folder, create=True):
        try:
            (folder / ".key").lstat()
        except FileNotFoundError:
            with contextlib.suppress(FileExistsError):
                area.publish(folder / ".key", os.urandom(32), job)
        record = {"asset_failures": rows, "asset_failures_truncated": truncated}
        if details:
            record["asset_details"] = details
        data = _record_bytes(record)
        tag = _tag(area, folder, run, data).encode("ascii")
        # Append the hex tag to the nonempty object without encoding all rows twice.
        suffix = b',"integrity":"' + tag + b'"}'
        if len(data) - 1 + len(suffix) > MAX_LOG:
            raise ValueError("Oversized asset log")
        data = b"".join((memoryview(data)[:-1], suffix))
        area.publish(folder / (run + ".json"), data, job)
        with contextlib.suppress(OSError, ValueError):
            _prune(area, folder, run)


def _verified_rows(area, folder, run):
    record = _read(area, folder / (run + ".json"), MAX_LOG)
    report = json.loads(record, object_pairs_hook=play_recovery._unique)
    if (not isinstance(report, dict) or report.keys() - {"asset_details"}
            != {"asset_failures", "asset_failures_truncated", "integrity"}):
        raise ValueError
    rows = report["asset_failures"]
    _validate_rows(rows, report["asset_failures_truncated"])
    tag = report.pop("integrity")
    data = _record_bytes(report)
    if not isinstance(tag, str) or not tag.isascii() or not hmac.compare_digest(tag, _tag(area, folder, run, data)):
        raise ValueError
    return rows


def _prune(area, folder, current):
    """Only retire signed records. Concurrent publication or cleanup can win the race."""
    from .playtest import _plain
    with area.directory(folder) as parent:
        names = []
        windows_entries = []
        with os.scandir(folder if parent is None else parent) as entries:
            for index, entry in enumerate(entries):
                if index >= MAX_SCAN:
                    return
                name = entry.name
                if not name.endswith(".json") or not RUN.fullmatch(name[:-5]):
                    continue
                names.append(name)
                if parent is None and len(names) <= KEEP_LOGS:
                    windows_entries.append(entry)
        if len(names) <= KEEP_LOGS:
            if len(names) * MAX_LOG <= KEEP_BYTES:
                return
            # Windows enumerates sizes. Only skip cleanup on that evidence, never delete on it.
            if parent is None:
                with contextlib.suppress(OSError):
                    if sum(entry.stat(follow_symlinks=False).st_size for entry in windows_entries) <= KEEP_BYTES:
                        return
        logs = []
        for name in names:
            with contextlib.suppress(OSError, ValueError):
                info = _plain(folder / name)
                if info.st_size <= MAX_LOG:
                    logs.append((info.st_mtime_ns, name, info))
        if len(logs) <= KEEP_LOGS and sum(info.st_size for _, _, info in logs) <= KEEP_BYTES:
            return
        # Always keep the log returned by this call, including tied timestamps.
        logs.sort(key=lambda item: (item[1][:-5] == current, item[0], item[1]), reverse=True)
        used = 0
        for index, (_, _, info) in enumerate(logs):
            used += info.st_size
            if index >= KEEP_LOGS or used > KEEP_BYTES:
                break
        remaining = 2 * MAX_LOG
        for _, name, before in reversed(logs[max(index, len(logs) - MAX_PRUNE):]):
            run = name[:-5]
            if run == current or before.st_size > remaining:
                continue
            remaining -= before.st_size
            with contextlib.suppress(OSError, ValueError, RecursionError):
                _verified_rows(area, folder, run)
                path = folder / name
                after = _plain(path)
                if (os.path.samestat(before, after) and before.st_size == after.st_size
                        and before.st_mtime_ns == after.st_mtime_ns):
                    os.unlink(path if parent is None else name, dir_fd=parent)


def _retry_decisions(rows):
    # A conflicting refusal for the same id takes precedence over a transient failure.
    by_reason = {}
    allowed = {}
    for row in rows:
        asset_id, reason = row["id"], row["reason"]
        if reason not in by_reason:
            by_reason[reason] = _reason_key(reason) in RETRYABLE
        allowed[asset_id] = allowed.get(asset_id, True) and by_reason[reason]
    return allowed


def _retry_ids(rows):
    return [asset_id for asset_id, retry in _retry_decisions(rows).items() if retry]


def selection(root, options):
    if options.get("asset_auth") != "studio":
        raise ValueError('seed_assets requires explicit asset_auth="studio"')
    validate(options, seed=True)
    if "from_run" not in options:
        return {k: options[k] for k in ("ids",) if k in options}
    run = options["from_run"]
    area, folder = _location(root)
    try:
        rows = _verified_rows(area, folder, run)
    except (ValueError, OSError, RecursionError):
        raise ValueError("from_run requires an intact local failure log from this workspace") from None
    ids = _retry_ids(rows)
    if not ids:
        raise ValueError("from_run contains no recoverable asset failures")
    if len(ids) > options.get("asset_limit", MAX_ASSETS):
        raise ValueError("from_run exceeds asset_limit after selecting recoverable failures")
    return {"ids": ids}


def collect(result, job, *, captures=None):
    """Remove private rows before a full, short or paged report can escape. Returns them for the picture summary."""
    fields = {"asset_failures", "asset_failures_truncated", "asset_scope", "asset_failures_reset", "asset_report",
              "asset_access", "asset_auth", "asset_failure_run", "asset_retry_count", "asset_failure_count"}
    if isinstance(result.get("runs"), list) and any(
            isinstance(run, dict) and run.keys() & fields
            for run in result["runs"]):
        raise ValueError("Asset failures require a top-level report")
    for key in ("asset_failure_run", "asset_failure_count", "asset_retry_count"):
        result.pop(key, None)
    report = result.get("asset_report", {})
    details = report.pop("additional_failures", []) if isinstance(report, dict) else []
    if not details and not result.keys() & {"asset_failures", "asset_failures_truncated"}:
        return []
    if not result.keys() & {"asset_failures", "asset_failures_truncated"}:
        rows, truncated = [], False
    else:
        rows = result.pop("asset_failures", None)
        truncated = result.pop("asset_failures_truncated", None)
    _validate_rows(rows, truncated, tries=True)
    failed, rows = rows, [{"id": row["id"], "reason": row["reason"]} for row in rows]
    result.update(asset_failure_count=len(rows), asset_retry_count=sum(_retry_decisions(rows).values()),
                  asset_failures_truncated=truncated)
    if rows or details:
        root = getattr(job, "workspace", None)
        if root is None and captures is not None and captures.standard:
            root = captures.root
        if root is not None:
            run = "run-" + os.urandom(12).hex()
            private = [row for row in failed if "tries" in row]
            if details:
                for group in (report.get("failed", []), details):
                    for detail in group:
                        _sample(detail)
                        private.append({k: detail[k] for k in ("id", "reason", "related_id", "where") if k in detail})
            _save(root, run, rows, truncated, job, private)
            result["asset_failure_run"] = run
    return failed

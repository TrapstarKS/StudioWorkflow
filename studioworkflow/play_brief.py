"""The default play_test answer: the verdict, what failed and why, and where the pictures are. What it leaves out is named
in `omitted` and stays readable with report="full" and the run_id."""

import json
import re

SMALL = 1200  # characters. A report up to this size is whole.
SAMPLES = 3
FILES = 5
FIRST = ("ok", "error", "summary", "failed_step", "steps_ok")
# What a passed step repeats from the request or measures. Any other field is an answer.
SILENT = {"i", "ok", "t", "ms", "frames", "wait", "run", "on", "as", "player", "target", "click", "key", "fire", "action",
          "prompt", "click_3d", "times", "every", "simulation_tick"}
SILENT_CAPTURE = SILENT | {"capture", "value"}
SHOT_DETAIL = "ms", "view", "origin"
# Advice that explains neither a failed step nor why ok is false.
STANDING = "Assets were requested without an account", "The first frame is incomplete", "The failure log is partial"


def _skeleton(text):
    return re.sub("[0-9]+", "#", text)


def _steps(steps):
    kept = []
    for step in steps:
        if isinstance(step, dict) and step.get("ok") is True and "why" not in step:
            # The value of a capture is its frame, listed in visual.
            if "capture" in step:
                if type(step.get("value", 0)) is int and SILENT_CAPTURE.issuperset(step):
                    continue
            elif SILENT.issuperset(step):
                continue
        kept.append(step)
    return kept


def _missing(missing):
    out = {}
    for key, value in missing.items():
        if key == "assets" and isinstance(value, dict):
            value = {kind: {why: {"count": len(ids), "samples": ids[:SAMPLES]} if isinstance(ids, list) and len(ids) > SAMPLES
                            else ids for why, ids in reasons.items()} if isinstance(reasons, dict) else reasons
                     for kind, reasons in value.items()}
        if value:
            _cut(out, key, value)
    return out


def _cut(out, key, value):
    out[key] = value
    if isinstance(value, list) and len(value) > FILES:
        more = out.get(f"{key}_omitted", 0)
        out[key], out[f"{key}_omitted"] = value[:FILES], len(value) - FILES + (more if type(more) is int else 0)


def _shots(shots):
    kept, before = [], (None, None)
    evidence = {}
    for shot in shots:
        if isinstance(shot, dict):
            shot = {key: value for key, value in shot.items() if key not in SHOT_DETAIL
                    and (value or key in ("frame", "game_time") or not key.endswith(("pending", "missing")))}
            for key in ("missing_visible", "missing_ui"):
                rows = shot.get(key)
                if not isinstance(rows, list) or not rows:
                    continue
                # Compare the complete supplied list before sampling, including any native omissions.
                detail = rows, shot.get(f"{key}_omitted", 0)
                if key in evidence and evidence[key][1] == detail:
                    del shot[key]
                    shot.pop(f"{key}_omitted", None)
                    shot[f"{key}_as_frame"] = evidence[key][0]
                else:
                    if type(shot.get("frame")) is int:
                        evidence[key] = shot["frame"], detail
                    _cut(shot, key, rows)
            if isinstance(shot.get("missing"), dict):
                whole = shot.pop("missing")
                if whole == before[1]:
                    shot["missing"] = f"as in frame {before[0]}"
                elif missing := _missing(whole):
                    shot["missing"] = missing
                    before = shot.get("frame"), whole
        kept.append(shot)
    return kept


def _assets(out):
    access = out.get("asset_access")
    if isinstance(access, dict) and isinstance(access.get("reasons"), dict):
        reasons = None
        for reason, detail in access["reasons"].items():
            samples = detail.get("samples") if isinstance(detail, dict) else None
            if isinstance(samples, list) and len(samples) > SAMPLES:
                if reasons is None:
                    reasons = dict(access["reasons"])
                    out["asset_access"] = dict(access, reasons=reasons, truncated=True)
                reasons[reason] = dict(detail, samples=samples[:SAMPLES], truncated=True)
    report = out.get("asset_report")
    if isinstance(report, dict) and isinstance(report.get("failed"), list) and len(report["failed"]) > SAMPLES:
        out["asset_report"] = dict(report, failed=report["failed"][:SAMPLES], failed_truncated=True)


def _files(files):
    more = 0
    if files and isinstance(files[-1], str) and (tail := re.fullmatch(r"\+([0-9]+) more", files[-1])):
        files, more = files[:-1], int(tail[1])
    more += max(0, len(files) - FILES)
    return [*files[:FILES], f"+{more} more"] if more else files


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _small(report, size, original_limits):
    if size is not None:
        if size <= SMALL:
            return True
        # Both braces together cover the comma removed if not_covered disappears.
        if original_limits is None or size - _size({"not_covered": original_limits}) > SMALL:
            return False
    return _size(report) <= SMALL


def brief(report, told, *, size=None, original_limits=None):
    """(answer, names of the shortened fields). told(topic) is True from the second time on in a session.
    size counts compact JSON characters before filtering not_covered from original_limits."""
    visual = report.get("visual")
    if (any(key in report for key in ("perf", "perf_id", "perf_comparison", "video"))  # a measurement is all evidence
            or isinstance(visual, dict) and "comparisons_requested" in visual
            or _small(report, size, original_limits)):
        return report, []
    out = {key: report[key] for key in FIRST if key in report}
    out.update((key, value) for key, value in report.items() if key not in out)

    def lines(key, once):
        items = out.get(key)
        if isinstance(items, list):
            out[key] = [item for item in items if not (isinstance(item, str) and once(item) and told((key, _skeleton(item))))]

    unsaid = {key for key in ("asset_retry_count", "asset_failures_truncated", "steps_skipped") if key in out and not out[key]}
    for key in unsaid:
        del out[key]
    if isinstance(out.get("steps"), list):
        out["steps"] = _steps(out["steps"])
    _assets(out)
    if isinstance(visual, dict):
        out["visual"] = {key: value for key, value in visual.items()
                         if key not in ("play_ms", "load_ms")
                         and not (key == "journal" and isinstance(value, dict) and value.get("write_failed") is False)}
        if isinstance(visual.get("captures"), list):
            out["visual"]["captures"] = _shots(visual["captures"])
    lines("hints", lambda text: text.startswith(STANDING))
    lines("warnings", lambda text: text.startswith("[kiustudio]"))
    if isinstance(out.get("asset_note"), str) and "asset_summary" in out and told(("asset_note", _skeleton(out["asset_note"]))):
        del out["asset_note"]
    rows = out.get("assets_failed_no_id")
    if isinstance(rows, list):
        fresh = []
        for row in rows:
            if len(fresh) == FILES:
                break
            if not told(("no_id", repr(row))):
                fresh.append(row)
        out["assets_failed_no_id"] = fresh
        if len(fresh) < len(rows):
            out["assets_failed_no_id_omitted"] = out.get("assets_failed_no_id_omitted", 0) + len(rows) - len(fresh)
    gaps = out.get("engine_gaps")
    if isinstance(gaps, dict):
        for key in ("top", "items"):
            if isinstance(gaps.get(key), list):
                fresh = [gap for gap in gaps[key] if not told(("gap", re.sub(" x[0-9]+$", "", gap) if isinstance(gap, str)
                                                              else repr((gap.get("class"), gap.get("member")))
                                                              if isinstance(gap, dict) else repr(gap)))]
                # What a picture lacks stands beside the list and is a fact of this run.
                out["engine_gaps"] = {**gaps, key: fresh} if fresh else {
                    name: value for name, value in gaps.items() if name in ("not_rendered", "capture")}
        if gaps.keys() <= {"total", "more"}:
            out["engine_gaps"] = {}
    problems = out.get("problems")
    if isinstance(problems, dict) and isinstance(problems.get("groups"), list):
        groups = [group for group in problems["groups"] if not (
            isinstance(group, dict) and group.get("level") == "warning" and str(group.get("message")).startswith("[kiustudio]")
            and told(("warnings", _skeleton(group["message"]))))]
        if len(groups) == len(problems["groups"]):
            unsaid.add("problems")  # only in another order
        groups.sort(key=lambda group: not (isinstance(group, dict) and group.get("level") == "error"))
        out["problems"] = {**problems, "groups": groups}
    scripts = out.get("local_scripts")
    if isinstance(scripts, dict):
        out["local_scripts"] = {key: _files(value) if isinstance(value, list) else value for key, value in scripts.items()}
    for key in ("steps", "hints", "warnings", "assets_failed_no_id", "engine_gaps"):
        if key in out and not out[key] and report[key]:
            del out[key]
    return out, [key for key in report if key not in unsaid and (key not in out or out[key] != report[key])]

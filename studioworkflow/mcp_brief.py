"""The short form of an answer: what decides the next call. Each call can ask for the rest (full=true, or mode=full for
status), and nothing that says something is wrong is left out."""

from __future__ import annotations


SHOWN_ENUM = 40
SHOWN_TEXT = 160
PRODUCT_OMITTED = ("description", "createdTimestamp", "updatedTimestamp", "universeId")
BINARY_FIELDS = ("path", "source", "stale", "available", "reason", "action")
STATUS_EXTRAS = ("versions", "supervisor", "binaries", "encoder", "startup")


def status(value, arguments):
    if arguments.get("mode"):
        return value
    if isinstance(value.get("projects"), dict):  # a catalog
        return {**value, "projects": {name: status(item, arguments) for name, item in value["projects"].items()}}
    if not isinstance(value.get("places"), dict):
        return value
    kept = {key: item for key, item in value.items() if key not in STATUS_EXTRAS}
    kept["places"] = {place: brief_routes(row) for place, row in value["places"].items()}
    versions = value.get("versions") or {}
    known = {versions.get(name) for name in ("loaded", "installed", "bridge")} - {None}
    if versions.get("restart_required") is not False or len(known) > 1:
        kept["versions"] = versions
    if (value.get("supervisor") or {}).get("state", "recent") != "recent":
        kept["supervisor"] = value["supervisor"]
    binaries = {name: {key: row[key] for key in BINARY_FIELDS if key in row}
                for name, row in (value.get("binaries") or {}).items()
                if row.get("available") is not True or row.get("stale") is not False}
    if binaries:
        kept["binaries"] = binaries
    encoder = value.get("encoder") or {}  # found on PATH in place of a configured one that this machine cannot use
    for name, fine in (("encoder", encoder.get("found") is True and encoder.get("video_ffmpeg") != "ignored"),
                       ("startup", not (value.get("startup") or {}).get("warning"))):
        if name in value and not fine:
            kept[name] = value[name]
    omitted = [name for name in STATUS_EXTRAS if name in value and name not in kept]
    return {**kept, "more": f"mode=full: {', '.join(omitted)}"} if omitted else kept


def brief_routes(row):
    if not isinstance(row, dict) or not isinstance(row.get("routes"), dict):
        return row
    routes = row["routes"]
    operations = routes.get("operations", {})
    keys = ("read", "runtime_read", "write", "clone", "sync")
    return {**row, "routes": {"authority": routes.get("authority"),
                              "operations": {k: operations[k] for k in keys if k in operations},
                              "more": "mode=health or full"}}


def verify_sync(value, arguments):
    if "in_sync" not in value:
        return value
    lists = ("differing", "pending_writes", "line_endings_only", "local_only", "missing_local")
    kept = {key: item for key, item in value.items()
            if not (key in lists and item == [] or key == "category_note")}
    if not any(value.get(name) for name in lists):
        kept.pop("note", None)
    if "ambiguous" in value:
        if not value["ambiguous"]:
            for key in ("ambiguous", "ambiguous_groups", "ambiguous_scripts", "ambiguous_by_category"):
                kept.pop(key, None)
        else:
            groups = [group for group in value["ambiguous"] if group.get("category") == "active_code"]
            kept["ambiguous"] = [{key: group[key] for key in ("parent", "name", "script_count") if key in group}
                                 for group in groups]
            kept["ambiguous_by_category"] = {name: totals for name, totals in
                                             (value.get("ambiguous_by_category") or {}).items() if totals.get("groups")}
            total = value.get("ambiguous_groups")
            every = f"full=true limit={total}" if total and total > len(value["ambiguous"]) else "full=true"
            cut = (kept["ambiguous_by_category"].get("active_code") or {}).get("groups", 0) > len(groups)
            kept["ambiguous_note"] = ("These siblings share a name and cannot receive edits. ambiguous lists the groups in "
                                      f"active code{', cut by limit' if cut else ''}: rename them in Studio after checking "
                                      f"their references. Code in storage can be live too: {every} lists all, with their "
                                      "scripts.")
    return kept


def short_schema(schema):
    if isinstance(schema, list):
        return [short_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    short = {key: short_schema(item) for key, item in schema.items()}
    names = schema.get("enum")
    if isinstance(names, list) and len(names) > SHOWN_ENUM:
        del short["enum"]
        short["values"] = f"{len(names)} names, such as {', '.join(map(str, names[:12]))}. full=true lists them all"
    return short


def studio_tools(value, arguments):
    rows = value.get("tools")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return value
    if "tool" not in arguments:
        return {**value, "tools": [{**row, "description": clipped(row.get("description"))} for row in rows]}
    tools = []
    for row in rows:
        kept = {key: short_schema(item) if key == "inputSchema" else item for key, item in row.items()
                if key not in ("title", "annotations", "outputSchema")}
        if (row.get("annotations") or {}).get("destructiveHint"):
            kept["annotations"] = {"destructiveHint": True}
        tools.append(kept)
    return {**value, "tools": tools}


def clipped(text):
    text = str(text or "")
    if len(text) <= SHOWN_TEXT:
        return text
    end = text.rfind(". ", 0, SHOWN_TEXT)
    return text[:end + 1] if end > 0 else text[:SHOWN_TEXT].rstrip() + "..."


def products(value, arguments):
    if arguments.get("action", "list") != "list":
        return value
    for name in ("developerProducts", "gamePasses"):
        rows = value.get(name)
        if isinstance(rows, list) and all(isinstance(row, dict) for row in rows):
            return {**value, name: [product(row) for row in rows],
                    "note": "Short rows. action=get with an id, or full=true, has the description and dates."}
    return value


def product(row):
    kept = {key: item for key, item in row.items() if key not in PRODUCT_OMITTED and item is not None}
    for name in ("isManagedPricingEnabled", "isImmutable", "isTrialEnabled"):
        if kept.get(name) is False:
            del kept[name]
    price = kept.get("priceInformation")
    if isinstance(price, dict) and price.get("enabledFeatures") == []:
        kept["priceInformation"] = {key: item for key, item in price.items() if key != "enabledFeatures"}
    return kept


def explorer(value, arguments):
    def short(row, parent):
        if not isinstance(row, dict):
            return row
        path = row.get("path")
        kept = dict(row)
        if parent is not None and isinstance(path, str) and path == f"{parent}.{row.get('name')}":
            del kept["path"]
        if row.get("children") == 0:
            del kept["children"]
        if isinstance(row.get("items"), list):
            kept["items"] = [short(item, path) for item in row["items"]]
        return kept

    return short(value, None)


def studio(value, arguments):
    """A failed inspection says the same sentence as note and as message."""
    def short(item):
        if not isinstance(item, dict):
            return item
        same = item.get("note") and item.get("message") == item["note"]
        return {key: short(part) for key, part in item.items() if not (same and key == "message")}

    return short(value)


SHORT = {"status": status, "verify_sync": verify_sync, "studio_tools": studio_tools, "game_passes": products,
         "developer_products": products, "explorer": explorer, "studio": studio}


def shorten(name, arguments, value):
    if name not in SHORT or not isinstance(value, dict) or not isinstance(arguments, dict) or arguments.get("full") is True:
        return value
    try:
        return SHORT[name](value, arguments)
    except (TypeError, ValueError, AttributeError, KeyError):
        return value  # the call was made: an unexpected shape must not turn its answer into an error

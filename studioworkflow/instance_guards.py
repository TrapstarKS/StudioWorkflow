"""Checks shared by MCP and the bridge for Studio instance requests and replies."""


def identified(operation, result):
    """Each successful write identifies its instance, including the members of a batch."""
    if not isinstance(result, dict):
        return False
    path = result.get("deleted" if operation == "delete" else "path")
    unverified = result.get("unverified_properties", [])
    return (isinstance(path, str) and bool(path) and type(result.get("undo_step", False)) is bool
            and isinstance(unverified, list) and all(isinstance(name, str) for name in unverified))


def check_name(name):
    if not isinstance(name, str) or not name or "\x00" in name:
        raise ValueError("expected a nonempty property name without NUL")
    if name.casefold() in ("source", "scriptguid", "linkedsource"):
        raise ValueError("edit the script file in studio/<place>/Files to preserve conflict checks and identity")
    if name.casefold() in ("parent", "name") and name not in ("Parent", "Name"):
        raise ValueError("use the exact property name, Parent or Name")


def check_if_properties(value):
    """Luau drops JSON nulls, which would silently remove a condition."""
    def valid(item):
        if isinstance(item, dict):
            return all(isinstance(key, str) and valid(child) for key, child in item.items())
        if isinstance(item, list):
            return all(map(valid, item))
        # Above this range Luau can read two adjacent integers as the same double.
        return isinstance(item, (str, bool)) or type(item) in (int, float) and abs(item) < 2**53

    if not isinstance(value, dict) or not value:
        raise ValueError("if_properties must be a nonempty object of property names and expected values")
    for name in value:
        try:
            check_name(name)
        except ValueError as error:
            raise ValueError(f"if_properties: {error}") from error
    try:
        if valid(value):
            return
    except RecursionError:
        pass
    raise ValueError("if_properties needs JSON values without nulls and with numbers strictly between -2^53 and 2^53")

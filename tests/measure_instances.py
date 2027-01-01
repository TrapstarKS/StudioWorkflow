"""Exercise the structured plugin search on a disposable Lune tree, including fixture setup and serialization."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folders", type=int, default=400)
    parser.add_argument("--width", type=int, default=500)
    args = parser.parse_args()
    if min(args.folders, args.width) < 1:
        parser.error("Use positive dimensions")
    lune = shutil.which("lune")
    if not lune:
        parser.error("Install Lune and add it to PATH")
    tests = Path(__file__).resolve().parent
    sys.path.insert(0, str(tests.parent))
    from studioworkflow import mcp_route

    payload = mcp_route.studio_request("find", dict(under="Workspace", name="Needle", exact=True, limit=3), 7)
    children = [{"name": f"Item{i}", "class": "Folder"} for i in range(args.width)]
    folders = [{"name": f"Group{i}", "class": "Folder", "children": children} for i in range(args.folders)]
    folders[-1]["children"] = [*children[:-1], {"name": "Needle", "class": "Folder"}]
    with tempfile.TemporaryDirectory() as directory:
        request = Path(directory) / "request.json"
        with request.open("w", encoding="utf-8") as stream:
            json.dump({"payload": payload, "tree": {"Workspace": folders},
                       "code": mcp_route.SCRIPT.read_text(encoding="utf-8")}, stream)
        start = time.perf_counter()
        process = subprocess.run([lune, "run", str(tests / "studio_instances.luau"), str(request)],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, check=True, timeout=180)
        seconds = time.perf_counter() - start
        reply = json.loads(process.stdout)["reply"]
    result = reply.get("result", {})
    if (reply.get("ok") is not True or result.get("scanned") != args.folders * (args.width + 1)
            or result.get("truncated") is not False
            or [row["path"] for row in result["results"]] != [f"Workspace.Group{args.folders - 1}.Needle"]):
        raise RuntimeError("Unexpected result or incomplete search")
    print(json.dumps({"descendants": result["scanned"], "matches": len(result["results"]),
                      "reply_chars": len(json.dumps(reply)), "lune_process_ms": round(seconds * 1000)}))


if __name__ == "__main__":
    main()

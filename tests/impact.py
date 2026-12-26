"""Which tests a change can reach, from what each one ran the last time it passed. Used by tests/run.py.

A test is remembered with the functions it entered, the module code behind them and the checkout files it opened.
It runs again when the text of any of those is different. What this cannot see (a new environment variable, another
Python) is left to the full run."""

import ast
import bisect
import hashlib
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
SOURCES = ("studioworkflow", "tests")
IGNORED = {".git", "build", "dist", "target", "__pycache__", ".venv", "venv"}
# Present in every test, tested only by the modules that import them.
RUNNER = {"tests/run.py", "tests/impact.py", "tests/turn.py"}
FORMAT = 1
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
MODULE = ""          # module statements and module fixtures
TREE = "*tree"       # any file of the package, for a child Python
NATIVE = "*native"   # the built executables
WHOLE = "*file"      # every byte of one file
LISTING = "*names"   # the names in one folder


def digest(data):
    return hashlib.blake2b(data, digest_size=9).hexdigest()


def relative(path):
    """The checkout path of a file or folder, or None outside it and in generated folders."""
    try:
        name = os.path.relpath(path, ROOT)
    except ValueError:  # another drive
        return None
    parts = name.replace("\\", "/").split("/")
    return None if parts[0] == ".." or not IGNORED.isdisjoint(parts) else "/".join(parts)


class Scan:
    """The functions of one source file. A function nested in another belongs to the outer one."""

    def __init__(self, name, source):
        self.name = name
        self.spans, self.outside, self.imports, self.classes = [], set(), {MODULE: set()}, {}
        lines = source.splitlines(keepends=True)
        self._visit(ast.parse(source), "")
        self.spans.sort()
        self.starts = [first for first, _, _ in self.spans]
        self.blocks = {block: digest(b"".join(lines[first - 1:last])) for first, last, block in self.spans}
        for first, last, block in self.spans:
            # A new module fixture affects tests that have never entered it.
            if block.partition("#")[0] in ("setUpModule", "tearDownModule"):
                self.outside.update(range(first, last + 1))
            else:
                self.outside.difference_update(range(first, last + 1))
        # A second function with the same name replaces the first when the module is imported.
        again = " ".join(block for block in self.blocks if "#" in block).encode()
        self.blocks[MODULE] = digest(b"".join(lines[line - 1] for line in sorted(self.outside)) + again)
        # A method added to a class can replace an inherited one that a test ran.
        for owner, names in self.classes.items():
            self.blocks[owner] = digest(" ".join(sorted(names)).encode())

    def _visit(self, node, prefix):
        """Comments and blank lines between statements belong to nothing, so an edit there reaches no test."""
        for child in ast.iter_child_nodes(node):
            if isinstance(child, FUNCTIONS):
                block, copies = prefix + child.name, 1
                while block in self.imports:
                    copies += 1
                    block = f"{prefix}{child.name}#{copies}"
                self.spans.append((self._first(child), child.end_lineno, block))
                self.imports[block] = {found for inner in ast.walk(child) for found in self._imported(inner)}
                if prefix:
                    self.classes[prefix].add(child.name)
            elif isinstance(child, ast.ClassDef):
                self.outside.update(range(self._first(child), child.body[0].lineno))
                self.classes.setdefault(f"{prefix}{child.name}.", set())
                self._visit(child, f"{prefix}{child.name}.")
            elif isinstance(child, ast.stmt):
                self.outside.update(range(child.lineno, child.end_lineno + 1))
                inner = list(ast.walk(child))
                self.imports[MODULE].update(found for item in inner for found in self._imported(item))
                if any(isinstance(item, (*FUNCTIONS, ast.ClassDef)) for item in inner):
                    self._visit(child, prefix)

    @staticmethod
    def _first(node):
        return min([node.lineno, *(item.lineno for item in node.decorator_list)])

    def _imported(self, node):
        if isinstance(node, ast.Import):
            return [(alias.name, ()) for alias in node.names]
        if isinstance(node, ast.ImportFrom):
            package = self.name.rsplit("/", 1)[0].replace("/", ".") if node.level else ""
            return [(".".join(filter(None, (package, node.module))), tuple(alias.name for alias in node.names))]
        return []

    def at(self, line):
        index = bisect.bisect_right(self.starts, line) - 1
        if index >= 0 and line <= self.spans[index][1]:
            return self.spans[index][2]
        return MODULE


class Tree:
    """The checkout as it is now. Hashes are read once, so a run describes one moment."""

    def __init__(self):
        self.scans, self.hashes, self.reached, self.resolved = {}, {}, {}, {}
        self.files = {}
        for folder in SOURCES:
            for path in sorted((ROOT / folder).glob("*.py")):
                self.files[f"{folder}/{path.name}"] = path.read_bytes()

    def scan(self, name):
        if name not in self.scans:
            self.scans[name] = Scan(name, self.files[name])
        return self.scans[name]

    def hash(self, name, block):
        key = name, block
        if key not in self.hashes:
            self.hashes[key] = self._hash(name, block)
        return self.hashes[key]

    def _hash(self, name, block):
        if block == NATIVE:
            return digest(repr(native()).encode())
        if block == TREE:
            package = ((path, key) for path in (ROOT / name).rglob("*") if path.is_file() and (key := relative(path)))
            parts = []
            for path, key in sorted(package):
                value = self.hash(key, WHOLE) if key in self.files else digest(path.read_bytes())
                parts.append(f"{key}{value}")
            return digest("".join(parts).encode())
        if block == LISTING:
            return digest("\n".join(names(ROOT / name)).encode())
        if block == WHOLE:
            try:
                return digest(self.files[name] if name in self.files else (ROOT / name).read_bytes())
            except OSError:
                return None
        return self.scan(name).blocks.get(block) if name in self.files else None

    def resolve(self, found):
        """Files of an import. `from package import name` may name a module or something inside the package."""
        if found in self.resolved:
            return self.resolved[found]
        module, members = found
        base = module.replace(".", "/")
        options = [f"{base}.py", f"{base.split('/')[0]}/__init__.py", f"tests/{base}.py"]
        options += [f"{base}/{member}.py" for member in members] + [f"tests/{member}.py" for member in members]
        self.resolved[found] = [name for name in options if name in self.files]
        return self.resolved[found]

    def closure(self, name):
        """The files whose module code ran for this one to be imported."""
        if name not in self.reached:
            seen, waiting = {name}, [name]
            while waiting:
                for found in self.scan(waiting.pop()).imports[MODULE]:
                    for file in self.resolve(found):
                        if file not in seen:
                            seen.add(file)
                            waiting.append(file)
            self.reached[name] = seen
        return self.reached[name]

    def needs(self, module, entered, extra, eager):
        """Everything one test depends on, as (file, block). `entered` holds the (file, line) of each function."""
        blocks, files = {tuple(item) for item in extra}, set()
        modules = self.closure(module).copy()
        unrelated = RUNNER - modules
        for name, line in entered:
            if name not in self.files or name in unrelated:
                continue
            scan = self.scan(name)
            block = scan.at(line)
            blocks.add((name, block))
            files.add(name)
            if "." in block:
                blocks.add((name, block.rsplit(".", 1)[0] + "."))
            files.update(file for found in scan.imports.get(block, ()) for file in self.resolve(found))
        for start in files - modules:
            modules.update(self.closure(start))
        for name in modules:
            blocks.add((name, MODULE))
            blocks.update((name, block) for block in eager.get(name, ()))
        return blocks


def names(folder):
    try:
        return sorted(item for item in os.listdir(folder) if item not in IGNORED)
    except OSError:
        return []


def native():
    """Path, size and time of every executable a test could start."""
    from studioworkflow import binaries
    found = []
    for name, variable in binaries.OVERRIDES.items():
        built = binaries.built(name)
        for path in {os.environ.get(variable), built and str(built[0])} - {None, ""}:
            try:
                info = os.stat(path)
                found.append((name, path, info.st_size, info.st_mtime_ns))
            except OSError:
                found.append((name, path))
    return sorted(found, key=str)


class Recorder:
    """What the current test touches. Needs sys.monitoring, so Python 3.12 or newer."""

    available = hasattr(sys, "monitoring")

    def __init__(self):
        self.entered, self.extra, self.places = set(), set(), {}
        if not self.available:
            return
        monitoring = sys.monitoring
        monitoring.use_tool_id(monitoring.COVERAGE_ID, "tests/run.py")
        monitoring.register_callback(monitoring.COVERAGE_ID, monitoring.events.PY_START, self._started)
        monitoring.set_events(monitoring.COVERAGE_ID, monitoring.events.PY_START)
        sys.addaudithook(self._audited)

    def begin(self):
        self.entered, self.extra = set(), set()
        if self.available:
            sys.monitoring.restart_events()

    def seen(self):
        """Since begin(), so tests that share a fixture all depend on it."""
        return sorted(self.entered), sorted(self.extra)

    def _place(self, path):
        if path not in self.places:
            self.places[path] = relative(path) if os.path.isabs(path) else None
        return self.places[path]

    def _started(self, code, offset):
        name = self._place(code.co_filename)
        if name:
            self.entered.add((name, code.co_firstlineno))
        return sys.monitoring.DISABLE

    def _audited(self, event, args):
        if event == "open" and isinstance(args[0], (str, os.PathLike)):
            caller = sys._getframe(1).f_code.co_filename
            if caller.startswith("<frozen importlib") or caller.endswith("linecache.py"):
                return
            name = relative(os.path.abspath(args[0]))
            if name:
                self.extra.add((name, WHOLE))
        elif event in ("os.listdir", "os.scandir") and args and isinstance(args[0], (str, os.PathLike)):
            name = relative(os.path.abspath(args[0]))
            if name:
                self.extra.add((name, LISTING))
        elif event in ("subprocess.Popen", "os.posix_spawn"):
            self.extra.add(("", NATIVE))
            if "python" in str(args[:2]).lower():
                self.extra.add(("studioworkflow", TREE))


class Memory:
    """The last pass of each test, for one checkout and one Python version."""

    def __init__(self, path=None):
        self.path = path or ROOT / "build" / f"tests-{sys.version_info[0]}.{sys.version_info[1]}.json"
        self.blocks, self.tests, self.modules, self.eager = [], {}, {}, {}
        self.scanner, self.verified = None, {}
        self.legacy = set()
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            if saved["format"] == FORMAT:
                self.blocks = [tuple(item) for item in saved["blocks"]]
                self.tests, self.modules, self.eager = saved["tests"], saved["modules"], saved["eager"]
                self.scanner, self.verified = saved.get("scanner"), saved.get("verified", {})
                self.legacy = set(saved.get("legacy", ()))
                if "scanner" not in saved or "legacy" not in saved:
                    # Older named runs listed even files with untried tests as complete.
                    self.modules = {}
                    self.legacy = {name.partition(".")[0] for name in self.tests}
                    failed = tuple(name.partition(" (")[2].removesuffix(")") + "." for name, test in self.tests.items()
                                   if test["needs"] is None and name.startswith(("tearDownClass (", "tearDownModule (")))
                    if failed:
                        for name, test in self.tests.items():
                            if name.startswith(failed):
                                test["needs"] = None
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def seconds(self, test):
        return self.tests.get(test, {}).get("seconds")

    def discovered(self, module, groups, shared):
        """Older passes recorded shared fixtures before cleanup. Only discovery knows which tests had one."""
        if module in self.legacy:
            for index in shared:
                for test in groups[index]:
                    if test in self.tests:
                        self.tests[test]["needs"] = None
            self.legacy.remove(module)

    @staticmethod
    def _scanner(tree):
        return [sys.version, tree.hash("tests/impact.py", WHOLE)]

    def _unchanged(self, tree):
        """Every remembered Python block in these files matched the same source bytes under this scanner."""
        if self.scanner != self._scanner(tree) or not isinstance(self.verified, dict):
            return {}
        return {name: value for name, value in self.verified.items()
                if name in tree.files and tree.hash(name, WHOLE) == value}

    def stale(self, tree):
        """(tests to run, modules to list again, changed blocks). A test that did not pass has no needs."""
        unchanged = self._unchanged(tree)
        same = [(name in unchanged and not block.startswith("*")) or tree.hash(name, block) == expected
                for name, block, expected in self.blocks]
        changed = sorted({(name, block) for (name, block, _), fine in zip(self.blocks, same) if not fine})
        tests = {test for test, saved in self.tests.items()
                 if saved["needs"] is None or not all(same[index] for index in saved["needs"])}
        modules = {name[len("tests/"):-len(".py")] for name in tree.files if name.startswith("tests/test_")}
        listed = {module for module in modules if self.modules.get(module) == self.identity(tree, module)}
        return tests, modules - (listed - self.legacy), changed

    @staticmethod
    def identity(tree, module):
        return tree.hash(f"tests/{module}.py", WHOLE)

    def save(self, tree, results, imported, listed):
        """`imported` has the lines of functions that ran while modules were imported: their code is module code.
        `listed` maps each test module imported in this run to all of its tests, so deleted ones are forgotten."""
        verified = self._unchanged(tree)
        eager = {name: set(blocks) if name in verified else
                 {block for block in blocks if name in tree.files and block in tree.scan(name).blocks}
                 for name, blocks in self.eager.items()}
        for name, lines in imported.items():
            if name in tree.files:
                eager.setdefault(name, set()).update({tree.scan(name).at(line) for line in lines} - {MODULE})
        for module, tests in listed.items():
            if all(test in results or test in self.tests for test in tests):
                self.modules[module] = self.identity(tree, module)
            else:  # A named run left new tests in this file untried.
                self.modules.pop(module, None)
        modules = {name[len("tests/"):-len(".py")] for name in tree.files if name.startswith("tests/")}
        self.legacy.intersection_update(modules)
        self.modules = {module: value for module, value in self.modules.items() if module in modules}
        self.tests = {test: saved for test, saved in self.tests.items()
                      if (module := test.split(".", 1)[0]) in modules and (module not in listed or test in listed[module])}
        now = Tree().files
        edited = {name for name in {*now, *tree.files} if now.get(name) != tree.files.get(name)}
        packages = {name.split("/", 1)[0] for name in edited}
        needed = {}
        for test, result in results.items():
            needed[test] = None
            if result["entered"] is not None:
                module, _, method = test.partition(".")
                source = f"tests/{module}.py"
                needs = tree.needs(source, result["entered"], result["extra"], eager)
                # A skip decorator can prevent the test method from ever being entered.
                if method in tree.scan(source).blocks:
                    needs.add((source, method))
                if not any(name in edited or (block == TREE and name in packages) for name, block in needs):
                    needed[test] = {(name, block, tree.hash(name, block)) for name, block in needs}
        for test, saved in self.tests.items():
            if test not in needed:
                needed[test] = None if saved["needs"] is None else {self.blocks[index] for index in saved["needs"]}
        order = {}
        tests = {}
        for test, needs in sorted(needed.items()):
            seconds = results[test]["seconds"] if test in results else self.tests[test]["seconds"]
            tests[test] = {"seconds": seconds, "needs": None if needs is None else
                           sorted(order.setdefault(item, len(order)) for item in needs)}
        self.blocks, self.tests = list(order), tests
        self.eager = {name: sorted(blocks) for name, blocks in eager.items() if blocks}
        verified.update((name, tree.hash(name, WHOLE)) for name in tree.scans)
        # A named run can leave other tests pointing to an earlier version of this same function.
        for name, block, expected in self.blocks:
            if name in tree.scans and not block.startswith("*") and tree.scans[name].blocks.get(block) != expected:
                verified.pop(name, None)
        self.scanner, self.verified = self._scanner(tree), verified
        self.path.parent.mkdir(exist_ok=True)
        partial = self.path.with_suffix(f".{os.getpid()}")
        partial.write_text(json.dumps({"format": FORMAT, "blocks": self.blocks, "tests": self.tests,
                                       "modules": self.modules, "eager": self.eager, "scanner": self.scanner,
                                       "verified": self.verified, "legacy": sorted(self.legacy)},
                                      separators=(",", ":")), encoding="utf-8")
        os.replace(partial, self.path)

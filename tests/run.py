"""Run the Python tests side by side, or only the ones a change can reach. See CONTRIBUTING.md.

    python tests/run.py                  every test
    python tests/run.py --changed        tests whose code or files changed since they last passed here
    python tests/run.py test_bridge      modules, classes, tests or part of a name
"""

import argparse
from collections import Counter, deque
import faulthandler
import json
import os
from pathlib import Path
import queue
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from time import monotonic, perf_counter
import traceback
import unittest
import warnings

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
sys.path[:0] = [str(TESTS), str(ROOT)]

import impact
import turn
from studioworkflow import binaries

WORKERS = 6
LIMIT = 180  # seconds for one test before its worker is stopped with a traceback
GUESS = 0.5  # seconds assumed for a test never timed, enough to start before the quick ones


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


class Result(unittest.TestResult):
    """Sends one answer per test. `names` are the tests of this job, which may share a class or module fixture."""

    def __init__(self, worker, names):
        super().__init__()
        self.worker, self.waiting, self.running = worker, list(names), None

    def startTest(self, test):
        super().startTest(test)
        faulthandler.dump_traceback_later(LIMIT, exit=True)
        self.running = self.worker.names[id(test)]
        self.outcome, self.detail, self.started = "passed", [], perf_counter()
        if self.worker.stall:
            self.worker.stall.begin()
        self.worker.answer(starting=self.running)

    def stopTest(self, test):
        super().stopTest(test)
        self._answer(self.running, self.outcome, self.detail, perf_counter() - self.started)
        self.running = None

    def _answer(self, name, outcome, detail, seconds=0.0):
        if name in self.waiting:
            self.waiting.remove(name)
        entered, extra = self.worker.recorder.seen()
        self.worker.answer(test=name, outcome=outcome, seconds=round(seconds, 3), entered=entered, extra=extra,
                           detail="\n".join(detail)[-20000:])

    def _note(self, outcome, test, text):
        if self.running:
            if outcome != "skipped" or self.outcome == "passed":
                self.outcome = outcome
                self.detail.append(text)
            return
        # A shared fixture failed or skipped, so the tests that depend on it never start.
        for name in self.waiting[:] or [str(test)]:
            self._answer(name, outcome, [text])

    def _bad(self, outcome, test, error):
        self._note(outcome, test, f"{test}\n{''.join(traceback.format_exception(*error))}")

    def addError(self, test, error):
        self._bad("error", test, error)

    def addFailure(self, test, error):
        self._bad("failed", test, error)

    def addSubTest(self, test, subtest, error):
        if error:
            self._bad("failed" if issubclass(error[0], test.failureException) else "error", subtest, error)

    def addSkip(self, test, reason):
        self._note("skipped", test, reason)

    def addExpectedFailure(self, test, error):
        pass

    def addUnexpectedSuccess(self, test):
        self._note("failed", test, f"{test} passed and was expected to fail")


class Unsynced(sqlite3.Connection):
    """Commits without waiting for the disk. Only a power cut tells the two apart, and the wait is most of the time
    of a test that opens an index. The level a caller asks for is what it reads back."""

    def __init__(self, *arguments, **keywords):
        super().__init__(*arguments, **keywords)
        self.level = 2
        super().execute("PRAGMA synchronous=OFF")

    def execute(self, sql, *arguments):
        name, _, value = sql.partition("=")
        if name.strip().lower() != "pragma synchronous":
            return super().execute(sql, *arguments)
        if value:
            self.level = {"OFF": 0, "NORMAL": 1, "FULL": 2, "EXTRA": 3}[value.strip().upper()]
        return super().execute("SELECT ?", (self.level,))


class Stall:
    """Clocks that jump ahead once in each test, as they do for a process on a machine that stopped for some seconds.
    A test cannot tell a jump that came before its first look at a clock, so that look is what picks the moment."""

    def __init__(self, seconds):
        self.seconds, self.ahead, self.at, self.end, self.within = seconds, 0, None, None, GUESS
        for name in ("time", "monotonic"):
            setattr(time, name, self.over(getattr(time, name)))

    def over(self, clock):
        def now():
            look, at, end = perf_counter(), self.at, self.end  # another thread can change them
            if end is not None:
                self.at, self.end = look + random.random() * max(0, end - look), None
            elif at is not None and look >= at:
                self.ahead, self.at = self.seconds, None
            return clock() + self.ahead
        return now

    def begin(self):
        self.ahead, self.at, self.end = 0, None, perf_counter() + self.within


def skip_disk_waits():
    connect = sqlite3.connect
    sqlite3.connect = lambda *arguments, **keywords: connect(*arguments, **{"factory": Unsynced, **keywords})
    os.fsync = lambda descriptor: None


class Worker:
    """The child side. Jobs and answers use private copies of stdin and stdout, so a test can print or start a child."""

    def __init__(self, stall=0):
        self.stall = Stall(stall) if stall else None  # before any module under test takes a clock
        self.jobs = os.fdopen(os.dup(0), "r", encoding="utf-8")
        self.answers = os.fdopen(os.dup(1), "w", encoding="utf-8")
        self.lock = threading.Lock()
        os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
        os.dup2(2, 1)  # stderr is this worker's log
        for stream in (sys.stdout, sys.stderr):
            stream.reconfigure(errors="backslashreplace", line_buffering=True)
        self.recorder = impact.Recorder()
        self.cases, self.names = {}, {}

    def load(self, module):
        """Lists of tests. A class or module with a shared fixture stays whole, as unittest expects."""
        groups = {}
        for test in flatten(unittest.TestLoader().discover(str(TESTS), pattern=f"{module}.py")):
            name, kind = test.id(), type(test)
            if not name.startswith(module + "."):  # unittest's own stand-in for a module it could not import
                name = f"{module}.{name}"
            owner = sys.modules.get(kind.__module__)
            if hasattr(owner, "setUpModule") or hasattr(owner, "tearDownModule"):
                group = module
            elif any(getattr(kind, fixture).__func__ is not getattr(unittest.TestCase, fixture).__func__
                     for fixture in ("setUpClass", "tearDownClass")):
                group = f"{module}.{kind.__qualname__}"
            else:
                group = name
            groups.setdefault(group, []).append(name)
            self.cases[name] = test
        return list(groups.values())

    def fresh(self, name):
        """A test keeps attributes from its last run, so each run gets a new object."""
        if name not in self.cases:
            self.load(name.split(".", 1)[0])
        test = self.cases[name]
        if type(test).__module__ == name.split(".", 1)[0]:
            test = type(test)(test._testMethodName)
        self.names[id(test)] = name
        return test

    def answer(self, **values):
        with self.lock:
            self.answers.write(json.dumps(values) + "\n")
            self.answers.flush()

    def run(self):
        for line in self.jobs:
            job = json.loads(line)
            faulthandler.dump_traceback_later(LIMIT, exit=True)
            self.recorder.begin()
            if "module" in job:
                groups = self.load(job["module"])
                self.answer(module=job["module"], groups=groups, entered=self.recorder.seen()[0])
            else:
                self.names.clear()
                if self.stall:
                    self.stall.within = job["seconds"]
                tests = [self.fresh(name) for name in job["tests"]]
                self.recorder.begin()
                unittest.TestSuite(tests)(Result(self, job["tests"]))
                self.answer(done=True)
            faulthandler.cancel_dump_traceback_later()


def environment():
    """The settings of a real workspace on this machine stay out. The binaries under test come from their variables."""
    kept = {*binaries.OVERRIDES.values()}
    return {name: value for name, value in os.environ.items() if name in kept or name.startswith("STUDIOWORKFLOW_TEST_")
            or not name.startswith(("STUDIOWORKFLOW_", "CLAUDE_"))}


class Child:
    """The parent side of one worker, with its own temporary folder and log."""

    def __init__(self, number, folder, events, stall):
        self.number, self.events = number, events
        self.folder = folder / f"w{number}"
        self.folder.mkdir()
        self.log = folder / f"w{number}.log"
        self.job, self.current, self.shown = None, None, 0
        env = {**environment(), **dict.fromkeys(("TEMP", "TMP", "TMPDIR"), str(self.folder))}
        with self.log.open("wb") as log:
            self.process = subprocess.Popen([sys.executable, *(["-X", "utf8"] if sys.flags.utf8_mode else []),
                                             str(Path(__file__).resolve()), "--worker", "--stall", str(stall)],
                                            cwd=ROOT, env=env,
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.process.stdout:
            self.events.put((self, json.loads(line)))
        self.events.put((self, None))

    def give(self, job):
        self.job, self.current = job, None
        self.process.stdin.write((json.dumps(job) + "\n").encode())
        self.process.stdin.flush()

    def printed(self):
        """The log since the last test, for a failure."""
        with self.log.open("rb") as log:
            log.seek(self.shown)
            text = log.read()
            self.shown = log.tell()
        return text[-6000:].decode("utf-8", "replace")

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(20)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


class Run:
    def __init__(self, workers, folder, memory, repeat=1, stall=0):
        self.workers, self.folder, self.memory, self.repeat, self.stall = workers, folder, memory, repeat, stall
        self.events, self.children, self.started = queue.Queue(), [], 0
        self.results, self.listed, self.eager = {}, {}, {}
        self.runs, self.failures, self.crashes = Counter(), [], 0

    def spawn(self):
        self.children.append(Child(self.started, self.folder, self.events, self.stall))
        self.started += 1

    def list_modules(self, modules):
        """Import the modules side by side. Everything waits for the list, because the longest tests go first."""
        waiting = deque(sorted(modules, key=lambda name: -(TESTS / f"{name}.py").stat().st_size))
        groups = []

        def answered(child, message):
            self.listed[message["module"]] = {name for ids in message["groups"] for name in ids}
            groups.extend(message["groups"])
            for name, line in message["entered"]:
                self.eager.setdefault(name, set()).add(line)
            child.job = None

        self._loop(lambda child: {"module": waiting.popleft()} if waiting else None, answered)
        return groups

    def tests(self, groups):
        def seconds(ids):
            return sum(self.memory.seconds(name) or GUESS for name in ids)

        jobs = deque(sorted((ids for ids in groups for _ in range(self.repeat)), key=seconds, reverse=True))

        def answered(child, message):
            if message.get("done"):
                child.job = None
            elif "starting" in message:
                child.current = message["starting"]
            else:
                self._finished(child, message)

        def job(child):
            if jobs:
                ids = jobs.popleft()
                return {"tests": ids, "seconds": seconds(ids) / len(ids)}

        self._loop(job, answered)
        for name in {name for ids in groups for name in ids} - self.results.keys():
            self.failures.append(name)
            print(f"\nNO ANSWER: {name}", flush=True)

    def _finished(self, child, message):
        name = message["test"]
        self.runs[name] += 1
        printed = child.printed()
        if message["outcome"] in ("failed", "error"):
            self.failures.append(name)
            print(f"\n{message['outcome'].upper()}: {name}\n{message['detail']}{printed}", flush=True)
            message["entered"] = None
        elif message["outcome"] == "skipped":
            # Most skips are for an executable that is not built, and nothing the test ran says so.
            message["extra"] = [*message["extra"], ("", impact.NATIVE)]
        previous = self.results.get(name)
        if previous and previous["entered"] is None:
            return
        self.results[name] = message

    def _loop(self, take, answered):
        while len(self.children) < self.workers:
            self.spawn()
        while True:
            for child in self.children:
                if child.job is None and (job := take(child)):
                    child.give(job)
            if all(child.job is None for child in self.children):
                return
            child, message = self.events.get()
            if message is None:
                self._died(child)
            else:
                answered(child, message)

    def _died(self, child):
        """A crash or the time limit ends one worker. Its other tests go to a new one."""
        self.children.remove(child)
        code = child.process.wait()
        if not child.job:
            return
        self.crashes += 1
        tests = child.job.get("tests", ())
        name = child.current or (tests[0] if tests else child.job["module"])  # a fixture runs before the first test
        self._finished(child, {"test": name, "outcome": "error", "seconds": 0, "extra": [], "entered": None,
                               "detail": f"The worker ended with code {code} during this test\n"})
        self.spawn()
        rest = tests[tests.index(name) + 1:] if name in tests else ()
        if rest:
            self.children[-1].give({"tests": rest})

    def close(self):
        for child in self.children:
            child.close()


def select(groups, patterns):
    """Exact names first: `test_mcp` is a module of its own and also the start of many others."""
    ids = [name for group in groups for name in group]
    wanted = set()
    for pattern in patterns:
        found = [name for name in ids if name == pattern or name.startswith(pattern + ".")
                 or name.endswith("." + pattern)] or [name for name in ids if pattern in name]
        if not found:
            raise SystemExit(f"No test matches {pattern}")
        wanted.update(found)
    return wanted


def keep(groups, wanted):
    return [ids for ids in ([name for name in group if name in wanted] for group in groups) if ids]


def modules_of(patterns):
    """Only the files a name can be in. A bare method name needs all of them."""
    everything = sorted(path.stem for path in TESTS.glob("test_*.py"))
    heads = [pattern.split(".", 1)[0] for pattern in patterns]
    return heads if all(head in everything for head in heads) else everything


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("names", nargs="*", help="module, class, test or part of a name")
    parser.add_argument("--changed", action="store_true", help="only the tests a change can reach")
    parser.add_argument("--list", action="store_true", help="with --changed, say what would run and stop")
    parser.add_argument("-j", "--jobs", type=int, default=WORKERS, help=f"tests at the same time (default {WORKERS})")
    parser.add_argument("--repeat", type=int, default=1, help="run each selected test this many times")
    parser.add_argument("--slowest", type=int, default=0, metavar="N", help="show the N slowest tests")
    parser.add_argument("--report", type=Path, help="write the result of every test to this JSON file")
    parser.add_argument("--memory", type=Path, help="keep times and what each test touches here, not in build/")
    parser.add_argument("--stall", type=float, default=0, metavar="SECONDS",
                        help="the clocks jump this far at a random moment of each test, to find those that a busy "
                             "machine can fail")
    parser.add_argument("--now", action="store_true", help=f"with every test, {turn.NOW}")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.worker:
        if not sys.warnoptions:
            warnings.simplefilter("default")
        skip_disk_waits()
        Worker(args.stall).run()
        return 0
    if args.names and args.changed:
        parser.error("choose --changed or names")
    if args.now or args.names or args.changed or args.list:
        return execute(args)
    try:
        with turn.hold():
            return execute(args)
    except TimeoutError as error:
        raise SystemExit(str(error))


def execute(args):
    began = monotonic()
    tree, memory = impact.Tree(), impact.Memory(args.memory)
    folder = Path(tempfile.mkdtemp(prefix="swt")).resolve()
    run = Run(max(1, args.jobs), folder, memory, repeat=args.repeat, stall=args.stall)
    try:
        if args.changed and memory.tests:
            stale, relist, changed = memory.stale(tree)
            print(f"{len(changed)} changed: " + ", ".join(
                f"{name}:{block or 'module'}" for name, block in changed[:12]) + ("..." if len(changed) > 12 else ""))
            modules = {name.split(".", 1)[0] for name in stale} | relist
            known = set(memory.tests)
            if args.list:
                print(f"{len(stale)} known tests, and every new one of {len(relist)} changed test files")
                return 0
            groups = run.list_modules(modules)
            groups = keep(groups, stale | {name for group in groups for name in group if name not in known})
        else:
            if args.changed:
                print("Nothing recorded yet for this checkout: every test runs once.")
            groups = run.list_modules(modules_of(args.names) if args.names else modules_of([""]))
            if args.names:
                groups = keep(groups, select(groups, args.names))
        run.tests(groups)
        run.close()
        if impact.Recorder.available and not args.stall:
            memory.save(tree, run.results, run.eager, run.listed)
    finally:
        for child in run.children:
            if child.process.poll() is None:
                child.process.kill()
        shutil.rmtree(folder, ignore_errors=True)
    return summary(args, run, monotonic() - began)


def summary(args, run, elapsed):
    outcomes = Counter(result["outcome"] for result in run.results.values())
    skipped = Counter(result["detail"] for result in run.results.values() if result["outcome"] == "skipped")
    for reason, count in skipped.most_common():
        print(f"skipped {count}: {reason}")
    ranked = sorted(run.results.items(), key=lambda item: -item[1]["seconds"])
    for name, result in ranked[:args.slowest]:
        print(f"{result['seconds']:7.2f}s {name}")
    if args.report:
        args.report.write_text(json.dumps({
            "python": sys.version.split()[0], "seconds": round(elapsed, 1), "failures": sorted(set(run.failures)),
            "crashes": run.crashes,
            "tests": {name: [result["outcome"], result["seconds"]] for name, result in sorted(run.results.items())},
            "skipped": dict(skipped)}, indent=1) + "\n", encoding="utf-8")
    total = sum(run.runs.values())
    print(f"\nRan {total} tests in {elapsed:.1f}s, {args.jobs} at a time")
    if run.failures:
        for name, count in Counter(run.failures).most_common():
            print(f"FAIL: {name}" + (f" ({count} of {run.runs[name]} runs)" if args.repeat > 1 else ""))
        print(f"FAILED (failures={len(run.failures)}, skipped={outcomes['skipped']})")
        return 1
    if not total and not args.changed:
        print("No tests ran")
        return 1
    print(f"OK (skipped={outcomes['skipped']})")
    return 0


if __name__ == "__main__":
    for output in (sys.stdout, sys.stderr):
        output.reconfigure(errors="backslashreplace")  # a test may print what this console cannot
    if "--worker" not in sys.argv:  # its parent already did
        turn.lower_priority()
    sys.exit(main())

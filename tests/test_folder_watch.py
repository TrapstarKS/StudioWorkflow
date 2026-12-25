"""The folder watch names every file that changed, or says that it cannot tell. No edit may fall between the two.

`Simulated` plays the notices of macOS on any system. `Disk` compares the watch of this system with the disk itself:
SW_TEST_SECONDS makes it last longer, and SW_TEST_SEED repeats a run."""

from contextlib import suppress
from functools import partial
import math
import os
from pathlib import Path
import random
import shutil
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from studioworkflow import bridge_files, bridge_live, mac_events

FILE, FOLDER = 0x10000, mac_events.IS_DIR
CREATED, REMOVED, RENAMED, MODIFIED = mac_events.CREATED, mac_events.REMOVED, mac_events.RENAMED, 0x1000
DROPPED = 0x1 | 0x4  # MustScanSubDirs, KernelDropped
MAIN, OTHER = "ServerScriptService/Main.server.luau", "ReplicatedStorage/Shared/Other.luau"


def place_of(folder):
    """What mac_events.locate answers, on any system."""
    try:
        return Path(folder).as_posix(), os.stat(folder).st_ino
    except OSError:
        return None, None


class WatchCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.files = self.root / "studio/main/Files"
        for path in (MAIN, OTHER):
            self.write(path, "return 1\n")
        self.wake = threading.Event()
        self.local = bridge_files.LocalFiles(self.root)
        self.listing = self.enterContext(patch.object(bridge_files, "listing", side_effect=bridge_files.listing))

    def write(self, path, text):
        file = self.files / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")

    def write_many(self, names):
        for folder in {(self.files / name).parent for name in names}:
            folder.mkdir(parents=True, exist_ok=True)
        for name in names:
            os.close(os.open(self.files / name, os.O_CREAT | os.O_WRONLY))

    def begin(self, places=("main",)):
        self.watch = bridge_live.FolderWatch([self.root / "studio" / place / "Files" for place in places], self.wake)
        self.addCleanup(self.end)
        self.assertTrue(self.watch.start())
        self.assertTrue(self.wake.wait(30), "saves made before the watch need a scan")
        self.wake.clear()
        self.local.watch = self.watch

    def end(self):
        self.watch.stopped.set()
        if self.watch.active and (self.root / "studio").is_dir():
            (self.root / "studio/ended").touch()  # any change ends the wait of Windows
        self.assertTrue(self.until(lambda: not self.watch.active))

    def until(self, condition, seconds=30):
        end = time.monotonic() + seconds
        while not condition() and time.monotonic() < end:
            time.sleep(0.005)
        return condition()

    def look(self, **options):
        return self.local.look(["main"], **options)["main"]

    def assertSeen(self, listed=None, **options):
        """The files as this look knows them are those on the disk. `listed`: whether it went over all of them."""
        self.listing.reset_mock()
        found = self.look(**options)
        if listed is not None:
            self.assertEqual(self.listing.called, listed)
        self.assertEqual(found, bridge_files.listing(self.files))


class Simulated(WatchCase):
    """FolderWatch as it runs on macOS, with the FSEvents stream and the names of the disk played by doubles."""

    def setUp(self):
        super().setUp()
        self.streams, self.network, self.links = [], False, {}
        case = self

        class Stream:
            def __init__(self, folders, notice):
                self.folders, self.notice, self.open = folders, notice, True
                case.streams.append(self)

            def close(self):
                self.open = False

        def locate(folder):
            return place_of(self.links.get(Path(folder), folder))

        self.enterContext(patch.object(bridge_live, "sys", SimpleNamespace(platform="darwin")))
        for name, double in (("Stream", Stream), ("_services", lambda: None), ("locate", locate),
                             ("disk", lambda folder: ("apfs", not self.network))):
            self.enterContext(patch.object(mac_events, name, double))
        self.told = True
        remove = os.unlink

        def unlink(path):
            remove(path)
            if self.told:  # macOS reports the mark in order, once it is gone
                self.streams[-1].notice([(Path(path).as_posix(), FILE | CREATED | REMOVED)])
        self.enterContext(patch.object(bridge_live.os, "unlink", unlink))
        self.enterContext(patch.object(bridge_live.FolderWatch, "CHECK_SECONDS", 0.02))
        self.begin()
        self.look()

    def test_a_place_made_later_joins(self):
        hub = self.root / "studio/hub/Files"
        self.watch.places["hub"] = str(hub)
        self.assertTrue(self.until(lambda: len(self.streams) == 2))
        self.assertEqual(self.local.look(["hub"]), {"hub": {}})
        self.assertEqual(self.local.look(["hub"]), {"hub": {}})
        (hub / "Workspace").mkdir(parents=True)
        (hub / "Workspace/New.luau").write_text("return 1\n", encoding="utf-8")
        self.wake.clear()
        self.streams[-1].notice([(hub.parent.as_posix(), FOLDER | CREATED), (hub.as_posix(), FOLDER | CREATED)])
        self.assertTrue(self.wake.wait(30))
        self.assertEqual(self.local.look(["hub"])["hub"].keys(), {"Workspace/New.luau"})
        self.assertEqual(len(self.streams), 2)

    def tell(self, *events):
        self.streams[-1].notice([((self.files / path).as_posix(), flags) for path, flags in events])

    def test_a_save_is_looked_at_alone_and_wakes_the_bridge(self):
        self.write(MAIN, "return 22\n")
        self.tell((MAIN, FILE | MODIFIED))
        self.assertTrue(self.wake.wait(30))
        self.assertSeen(listed=False, settle=False)
        self.assertEqual(self.local.read_again().keys(), {("main", MAIN)})
        self.assertSeen(listed=False)

    def test_an_edit_whose_notice_was_lost_is_found_by_looking_at_everything(self):
        for case, notice in (
                ("dropped", [(self.files.as_posix(), DROPPED)]), ("dropped in another place", [("/", DROPPED)]),
                ("dropped at the mirror", [((self.root / "studio/main/Source/A").as_posix(), DROPPED)]),
                ("the folder moved", [((self.root / "studio").as_posix(), 0x20)]), ("a disk below", [("/x", 0x40)]),
                ("unreadable", None), ("a name of nowhere", [("/elsewhere/File.luau", FILE | MODIFIED)]),
                ("a name with a backslash", [((self.files / "A").as_posix() + "\\b.luau", FILE | CREATED)])):
            with self.subTest(case):
                self.write(OTHER, f"return '{case}'\n")
                self.wake.clear()
                self.streams[-1].notice(notice)
                self.assertTrue(self.wake.wait(30))
                self.assertSeen(listed=True)
                self.assertSeen(listed=False)

    def test_a_loss_in_the_middle_of_a_batch_counts_for_all_of_it(self):
        self.write(MAIN, "return 22\n")
        self.write(OTHER, "return 333\n")
        self.streams[-1].notice([((self.files / MAIN).as_posix(), FILE | MODIFIED), (self.files.as_posix(), DROPPED),
                                 ((self.files / MAIN).as_posix(), FILE | MODIFIED)])
        self.assertSeen(listed=True)

    def test_a_folder_that_was_renamed_moves_its_files(self):
        (self.files / "ReplicatedStorage/Shared").rename(self.files / "ReplicatedStorage/Common")
        self.tell(("ReplicatedStorage/Shared", FOLDER | RENAMED), ("ReplicatedStorage/Common", FOLDER | RENAMED))
        self.assertSeen(listed=True)
        self.assertIn("ReplicatedStorage/Common/Other.luau", self.look())
        shutil.move(self.files / "ReplicatedStorage/Common", self.root / "outside")  # one notice: the new name is not ours
        self.tell(("ReplicatedStorage/Common", FOLDER | RENAMED))
        self.assertSeen(listed=True)
        self.assertEqual(self.look().keys(), {MAIN})

    def test_a_file_replaced_by_another_is_looked_at_without_the_rest(self):
        before = (self.files / MAIN).stat()
        temporary = self.files / "ServerScriptService/.Main.tmp"
        temporary.write_bytes((self.files / MAIN).read_bytes().replace(b"1", b"2"))
        os.utime(temporary, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(temporary, self.files / MAIN)
        self.tell(("ServerScriptService/.Main.tmp", FILE | CREATED | RENAMED), (MAIN, FILE | RENAMED))
        self.assertSeen(listed=False)
        self.assertEqual(self.local.read_again().keys(), {("main", MAIN)})  # the same size and time say nothing

    def test_many_files_at_once(self):
        every = [f"ServerStorage/Many/Module{number}.luau" for number in range(bridge_files.NAMES_LIMIT + 1)]
        written = 0
        for count, listed in ((bridge_files.NAMES_LIMIT, False), (bridge_files.NAMES_LIMIT + 1, True)):
            with self.subTest(count=count):
                names = every[:count]
                self.write_many(names[written:])
                written = count
                for start in range(0, count, 100):
                    self.tell(*((name, FILE | CREATED | MODIFIED) for name in names[start:start + 100]))
                self.assertSeen(listed=listed)
                self.assertEqual(len(self.look().keys() & set(names)), count)

    def test_a_save_told_during_the_look_is_in_the_next_one(self):
        def slow(folder):
            found = bridge_files.listing.__wrapped__(folder)
            self.write(MAIN, "return 'meanwhile'\n")
            self.tell((MAIN, FILE | MODIFIED))
            return found
        real = self.listing.side_effect
        with patch.object(bridge_files, "listing", side_effect=slow) as listing:
            listing.__wrapped__ = real
            self.look(fresh=True)
        self.assertSeen(listed=False)

    def test_a_name_in_another_case_is_never_a_second_file(self):
        (self.files / MAIN).rename(self.files / MAIN.replace("Main", "main"))
        self.tell((MAIN, FILE | RENAMED), (MAIN.replace("Main", "main"), FILE | RENAMED))
        self.assertSeen(listed=True)
        accent = "ServerScriptService/A\u00e7\u00e3o.luau"
        self.write(accent, "return 1\n")
        self.tell((accent, FILE | CREATED))
        self.assertSeen(listed=False)
        self.tell(("ServerScriptService/Ac\u0327a\u0303o.luau", FILE | MODIFIED))
        self.assertSeen(listed=True)

    def test_what_nobody_tells_is_looked_for_now_and_then(self):
        """macOS tells of a write when the file is closed, and only one of the names of a file that has two."""
        self.write(MAIN, "return 'still open'\n")
        now = time.monotonic()
        with patch.object(bridge_live.time, "monotonic", lambda: now + self.watch.LOOK_AGAIN_SECONDS + 1):
            self.assertSeen(listed=True, settle=False)
            self.assertSeen(listed=False, settle=False)

    def test_only_a_change_of_the_files_wakes_the_bridge(self):
        studio = (self.root / "studio").as_posix()
        self.streams[-1].notice([(f"{studio}/main/Source/{MAIN}", FILE | MODIFIED), (f"{studio}/main", FOLDER | 0x400),
                                 (f"{studio}/main/Files/ServerScriptService", FOLDER | 0x8000),
                                 (f"{studio}/main/Files/.workflow-tmp", FILE | CREATED)])
        self.assertTrue(self.watch.settle())
        self.assertFalse(self.wake.wait(0.2))
        self.assertSeen(listed=False)

    def test_marks_that_do_not_come_back_leave_only_the_wakes(self):
        self.told = False
        for _ in range(self.watch.MISSES):
            self.assertFalse(self.watch.settle(0.01))
        self.write(MAIN, "return 'nobody knows'\n")
        self.assertSeen(listed=True)
        self.assertTrue(self.until(lambda: len(self.streams) == 2 and self.wake.is_set()))
        self.assertFalse(self.streams[0].open)
        self.wake.clear()
        self.tell((MAIN, FILE | MODIFIED))
        self.assertTrue(self.wake.wait(30))
        self.assertTrue(self.watch.active)
        self.assertSeen(listed=True)

    def test_a_place_behind_a_link_or_on_a_network_disk_is_always_listed(self):
        for case in ("link", "network"):
            with self.subTest(case):
                (self.root / "elsewhere").mkdir(exist_ok=True)
                self.wake.clear()
                count = len(self.streams)  # before the change: the watch may answer it at once
                self.links = {self.files: self.root / "elsewhere"} if case == "link" else {}
                self.network = case == "network"
                self.assertTrue(self.until(lambda: len(self.streams) > count and self.wake.is_set()))
                self.assertEqual(len(self.streams[-1].folders), 2 if case == "link" else 1)
                self.wake.clear()
                self.streams[-1].notice([(f"{(self.root / 'elsewhere').as_posix() if case == 'link' else self.files.as_posix()}"
                                          f"/{MAIN}", FILE | MODIFIED)])
                self.assertTrue(self.wake.wait(30))
                self.assertSeen(listed=True)
                self.assertSeen(listed=True)

    @staticmethod
    def renamed(old, new):
        """Windows refuses while the watch has a folder inside open."""
        if old.exists():
            with suppress(PermissionError):
                old.rename(new)
        return not old.exists()

    def test_a_folder_that_is_replaced_gets_a_new_stream(self):
        studio = self.root / "studio"
        self.assertTrue(self.until(lambda: self.renamed(studio, self.root / "old")))
        self.assertTrue(self.until(lambda: not self.streams[-1].open))
        self.assertEqual(self.look(), {})
        self.wake.clear()
        self.write(OTHER, "return 'new'\n")
        self.assertTrue(self.until(lambda: len(self.streams) == 2 and self.wake.is_set()))
        self.assertSeen(listed=True)
        self.assertEqual(self.look().keys(), {OTHER})

    def test_without_the_services_of_macos_the_timed_scan_does_it(self):
        with patch.object(mac_events, "_services", side_effect=OSError):
            watch = bridge_live.FolderWatch([self.files], self.wake)
            self.assertFalse(watch.start())
        self.assertFalse(watch.active)
        self.assertIsNone(watch.take(self.files))


@unittest.skipUnless(os.name == "nt" or sys.platform == "darwin", "Only Windows and macOS name the files that changed")
class Disk(WatchCase):
    """The watch of this system against the disk, after the writes that editors, Git and people make."""

    NAMES = "Module", "A\u00e7\u00e3o", "a.b"

    def setUp(self):
        super().setUp()
        self.begin()
        self.enterContext(patch.object(bridge_live.FolderWatch, "LOOK_AGAIN_SECONDS", math.inf))  # no second chance
        self.watch.settle = partial(self.watch.settle, 30)  # a busy computer is not a lost change either
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.number = 0
        self.seed = int(os.environ.get("SW_TEST_SEED") or time.time_ns() % 10 ** 6)
        self.dice = random.Random(self.seed)

    def fresh(self, folder, suffix=".luau"):
        self.number += 1
        return folder / f"{self.dice.choice(self.NAMES)}{self.number}{suffix}"

    def step(self):
        dice = self.dice
        folders = [self.files, *(path for path in self.files.rglob("*") if path.is_dir())]
        scripts = [path for path in self.files.rglob("*.luau") if path.is_file()]
        folder, script = dice.choice(folders), dice.choice(scripts) if scripts else None
        kind = dice.choice(("new", "save", "save", "replace", "replace", "same", "case", "move", "delete", "folder",
                            "folder away", "folder back", "folder gone", "many"))
        if kind == "new" or script is None:
            self.fresh(folder).write_text("return 1\n", encoding="utf-8")
        elif kind == "save":
            script.write_text(f"return {dice.random()}\n", encoding="utf-8")
        elif kind == "replace":
            temporary = self.fresh(dice.choice((script.parent, self.outside)), ".tmp")
            temporary.write_text(f"return {dice.random()}\n", encoding="utf-8")
            os.replace(temporary, script)
        elif kind == "same":
            info, data = script.stat(), script.read_bytes()
            script.write_bytes(data[::-1])
            os.utime(script, ns=(info.st_atime_ns, info.st_mtime_ns))
        elif kind == "case":
            script.rename(script.with_name(script.name.swapcase()[:-5] + ".luau"))
        elif kind == "move":
            script.rename(self.fresh(folder))
        elif kind == "delete":
            script.unlink()
        elif kind == "folder":
            (folder / f"Folder{self.number}").mkdir(exist_ok=True)
            self.number += 1
        elif kind == "folder away" and folder != self.files:
            self.number += 1
            folder.rename(self.outside / f"Kept{self.number}")
        elif kind == "folder back":
            for kept in list(self.outside.glob("Kept*"))[:1]:
                kept.rename(self.files / f"Back{self.number}")
                self.number += 1
        elif kind == "folder gone" and folder != self.files:
            shutil.rmtree(folder)
        elif kind == "many":
            for _ in range(40):
                self.fresh(folder).write_text("return {}\n", encoding="utf-8")
        return kind

    def test_after_any_change_the_look_and_the_disk_agree(self):
        seed, dice = self.seed, self.dice
        begun, rounds, done, listed = time.monotonic(), 0, [], 0
        while time.monotonic() - begun < float(os.environ.get("SW_TEST_SECONDS") or 3) or rounds < 15:
            done.append([self.step() for _ in range(dice.randint(1, 4))])
            self.listing.reset_mock()
            found = self.look()
            listed += self.listing.called
            self.assertEqual(found, bridge_files.listing(self.files), f"SW_TEST_SEED={seed}, round {rounds}: {done[-3:]}")
            rounds += 1
        self.assertLess(listed, rounds)
        self.assertTrue(self.watch.active and not self.watch.only_wakes)
        if "SW_TEST_SECONDS" in os.environ:
            print(f"{rounds} rounds, {listed} went over every file, SW_TEST_SEED={seed}", file=sys.stderr)

    def test_a_save_is_named_and_the_rest_is_left_alone(self):
        self.look()
        self.wake.clear()
        self.write(MAIN, "return 22\n")
        self.assertTrue(self.wake.wait(30))
        self.assertSeen(listed=False)
        temporary = self.outside / "Main.tmp"
        temporary.write_text("return 333\n", encoding="utf-8")
        self.wake.clear()
        os.replace(temporary, self.files / MAIN)
        self.assertTrue(self.wake.wait(30))
        self.assertSeen(listed=False)

    def test_a_thousand_files_at_once(self):
        self.look()
        self.write_many([f"ServerStorage/Folder{number % 20}/Module{number}.luau" for number in range(1000)])
        self.assertSeen()
        self.assertEqual(len(self.look()), 1002)

    def test_more_than_the_system_keeps_while_nobody_reads(self):
        folder = "ServerStorage/" + "a long name of a folder/" * 5
        (self.files / folder).mkdir(parents=True)
        self.look(fresh=True)
        self.assertSeen(listed=False)
        with self.watch.lock:  # the thread of the watch stops at its first notice
            self.write_many([f"{folder}Module{number}.luau" for number in range(450)])
        self.assertSeen(listed=True if os.name == "nt" else None)  # its 64 KiB hold about 170 of these names
        self.assertEqual(len(self.look()), 452)


@unittest.skipUnless(os.name == "nt", "Needs the notices of Windows")
class MacCodeOnThisDisk(Disk):
    """The macOS half of the watch, fed with what this disk really reports, told as macOS tells it."""

    def setUp(self):
        class Stream:
            def __init__(self, folders, notice):
                self.root, self.notice, self.stopped = folders[0], notice, threading.Event()
                self.api = bridge_live.FolderWatch._load()
                self.folder = bridge_live._Folder.open(self.api, self.root, 65536)
                self.thread = threading.Thread(target=self.run)
                self.thread.start()

            def run(self):
                while not self.stopped.is_set():
                    if self.api.WaitForSingleObject(self.folder.signal, 20) == 0:
                        names = self.folder.read()
                        self.folder.listen()
                        self.notice([(self.root, DROPPED)] if names is None else [self.event(*name) for name in names])
                self.folder.close()

            def event(self, action, name):
                path = f"{self.root}/{name}".replace("\\", "/")
                return path, (0, CREATED, REMOVED, MODIFIED, RENAMED, RENAMED)[action] | (
                    FOLDER if os.path.isdir(path) else FILE)

            def close(self):
                self.stopped.set()
                self.thread.join()

        self.enterContext(patch.object(bridge_live, "sys", SimpleNamespace(platform="darwin")))
        self.enterContext(patch.object(bridge_live.FolderWatch, "CHECK_SECONDS", 0.05))
        for name, double in (("Stream", Stream), ("_services", lambda: None), ("disk", lambda folder: ("apfs", True)),
                             ("locate", place_of)):
            self.enterContext(patch.object(mac_events, name, double))
        super().setUp()


if __name__ == "__main__":
    unittest.main()

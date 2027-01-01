"""What is on disk under Files/, and which of it the index already knows word for word.

`local_files` keeps the size, time and hash of each file when it was last read. A file that still has that size and
time is not opened again, and one whose hash is the place's own is found through the word index of the place."""

from __future__ import annotations

import collections
import itertools
import os
import re
import sqlite3
import stat
import threading
from typing import NamedTuple
import unicodedata


WORDS = 1  # raise it with every change to UNEVEN
# Here the word index and `\bterm` can disagree about where a word starts or how a letter folds: private-use icons,
# combining accents, letters newer than the tables of SQLite. A text with one of these is read, never looked up.
UNEVEN = re.compile("[^\x01-\u012f\u0132-\u024f\u0400-\u0481\u048a-\u0527\u2000-\u2064\u20a0-\u20b9\u2100-\u2189"
                    "\u2190-\u23f3\u2460-\u26ff\u2701-\u27bf\u3000-\u303f\u3041-\u3096\u30a0-\u30ff\u4e00-\u9fa5"
                    "\uac00-\ud7a3\ufe00-\ufe0f\uff01-\uffbe\U0001f300-\U0001f320\U0001f337-\U0001f37c"
                    "\U0001f380-\U0001f393\U0001f3a0-\U0001f3c4\U0001f3e0-\U0001f3f0\U0001f400-\U0001f43e"
                    "\U0001f442-\U0001f4f7\U0001f500-\U0001f53d\U0001f550-\U0001f567\U0001f5fb-\U0001f640"
                    "\U0001f645-\U0001f64f\U0001f680-\U0001f6c5]")
# Two writes this close can leave the same time and size behind. A file read so soon after its save is read again.
RACY_NS = 3 * 10 ** 9
NAMES_LIMIT = 500  # past this many saves at once, looking at the whole place costs less
SHORT_NAME = re.compile(r"~\d")
HIDDEN = 0, -1, 0
READERS = 8
FEW_FILES = 16  # read by the caller itself: on a busy PC each new thread can wait longer than these reads take
SHOWN_UNREAD = 8
DENSE = 4  # a term in one of four scripts is not worth the index

SCHEMA = """CREATE TABLE IF NOT EXISTS local_files (
    place TEXT NOT NULL, path TEXT NOT NULL, mtime INTEGER NOT NULL, size INTEGER NOT NULL, stamp INTEGER NOT NULL,
    hash TEXT NOT NULL, words INTEGER NOT NULL, checked INTEGER NOT NULL, PRIMARY KEY(place,path)
) WITHOUT ROWID"""


def seen_file(info):
    """What tells one version of a file from the next: (mtime, size, stamp). The stamp changes with every write on
    POSIX (ctime) and with every replacement on Windows (file number)."""
    stamp = info.st_ino if os.name == "nt" else info.st_ctime_ns
    return info.st_mtime_ns, info.st_size, stamp & 0x7FFFFFFFFFFFFFFF


class Known(NamedTuple):
    """One row of local_files."""
    mtime: int
    size: int
    stamp: int
    hash: str
    words: int
    checked: int

    @property
    def seen(self):
        return self[:3]

    @property
    def written(self):
        return self.mtime if os.name == "nt" else max(self.mtime, self.stamp)

    @property
    def settled(self):
        """Whether the file was old enough when it was read for its time to tell a later write."""
        return self.checked - self.written > RACY_NS


class Shelf(NamedTuple):
    """The scripts of a place, in order, by what its files hold against the index."""
    version: int | None
    records: int | None
    seen: dict
    paths: dict
    stale: set  # only the file tells
    uneven: set  # the index has the text, and its words may be split in another way


class Comparison(NamedTuple):
    """A read transaction's comparison of scripts, file bases and identities, without any source texts."""
    version: int | None
    session: str | None
    based: dict  # hash when the base and the script are identical, None otherwise
    unbased: list
    replaced: set


def record(connection, place, path, seen, text, hashed, checked):
    """`seen` was taken before the text was read, so a write in between leaves another time behind."""
    uneven = "\x00" in text if text.isascii() else UNEVEN.search(text)
    known = Known(*seen, hashed, 0 if uneven else WORDS, checked)
    connection.execute("INSERT OR REPLACE INTO local_files VALUES(?,?,?,?,?,?,?,?)", (place, path, *known))
    return known


def listing(root):
    """{relative path: seen_file} of the .luau files under root, HIDDEN for one that shows nothing. Links are left
    out, because only work_file decides whether one may be followed."""
    found, folders = {}, [("", str(root))]
    while folders:
        prefix, folder = folders.pop()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    script = entry.name.endswith(".luau")
                    try:
                        if os.name != "nt" and not script and not entry.is_dir(follow_symlinks=False):
                            continue
                        info = (os.stat(entry.path, follow_symlinks=False) if script and os.name != "nt"
                                else entry.stat(follow_symlinks=False))
                        if _is_link(info):
                            continue
                        if stat.S_ISDIR(info.st_mode):
                            folders.append((prefix + entry.name + "/", entry.path))
                        elif script:
                            # On Windows the entry can still show the time of the previous write.
                            found[prefix + entry.name] = seen_file(os.stat(entry.path) if os.name == "nt" else info)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        if script:
                            found[prefix + entry.name] = HIDDEN
        except OSError:
            continue
    return found


def _is_link(info):
    # Cloud folders mark every entry as a reparse point. Only a tag that names another place is a link.
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_reparse_tag", 0) & 0x20000000)


def spelled(path):
    """Equal for two names that a disk of Windows or macOS can take for the same file."""
    return path.casefold() if path.isascii() else unicodedata.normalize("NFC", path).casefold()


class LocalFiles:
    """The files of each place as last seen. With a folder watch only the names it reports are looked at again;
    without one every look goes over the whole place."""

    def __init__(self, root):
        self.root = root
        self.watch = None
        self.locks = {}
        self.places = {}
        self.retry = {}  # a locked file can open again without another notice
        self.stopped = {}
        self.lock = threading.Lock()
        self.numbers = itertools.count(1)
        self.touched = {}  # {(place, relative): number} written since they were last read, whatever their time says

    def folder(self, place):
        return self.root / "studio" / place / "Files"

    def look(self, places, *, settle=True, fresh=False):
        """{place: {relative: seen_file}}, changed by nobody afterwards. settle=True includes every save made
        before this call; a scan that the watch wakes again does not need it."""
        watch = self.watch
        if watch is not None and settle and not watch.settle():
            fresh = True
        return {place: self._look(place, watch, fresh) for place in places}

    def _look(self, place, watch, fresh):
        with self.lock:
            lock = self.locks.setdefault(place, threading.Lock())
        with lock:
            # Taken before looking, so a save made meanwhile is reported again.
            active = watch is not None and watch.active
            names = watch.take(self.folder(place)) if active else None
            if names is not None and (retry := self.retry.pop(place, None)):
                names = {name.replace("\\", "/") for name in names} | retry
            seen = self.places.get(place)
            if fresh or seen is None or names is None or len(names) > NAMES_LIMIT:
                seen = None
            elif names:
                seen = self._revise(place, seen, names)
            if seen is None:
                seen = listing(self.folder(place))
                if active:
                    self.retry[place] = {path for path, info in seen.items() if info == HIDDEN}
                # A missed Windows notification can hide a write that kept the file ID, size and time.
                if (os.name == "nt" and watch is not None and not watch.mac
                        and (active or self.stopped.get(place) is not watch)):
                    self.touch(place, seen)
                    if not active:
                        self.stopped[place] = watch
                elif names:
                    self.touch(place, (name.replace("\\", "/") for name in names if name.endswith(".luau")))
                previous = self.places.get(place)
                if previous == seen:
                    return previous
            self.places[place] = seen
            return seen

    @property
    def watching(self):
        return self.watch is not None and self.watch.active

    @property
    def lost_watch(self):
        return os.name == "nt" and self.watch is not None and not self.watch.active

    def touch(self, place, relatives):
        with self.lock:
            for relative in relatives:
                self.touched[place, relative] = next(self.numbers)

    def read_again(self):
        """The files whose record must not be trusted. Pass the answer to `trusted` once they are recorded."""
        with self.lock:
            return dict(self.touched)

    def trusted(self, identity, number):
        with self.lock:
            if number is not None and self.touched.get(identity) == number:
                del self.touched[identity]

    def _revise(self, place, seen, names):
        """`seen` with these files looked at again, or None when the names do not say which files changed."""
        root, touched, known = self.folder(place), [], None
        revised, removed = {}, []
        for name in names:
            relative = name.replace("\\", "/")
            script = relative.endswith(".luau")
            if not script and relative.lower().endswith(".luau"):
                return None
            if relative not in seen:
                if SHORT_NAME.search(relative):
                    return None
                if script:
                    known = known or {spelled(path) for path in seen}
                    if spelled(relative) in known:
                        return None
                    known.add(spelled(relative))
            try:
                info = os.lstat(root / relative)
            except (FileNotFoundError, NotADirectoryError):
                if relative in seen:
                    removed.append(relative)
                else:  # a folder can also end in .luau
                    known = known or {spelled(path) for path in seen}
                    prefix = spelled(relative) + "/"
                    if any(path.startswith(prefix) for path in known):
                        return None
                continue
            except OSError:
                if script:
                    revised[relative] = HIDDEN
                    self.retry.setdefault(place, set()).add(relative)
                    continue
                return None
            if not stat.S_ISREG(info.st_mode) or _is_link(info):
                return None
            if script:
                if (current := seen_file(info)) != seen.get(relative):
                    revised[relative] = current
                touched.append(relative)
        self.touch(place, touched)
        if not revised and not removed:
            return seen
        files = {**seen, **revised}
        for relative in removed:
            del files[relative]
        return files


def finder(term):
    """A function of (text, the text in lower case or None) that gives where the first `\\bterm` starts, or None."""
    pattern = re.compile(r"\b" + re.escape(term), re.IGNORECASE)
    lowered_term = term.lower() if term.isascii() else None

    def find(text, lowered):
        if lowered is None or lowered_term is None:
            match = pattern.search(text)
            return match.start() if match else None
        # Plain ASCII, by far the most scripts: ten times faster than the regular expression.
        start = lowered.find(lowered_term)
        while start > 0 and (lowered[start - 1].isalnum() or lowered[start - 1] == "_"):
            start = lowered.find(lowered_term, start + 1)
        return start if start >= 0 else None

    return find


def excerpt(text, finders, named):
    """The line where the last of the terms first appears, or None when one is missing. `named` says which terms the
    path already has: with all of them there, the excerpt is the first line."""
    lowered = text.lower() if text.isascii() and not all(named) else None
    last = None
    for index, find in enumerate(finders):
        if named[index]:
            continue
        found = find(text, lowered)
        if found is None:
            return None
        line = max(text.rfind("\n", 0, found), text.rfind("\r", 0, found)) + 1
        if last is None or (line, index) > last[:2]:
            last = line, index, found
    line, _, found = last or (0, 0, 0)
    start = max(line, found - 80)
    # The slice only bounds a minified line of megabytes.
    return re.match(r"[^\r\n]*", text[start:start + 500])[0]


def expression(terms):
    """The same terms for the word index, which finds every text that has them and some that do not (it splits words
    at underscores). None when a term has nothing the index keeps."""
    if any(UNEVEN.search(term) or not term.strip("_") for term in terms):
        return None
    return " AND ".join('"' + term + '"*' for term in terms)


class FileSearch:
    """Mixed into Workspace."""

    @staticmethod
    def _file_version(connection, place):
        try:
            row = connection.execute("SELECT version FROM local_file_versions WHERE place=?", (place,)).fetchone()
            return row[0] if row else None
        except sqlite3.OperationalError as error:
            if "no such table" not in str(error):
                raise
            return None

    def known_files(self, connection, place, *, version=None):
        """{path: Known}. Pass a version only in a read transaction. A writer can still roll back."""
        kept = self.file_records.get(place)
        if version is not None and kept and kept[0] == version:
            return kept[1]
        try:
            rows = connection.execute("SELECT path,mtime,size,stamp,hash,words,checked FROM local_files WHERE place=?",
                                      (place,))
            known = {row[0]: Known(*row[1:]) for row in rows}
        except sqlite3.OperationalError as error:
            if "no such table" not in str(error):
                raise
            return {}
        if version is not None:
            self.file_records[place] = version, known
        return known

    def _comparison(self, connection, place):
        """Base and identity checks shared by changes, /wait and full scans. Only inside read transactions."""
        version = self._inventory_versions(connection).get(place)
        row = connection.execute("SELECT session FROM sessions WHERE place=?", (place,)).fetchone()
        session = row[0] if row else None
        kept = self.comparisons.get(place)
        if version is not None and kept and kept.version == version and kept.session == session:
            return kept
        based, unbased, replaced = {}, [], set()
        for path, has_base, same, changed in connection.execute("""
                SELECT s.path,b.path IS NOT NULL,CASE WHEN b.source=s.source THEN s.hash END,
                       i.session<>?1 OR i.instance_id<>COALESCE(json_extract(s.metadata,'$.instance_id'),'')
                FROM scripts s LEFT JOIN file_bases b ON b.place=s.place AND b.path=s.path
                LEFT JOIN file_identities i ON i.place=s.place AND i.path=s.path
                WHERE s.place=?2 ORDER BY s.path""", (session, place)):
            if changed and session is not None:
                replaced.add(path)
            if has_base:
                based[path] = same
            else:
                unbased.append(path)
        removed = connection.execute("""SELECT b.path FROM file_bases b WHERE b.place=?
            AND NOT EXISTS (SELECT 1 FROM scripts s WHERE s.place=b.place AND s.path=b.path)""", (place,)).fetchall()
        if removed:
            based.update((row[0], None) for row in removed)
            based = dict(sorted(based.items()))
        comparison = Comparison(version, session, based, unbased, replaced)
        if version is not None:
            self.comparisons[place] = comparison
        return comparison

    def _shelf(self, connection, place, seen, version, paths=None):
        """What the index knows about the files of this place, kept until the place or one of its files changes."""
        records = self._file_version(connection, place)
        kept = self.shelves.get(place)
        if (kept and version is not None and records is not None and kept.seen is seen
                and (kept.version, kept.records) == (version, records)):
            return kept
        known = self.known_files(connection, place, version=records)
        if paths is None:
            paths = (kept.paths if kept and version is not None and kept.version == version else
                     dict(connection.execute("SELECT path,hash FROM scripts WHERE place=? ORDER BY path", (place,))))
        stale, uneven = set(), set()
        for path, hashed in paths.items():
            now, file = seen.get(path), known.get(path)
            if now is None or file is None or file.seen != now or file.hash != hashed or not file.settled:
                stale.add(path)
            elif file.words != WORDS or UNEVEN.search(path):
                uneven.add(path)
        shelf = self.shelves[place] = Shelf(version, records, seen, paths, stale, uneven)
        return shelf

    def _hits(self, connection, terms, places):
        """{place: paths} of the scripts whose Source may have every term, or None to look at each one: the word
        index cannot tell, or so many have them that the first ones in order come sooner without it."""
        query = expression(terms)
        if query is None:
            return None
        try:
            total = connection.execute("SELECT count(*) FROM search_docsize").fetchone()[0]
            if total != connection.execute("SELECT count(*) FROM scripts").fetchone()[0]:
                return None
            limit = total // DENSE + 1
            ids = [row[0] for row in connection.execute("SELECT rowid FROM search WHERE search MATCH ? LIMIT ?",
                                                       (query, limit))]
            if len(ids) == limit:
                return None
            hits = {place: set() for place in places}
            for start in range(0, len(ids), 128):
                batch = ids[start:start + 128]
                values = ",".join(["(?)"] * len(batch))
                # Keep the rowid lookup on the inside. Reading a column of the word index opens its content.
                for place, path in connection.execute(f"""WITH wanted(id) AS (VALUES {values})
                        SELECT place,path FROM wanted CROSS JOIN search WHERE search.rowid=wanted.id""", batch):
                    if place in hits:
                        hits[place].add(path)
            return hits
        except sqlite3.OperationalError as error:
            if "locked" in str(error) or "busy" in str(error):
                raise
            return None
        except sqlite3.DatabaseError:
            return None

    def _texts(self, pool, identities, *, window=64):
        """The text of each file in order, None when it is not there and False when it cannot be read. Without a pool
        they are read here, one by one."""
        def read(path):
            try:
                with path.open(encoding="utf-8", newline="") as stream:
                    return stream.read()
            except (FileNotFoundError, NotADirectoryError):
                return None
            except (OSError, UnicodeError):
                return False

        def start(identity):
            try:
                return pool.submit(read, self.work_file(*identity))  # here, where the checks of a folder are kept
            except (OSError, ValueError):
                return None

        if pool is None:
            for identity in identities:
                try:
                    path = self.work_file(*identity)
                except (OSError, ValueError):
                    yield False
                else:
                    yield read(path)
            return
        ahead = collections.deque()
        identities = iter(identities)
        while True:
            ahead.extend(map(start, itertools.islice(identities, window - len(ahead))))
            if not ahead:
                return
            first = ahead.popleft()
            yield False if first is None else first.result()

    def _file_matches(self, connection, terms, places, unread):
        """(row, excerpt) of the files that have every term, by place and path. What the index already knows word
        for word is not opened. `unread` collects the files nobody could read."""
        if any(place not in self.config["places"] for place in places):
            raise ValueError("Unknown place alias; use a name from studio-workflow.json")
        finders = [finder(term) for term in terms]
        seen = self.local_files.look(places)
        doubtful = self.local_files.read_again()
        connection.execute("BEGIN")  # one moment of the index: a place can be refreshed while this reads
        versions = self._inventory_versions(connection)
        shelves = {place: self._shelf(connection, place, seen[place], versions.get(place)) for place in sorted(places)}
        lost_watch = self.local_files.lost_watch
        indexed = not lost_watch and any(len(shelf.stale) + len(shelf.uneven) < len(shelf.paths)
                                         for shelf in shelves.values())
        hits = self._hits(connection, terms, places) if indexed else None

        def wanted():
            """((place, path), whether the file has to be opened)"""
            for place, shelf in shelves.items():
                stale = shelf.stale
                if doubtful:
                    stale = stale.union(path for name, path in doubtful if name == place and path in shelf.paths)
                paths = shelf.paths if hits is None else sorted(stale | shelf.uneven | hits[place] & shelf.paths.keys())
                for path in paths:
                    yield (place, path), lost_watch or path in stale

        def matched(path, text):
            lowered = path.lower() if path.isascii() else None
            return excerpt(text, finders, [find(path, lowered) is not None for find in finders])

        watch = self.local_files.watch
        verify_hits = watch is not None and getattr(watch, "mac", False)
        identities, pool, opened = wanted(), None, 0
        try:
            while batch := list(itertools.islice(identities, 64)):
                files = [identity for identity, disk in batch if disk]
                opened += len(files)
                if pool is None and opened > FEW_FILES:
                    from concurrent.futures import ThreadPoolExecutor  # it loads logging, and few processes search
                    pool = ThreadPoolExecutor(max_workers=READERS)
                # A search may stop at the first match. Keep two reads per worker in flight.
                texts = self._texts(pool, files, window=2 * READERS)
                for identity, disk in batch:
                    if disk:
                        text = next(texts)
                        if text is None:
                            continue
                        found = False if text is False else matched(identity[1], text)
                        if found is None:
                            continue
                    row = connection.execute(
                        f"""SELECT place,path,instance_path,hash,native_path,metadata,{'NULL' if disk else 'source'} AS source
                        FROM scripts WHERE place=? AND path=?""", identity).fetchone()
                    if not disk:
                        found = matched(identity[1], row["source"])
                        # A macOS removal notice can arrive after the search marker.
                        if verify_hits and found is not None:
                            try:
                                info = self.work_file(*identity).lstat()
                            except (FileNotFoundError, NotADirectoryError):
                                continue
                            except (OSError, ValueError):
                                found = False
                            else:
                                if not stat.S_ISREG(info.st_mode) or _is_link(info):
                                    found = False
                    if found is False:
                        unread.append((row, identity))
                    elif found is not None:
                        yield row, found
        finally:
            if pool is not None:
                pool.shutdown(cancel_futures=True)

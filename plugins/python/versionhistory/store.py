# SPDX-License-Identifier: GPL-3.0-or-later
"""On-disk version store for Krita documents. Does not depend on Krita.

A .kra file is a ZIP. Pixel layers inside it are lists of independently
compressed 64x64 tiles, so each version is stored like a Git tree:

    version -> manifest (list of ZIP entries)
    entry   -> raw bytes, or a tile list
    tile    -> compressed pixels

Every object is stored once, found by the hash of its contents.

Saving a version reads only the parts of the file that changed since the last
one: the ZIP directory already holds a checksum and size for every entry, and
`stamps` remembers which stored object each of them was.
"""

import hashlib
import json
import os
import re
import sqlite3
import struct
import tempfile
import time
import zipfile
import zlib
from contextlib import contextmanager
from datetime import date
from pathlib import Path

SCHEMA_VERSION = 1
ID_ANNOTATION = "versionhistory-id"

# Krita can rebuild these from the layers, and they change on almost every save.
SKIPPED_ENTRIES = {"mergedimage.png"}
# These change even when the painting does not (editing time, thumbnail).
VOLATILE_ENTRIES = {"documentinfo.xml", "preview.png"}

# Stored only together with a new version, so a save that changes nothing
# writes nothing. They are small, and are read on every save.
_ID_ENTRY = "/annotations/" + ID_ANNOTATION

RAW, TILES = "raw", "tiles"
READ_BATCH = 32 << 20   # bytes read each time the file is opened
WAL_LIMIT = 4 << 20     # size at which the write-ahead log is given back
# Tiles are a few KB each. With SQLite's default 4 KB pages most of them get a
# page to themselves, and the history of a real painting came out 36% larger
# than its data; with 16 KB pages, 15%. Larger pages do a little better still
# on typical tiles but waste half the file on tiles that don't compress (noise,
# photo textures), which then just fail to fit two to a page. Only applies to
# a new history file.
PAGE_SIZE = 16384
BUSY_MS = 30000

_TILE_HEADER = re.compile(
    rb"VERSION 2\nTILEWIDTH \d+\nTILEHEIGHT \d+\nPIXELSIZE \d+\nDATA (\d+)\n")
_TILE_REF = struct.Struct("<iiq")  # x, y, object id
# Parts of maindoc.xml that can differ between saves of the same painting: our
# own ID, the active layer, and channel locks, which are written as "" or as all
# ones depending on whether the file was reopened.
_NOISE = re.compile(
    rb' channellockflags="1*"| selected="\w+"'
    rb'|<annotation\b[^>]*"' + ID_ANNOTATION.encode() + rb'"[^>]*/>'
    rb'|</?annotations\b[^>]*>|\s+', re.IGNORECASE)
_VALID_ID = re.compile(r"[0-9a-f]{32}")


class StoreError(Exception):
    """A problem that can be shown to the user."""


class FileChangedError(StoreError):
    """The file was rewritten while it was being read."""


def new_document_id():
    return os.urandom(16).hex()


def valid_document_id(value):
    return bool(value) and _VALID_ID.fullmatch(value) is not None


def path_key(path):
    """One spelling per file: Windows ignores case and accepts both slashes."""
    return os.path.normcase(str(Path(path)))


def parse_tiles(data):
    """Split a Krita pixel entry into (header, {(y, x): (codec, bytes)}).

    Returns None for anything that is not exactly the expected format. The
    caller then stores the entry whole, so unknown data is never altered.
    """
    match = _TILE_HEADER.match(data)
    if not match:
        return None
    tiles = {}
    pos = match.end()
    try:
        for _ in range(int(match.group(1))):
            end = data.index(b"\n", pos, pos + 64)
            x, y, codec, size = data[pos:end].split(b",")
            pos = end + 1 + int(size)
            if int(size) < 0 or pos > len(data) or (int(y), int(x)) in tiles:
                return None
            tiles[int(y), int(x)] = (codec, data[end + 1:pos])
    except ValueError:
        return None
    if pos != len(data):
        return None
    return match.group(0), tiles


def _deferred(name):
    return name == "maindoc.xml" or name in VOLATILE_ENTRIES or name.endswith(_ID_ENTRY)


class _KraFile:
    """Reads a .kra file in short bursts.

    Windows won't let Krita save over a file that is open here, so the file is
    held only while one batch is read, and each time it is checked to still be
    the file that was first opened.
    """

    def __init__(self, path):
        self.path = path
        self._stamp = None
        with self._open() as archive:
            self.entries = [info for info in archive.infolist() if not info.is_dir()]

    def _open(self):
        archive = zipfile.ZipFile(self.path)
        try:
            self._compare(archive.fp)
        except BaseException:
            archive.close()
            raise
        return archive

    def check(self):
        with open(self.path, "rb") as handle:
            self._compare(handle)

    def _compare(self, handle):
        # Always asked of an open file: on Windows, the same question asked of
        # a path can be answered from a folder listing that is out of date.
        status = os.fstat(handle.fileno())
        stamp = (status.st_mtime_ns, status.st_size)
        if self._stamp is None:
            self._stamp = stamp
        elif stamp != self._stamp:
            raise FileChangedError("The file changed while it was being read.")

    def read(self, entries):
        """Yield (entry, bytes) for each of the entries, in order."""
        entries = list(entries)
        start = 0
        while start < len(entries):
            batch, size = [], 0
            with self._open() as archive:
                while start < len(entries) and (
                        not batch or size + entries[start].file_size <= READ_BATCH):
                    batch.append((entries[start], archive.read(entries[start])))
                    size += entries[start].file_size
                    start += 1
            yield from batch


class HistoryStore:
    """One connection to the history database. Use each instance in one thread."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(
            str(self.path), timeout=BUSY_MS / 1000, isolation_level=None)
        try:
            self._prepare()
        except BaseException:
            self.db.close()
            raise

    def _prepare(self):
        self.db.row_factory = sqlite3.Row
        self._usage = None  # what document_size last worked out, to build on
        # These two only affect a new file, and only in this order.
        self.db.execute(f"PRAGMA page_size = {PAGE_SIZE}")
        self.db.execute("PRAGMA auto_vacuum = INCREMENTAL")
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA synchronous = NORMAL")
        self.db.execute("PRAGMA temp_store = MEMORY")
        self.db.execute(f"PRAGMA journal_size_limit = {WAL_LIMIT}")
        if (self.db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
                and self.db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name = 'stamps'").fetchone()):
            return  # already set up, so there's no need to wait for the write lock
        with self._transaction():
            found = self.db.execute("PRAGMA user_version").fetchone()[0]
            if found > SCHEMA_VERSION:
                raise StoreError("This history was made by a newer version of the plugin.")
            if found == 0:
                for statement in (
                    """CREATE TABLE objects(
                         id INTEGER PRIMARY KEY AUTOINCREMENT,
                         hash BLOB NOT NULL UNIQUE,
                         data BLOB NOT NULL)""",
                    """CREATE TABLE documents(
                         id TEXT PRIMARY KEY,
                         path TEXT NOT NULL)""",
                    """CREATE TABLE versions(
                         id INTEGER PRIMARY KEY AUTOINCREMENT,
                         document_id TEXT NOT NULL REFERENCES documents(id),
                         created REAL NOT NULL,
                         name TEXT NOT NULL DEFAULT '',
                         file_name TEXT NOT NULL,
                         manifest_id INTEGER NOT NULL,
                         preview_id INTEGER,
                         fingerprint BLOB NOT NULL,
                         added_bytes INTEGER NOT NULL)""",
                    "CREATE INDEX versions_by_document ON versions(document_id, id)",
                    f"PRAGMA user_version = {SCHEMA_VERSION}",
                ):
                    self.db.execute(statement)
            # Added later. Older versions of the plugin ignore this table, and
            # the history stays readable by them.
            self.db.execute(
                """CREATE TABLE IF NOT EXISTS stamps(
                     document_id TEXT PRIMARY KEY,
                     version_id INTEGER NOT NULL,
                     data BLOB NOT NULL)""")

    def close(self):
        self._trim_log(limit=0)
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    @contextmanager
    def _transaction(self):
        # IMMEDIATE takes the write lock up front, so cleanup in one Krita
        # window can never remove objects another one is about to reference.
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    # -- objects ---------------------------------------------------------

    def _put(self, data):
        """Store bytes once. Returns (object id, number of bytes added)."""
        digest = hashlib.sha256(data).digest()
        row = self.db.execute("SELECT id FROM objects WHERE hash = ?", (digest,)).fetchone()
        if row:
            return row[0], 0
        cursor = self.db.execute("INSERT INTO objects(hash, data) VALUES(?, ?)", (digest, data))
        return cursor.lastrowid, len(data)

    def _get(self, object_id):
        row = self.db.execute(
            "SELECT hash, data FROM objects WHERE id = ?", (object_id,)).fetchone()
        if row is None or hashlib.sha256(row["data"]).digest() != row["hash"]:
            raise StoreError("This version is damaged and can't be restored.")
        return row["data"]

    def _put_entry(self, data):
        parsed = parse_tiles(data)
        if parsed is None or any(codec != b"LZF" for codec, _ in parsed[1].values()):
            object_id, added = self._put(data)
            return [RAW, object_id], added
        header, tiles = parsed
        added = 0
        refs = bytearray()
        # Krita writes tiles in hash-table order, which can differ between
        # saves. Sorting makes an unchanged layer produce an identical list.
        for (y, x), (_codec, pixels) in sorted(tiles.items()):
            tile_id, size = self._put(pixels)
            added += size
            refs += _TILE_REF.pack(x, y, tile_id)
        list_id, size = self._put(zlib.compress(header + bytes(refs), 1))
        return [TILES, list_id], added + size

    def _tile_list(self, object_id):
        data = zlib.decompress(self._get(object_id))
        header = _TILE_HEADER.match(data).group(0)
        return header, _TILE_REF.iter_unpack(data[len(header):])

    def _get_entry(self, kind, object_id):
        if kind == RAW:
            return self._get(object_id)
        header, refs = self._tile_list(object_id)
        parts = [header]
        for x, y, tile_id in refs:
            pixels = self._get(tile_id)
            parts.append(b"%d,%d,LZF,%d\n" % (x, y, len(pixels)))
            parts.append(pixels)
        return b"".join(parts)

    def _manifest(self, object_id):
        return json.loads(zlib.decompress(self._get(object_id)))

    def _stamps(self, document_id):
        """(version id, {entry name: [checksum, size, kind, object id]}) as of
        the document's last save. Used only while that version still exists,
        because that is what keeps the objects it names alive."""
        row = self.db.execute(
            "SELECT s.version_id, s.data FROM stamps s JOIN versions v ON v.id = s.version_id "
            "WHERE s.document_id = ? AND v.document_id = s.document_id",
            (document_id,)).fetchone()
        return (row[0], json.loads(zlib.decompress(row[1]))) if row else (None, {})

    def _trim_log(self, limit=None):
        """Give back the disk space of a log left large by a big write."""
        try:
            if os.path.getsize(f"{self.path}-wal") <= (WAL_LIMIT if limit is None else limit):
                return
            self.db.execute("PRAGMA busy_timeout = 1000")  # don't wait long for readers
            try:
                self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            finally:
                self.db.execute(f"PRAGMA busy_timeout = {BUSY_MS}")
        except (OSError, sqlite3.Error):
            pass  # it is retried after the next write

    # -- versions --------------------------------------------------------

    def document_for_path(self, path):
        row = self.db.execute(
            "SELECT d.id FROM documents d JOIN versions v ON v.document_id = d.id "
            "WHERE d.path = ? ORDER BY v.id DESC LIMIT 1", (path_key(path),)).fetchone()
        return row[0] if row else None

    def snapshot(self, source, name="", document_id=None, display_path=None, thumbnail=None):
        """Record `source` as a version.

        Returns (document id, version id, created). If nothing in the painting
        changed since its latest version, that version is returned instead,
        `created` is False and nothing is written.

        `thumbnail` turns Krita's preview image (PNG bytes) into something
        smaller to keep for the version list; without it the preview is kept
        as it is. Either way the preview is not part of the restored file:
        Krita makes a new one whenever it saves.
        """
        source = Path(source)
        shown = Path(display_path) if display_path else source
        try:
            with self._transaction():
                kra = _KraFile(source)
                result = self._snapshot(kra, name, document_id, shown, thumbnail)
                kra.check()
        except (zipfile.BadZipFile, zlib.error, EOFError) as error:
            raise StoreError(f"{shown.name} isn't a readable Krita file.") from error
        self._trim_log()
        return result

    def _snapshot(self, kra, name, document_id, shown, thumbnail):
        entries = [entry for entry in kra.entries if entry.filename not in SKIPPED_ENTRIES]
        if not any(entry.filename == "maindoc.xml" for entry in entries):
            raise StoreError(f"{shown.name} isn't a Krita document.")
        if document_id is None:
            for _entry, data in kra.read(e for e in entries if e.filename.endswith(_ID_ENTRY)):
                candidate = data.decode("ascii", "replace")
                if valid_document_id(candidate):
                    document_id = candidate
            document_id = document_id or self.document_for_path(shown)
        stamped_version, known = self._stamps(document_id) if document_id else (None, {})

        # Entries whose checksum and size match the last save are not read at all.
        results = [None] * len(entries)  # [kind, object id] of each entry
        for index, entry in enumerate(entries):
            stamp = known.get(entry.filename)
            if (stamp and stamp[:2] == [entry.CRC, entry.file_size]
                    and not _deferred(entry.filename)):
                results[index] = stamp[2:]
        unread = [index for index, result in enumerate(results) if result is None]
        deferred, added = {}, 0
        for index, (entry, data) in zip(unread, kra.read(entries[i] for i in unread)):
            if _deferred(entry.filename):
                deferred[index] = data
            else:
                results[index], size = self._put_entry(data)
                added += size

        fingerprint = hashlib.sha256()
        for index, entry in enumerate(entries):
            if entry.filename == "maindoc.xml":
                fingerprint.update(json.dumps([entry.filename, RAW]).encode())
                fingerprint.update(hashlib.sha256(_NOISE.sub(b"", deferred[index])).digest())
            elif index not in deferred:
                kind, object_id = results[index]
                fingerprint.update(json.dumps([entry.filename, kind]).encode())
                fingerprint.update(str(object_id).encode())
        digest = fingerprint.digest()

        document_id = document_id or new_document_id()
        if not self.db.execute("SELECT 1 FROM documents WHERE id = ? AND path = ?",
                               (document_id, path_key(shown))).fetchone():
            self.db.execute(
                "INSERT INTO documents(id, path) VALUES(?, ?) "
                "ON CONFLICT(id) DO UPDATE SET path = excluded.path",
                (document_id, path_key(shown)))
        latest = self.db.execute(
            "SELECT id, name, fingerprint FROM versions WHERE document_id = ? "
            "ORDER BY id DESC LIMIT 1", (document_id,)).fetchone()
        created = not (latest and latest["fingerprint"] == digest
                       and not (name and latest["name"]))
        if created:
            preview_id = None
            for index, data in deferred.items():
                preview = entries[index].filename == "preview.png"
                if preview and thumbnail:
                    try:
                        data = thumbnail(data) or data
                    except Exception:
                        pass  # keep Krita's own preview
                object_id, size = self._put(data)
                added += size
                if preview:
                    preview_id = object_id
                else:
                    results[index] = [RAW, object_id]
            manifest = [[entry.filename, *result]
                        for entry, result in zip(entries, results) if result]
            manifest_id, size = self._put(zlib.compress(json.dumps(manifest).encode()))
            version_id = self.db.execute(
                "INSERT INTO versions(document_id, created, name, file_name, manifest_id, "
                "preview_id, fingerprint, added_bytes) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (document_id, time.time(), name, shown.name, manifest_id,
                 preview_id, digest, added + size)).lastrowid
        else:
            version_id = latest["id"]
            if name:
                self.db.execute("UPDATE versions SET name = ? WHERE id = ?", (name, version_id))

        # Every object named here belongs to `version_id`: either it was just
        # written into its manifest, or the fingerprints match.
        stamps = {entry.filename: [entry.CRC, entry.file_size, *results[index]]
                  for index, entry in enumerate(entries) if index not in deferred}
        if stamps != known or stamped_version != version_id:
            self.db.execute(
                "INSERT OR REPLACE INTO stamps(document_id, version_id, data) VALUES(?, ?, ?)",
                (document_id, version_id, zlib.compress(json.dumps(stamps).encode())))
        return document_id, version_id, created

    def versions(self, document_id):
        """All versions of a document, newest first."""
        return [dict(row) for row in self.db.execute(
            "SELECT id, created, name, file_name, added_bytes FROM versions "
            "WHERE document_id = ? ORDER BY id DESC", (document_id,))]

    def _version(self, version_id):
        row = self.db.execute("SELECT * FROM versions WHERE id = ?", (version_id,)).fetchone()
        if row is None:
            raise StoreError("That version no longer exists.")
        return row

    def preview(self, version_id):
        """The version's thumbnail as image file bytes (PNG or JPEG), or None."""
        preview_id = self._version(version_id)["preview_id"]
        return self._get(preview_id) if preview_id is not None else None

    def restore(self, version_id, target):
        """Rebuild a version as a new .kra file. Never overwrites a file."""
        target = Path(target)
        if target.exists():
            raise StoreError(f"{target.name} already exists.")
        handle, partial = tempfile.mkstemp(dir=str(target.parent), suffix=".partial")
        os.close(handle)
        try:
            self.db.execute("BEGIN")  # one consistent view while reading
            try:
                manifest = self._manifest(self._version(version_id)["manifest_id"])
                # "mimetype" must come first and be uncompressed.
                manifest.sort(key=lambda entry: entry[0] != "mimetype")
                with zipfile.ZipFile(partial, "w", zipfile.ZIP_STORED) as archive:
                    for entry_name, kind, object_id in manifest:
                        archive.writestr(entry_name, self._get_entry(kind, object_id))
            finally:
                self.db.execute("COMMIT")
            os.replace(partial, target)
        except BaseException:
            if os.path.exists(partial):
                os.unlink(partial)
            raise
        return target

    def rename(self, version_id, name):
        with self._transaction():
            self._version(version_id)
            self.db.execute("UPDATE versions SET name = ? WHERE id = ?", (name, version_id))

    # -- cleanup ---------------------------------------------------------

    def delete(self, version_ids):
        """Delete versions, then any objects nothing else uses."""
        with self._transaction():
            self.db.executemany(
                "DELETE FROM versions WHERE id = ?", [(v,) for v in version_ids])
            self._collect_garbage()
        self.db.execute("PRAGMA incremental_vacuum").fetchall()
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()

    def _collect_garbage(self):
        live, tile_lists = set(), set()
        for manifest_id, preview_id in self.db.execute(
                "SELECT manifest_id, preview_id FROM versions").fetchall():
            live.add(manifest_id)
            if preview_id is not None:
                live.add(preview_id)
            for _name, kind, object_id in self._manifest(manifest_id):
                live.add(object_id)
                if kind == TILES:
                    tile_lists.add(object_id)
        for list_id in tile_lists:
            live.update(tile_id for _x, _y, tile_id in self._tile_list(list_id)[1])
        self.db.execute("CREATE TEMP TABLE IF NOT EXISTS live(id INTEGER PRIMARY KEY)")
        self.db.execute("DELETE FROM temp.live")
        self.db.executemany("INSERT INTO temp.live VALUES(?)", ((i,) for i in live))
        self.db.execute("DELETE FROM objects WHERE id NOT IN (SELECT id FROM temp.live)")
        self.db.execute("DELETE FROM temp.live")
        self.db.execute(
            "DELETE FROM documents WHERE id NOT IN (SELECT document_id FROM versions)")
        self.db.execute("DELETE FROM stamps WHERE version_id NOT IN (SELECT id FROM versions)")

    def thinning_candidates(self, document_id, now=None):
        """Unnamed versions that can go: keeps everything from the last day,
        then the newest per day for 30 days, then the newest per week.
        The latest version and all named versions are always kept."""
        now = time.time() if now is None else now
        seen, remove = set(), []
        for index, version in enumerate(self.versions(document_id)):
            age = now - version["created"]
            if index == 0 or version["name"] or age < 86400:
                continue
            day = date.fromtimestamp(version["created"])
            bucket = day if age < 30 * 86400 else tuple(day.isocalendar())[:2]
            if bucket in seen:
                remove.append(version["id"])
            seen.add(bucket)
        return remove

    def document_size(self, document_id):
        """Bytes of stored data that all versions of a document use together.
        Data shared with another painting is counted for both."""
        versions = {row[0]: row[1:] for row in self.db.execute(
            "SELECT id, manifest_id, preview_id FROM versions WHERE document_id = ?",
            (document_id,))}
        # Carry on from last time unless a version has been deleted since.
        if self._usage and self._usage[0] == document_id and self._usage[1] <= versions.keys():
            _id, seen, lists, counted, total = self._usage
        else:
            seen, lists, counted, total = set(), set(), set(), 0
        found = set()
        for version_id in versions.keys() - seen:
            manifest_id, preview_id = versions[version_id]
            found.add(manifest_id)
            if preview_id is not None:
                found.add(preview_id)
            for _name, kind, object_id in self._manifest(manifest_id):
                found.add(object_id)
                if kind == TILES and object_id not in lists:
                    lists.add(object_id)
                    found.update(tile_id for _x, _y, tile_id in self._tile_list(object_id)[1])
        found = sorted(found - counted)
        for start in range(0, len(found), 500):
            chunk = found[start:start + 500]
            total += self.db.execute(
                "SELECT coalesce(sum(length(data)), 0) FROM objects WHERE id IN (%s)"
                % ",".join("?" * len(chunk)), chunk).fetchone()[0]
        counted.update(found)
        self._usage = (document_id, set(versions), lists, counted, total)
        return total

    def size_on_disk(self):
        return sum(os.path.getsize(p) for p in (self.path, Path(f"{self.path}-wal"))
                   if p.exists())

# SPDX-License-Identifier: GPL-3.0-or-later
"""Run from plugins/python/versionhistory: python3 -m unittest discover tests"""

import importlib.util
import ntpath
import random
import sqlite3
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path, PureWindowsPath
from unittest import mock

# Loaded by path because the package's __init__ needs Krita.
_spec = importlib.util.spec_from_file_location(
    "store", Path(__file__).parents[1] / "store.py")
store = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(store)

rnd = random.Random(3)


def layer_bytes(tiles, shuffle=False):
    items = list(tiles.items())
    if shuffle:
        rnd.shuffle(items)
    out = [b"VERSION 2\nTILEWIDTH 64\nTILEHEIGHT 64\nPIXELSIZE 4\nDATA %d\n" % len(items)]
    for (x, y), data in items:
        out.append(b"%d,%d,LZF,%d\n" % (x, y, len(data)) + data)
    return b"".join(out)


def make_layer(side=8):
    return {(x * 64, y * 64): rnd.randbytes(2000) for x in range(-1, side) for y in range(side)}


class StoreTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.store = store.HistoryStore(self.dir / "history" / "history.db")
        # Whichever store the test ends with: Windows can't delete the folder
        # while a reopened one still holds the database.
        self.addCleanup(lambda: self.store.close())
        self.kra = self.dir / "art.kra"
        self.layers = [make_layer(), make_layer()]

    def write(self, path=None, shuffle=False, doc_id=None, info=b"<info/>", extra=None):
        entries = {"mimetype": b"application/x-krita", "maindoc.xml": b"<DOC/>",
                   "documentinfo.xml": info, "preview.png": b"png" + info,
                   "mergedimage.png": rnd.randbytes(5000)}
        for i, tiles in enumerate(self.layers):
            entries[f"art/layers/layer{i}"] = layer_bytes(tiles, shuffle)
        if doc_id:
            entries["art/annotations/" + store.ID_ANNOTATION] = doc_id.encode()
        entries.update(extra or {})
        with zipfile.ZipFile(path or self.kra, "w") as z:
            for name, data in entries.items():
                z.writestr(name, data)
        return entries

    def restored(self, version):
        target = self.dir / f"restored-{version}-{rnd.random()}.kra"
        self.store.restore(version, target)
        with zipfile.ZipFile(target) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(z.infolist()[0].filename, "mimetype")
            self.assertEqual(z.infolist()[0].compress_type, zipfile.ZIP_STORED)
            return {n: z.read(n) for n in z.namelist()}

    def assertLayers(self, entries, layers):
        for i, tiles in enumerate(layers):
            _header, got = store.parse_tiles(entries[f"art/layers/layer{i}"])
            self.assertEqual({(x, y): d for (y, x), (_c, d) in got.items()}, tiles)

    def test_every_version_restores_exactly(self):
        history = []
        for _ in range(4):
            self.layers[1][0, 0] = rnd.randbytes(1500)
            self.write(shuffle=True)
            _doc, version, created = self.store.snapshot(self.kra)
            self.assertTrue(created)
            history.append((version, [dict(t) for t in self.layers]))
        for version, layers in history:
            entries = self.restored(version)
            self.assertLayers(entries, layers)
            self.assertNotIn("mergedimage.png", entries)
            self.assertNotIn("preview.png", entries)
            self.assertEqual(entries["maindoc.xml"], b"<DOC/>")

    def test_small_edit_adds_little_even_when_tiles_are_reordered(self):
        self.write()
        doc, *_ = self.store.snapshot(self.kra)
        self.layers[0][64, 64] = rnd.randbytes(2000)
        self.write(shuffle=True)
        self.store.snapshot(self.kra)
        new, old = self.store.versions(doc)
        self.assertGreater(old["added_bytes"], 250_000)
        self.assertLess(new["added_bytes"], 6_000)

    def test_unchanged_save_makes_no_version(self):
        self.write(info=b"1")
        doc, first, _ = self.store.snapshot(self.kra)
        self.write(info=b"2", shuffle=True)
        self.assertEqual(self.store.snapshot(self.kra), (doc, first, False))
        self.assertEqual(self.store.snapshot(self.kra, name="Done"), (doc, first, False))
        self.assertEqual([v["name"] for v in self.store.versions(doc)], ["Done"])

    def test_meaningless_xml_differences_make_no_version(self):
        def save(flags, selected="", annotation="", opacity="255"):
            self.write(extra={"maindoc.xml": (
                f'<DOC><layer name="a" opacity="{opacity}" channellockflags="{flags}"{selected}/>'
                f'{annotation}</DOC>').encode()})
            return self.store.snapshot(self.kra)[2]
        own = f'\n<annotations>\n <annotation type="{store.ID_ANNOTATION}" description="x"/>\n</annotations>\n'
        self.assertTrue(save(""))
        self.assertFalse(save("1111", ' selected="true"', own))
        self.assertTrue(save("1101"))               # a real channel lock
        self.assertTrue(save("1101", opacity="90"))
        self.assertTrue(save("1101", annotation=own.replace(store.ID_ANNOTATION, "exif")))

    def reads(self):
        """Record which entries of the file a snapshot reads."""
        names, real = [], zipfile.ZipFile.read

        def read(archive, entry, *args):
            names.append(getattr(entry, "filename", entry))
            return real(archive, entry, *args)
        patcher = mock.patch.object(zipfile.ZipFile, "read", read)
        patcher.start()
        self.addCleanup(patcher.stop)
        return names

    def test_unchanged_save_reads_no_layers_and_writes_nothing(self):
        self.write(info=b"1")
        self.store.snapshot(self.kra)
        names, changes = self.reads(), self.store.db.total_changes
        self.write(info=b"2")
        self.assertFalse(self.store.snapshot(self.kra)[2])
        self.assertEqual(sorted(names), ["documentinfo.xml", "maindoc.xml", "preview.png"])
        self.assertEqual(self.store.db.total_changes, changes)

    def test_only_changed_layers_are_read(self):
        self.write()
        self.store.snapshot(self.kra)
        names = self.reads()
        self.layers[1][0, 0] = rnd.randbytes(1500)
        self.write()
        _doc, version, created = self.store.snapshot(self.kra)
        self.assertTrue(created)
        self.assertIn("art/layers/layer1", names)
        self.assertNotIn("art/layers/layer0", names)
        self.assertLayers(self.restored(version), self.layers)

    def test_reordered_tiles_are_read_once_then_remembered(self):
        self.write()
        self.store.snapshot(self.kra)
        self.write(shuffle=True)
        whole = self.kra.read_bytes()
        self.assertFalse(self.store.snapshot(self.kra)[2])
        names = self.reads()
        self.kra.write_bytes(whole)   # saved again, byte for byte
        self.assertFalse(self.store.snapshot(self.kra)[2])
        self.assertNotIn("art/layers/layer0", names)

    def test_deleted_versions_are_never_reused(self):
        self.write()
        self.store.snapshot(self.kra)
        self.layers[0] = make_layer()
        self.write()
        doc, second, _ = self.store.snapshot(self.kra)
        stale = self.store.db.execute("SELECT * FROM stamps").fetchall()
        self.store.delete([second])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM stamps").fetchone()[0], 0)
        # An older plugin deletes versions without clearing what was remembered.
        self.store.db.executemany(
            "INSERT INTO stamps VALUES(?, ?, ?)", [tuple(row) for row in stale])
        _doc, third, created = self.store.snapshot(self.kra)
        self.assertTrue(created)
        self.assertLayers(self.restored(third), self.layers)

    def test_large_files_are_read_in_several_short_holds(self):
        opened, real = [], zipfile.ZipFile.__init__

        def init(archive, *args, **kwargs):
            opened.append(args)
            real(archive, *args, **kwargs)
        self.write()
        with mock.patch.object(store, "READ_BATCH", 50_000), \
                mock.patch.object(zipfile.ZipFile, "__init__", init):
            _doc, version, _ = self.store.snapshot(self.kra)
        self.assertGreater(len(opened), 3)
        self.assertLayers(self.restored(version), self.layers)

    def test_history_from_the_first_release_is_upgraded_in_place(self):
        self.write()
        doc, first, _ = self.store.snapshot(self.kra)
        self.store.db.execute("DROP TABLE stamps")   # what the first release left behind
        self.store.close()
        self.store = store.HistoryStore(self.store.path)
        self.assertEqual(self.store.snapshot(self.kra), (doc, first, False))
        self.layers[0][0, 0] = b"new"
        self.write()
        _doc, second, created = self.store.snapshot(self.kra)
        self.assertTrue(created)
        self.assertLayers(self.restored(second), self.layers)
        self.assertEqual(self.store.db.execute("PRAGMA user_version").fetchone()[0], 1)

    def test_log_is_given_back_after_a_big_write(self):
        self.write()
        with mock.patch.object(store, "WAL_LIMIT", 10_000):
            self.store.snapshot(self.kra)
        self.assertLess(Path(f"{self.store.path}-wal").stat().st_size, 10_000)

    def test_second_name_does_not_replace_the_first(self):
        self.write()
        doc, *_ = self.store.snapshot(self.kra, name="A")
        self.store.snapshot(self.kra, name="B")
        self.assertEqual([v["name"] for v in self.store.versions(doc)], ["B", "A"])

    def test_history_follows_the_id_through_a_rename(self):
        doc_id = store.new_document_id()
        self.write(doc_id=doc_id)
        self.assertEqual(self.store.snapshot(self.kra)[0], doc_id)
        moved = self.dir / "renamed.kra"
        self.layers[0][0, 0] = b"new"
        self.write(moved, doc_id=doc_id)
        self.assertEqual(self.store.snapshot(moved)[0], doc_id)
        self.assertEqual(len(self.store.versions(doc_id)), 2)

    def test_files_without_an_id_are_matched_by_path(self):
        self.write()
        doc, *_ = self.store.snapshot(self.kra)
        self.layers[0][0, 0] = b"new"
        self.write()
        self.assertEqual(self.store.snapshot(self.kra)[0], doc)
        other = self.dir / "other.kra"
        self.write(other)
        self.assertNotEqual(self.store.snapshot(other)[0], doc)

    def test_windows_paths_match_in_any_spelling(self):
        # Runs the Windows path rules on any computer.
        with mock.patch.object(store, "Path", PureWindowsPath), \
                mock.patch.object(store.os.path, "normcase", ntpath.normcase):
            self.assertEqual(store.path_key("C:/Art/Cat.kra"), store.path_key(r"c:\art\cat.KRA"))
            self.assertNotEqual(store.path_key("C:/Art/Cat.kra"), store.path_key("C:/Art/Dog.kra"))

    def test_delete_frees_space_and_keeps_shared_tiles(self):
        self.write()
        _doc, first, _ = self.store.snapshot(self.kra)
        self.layers[0] = make_layer()
        self.write()
        _doc, second, _ = self.store.snapshot(self.kra)
        other = self.dir / "other.kra"
        self.write(other)
        _doc, third, _ = self.store.snapshot(other)
        size = self.store.size_on_disk()
        self.store.delete([first])
        self.assertLess(self.store.size_on_disk(), size - 100_000)
        self.store.delete([second])
        self.assertLayers(self.restored(third), self.layers)
        self.store.delete([third])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM objects").fetchone()[0], 0)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM documents").fetchone()[0], 0)

    def test_thumbnail_replaces_the_preview(self):
        self.write(info=b"1")
        doc, first, _ = self.store.snapshot(self.kra, thumbnail=lambda png: b"small:" + png[:4])
        self.assertEqual(self.store.preview(first), b"small:png1")
        self.layers[0][0, 0] = b"changed"
        self.write(info=b"2")
        second = self.store.snapshot(self.kra, thumbnail=lambda png: 1 / 0)[1]   # a failing one
        self.assertEqual(self.store.preview(second), b"png2")
        self.layers[0][0, 0] = b"again"
        self.write(info=b"3")
        third = self.store.snapshot(self.kra, thumbnail=lambda png: None)[1]     # declines
        self.assertEqual(self.store.preview(third), b"png3")
        self.store.delete([first, second])
        self.assertEqual(self.store.preview(third), b"png3")
        self.assertEqual(self.store.document_size(doc), sum(
            len(row[0]) for row in self.store.db.execute("SELECT data FROM objects")))

    def test_new_history_files_use_large_pages(self):
        self.assertEqual(self.store.db.execute("PRAGMA page_size").fetchone()[0], store.PAGE_SIZE)
        self.assertEqual(self.store.db.execute("PRAGMA auto_vacuum").fetchone()[0], 2)
        self.assertEqual(self.store.db.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_document_size_counts_shared_data_once(self):
        def stored(doc):   # worked out the slow, obvious way
            ids = set()
            for manifest_id, preview_id in self.store.db.execute(
                    "SELECT manifest_id, preview_id FROM versions WHERE document_id = ?", (doc,)):
                ids.update((manifest_id, preview_id))
                for _name, kind, object_id in self.store._manifest(manifest_id):
                    ids.add(object_id)
                    if kind == store.TILES:
                        ids.update(t for _x, _y, t in self.store._tile_list(object_id)[1])
            return sum(len(self.store._get(i)) for i in ids if i is not None)
        self.write()
        doc, first, _ = self.store.snapshot(self.kra)
        whole = self.store.document_size(doc)
        self.assertEqual(whole, stored(doc))
        self.assertGreater(whole, 280_000)
        for _ in range(3):
            self.layers[0][64, 64] = rnd.randbytes(2000)
            self.write()
            self.store.snapshot(self.kra)
            self.assertEqual(self.store.document_size(doc), stored(doc))   # built on last time
        self.assertLess(self.store.document_size(doc), whole + 30_000)
        other = self.dir / "other.kra"
        self.write(other)
        other_doc = self.store.snapshot(other)[0]
        self.assertEqual(self.store.document_size(other_doc), stored(other_doc))
        self.store.delete([v["id"] for v in self.store.versions(doc)][:2])
        self.assertEqual(self.store.document_size(doc), stored(doc))        # after a deletion
        self.store.delete([v["id"] for v in self.store.versions(doc)])
        self.assertEqual(self.store.document_size(doc), 0)

    def test_unfamiliar_pixel_data_is_kept_byte_for_byte(self):
        good = layer_bytes({(0, 0): b"abc"})
        odd = {"art/layers/a": good + b"trailing", "art/layers/b": good[:-1],
               "art/layers/c": good.replace(b"LZF", b"NEW"),
               "art/layers/d": good.replace(b"VERSION 2", b"VERSION 3"),
               "art/layers/e": good.replace(b"DATA 1", b"DATA 2") + b"0,0,LZF,3\nxyz",
               "art/layers/empty": layer_bytes({})}
        self.write(extra=odd)
        entries = self.restored(self.store.snapshot(self.kra)[1])
        for name, data in odd.items():
            self.assertEqual(entries[name], data, name)

    def test_bad_files_leave_no_trace(self):
        self.write()
        whole = self.kra.read_bytes()
        self.kra.write_bytes(whole[:len(whole) // 2])
        with self.assertRaises(store.StoreError):
            self.store.snapshot(self.kra)
        self.kra.write_bytes(whole.replace(self.layers[1][0, 0], b"\0" * 2000))
        with self.assertRaises(store.StoreError):   # CRC mismatch midway through
            self.store.snapshot(self.kra)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM objects").fetchone()[0], 0)

    def test_file_rewritten_while_reading_is_rejected(self):
        self.write()
        original = self.store._put_entry

        def touch_then_put(data):
            with open(self.kra, "ab") as f:
                f.write(b"x")
            return original(data)
        self.store._put_entry = touch_then_put
        with self.assertRaises(store.FileChangedError):
            self.store.snapshot(self.kra)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM versions").fetchone()[0], 0)

    def test_damage_is_reported_and_leaves_no_file(self):
        self.write()
        _doc, version, _ = self.store.snapshot(self.kra)
        self.store.db.execute("UPDATE objects SET data = x'00' WHERE length(data) = 2000")
        target = self.dir / "out.kra"
        with self.assertRaises(store.StoreError):
            self.store.restore(version, target)
        self.assertFalse(target.exists())
        self.assertEqual(list(self.dir.glob("*.partial")), [])

    def test_restore_never_overwrites(self):
        self.write()
        _doc, version, _ = self.store.snapshot(self.kra)
        before = self.kra.read_bytes()
        with self.assertRaises(store.StoreError):
            self.store.restore(version, self.kra)
        self.assertEqual(self.kra.read_bytes(), before)

    def test_thinning_keeps_named_recent_and_one_per_period(self):
        self.write()
        doc, *_ = self.store.snapshot(self.kra)
        noon = time.mktime((2026, 6, 17, 12, 0, 0, 0, 0, -1))
        self.store.db.execute("DELETE FROM versions")
        rows = [(100, ""), (99.9, ""), (99.8, "keep me"), (5, ""), (4.99, ""), (0.5, ""), (0.4, ""), (0, "")]
        ids = [self.store.db.execute(
            "INSERT INTO versions(document_id, created, name, file_name, manifest_id, fingerprint,"
            " added_bytes) VALUES(?,?,?,'a',0,x'',0)", (doc, noon - d * 86400, n)).lastrowid
            for d, n in rows]
        self.assertEqual(sorted(self.store.thinning_candidates(doc, now=noon)), [ids[0], ids[3]])

    def test_two_connections_can_write_at_once(self):
        errors = []

        def work(n):
            try:
                path = self.dir / f"t{n}.kra"
                with zipfile.ZipFile(path, "w") as z:
                    z.writestr("mimetype", "application/x-krita")
                    z.writestr("maindoc.xml", f"<DOC n='{n}'/>")
                    z.writestr("art/layers/layer0", layer_bytes(self.layers[0]))
                with store.HistoryStore(self.store.path) as mine:
                    for _ in range(5):
                        _doc, version, _ = mine.snapshot(path)
                        mine.delete([version])
                    mine.snapshot(path)
            except Exception as error:
                errors.append(error)
        threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        versions = self.store.db.execute("SELECT id FROM versions").fetchall()
        self.assertEqual(len(versions), 4)
        for (version,) in versions:
            self.assertEqual(store.parse_tiles(self.restored(version)["art/layers/layer0"])[1],
                             store.parse_tiles(layer_bytes(self.layers[0]))[1])

    def test_newer_database_is_refused(self):
        path = self.dir / "future.db"
        db = sqlite3.connect(path)
        db.execute("PRAGMA user_version = 99")
        db.close()
        with self.assertRaises(store.StoreError):
            store.HistoryStore(path)


if __name__ == "__main__":
    unittest.main()

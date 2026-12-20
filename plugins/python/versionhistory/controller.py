# SPDX-License-Identifier: GPL-3.0-or-later
"""Connects Krita to the store: snapshots on save, and one background thread
that does all writing so that saving never waits for the history."""

import os
import queue
import shutil
import tempfile
import threading
import time
import traceback
from pathlib import Path

try:
    from PyQt6.QtCore import (
        QBuffer, QByteArray, QIODevice, QObject, QStandardPaths, Qt, pyqtSignal)
    from PyQt6.QtGui import QImage, QPainter
except ImportError:
    from PyQt5.QtCore import (
        QBuffer, QByteArray, QIODevice, QObject, QStandardPaths, Qt, pyqtSignal)
    from PyQt5.QtGui import QImage, QPainter
from krita import Krita

from .store import (
    ID_ANNOTATION, HistoryStore, StoreError, new_document_id, path_key, valid_document_id)

KRITA_SUFFIXES = {".kra", ".krz"}
READ_ATTEMPTS = 4
THUMBNAIL_SIZE = 128  # the version list shows 64 points, doubled on sharp displays


def history_path():
    app = Krita.instance()
    if hasattr(app, "getAppDataLocation"):
        base = app.getAppDataLocation()
    else:
        base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppDataLocation)
    return Path(base) / "version-history" / "history.db"


def make_thumbnail(preview):
    """Shrink Krita's 256-pixel preview to a small JPEG for the version list.

    A detailed painting's preview is close to 100 KB, which would be most of
    what a small touch-up adds to the history; this is a few KB. Runs on the
    background thread, so it only uses QImage.
    """
    image = QImage.fromData(preview)
    if image.isNull():
        return None
    image = image.scaled(THUMBNAIL_SIZE, THUMBNAIL_SIZE, Qt.AspectRatioMode.KeepAspectRatio,
                         Qt.TransformationMode.SmoothTransformation)
    flat = QImage(image.size(), QImage.Format.Format_RGB32)  # JPEG has no transparency
    flat.fill(Qt.GlobalColor.white)
    painter = QPainter(flat)
    painter.drawImage(0, 0, image)
    painter.end()
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    return bytes(data) if flat.save(buffer, "JPG", 85) else None


class Controller(QObject):
    changed = pyqtSignal()            # the list of versions changed
    message = pyqtSignal(str)         # progress or error text for the panel
    _finished = pyqtSignal(object, object, object)  # job, result, error

    def __init__(self):
        super().__init__()
        self.path = history_path()
        self.store = HistoryStore(self.path)  # for reading on the main thread
        self._jobs = queue.Queue()
        self._sizes = {}       # document id -> bytes its versions use (may be out of date)
        self._sized = set()    # documents whose size is up to date or being worked out
        self._finished.connect(self._on_finished, Qt.ConnectionType.QueuedConnection)
        self._thread = threading.Thread(target=self._work, name="version-history", daemon=True)
        self._thread.start()
        self._notifier = Krita.instance().notifier()
        self._notifier.setActive(True)
        self._notifier.imageSaved.connect(self._on_saved)
        self._notifier.applicationClosing.connect(self.shut_down)

    # -- background thread -----------------------------------------------

    def _work(self):
        store = None
        while True:
            job = self._jobs.get()
            if job is None:
                break
            task = job[0]
            try:
                store = store or HistoryStore(self.path)
                result, error = task(store), None
            except Exception as problem:  # reported to the user in _on_finished
                result, error = None, problem
                if not isinstance(problem, StoreError):
                    traceback.print_exc()
            try:
                self._finished.emit(job, result, error)
            except RuntimeError:  # Krita is closing and this object is gone
                break
        if store:
            store.close()

    def _run(self, task, callback=None, quiet=False):
        """Queue work for the background thread. A quiet job changes nothing
        that is stored, and leaves the panel's message alone."""
        self._jobs.put((task, callback, quiet))

    def _on_finished(self, job, result, error):
        _task, callback, quiet = job
        if not quiet:
            self.message.emit(f"Version history problem: {error}" if error else "")
            self._sized.clear()  # sizes are worked out again when next asked for
        if callback and not error:
            callback(result)
        self.changed.emit()

    def history_size(self, document_id):
        """Bytes used by all versions of a document, or None if not known yet.
        Worked out in the background; `changed` is sent when it is ready."""
        if document_id not in self._sized:
            self._sized.add(document_id)
            self._run(lambda store: store.document_size(document_id),
                      lambda size: self._sizes.__setitem__(document_id, size), quiet=True)
        return self._sizes.get(document_id)

    def shut_down(self):
        """Finish pending work, so a save right before quitting is recorded."""
        if self._thread.is_alive():
            self._jobs.put(None)
            self._thread.join(60)

    # -- documents -------------------------------------------------------

    def document_id(self, document):
        """The painting's permanent ID. It is created on first use and kept in
        the .kra file, so the history survives renaming and moving the file."""
        current = bytes(document.annotation(ID_ANNOTATION)).decode("ascii", "replace")
        if valid_document_id(current):
            return current
        path = document.fileName()
        found = (path and self.store.document_for_path(path)) or new_document_id()
        document.setAnnotation(ID_ANNOTATION, "Version History ID", QByteArray(found.encode()))
        return found

    @staticmethod
    def _open_document(path):
        wanted = path_key(os.path.realpath(path))
        for document in Krita.instance().documents():
            name = document.fileName()
            if name and path_key(os.path.realpath(name)) == wanted:
                return document
        return None

    def _on_saved(self, path):
        # Krita also sends this for exports; those don't match an open document.
        document = self._open_document(path)
        if document and Path(path).suffix.lower() in KRITA_SUFFIXES:
            self._snapshot_file(Path(path), self.document_id(document))

    # -- actions ---------------------------------------------------------

    def _snapshot_file(self, path, document_id, name="", callback=None):
        """Record a painting's own file."""
        def task(store):
            for attempt in range(READ_ATTEMPTS):
                try:
                    return store.snapshot(path, name, document_id, thumbnail=make_thumbnail)
                except (StoreError, OSError):
                    # Most likely Krita is already saving the file again.
                    if attempt == READ_ATTEMPTS - 1:
                        raise
                    time.sleep(0.5)
        self.message.emit("Saving version…")
        self._run(task, callback)

    def save_version(self, document, name, callback=None):
        """Record the painting as it is now, without saving over its file."""
        document_id = self.document_id(document)
        path = document.fileName()
        if (path and not document.modified() and os.path.exists(path)
                and Path(path).suffix.lower() in KRITA_SUFFIXES):
            self._snapshot_file(Path(path), document_id, name, callback)
            return
        folder = tempfile.mkdtemp(prefix="krita-version-")
        temporary = Path(folder) / "version.kra"
        document.waitForDone()
        copy = document.clone()
        try:
            copy.setBatchmode(True)
            saved = copy.saveAs(str(temporary)) and temporary.exists()
        finally:
            copy.close()
        if not saved:
            shutil.rmtree(folder, ignore_errors=True)
            self.message.emit("Krita couldn't prepare this version.")
            return
        shown = Path(path) if path else Path("Unsaved painting")

        def task(store):
            try:
                return store.snapshot(temporary, name, document_id, shown, make_thumbnail)
            finally:
                shutil.rmtree(folder, ignore_errors=True)
        self.message.emit("Saving version…")
        self._run(task, callback)

    def open_version(self, version, window):
        """Open a version as a new, unsaved painting."""
        folder = tempfile.mkdtemp(prefix="krita-version-")
        target = Path(folder) / "version.kra"

        def task(store):
            try:
                return store.restore(version["id"], target)
            except BaseException:
                shutil.rmtree(folder, ignore_errors=True)
                raise

        def show(_result):
            try:
                document = Krita.instance().openDocument(str(target))
                if document is None:
                    self.message.emit("Krita couldn't open this version.")
                    return
                # Without a path, Save asks for a location instead of writing
                # to the temporary file or over the current painting.
                document.setFileName("")
                window.addView(document)
            finally:
                shutil.rmtree(folder, ignore_errors=True)

        self.message.emit("Opening version…")
        self._run(task, show)

    def rename(self, version_id, name):
        self._run(lambda store: store.rename(version_id, name))

    def delete(self, version_ids):
        self.message.emit("Deleting…")
        self._run(lambda store: store.delete(version_ids))


_controller = None


def controller():
    global _controller
    if _controller is None:
        _controller = Controller()
    return _controller

# SPDX-License-Identifier: GPL-3.0-or-later
"""The Version History panel."""

import os
import time
from datetime import datetime

try:
    from PyQt6.QtCore import QSize, Qt, QTimer
    from PyQt6.QtGui import QIcon, QPixmap
    from PyQt6.QtWidgets import (
        QAbstractItemView, QHBoxLayout, QInputDialog, QLabel, QListWidget, QListWidgetItem,
        QMessageBox, QPushButton, QVBoxLayout, QWidget)
except ImportError:
    from PyQt5.QtCore import QSize, Qt, QTimer
    from PyQt5.QtGui import QIcon, QPixmap
    from PyQt5.QtWidgets import (
        QAbstractItemView, QHBoxLayout, QInputDialog, QLabel, QListWidget, QListWidgetItem,
        QMessageBox, QPushButton, QVBoxLayout, QWidget)
from krita import DockWidget, Krita

from .controller import controller
from .store import StoreError

TITLE = "Version History"
ROLE = Qt.ItemDataRole.UserRole
ICON_SIZE = 64
ICON_CACHE = 400     # thumbnails kept in memory
ICON_SLICE = 0.008   # seconds spent loading thumbnails before letting Krita draw


def format_size(size):
    for unit in ("bytes", "KB", "MB"):
        if size < 1000:
            return f"{size:.0f} {unit}"
        size /= 1000
    return f"{size:.1f} GB"


def format_sizes(values):
    """Format sizes in one shared unit, rounded first so that they visibly add
    up. Returns the text for each value, then for their sum."""
    total = sum(values)
    for unit, scale, digits in (("bytes", 1, 0), ("KB", 1e3, 0), ("MB", 1e6, 1), ("GB", 1e9, 2)):
        if total < scale * 1000:
            break
    while digits < 3 and any(value and not round(value / scale, digits) for value in values):
        digits += 1  # keep a small amount from showing as zero
    rounded = [round(value / scale, digits) for value in values]
    return [f"{number:.{digits}f} {unit}" for number in rounded + [sum(rounded)]]


def format_date(timestamp):
    when = datetime.fromtimestamp(timestamp)
    days = (datetime.now().date() - when.date()).days
    day = {0: "Today", 1: "Yesterday"}.get(days) or f"{when.day} {when:%b %Y}"
    return f"{day}, {when:%H:%M}"


class VersionHistoryDocker(DockWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(TITLE)
        self.controller = controller()
        self._icons = {}     # version id -> thumbnail
        self._waiting = {}   # version id -> list item still without its thumbnail
        self._stale = True   # the list needs rebuilding once the panel is visible
        blank = QPixmap(ICON_SIZE, ICON_SIZE)
        blank.fill(Qt.GlobalColor.transparent)
        self._blank = QIcon(blank)
        self._loader = QTimer(self)
        self._loader.timeout.connect(self.load_icons)

        self.save_button = QPushButton("Save Version…")
        self.save_button.setToolTip(
            "Keep the painting as it is now. Your file isn't saved or changed.")
        self.list = QListWidget()
        self.list.setIconSize(QSize(ICON_SIZE, ICON_SIZE))
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        # Long names wrap inside the panel; the list never scrolls sideways.
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.list.setWordWrap(True)
        self.open_button = QPushButton("Open")
        self.open_button.setToolTip("Open this version as a new painting")
        self.rename_button = QPushButton("Rename…")
        self.delete_button = QPushButton("Delete…")
        self.clean_button = QPushButton("Clean Up…")
        self.clean_button.setToolTip("Remove older unnamed versions to free space")
        self.status = QLabel()
        self.status.setWordWrap(True)

        body = QWidget()
        layout = QVBoxLayout(body)
        layout.addWidget(self.save_button)
        layout.addWidget(self.list, 1)
        for pair in ((self.open_button, self.rename_button),
                     (self.delete_button, self.clean_button)):
            row = QHBoxLayout()
            for button in pair:
                row.addWidget(button)
            layout.addLayout(row)
        layout.addWidget(self.status)
        self.setWidget(body)

        self.save_button.clicked.connect(self.save_version)
        self.open_button.clicked.connect(self.open_version)
        self.list.itemDoubleClicked.connect(lambda _item: self.open_version())
        self.rename_button.clicked.connect(self.rename_version)
        self.delete_button.clicked.connect(self.delete_versions)
        self.clean_button.clicked.connect(self.clean_up)
        self.list.itemSelectionChanged.connect(self.update_buttons)
        self.controller.changed.connect(self.refresh)
        self.controller.message.connect(self.show_message)
        self.visibilityChanged.connect(self.on_visibility)
        self._problem = ""
        self.refresh()

    # -- display ---------------------------------------------------------

    def canvasChanged(self, canvas):
        self._problem = ""
        self.refresh()

    def document(self):
        """The painting shown in this panel's own window."""
        canvas = self.canvas()
        view = canvas.view() if canvas else None
        return view.document() if view else None

    def show_message(self, text):
        self._problem = text
        self.update_status()

    def selected(self):
        return [item.data(ROLE) for item in self.list.selectedItems()]

    def on_visibility(self, visible):
        if visible and self._stale:
            self.refresh()

    def refresh(self):
        if not self.isVisible():
            self._stale = True  # a hidden panel costs nothing; it catches up when shown
            return
        self._stale = False
        document = self.document()
        versions = []
        if document:
            try:
                versions = self.controller.store.versions(self.controller.document_id(document))
            except (StoreError, OSError) as error:
                self._problem = str(error)
        chosen = {version["id"] for version in self.selected()}
        position = self.list.verticalScrollBar().value()
        self.list.blockSignals(True)
        self._waiting = {}
        self.list.clear()
        for version in versions:
            date = format_date(version["created"])
            details = f"{version['file_name']}  ·  +{format_size(version['added_bytes'])}"
            lines = [version["name"], date] if version["name"] else [date]
            icon = self._icons.get(version["id"])
            item = QListWidgetItem(icon or self._blank, "\n".join(lines + [details]))
            if icon is None:
                self._waiting[version["id"]] = item
            item.setData(ROLE, version)
            if version["name"]:
                font = item.font()
                font.setBold(True)
                item.setFont(font)
            self.list.addItem(item)
            item.setSelected(version["id"] in chosen)
        self.list.blockSignals(False)
        self.list.verticalScrollBar().setValue(position)
        if len(self._icons) > ICON_CACHE:
            shown = {version["id"] for version in versions}
            self._icons = {key: icon for key, icon in self._icons.items() if key in shown}
        if self._waiting:
            self._loader.start(0)
        self.save_button.setEnabled(document is not None)
        self.clean_button.setEnabled(len(versions) > 1)
        self.update_buttons()
        self.update_status()

    def load_icons(self):
        """Fill in thumbnails a few at a time, newest first, so that a long
        history never makes Krita stutter."""
        deadline = time.monotonic() + ICON_SLICE
        while self._waiting and time.monotonic() < deadline:
            version_id = next(iter(self._waiting))
            item = self._waiting.pop(version_id)
            icon = self._icons[version_id] = self.make_icon(version_id)
            item.setIcon(icon)
        if not self._waiting:
            self._loader.stop()

    def make_icon(self, version_id):
        pixmap = QPixmap()
        try:
            pixmap.loadFromData(self.controller.store.preview(version_id) or b"")
        except Exception:  # the version can still be listed without a picture
            return self._blank
        side = round(ICON_SIZE * self.devicePixelRatioF())
        if max(pixmap.width(), pixmap.height()) > side:
            # Krita's previews are 256 pixels; keeping them whole costs 4-16x the memory.
            pixmap = pixmap.scaled(side, side, Qt.AspectRatioMode.KeepAspectRatio,
                                   Qt.TransformationMode.SmoothTransformation)
        return QIcon(pixmap) if not pixmap.isNull() else self._blank

    def update_buttons(self):
        count = len(self.list.selectedItems())
        self.open_button.setEnabled(count == 1)
        self.rename_button.setEnabled(count == 1)
        self.delete_button.setEnabled(count > 0)

    def update_status(self):
        if self._problem:
            self.status.setText(self._problem)
        elif self.document() is None:
            self.status.setText("Open a painting to see its versions.")
        elif self.list.count() == 0:
            self.status.setText("No versions yet. One is added each time you save.")
        else:
            document = self.document()
            count = self.list.count()
            used = self.controller.history_size(self.controller.document_id(document))
            try:
                painting = os.path.getsize(document.fileName())
            except OSError:
                painting = None  # not saved to a file yet
            versions, file, combined = format_sizes([used or 0, painting or 0])
            everything = format_size(self.controller.store.size_on_disk())
            self.status.setText(
                f"{f'All {count} versions' if count != 1 else '1 version'}: "
                f"{versions if used is not None else '…'}\n"
                f"Painting (.kra): {file if painting is not None else 'not saved yet'}\n"
                f"Combined: {combined if used is not None else '…'}")
            self.status.setToolTip(
                "The painting's file and its versions are stored separately, so together "
                "they take the combined amount. Versions are kept in Krita's data folder.\n\n"
                f"The versions of all your paintings take {everything} on this computer.")

    # -- actions ---------------------------------------------------------

    def save_version(self):
        document = self.document()
        if document is None:
            return
        name, accepted = QInputDialog.getText(
            self, TITLE, "Name for this version (optional):")
        if accepted:
            self.controller.save_version(document, name.strip())

    def open_version(self):
        chosen = self.selected()
        view = self.canvas().view() if self.canvas() else None
        if len(chosen) == 1 and view:
            self.controller.open_version(chosen[0], view.window())

    def rename_version(self):
        chosen = self.selected()
        if len(chosen) != 1:
            return
        name, accepted = QInputDialog.getText(
            self, TITLE, "Name for this version:", text=chosen[0]["name"])
        if accepted:
            self.controller.rename(chosen[0]["id"], name.strip())

    def confirm_delete(self, ids, text):
        buttons = QMessageBox.StandardButton
        answer = QMessageBox.question(
            self, TITLE, text + "\n\nThis can't be undone. Your painting isn't affected.",
            buttons.Yes | buttons.Cancel, buttons.Cancel)
        if answer == buttons.Yes:
            self.controller.delete(ids)

    def delete_versions(self):
        ids = [version["id"] for version in self.selected()]
        if ids:
            what = "this version" if len(ids) == 1 else f"these {len(ids)} versions"
            self.confirm_delete(ids, f"Delete {what}?")

    def clean_up(self):
        document = self.document()
        if document is None:
            return
        ids = self.controller.store.thinning_candidates(self.controller.document_id(document))
        if not ids:
            QMessageBox.information(
                self, TITLE, "Nothing to clean up. Named versions, versions from the last "
                "24 hours, and one version per day or week are always kept.")
            return
        what = "1 older unnamed version" if len(ids) == 1 else f"{len(ids)} older unnamed versions"
        self.confirm_delete(
            ids, f"Delete {what} of this painting?\n\nThis keeps all named versions, everything "
            "from the last 24 hours, one per day for 30 days, and one per week before that.")


def register():
    from krita import DockWidgetFactory, DockWidgetFactoryBase
    controller()  # start recording saves even if the panel stays hidden
    Krita.instance().addDockWidgetFactory(DockWidgetFactory(
        "versionhistory", DockWidgetFactoryBase.DockPosition.DockRight, VersionHistoryDocker))

"""Files between this PC and an iPad: a button to choose them, a place to drop them, and how far each one is."""
from __future__ import annotations

from pathlib import Path
from typing import Dict, List

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QProgressBar, QVBoxLayout, QWidget

from airbridge.app import theme
from airbridge.app.widgets import Button, ElidedLabel, Group, IconButton, Label
from airbridge.model import DeviceView, Transfer
from airbridge.text import tr

ROWS = 5                                     # the newest; the others are only counted


def size_text(size: int) -> str:
    for unit, step in (("GB", 1 << 30), ("MB", 1 << 20)):
        if size >= step:
            return f"{size / step:.1f} {unit}"
    return f"{(size + 1023) // 1024} KB"


def state_text(transfer: Transfer) -> str:
    if transfer.state == "waiting":
        return tr("Waiting")
    if transfer.state == "running":
        return tr("{done} of {size}", done=size_text(transfer.done), size=size_text(transfer.size))
    if transfer.state == "done":
        return tr("Sent") if transfer.out else tr("Saved in Downloads")
    return transfer.detail


def dropped(data) -> List[str]:
    """The files in something that is dragged; [] if it holds anything else."""
    urls = data.urls() if data is not None and data.hasUrls() else []
    paths = [url.toLocalFile() for url in urls if url.isLocalFile()]
    return paths if paths and len(paths) == len(urls) else []


class _Line(QWidget):
    cancelled, opened = Signal(int), Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.transfer = None
        line = QHBoxLayout(self)
        line.setContentsMargins(0, 5, 0, 5)
        line.setSpacing(12)
        texts = QVBoxLayout()
        texts.setSpacing(2)
        self.name = ElidedLabel("")
        self.state = ElidedLabel("", "secondary", points=theme.SMALL)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(4)
        self.bar.setRange(0, 1000)
        for part in (self.name, self.bar, self.state):
            texts.addWidget(part)
        line.addLayout(texts, 1)
        self.stop = IconButton(theme.G_CLOSE, tr("Cancel"), on_click=lambda: self.cancelled.emit(self.transfer.number))
        self.show_it = Button(tr("Show"), on_click=lambda: self.opened.emit(self.transfer.path))
        line.addWidget(self.stop)
        line.addWidget(self.show_it)

    def set(self, transfer: Transfer) -> None:
        if transfer == self.transfer:
            return
        self.transfer = transfer
        moving = transfer.state in ("waiting", "running")
        self.name.setText(transfer.name)
        self.state.setText(state_text(transfer))
        self.bar.setValue(round(1000 * transfer.done / transfer.size) if transfer.size else 0)
        self.bar.setAccessibleName(transfer.name)
        self.bar.setVisible(transfer.state == "running")
        self.stop.setVisible(moving)
        self.show_it.setVisible(transfer.state == "done" and not transfer.out and bool(transfer.path))


class FilesPanel(Group):
    """Shown for an iPad once files are allowed in either direction."""
    chosen = Signal(list)
    cancelled = Signal(int)
    cleared = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        head = QWidget()
        line = QHBoxLayout(head)
        line.setContentsMargins(0, 5, 0, 5)
        line.setSpacing(12)
        self.hint = Label("", "secondary", wrap=True)
        self.clear = Button(tr("Clear list"), on_click=self.cleared.emit)
        self.choose = Button(tr("Send files…"), on_click=self._choose)
        line.addWidget(self.hint, 1)
        line.addWidget(self.clear)
        line.addWidget(self.choose)
        self.body.addWidget(head)
        self._lines: Dict[int, _Line] = {}
        self.more = Label("", "secondary", points=theme.SMALL)
        self.body.addWidget(self.more)
        self.more.hide()

    def set_view(self, view: DeviceView) -> None:
        device, transfers = view.device, view.transfers
        ready = device.share_out and view.can_share
        self.hint.setText(
            tr("Drop files here to send them to this iPad.") if ready else
            tr("Update the AirBridge app on the iPad to share the clipboard and files.")
            if view.route and not view.can_share else
            tr("Open AirBridge on the iPad to send files.") if device.share_out else
            tr("Files from this iPad are saved in Downloads."))
        self.choose.setVisible(device.share_out)
        self.choose.setEnabled(ready)
        self.clear.setVisible(any(t.state not in ("waiting", "running") for t in transfers))
        moving = [t for t in transfers if t.state in ("waiting", "running")]
        over = [t for t in transfers if t.state not in ("waiting", "running")]
        shown = moving[:ROWS]
        shown += over[::-1][:ROWS - len(shown)]
        for number in set(self._lines) - {t.number for t in shown}:
            self._lines.pop(number).deleteLater()
        for transfer in shown:
            row = self._lines.get(transfer.number)
            if row is None:
                row = self._lines[transfer.number] = _Line()
                row.cancelled.connect(self.cancelled)
                row.opened.connect(self._open)
                self.body.insertWidget(self.body.count() - 1, row)
            row.set(transfer)
        left = len(transfers) - len(shown)
        self.more.setText(tr("{count} more", count=left) if left else "")
        self.more.setVisible(bool(left))

    def _choose(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self.window(), tr("Send files…"))
        if paths:
            self.chosen.emit(paths)

    @staticmethod
    def _open(path: str) -> None:
        """Its folder, never the file itself."""
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))

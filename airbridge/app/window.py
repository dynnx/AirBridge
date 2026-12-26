"""The AirBridge window: tabs, the device list, the desk and the panel of the selected device.

The window only shows what the manager reports (`views()`) and passes on what the person chooses.
The manager calls from any thread; `notify` turns any number of such calls into one refresh on the
UI thread, and a refresh only changes what is different, so focus and open menus stay where they are.
"""
from __future__ import annotations

import logging
import threading
from typing import Dict, List, Optional

from PySide6.QtCore import QObject, QRectF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (QButtonGroup, QFrame, QHBoxLayout, QSizePolicy, QStackedWidget, QVBoxLayout,
                               QWidget)

from airbridge import model
from airbridge.app import theme
from airbridge.app.desk import Desk, Screen, place
from airbridge.app.devices import SAFARI, DeviceList, DevicePanel, EmptyState, SafariCard
from airbridge.app.widgets import (Button, Label, Notice, ScrollPage, _Pressable, draw_focus, keyboard_focus,
                                   painter)
from airbridge.displays import Monitor, list_monitors
from airbridge.text import tr

log = logging.getLogger("airbridge")

RELEASES = "https://github.com/dynnx/AirBridge/releases"
REFRESH_MS = 50                          # changes within this time become one refresh
MESSAGE_MS = 8000
PAGES = ("screens", "check", "settings")


class _Bridge(QObject):
    """Carries calls from the manager's threads to the UI thread."""

    changed = Signal()
    message = Signal(str)


class _Tab(_Pressable):
    def __init__(self, text: str, parent=None) -> None:
        super().__init__(parent)
        self.setText(text)
        self.setCheckable(True)
        self.setFont(theme.font(theme.BODY))
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Expanding)
        self.setFixedWidth(self.fontMetrics().horizontalAdvance(text) + 24)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = painter(self)
        rect = QRectF(self.rect())
        lit = self.isChecked() or self.underMouse()
        p.setFont(self.font())
        p.setPen(QColor(theme.TEXT if lit else theme.TEXT_2))
        p.drawText(rect, int(Qt.AlignCenter), self.text())
        if self.isChecked():
            p.fillRect(QRectF(12, rect.height() - 2, rect.width() - 24, 2), QColor(theme.RING))
        if keyboard_focus(self):
            draw_focus(p, rect.adjusted(2, 5, -2, -6), 6)


class TabBar(QFrame):
    chosen = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("tabbar")
        self.setFixedHeight(42)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 0, 12, 0)
        layout.setSpacing(0)
        self._group = QButtonGroup(self)
        self.tabs: Dict[str, _Tab] = {}
        for name, text in zip(PAGES, (tr("Screens"), tr("Check my setup"), tr("Settings"))):
            tab = self.tabs[name] = _Tab(text)
            tab.clicked.connect(lambda _on=False, name=name: self.chosen.emit(name))
            self._group.addButton(tab)
            layout.addWidget(tab)
        layout.addStretch(1)
        self.load = Label("", "secondary", theme.SMALL)
        layout.addWidget(self.load)
        layout.addSpacing(6)
        self.pause = Button(tr("Pause"), "flat", theme.G_PAUSE)
        self.stop = Button(tr("Stop all"), "flat")
        for button in (self.pause, self.stop):
            button.setMaximumHeight(32)
            layout.addWidget(button, 0, Qt.AlignVCenter)
        self.show_page("screens")

    def show_page(self, name: str) -> None:
        self.tabs[name].setChecked(True)

    def set_activity(self, active: int, paused: bool, mbps: float) -> None:
        self.pause.setVisible(active > 0 or paused)
        self.pause.setText(tr("Continue") if paused else tr("Pause"))
        self.pause.set_icon(theme.G_PLAY if paused else theme.G_PAUSE)
        self.stop.setVisible(active > 0)
        sending = mbps >= 1 and not paused
        self.load.setText(tr("Sending {number} Mbit/s", number=round(mbps)) if sending else "")
        self._fit()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._fit()

    def _fit(self) -> None:
        """The number is the first thing to go in a narrow window."""
        self.load.setVisible(bool(self.load.text()) and self.width() > 840)


class ScreensPage(QWidget):
    """Device list, desk and the panel below it."""

    def __init__(self, manager, parent=None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.list = DeviceList()
        layout.addWidget(self.list)
        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)

        main = QWidget()
        column = QVBoxLayout(main)
        column.setContentsMargins(0, 16, 0, 0)
        column.setSpacing(0)
        top = QVBoxLayout()
        top.setContentsMargins(20, 0, 20, 0)
        top.setSpacing(10)
        self.desk = Desk()
        self.message = Notice()
        self.warning = Notice()
        top.addWidget(self.message)
        top.addWidget(self.desk)
        top.addWidget(self.warning)
        column.addLayout(top)
        self.scroll = ScrollPage(margin=20, spacing=12)
        self.panel = DevicePanel(manager)
        self.safari = SafariCard()
        self.scroll.body.addWidget(self.safari)
        self.scroll.body.addWidget(self.panel)
        column.addWidget(self.scroll, 1)
        self.empty = EmptyState()
        self.stack.addWidget(main)
        self.stack.addWidget(self.empty)
        self.panel.advanced_opened.connect(self._show_advanced)

    PANEL_SPACE = 402                        # what the panel needs without Advanced
    ADVANCED_SPACE = 206

    def resizeEvent(self, event) -> None:  # noqa: N802
        """The panel comes first; the desk grows with what is left."""
        super().resizeEvent(event)
        self._share_height()

    def _share_height(self) -> None:
        most = max(420, self.height() // 2)
        needed = self.PANEL_SPACE + (self.ADVANCED_SPACE if self.panel.advanced.isChecked() else 0)
        self.desk.setFixedHeight(max(190, min(most, self.height() - needed)))

    def _show_advanced(self, on: bool) -> None:
        self._share_height()
        if on:                               # once the layout knows the new height
            QTimer.singleShot(0, lambda: self.scroll.ensureWidgetVisible(self.panel.advanced_box, 0, 14))


class MainWindow(QWidget):
    hidden_to_tray = Signal()
    state_changed = Signal(str)              # idle | busy | streaming | error  (for the tray icon)

    def __init__(self, manager, app=None, parent=None) -> None:
        super().__init__(parent)
        self.manager = manager
        self.app = app if app is not None else manager.app
        self.state = "idle"
        self._selected = ""
        self._quitting = False
        self._monitors: List[Monitor] = []
        self._pages: Dict[str, QWidget] = {}
        self._pending = threading.Event()
        self._bridge = _Bridge(self)
        self._bridge.changed.connect(self._schedule, Qt.QueuedConnection)
        self._bridge.message.connect(self.show_message, Qt.QueuedConnection)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(REFRESH_MS)
        self._timer.timeout.connect(self.refresh)
        self._clock = QTimer(self)               # the running time and the numbers
        self._clock.setInterval(1000)
        self._clock.timeout.connect(self._tick)
        self._message_timer = QTimer(self)
        self._message_timer.setSingleShot(True)
        self._message_timer.setInterval(MESSAGE_MS)

        self.setWindowTitle("AirBridge")
        self.setWindowIcon(theme.make_icon())
        self.setMinimumSize(760, 560)
        self.resize(1000, 700)
        self._build()
        self._connect_manager()
        theme.changed.connect(self._theme_changed)
        QGuiApplication.instance().commitDataRequest.connect(lambda _session: self.prepare_quit())
        self.refresh()

    # ------------------------------------------------------------------ construction
    def _build(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.tabbar = TabBar()
        self.tabbar.chosen.connect(self.open_page)
        self.tabbar.pause.clicked.connect(
            lambda: self._call(lambda: self.manager.pause_all(not self.manager.paused)))
        self.tabbar.stop.clicked.connect(lambda: self._call(self.manager.stop_all))
        self.stack = QStackedWidget()
        layout.addWidget(self.tabbar)
        layout.addWidget(self.stack, 1)
        self.screens = ScreensPage(self.manager)
        self._pages["screens"] = self.screens
        self.stack.addWidget(self.screens)
        self.screens.list.chosen.connect(self.show_device)
        self.screens.list.add.connect(self.add_device)
        self.screens.empty.add.connect(self.add_device)
        self.screens.desk.selected.connect(self._desk_selected)
        self.screens.desk.moved.connect(self._screen_moved)
        panel = self.screens.panel
        panel.problem.connect(self.show_message)
        panel.fix.connect(self._fix)
        panel.pair.connect(self._pair_again)
        self._message_timer.timeout.connect(self.screens.message.clear)
        for index, name in enumerate(PAGES):
            QShortcut(QKeySequence(f"Ctrl+{index + 1}"), self,
                      activated=lambda name=name: self.open_page(name))
        QShortcut(QKeySequence("Ctrl+N"), self, activated=self.add_device)
        QShortcut(QKeySequence("Ctrl+W"), self, activated=self.close)

    def _connect_manager(self) -> None:
        """Listen to the manager, and keep whoever listened before (the tray, for example)."""
        for name, ours in (("on_change", self.notify), ("on_message", self._bridge.message.emit)):
            before = getattr(self.manager, name, None)

            def both(*args, before=before, ours=ours) -> None:
                ours(*args)
                if callable(before):
                    before(*args)

            setattr(self.manager, name, both)

    # ------------------------------------------------------------------ updates
    def notify(self) -> None:
        """Something changed.  May be called from any thread and as often as one likes."""
        if not self._pending.is_set():
            self._pending.set()
            try:
                self._bridge.changed.emit()
            except RuntimeError:                         # the window is gone: quitting
                pass

    def _schedule(self) -> None:
        if not self._timer.isActive():
            self._timer.start()

    def _tick(self) -> None:
        """Once a second while the window is open: numbers move on without a change."""
        self.refresh()

    def refresh(self) -> None:
        """Show what the manager reports now."""
        self._pending.clear()
        wanted = getattr(self.manager.app, "theme", theme.mode)
        if wanted != theme.mode:
            theme.apply(wanted)
        views = list(self.manager.views())
        self._set_state(views)
        active = sum(view.active for view in views)
        try:
            mbps, warning = self.manager.network_load()
        except Exception:  # noqa: BLE001
            mbps, warning = 0.0, ""
        paused = bool(self.manager.paused)
        self.tabbar.set_activity(active, paused, mbps if active else 0.0)
        info = self.manager.browser_info()
        nearby = len(self.manager.found())
        self._choose_selection(views, bool(info))

        page = self.screens
        page.list.set_content(views, self._selected, nearby, bool(info))
        page.stack.setCurrentIndex(0 if views or info else 1)
        page.list.setVisible(bool(views or info))
        page.empty.set_nearby(nearby)
        if warning:
            page.warning.show_message("warn", warning)
        else:
            page.warning.clear()
        self._read_monitors(views)
        view = next((view for view in views if view.id == self._selected), None)
        page.safari.set_info(info if self._selected == SAFARI else None)
        page.panel.setVisible(view is not None)
        if view is not None:
            page.panel.set_view(view)
        page.desk.set_selection(self._selected)
        page.desk.set_screens(self._screens(views, view))

    def _set_state(self, views: List[model.DeviceView]) -> None:
        states = {view.state for view in views}
        state = ("streaming" if states & {model.LIVE, model.PAUSED} else "busy" if model.CONNECTING in states
                 else "error" if model.ERROR in states else "idle")
        if state != self.state:
            self.state = state
            self.state_changed.emit(state)

    def _choose_selection(self, views: List[model.DeviceView], safari: bool) -> None:
        ids = [view.id for view in views] + ([SAFARI] if safari else [])
        if self._selected not in ids:
            first = next((view.id for view in views if view.active), None)
            self._selected = first or (ids[0] if ids else "")
            self.screens.scroll.verticalScrollBar().setValue(0)

    # ------------------------------------------------------------------ the desk
    def _read_monitors(self, views: List[model.DeviceView]) -> None:
        """The real monitors: everything Windows has, without the extra screens of devices."""
        extra = {view.screen.lower() for view in views if view.device.show == model.EXTEND and view.screen}
        try:
            monitors = list_monitors()
        except Exception:  # noqa: BLE001
            log.exception("could not list the monitors")
            monitors = []
        self._monitors = [monitor for monitor in monitors if monitor.device.lower() not in extra]
        self.screens.panel.set_monitors(
            [(f"{self._monitor_name(index)}, {monitor.width} × {monitor.height}", monitor.device)
             for index, monitor in enumerate(self._monitors)])

    def _monitor_name(self, index: int) -> str:
        return tr("This PC") if self._monitors[index].primary else tr("Monitor {number}", number=index + 1)

    def _screens(self, views: List[model.DeviceView], selected: Optional[model.DeviceView]) -> List[Screen]:
        screens = []
        known = [monitor.device for monitor in self._monitors]
        for index, monitor in enumerate(self._monitors):
            on = [view for view in views if view.active]
            mirrored = [view.device.name for view in on if view.device.show == model.MIRROR
                        and (view.device.monitor == monitor.device
                             or monitor.primary and view.device.monitor not in known)]
            lines = [tr("Also on {names}", names=", ".join(mirrored))] if mirrored else []
            if monitor.primary:
                lines += [tr("One window on {name}", name=view.device.name) for view in on
                          if view.device.show == model.WINDOW]
            screens.append(Screen(monitor.device, self._monitor_name(index),
                                  (monitor.x, monitor.y, monitor.width, monitor.height), "\n".join(lines)))
        for view in views:
            if view.rect and view.device.show == model.EXTEND:
                size = f"{view.rect[2]} × {view.rect[3]}"
                screens.append(Screen(view.id, view.device.name, tuple(view.rect), size, movable=True))
        if selected is not None and not selected.rect and selected.device.show == model.EXTEND and screens:
            screens.append(self._planned(selected, [screen.rect for screen in screens]))
        return screens

    @staticmethod
    def _planned(view: model.DeviceView, others: List[tuple]) -> Screen:
        """Where the extra screen of a device that is not connected will be."""
        device = view.device
        width, height = (device.width, device.height) if device.width and device.height else (1920, 1080)
        if device.position:
            x, y = place((*device.position, width, height), others)
        else:
            x, y = place((max(r[0] + r[2] for r in others), 0, width, height), others)
        text = tr("Connecting…") if view.state == model.CONNECTING else tr("Not connected")
        return Screen(view.id, device.name, (x, y, width, height), text, movable=True, connected=False)

    def _desk_selected(self, device_id: str) -> None:
        if device_id != self._selected and self.manager.view(device_id) is not None:
            self._selected = device_id
            self._schedule()

    def _screen_moved(self, device_id: str, x: int, y: int) -> None:
        self._call(lambda: self.manager.update(device_id, position=[x, y]))

    # ------------------------------------------------------------------ pages and actions
    def show_device(self, device_id: str) -> None:
        self.open_page("screens")
        if device_id != self._selected:
            self._selected = device_id
            self.screens.scroll.verticalScrollBar().setValue(0)
        self.refresh()

    def open_page(self, name: str) -> None:
        """"screens", "check" or "settings"."""
        if name not in PAGES:
            return
        if name not in self._pages:
            self._pages[name] = page = self._make_page(name)
            self.stack.addWidget(page)
        self.tabbar.show_page(name)
        self.stack.setCurrentWidget(self._pages[name])

    def _make_page(self, name: str) -> QWidget:
        try:
            from airbridge.app import pages
            return (pages.CheckPage if name == "check" else pages.SettingsPage)(self.manager)
        except Exception:  # noqa: BLE001  (a broken page must not take the window with it)
            log.exception("could not open the page %s", name)
            page = ScrollPage()
            page.body.addWidget(Label(tr("This page can't be shown."), "secondary"))
            return page

    def add_device(self) -> None:
        self._dialog("AddDeviceDialog")

    def _dialog(self, name: str, *args) -> None:
        try:
            from airbridge.app import dialogs
            dialog = getattr(dialogs, name)(self.manager, *args, self)
        except Exception:  # noqa: BLE001
            log.exception("could not open %s", name)
            self.show_message(tr("This can't be opened right now."))
            return
        dialog.exec()
        self.refresh()

    def _pair_again(self, device_id: str) -> None:
        from airbridge.app import dialogs
        view = self.manager.view(device_id)
        if view is not None:
            dialogs.pair_again(self.manager, view, self)
            self.refresh()

    def _ask_password(self, device_id: str) -> None:
        """A TV that was paired before now also wants its AirPlay password."""
        from airbridge.app import dialogs
        from airbridge.sender.pairing import store_password
        view = self.manager.view(device_id)
        if view is None:
            return
        dialog = dialogs.PasswordDialog(view.device.name, self)
        if dialog.exec():
            store_password(view.device.address or device_id.partition(":")[2], dialog.password())
            self.manager.connect(device_id)

    def _fix(self, device_id: str, kind: str) -> None:
        """The button in the error area."""
        if kind == model.ERR_PASSWORD:
            self._call(lambda: self._ask_password(device_id))
        elif kind == model.ERR_UNPAIRED:
            self._call(lambda: self._pair_again(device_id))
        elif kind == model.ERR_UPDATE:
            QDesktopServices.openUrl(QUrl(RELEASES))
        else:
            self.open_page("check")

    def _call(self, action) -> None:
        self.screens.panel.call(action)

    def show_message(self, text: str) -> None:
        """A sentence above the desk that goes away by itself."""
        if text:
            self.screens.message.show_message("info", text)
            self._message_timer.start()

    # ------------------------------------------------------------------ window
    def _theme_changed(self) -> None:
        theme.apply_chrome(self)
        for widget in self.findChildren(QWidget):
            widget.update()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        theme.apply_chrome(self)
        self.refresh()
        self._clock.start()

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._clock.stop()

    def prepare_quit(self) -> None:
        """From now on closing the window really closes it."""
        self._quitting = True
        self._clock.stop()

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._quitting:
            event.accept()
            return
        event.ignore()
        self.hide()
        self.hidden_to_tray.emit()

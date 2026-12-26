"""The icon next to the clock: every device at hand without opening the window."""
from __future__ import annotations

import time
from typing import Callable, Dict, List, Optional

from PySide6.QtCore import QObject
from PySide6.QtGui import QAction, QCursor, QGuiApplication
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from airbridge.app import theme
from airbridge.model import CONNECTING, ERROR, LIVE, OFFLINE, PAUSED, DeviceView
from airbridge.text import tr

QUIET_S = 600                    # the same notice is not repeated within this time
TOOLTIP_MAX = 120                # Windows cuts longer ones


def join_names(names: List[str]) -> str:
    if len(names) < 2:
        return "".join(names)
    return tr("{names} and {last}", names=", ".join(names[:-1]), last=names[-1])


def overall_state(views: List[DeviceView]) -> str:
    """One icon for all devices: idle | busy | streaming | error."""
    states = {view.state for view in views}
    if LIVE in states:
        return "streaming"
    if states & {CONNECTING, PAUSED}:
        return "busy"
    return "error" if ERROR in states else "idle"


def tooltip(views: List[DeviceView], paused: bool) -> str:
    def names(*states: str) -> List[str]:
        return [view.device.name for view in views if view.state in states]

    if paused and names(LIVE, PAUSED):
        text = tr("AirBridge: paused")
    elif names(LIVE):
        text = tr("AirBridge: live on {names}", names=join_names(names(LIVE)))
        if len(text) > TOOLTIP_MAX:
            text = tr("AirBridge: live on {count} devices", count=len(names(LIVE)))
    elif names(PAUSED):
        text = tr("AirBridge: paused")
    elif names(CONNECTING):
        text = tr("AirBridge: connecting to {names}", names=join_names(names(CONNECTING)))
    elif names(ERROR):
        text = tr("AirBridge: {names} stopped", names=join_names(names(ERROR)))
    else:
        text = "AirBridge"
    return text if len(text) <= TOOLTIP_MAX else text[:TOOLTIP_MAX - 1] + "…"


class Tray(QObject):
    def __init__(self, app: QApplication, window, manager, on_quit: Callable[[], None]) -> None:
        super().__init__(app)
        self.app, self.window, self.manager = app, window, manager
        self._on_quit = on_quit
        self._icons = {state: theme.make_icon(state) for state in ("idle", "busy", "streaming", "error")}
        self._state = ""
        self._told: Dict[str, float] = {}
        self._last_states: Dict[str, str] = {}
        self._on_click: Optional[Callable[[], None]] = None
        self._update_action: Optional[QAction] = None
        self.tray = QSystemTrayIcon(self._icons["idle"], self)
        self.menu = QMenu()
        self.menu.aboutToShow.connect(self.fill_menu)
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self._activated)
        self.tray.messageClicked.connect(self._message_clicked)
        self._pending_update = None
        self._show_update: Callable[[], None] = lambda: None
        window.hidden_to_tray.connect(self._hidden)
        self.fill_menu()                         # Windows does not open a menu that is empty
        self.refresh()
        self.tray.show()

    # ------------------------------------------------------------------ menu
    def fill_menu(self) -> None:
        self.menu.clear()
        views = self.manager.views()
        for view in views:
            self.menu.addAction(self._device_action(view))
        if not views:
            self._add(tr("Add a device"), self._add_device)
        self.menu.addSeparator()
        active = any(view.active for view in views)
        paused = bool(self.manager.paused)
        pause = self._add(tr("Continue") if paused else tr("Pause"),
                          lambda: self.manager.pause_all(not paused))
        pause.setEnabled(active or paused)
        self._add(tr("Stop all"), self.manager.stop_all).setEnabled(active)
        self.menu.addSeparator()
        if self._pending_update is not None:
            self._add(tr("Update to AirBridge {version}", version=self._pending_update.version),
                      lambda: self._show_update())
        opener = self._add(tr("Open AirBridge"), self.show_window)
        self.menu.setDefaultAction(opener)
        self._add(tr("Quit"), self.quit)

    def _add(self, text: str, slot: Callable[[], object]) -> QAction:
        action = QAction(text.replace("&", "&&"), self.menu)
        action.triggered.connect(lambda _checked=False: slot())
        self.menu.addAction(action)
        return action

    def _device_action(self, view: DeviceView) -> QAction:
        """"Studio iPad      Disconnect": the name, and what a click does, at the right."""
        what = (tr("Disconnect") if view.active else tr("Not here") if view.state == OFFLINE else tr("Connect"))
        name = view.device.name if len(view.device.name) <= 32 else view.device.name[:31] + "…"
        action = QAction(name.replace("&", "&&") + "\t" + what, self.menu)
        action.setEnabled(view.active or view.state != OFFLINE)
        action.triggered.connect(lambda _checked=False: self._toggle(view.id))
        return action

    def _toggle(self, device_id: str) -> None:
        view = self.manager.view(device_id)              # as it is now, not when the menu opened
        if view is None:
            return
        if view.active:
            self.manager.disconnect(device_id)
        else:
            self.manager.connect(device_id)

    def _add_device(self) -> None:
        from airbridge.app.dialogs import AddDeviceDialog

        self.show_window()
        AddDeviceDialog(self.manager, self.window).exec()

    # ------------------------------------------------------------------ state
    def refresh(self) -> None:
        """Called on every change of the manager."""
        views = self.manager.views()
        state = overall_state(views)
        if state != self._state:
            self._state = state
            self.tray.setIcon(self._icons[state])
        self.tray.setToolTip(tooltip(views, bool(self.manager.paused)))
        for view in views:
            before = self._last_states.get(view.id)
            self._last_states[view.id] = view.state
            if view.state == ERROR and before in (CONNECTING, LIVE, PAUSED):
                self.notify(tr("{name} stopped", name=view.device.name),
                            view.detail or tr("Open AirBridge to see why."), warning=True)

    # ------------------------------------------------------------------ notices
    def window_in_view(self) -> bool:
        return self.window.isVisible() and not self.window.isMinimized() and self.window.isActiveWindow()

    def notify(self, title: str, text: str, warning: bool = False, always: bool = False,
               on_click: Optional[Callable[[], None]] = None) -> bool:
        """A Windows notification, unless the window shows it anyway or it was just said."""
        now = time.monotonic()
        key = f"{title}|{text}"
        if not always and (self.window_in_view() or now - self._told.get(key, -QUIET_S) < QUIET_S):
            return False
        self._told[key] = now
        self._on_click = on_click or self.show_window
        self.tray.showMessage(title, text, self._icons["error" if warning else "idle"], 6000)
        return True

    def offer_update(self, update, show: Callable[[], None]) -> None:
        first = self._pending_update is None or self._pending_update.version != update.version
        self._pending_update, self._show_update = update, show
        if first:
            self.notify(tr("AirBridge {version} is ready", version=update.version),
                        tr("Click to see what is new."), always=True, on_click=show)

    def _message_clicked(self) -> None:
        if self._on_click is not None:
            self._on_click()

    def _hidden(self) -> None:
        if not self.manager.app.tray_hint_shown:
            self.manager.update_app(tray_hint_shown=True)
            self.notify(tr("AirBridge is still running"), tr("Click its icon here to open it again."),
                        always=True)

    # ------------------------------------------------------------------ window
    def _activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.show_window()

    def show_window(self) -> None:
        window = self.window
        if not window.isVisible() and not getattr(window, "_was_placed", False):
            window._was_placed = True                    # where the person moves it later is kept
            screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
            if screen is not None:
                area = screen.availableGeometry()
                size = window.size().boundedTo(area.size())
                window.move(area.center().x() - size.width() // 2, area.center().y() - size.height() // 2)
        if window.isMinimized() or not window.isVisible():
            window.showNormal()
        window.raise_()
        window.activateWindow()

    def quit(self) -> None:
        self.tray.hide()
        self._on_quit()

"""The AirBridge control window (opened from the tray icon).

Layout, top to bottom: a live picture of what the TV gets, one status line, the
target device, the mode, a collapsible "Picture" section and the one big action.
"""
from __future__ import annotations

import html
import logging
import threading
import time
from typing import Dict, Optional

from PySide6.QtCore import QObject, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLayout,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from airbridge import firewall
from airbridge import settings as settings_mod
from airbridge import sunshine
from airbridge import vdisplay
from airbridge.app import theme
from airbridge.app.widgets import DeviceButton, DisclosureButton, InfoBar, Segmented, StageView
from airbridge.app.workers import DriverInstallWorker, PairingWorker, ScanWorker
from airbridge.discovery import Receiver
from airbridge.displays import list_monitors, side_of_primary
from airbridge.manager import (CONNECTING, ERROR, IDLE, MOONLIGHT_READY, MOONLIGHT_STALE, PREPARING,
                               STOPPING, STREAMING, SessionManager)
from airbridge.paths import APP_DIR
from airbridge.sender.pairing import known_receivers, load_credentials, store_password
from airbridge.sender.streamer import StreamStats

log = logging.getLogger("airbridge")

FIREWALL_BLOCKED = "Windows Firewall is stopping the TV from reaching AirBridge."


class Bridge(QObject):
    """Carries callbacks from worker threads onto the UI thread."""

    state = Signal(str, str)
    stats = Signal(object)
    firewall = Signal(bool)


# --------------------------------------------------------------------------- dialogs
class _Dialog(QDialog):
    def __init__(self, title: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(392)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(20, 16, 20, 18)
        self.body.setSpacing(12)
        self.heading = QLabel(title)
        self.heading.setFont(theme.font(13, QFont.DemiBold, display=True))
        self.body.addWidget(self.heading)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        theme.apply_chrome(self)

    def _buttons(self, confirm_text: str):
        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        confirm = QPushButton(confirm_text)
        confirm.setObjectName("accent")
        confirm.setMinimumWidth(96)
        confirm.setDefault(True)
        row.addWidget(cancel)
        row.addWidget(confirm)
        self.body.addSpacing(4)
        self.body.addLayout(row)
        return cancel, confirm


class PairDialog(_Dialog):
    """One-time pairing: type the code from the TV, or the TV's AirPlay password."""

    def __init__(self, receiver: Receiver, sender_name: str, parent=None) -> None:
        super().__init__(f"Pair with {receiver.name}", parent)
        self.receiver = receiver
        self._sender_name = sender_name
        self._worker: Optional[PairingWorker] = None
        self._waiting_for_code = False

        self.info = QLabel()
        self.info.setWordWrap(True)
        self.info.setObjectName("secondary")
        self.entry = QLineEdit()
        self.entry.returnPressed.connect(self._submit)
        self.password_mode = QCheckBox("The TV shows no code — it asks for its AirPlay password")
        self.password_mode.setChecked(receiver.requires_password)
        self.password_mode.toggled.connect(self._update_prompt)
        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.setStyleSheet(f"color: {theme.LIVE};")
        self.error.hide()
        self.body.addWidget(self.info)
        self.body.addWidget(self.entry)
        self.body.addWidget(self.password_mode)
        self.body.addWidget(self.error)
        _, self.pair_button = self._buttons("Pair")
        self.pair_button.clicked.connect(self._primary_clicked)
        self._begin()

    def _begin(self) -> None:
        self._waiting_for_code = False
        self.error.hide()
        self.info.setText(f"Contacting {self.receiver.name}…")
        self.entry.clear()
        self.entry.setEnabled(False)
        self.pair_button.setText("Pair")
        self.pair_button.setEnabled(False)
        worker = PairingWorker(self.receiver.address, self._sender_name, self)
        worker.ready.connect(self._on_ready)
        worker.succeeded.connect(self.accept)
        worker.failed.connect(self._on_failed)
        self._worker = worker
        worker.start()

    def _update_prompt(self) -> None:
        if not self._waiting_for_code:
            return
        if self.password_mode.isChecked():
            self.info.setText("Enter the AirPlay password set on the TV "
                              "(Settings → AirPlay and HomeKit → Require Password).")
            self.entry.setEchoMode(QLineEdit.Password)
            self.entry.setPlaceholderText("AirPlay password")
        else:
            self.info.setText("Enter the 4-digit code now shown on the TV.")
            self.entry.setEchoMode(QLineEdit.Normal)
            self.entry.setPlaceholderText("Code from the TV")

    def _on_ready(self) -> None:
        self._waiting_for_code = True
        self.entry.setEnabled(True)
        self.pair_button.setEnabled(True)
        self._update_prompt()
        self.entry.setFocus()

    def _primary_clicked(self) -> None:
        if self._waiting_for_code:
            self._submit()
        else:
            self._begin()                      # "Try again"

    def _submit(self) -> None:
        secret = self.entry.text().strip()
        if not secret or not self._waiting_for_code or self._worker is None:
            return
        self._waiting_for_code = False
        self.entry.setEnabled(False)
        self.pair_button.setEnabled(False)
        self.info.setText("Pairing…")
        self._worker.submit(secret, self.password_mode.isChecked())

    def _on_failed(self, message: str) -> None:
        self._waiting_for_code = False
        self.error.setText(message)
        self.error.show()
        self.info.setText("Pairing did not complete.")
        self.entry.setEnabled(False)
        self.pair_button.setText("Try again")
        self.pair_button.setEnabled(True)

    def done(self, result: int) -> None:
        worker = self._worker
        if worker is not None:
            worker.cancel()
            worker.wait(3000)
        super().done(result)


class PasswordDialog(_Dialog):
    """Asks for the AirPlay password when an already-paired TV starts requiring it."""

    def __init__(self, receiver_name: str, parent=None) -> None:
        super().__init__("AirPlay password", parent)
        info = QLabel(f"{receiver_name} now requires its AirPlay password "
                      "(Settings → AirPlay and HomeKit → Require Password).")
        info.setWordWrap(True)
        info.setObjectName("secondary")
        self.entry = QLineEdit()
        self.entry.setEchoMode(QLineEdit.Password)
        self.entry.setPlaceholderText("AirPlay password")
        self.entry.returnPressed.connect(self.accept)
        self.body.addWidget(info)
        self.body.addWidget(self.entry)
        _, confirm = self._buttons("Continue")
        confirm.clicked.connect(self.accept)

    def password(self) -> str:
        return self.entry.text()


# --------------------------------------------------------------------------- main window
class MainWindow(QWidget):
    state_changed = Signal(str)          # idle | busy | streaming | error  (for the tray icon)
    hidden_to_tray = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.app = settings_mod.load()
        self.bridge = Bridge()
        self.manager = SessionManager(self.bridge.state.emit, self.bridge.stats.emit)
        self.bridge.state.connect(self._on_state)
        self.bridge.stats.connect(self._on_stats)
        self.bridge.firewall.connect(self._firewall_done)
        self.receivers: Dict[str, Receiver] = {}
        self._address = ""
        self._scan: Optional[ScanWorker] = None
        self._installer: Optional[DriverInstallWorker] = None
        self._quitting = False
        self._error_text = ""
        self._error_handled = ""
        self._notice_text = ""
        self._firewall_text = FIREWALL_BLOCKED
        self._firewall_rule_added = False     # we added the rule and it has not worked since
        self._extend_hint = ""
        self._live_since = 0.0
        self._sunshine = sunshine.installed()     # Moonlight's PC half: offers "Send with"
        self._chrome_applied = False
        self._clock = QTimer(self)
        self._clock.setInterval(1000)
        self._clock.timeout.connect(self._tick)

        self.setWindowTitle("AirBridge")
        self.setWindowIcon(theme.make_icon())
        self._build()
        self._load_known_receivers()
        self.refresh_monitors()
        self._apply_settings_to_ui()
        self._render_state(IDLE, "")
        self.scan()

    # ------------------------------------------------------------------ construction
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 8, 16, 16)
        root.setSpacing(12)
        root.setSizeConstraint(QLayout.SetFixedSize)

        self.stage = StageView()
        root.addWidget(self.stage)

        status_row = QHBoxLayout()
        status_row.setContentsMargins(2, 0, 2, 0)
        self.status = QLabel()
        self.status.setObjectName("status")
        self.status.setTextFormat(Qt.RichText)
        self.telemetry = QLabel("")
        self.telemetry.setObjectName("telemetry")
        self.telemetry.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        status_row.addWidget(self.status)
        status_row.addStretch(1)
        status_row.addWidget(self.telemetry)
        root.addLayout(status_row)

        self.device_button = DeviceButton()
        self.device_button.clicked.connect(self._device_menu)
        root.addWidget(self.device_button)

        self.mode = Segmented([("Mirror screen", "mirror"), ("Extend desktop", "extend")], height=38)
        self.mode.changed.connect(self._mode_changed)
        root.addWidget(self.mode)

        self.via_row = QWidget()
        self.via_row.setObjectName("plain")
        via_layout = QHBoxLayout(self.via_row)
        via_layout.setContentsMargins(2, 0, 2, 0)
        via_layout.setSpacing(12)
        via_label = QLabel("Send with")
        via_label.setObjectName("rowlabel")
        via_label.setFixedWidth(78)
        self.via = Segmented([("AirPlay", "airplay"), ("Moonlight", "moonlight")], height=30)
        self.via.setToolTip("AirPlay: nothing to install on the TV.\n"
                            "Moonlight: less delay; needs the free Moonlight app on the TV.")
        self.via.changed.connect(self._via_changed)
        via_layout.addWidget(via_label)
        via_layout.addWidget(self.via, 1)
        root.addWidget(self.via_row)

        self.monitor_combo = QComboBox()
        self.monitor_combo.currentIndexChanged.connect(self._settings_changed)
        root.addWidget(self.monitor_combo)

        self.picture_button = DisclosureButton("Picture")
        self.picture_button.clicked.connect(self._toggle_picture)
        root.addWidget(self.picture_button)

        self.picture_panel = QWidget()
        self.picture_panel.setObjectName("plain")
        grid = QGridLayout(self.picture_panel)
        grid.setContentsMargins(2, 0, 2, 2)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(8)
        grid.setColumnMinimumWidth(0, 78)
        grid.setColumnStretch(1, 1)
        self.resolution = Segmented([("720p", "720p"), ("1080p", "1080p")], height=30)
        self.fps = Segmented([("30 fps", 30), ("60 fps", 60)], height=30)
        self.quality = Segmented([("Fastest", "speed"), ("Balanced", "balanced"), ("Sharpest", "quality")],
                                 height=30)
        self.delay = Segmented([("Lowest", "low"), ("Normal", "normal"), ("Smoothest", "smooth")], height=30)
        self.delay.setToolTip("How long after it happens the TV shows a frame: "
                              + ", ".join(f"{ms} ms" for ms in settings_mod.DELAYS.values()) + ".\n"
                              "Lowest needs a good network; go up if the picture stutters.")
        self.extra_resolution = Segmented([(name, name) for name in settings_mod.EXTRA_SCREENS], height=30)
        self.extra_refresh = Segmented([(f"{hz} Hz", hz) for hz in settings_mod.EXTRA_REFRESH], height=30)
        self.extra_refresh.setToolTip("60 Hz suits an Apple TV; 144 Hz is for devices that show 120 fps.")
        for picker in (self.resolution, self.fps, self.quality, self.delay, self.extra_resolution,
                       self.extra_refresh):
            picker.changed.connect(lambda _value: self._settings_changed())
        self.bitrate_slider = QSlider(Qt.Horizontal)
        self.bitrate_slider.setRange(2, 60)
        self.bitrate_slider.setCursor(Qt.PointingHandCursor)
        self.bitrate_slider.valueChanged.connect(self._bitrate_changed)
        self.bitrate_label = QLabel("20 Mbit/s")
        self.bitrate_label.setObjectName("rowlabel")
        self.bitrate_label.setMinimumWidth(66)
        self.bitrate_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        bitrate_box = QWidget()
        bitrate_box.setObjectName("plain")
        bitrate_layout = QHBoxLayout(bitrate_box)
        bitrate_layout.setContentsMargins(0, 0, 0, 0)
        bitrate_layout.addWidget(self.bitrate_slider, 1)
        bitrate_layout.addWidget(self.bitrate_label)
        self._picture_rows = []                # (is it a Moonlight row?, label, control)
        for index, (text, widget, moonlight) in enumerate((
                ("Resolution", self.resolution, False), ("Frame rate", self.fps, False),
                ("TV delay", self.delay, False), ("Encoder", self.quality, False),
                ("Bitrate", bitrate_box, False),
                ("Resolution", self.extra_resolution, True), ("Refresh rate", self.extra_refresh, True))):
            label = QLabel(text)
            label.setObjectName("rowlabel")
            grid.addWidget(label, index, 0)
            grid.addWidget(widget, index, 1)
            self._picture_rows.append((moonlight, label, widget))
        self.picture_panel.hide()
        root.addWidget(self.picture_panel)

        self.infobar = InfoBar()
        root.addWidget(self.infobar)

        self.start_button = QPushButton("Start mirroring")
        self.start_button.setObjectName("primary")
        self.start_button.setCursor(Qt.PointingHandCursor)
        self.start_button.clicked.connect(self.toggle)
        root.addWidget(self.start_button)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._chrome_applied:
            self._chrome_applied = True
            theme.apply_chrome(self)

    # ------------------------------------------------------------------ receivers
    def _load_known_receivers(self) -> None:
        for address, entry in known_receivers().items():
            name = self.app.receiver_names.get(address) or entry.get("name") or address
            if name == "AirBridge":                 # early builds stored the sender name here
                name = address
            self.receivers[address] = Receiver(name=name, address=address)
        for address, name in self.app.receiver_names.items():
            self.receivers.setdefault(address, Receiver(name=name, address=address))
        self._choose_default_device()

    def _choose_default_device(self) -> None:
        if self._address in self.receivers:
            pass
        elif self.app.last_host in self.receivers:
            self._address = self.app.last_host
        elif self.receivers:
            paired = [a for a in self.receivers if load_credentials(a)]
            pool = paired or list(self.receivers)
            self._address = sorted(pool, key=lambda a: self.receivers[a].name.lower())[0]
        self._update_device_button()

    def current_address(self) -> str:
        return self._address

    def current_receiver(self) -> Optional[Receiver]:
        return self.receivers.get(self._address)

    def _select_device(self, address: str) -> None:
        self._address = address
        receiver = self.current_receiver()
        if receiver is not None:
            self.app.last_host, self.app.last_name = receiver.address, receiver.name
            settings_mod.save(self.app)
        self._update_device_button()

    def extend_uses_moonlight(self) -> bool:
        return self.app.extend_via == "moonlight" and self._sunshine

    def moonlight(self) -> bool:
        """True if Start would extend the desktop and leave the sending to Sunshine."""
        return self.app.mode == "extend" and self.extend_uses_moonlight()

    def target_name(self) -> str:
        """Where the picture goes, for the tray menu and tooltip ("" = no TV chosen yet)."""
        receiver = self.current_receiver()
        return "Moonlight" if self.moonlight() else receiver.name if receiver else ""

    def _update_device_button(self) -> None:
        receiver = self.current_receiver()
        if self.moonlight():
            self.device_button.set_texts("Moonlight", "Open the app on your TV and choose Desktop")
        elif receiver is None:
            searching = self._scan is not None and self._scan.isRunning()
            self.device_button.set_texts(
                "Looking for AirPlay devices…" if searching else "No AirPlay device found",
                "The TV and this PC must be on the same network", attention=False)
        else:
            kind = receiver.description.split(",")[0] if receiver.description else receiver.address
            paired = bool(load_credentials(receiver.address))
            self.device_button.set_texts(
                receiver.name, f"{kind}  ·  " + ("Paired" if paired else "Not paired yet"),
                attention=not paired)
        self._sync_stage()

    def _device_menu(self) -> None:
        menu = QMenu(self)
        for receiver in sorted(self.receivers.values(), key=lambda r: r.name.lower()):
            label = receiver.name
            if receiver.description:
                label += f"     {receiver.description.split(',')[0]}"
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(receiver.address == self._address)
            action.triggered.connect(lambda _checked=False, a=receiver.address: self._select_device(a))
        if not self.receivers:
            menu.addAction("No devices found yet").setEnabled(False)
        menu.addSeparator()
        menu.addAction("Search again", self.scan)
        menu.addAction("Add by IP address…", self._add_by_ip)
        receiver = self.current_receiver()
        if receiver is not None:
            paired = bool(load_credentials(receiver.address))
            menu.addAction("Pair again…" if paired else "Pair…", lambda: self.pair_current())
        menu.setMinimumWidth(self.device_button.width())
        menu.exec(self.device_button.mapToGlobal(QPoint(0, self.device_button.height() + 4)))

    def scan(self) -> None:
        if self._scan is not None and self._scan.isRunning():
            return
        hosts = set(self.receivers) | set(self.app.manual_hosts)
        if self.app.last_host:
            hosts.add(self.app.last_host)
        self._scan = ScanWorker(sorted(hosts), self)
        self._scan.found.connect(self._scan_done)
        self._scan.start()
        self._update_device_button()

    def _scan_done(self, found: list) -> None:
        for receiver in found:
            if not receiver.supports_mirroring:
                continue
            self.receivers[receiver.address] = receiver
            self.app.receiver_names[receiver.address] = receiver.name
        self._choose_default_device()
        settings_mod.save(self.app)

    def _add_by_ip(self) -> None:
        text, ok = QInputDialog.getText(self, "Add a device", "IP address of the Apple TV:")
        address = text.strip()
        if ok and address:
            if address not in self.app.manual_hosts:
                self.app.manual_hosts.append(address)
            self.receivers.setdefault(address, Receiver(name=address, address=address))
            self._select_device(address)
            self.scan()

    def pair_current(self) -> bool:
        receiver = self.current_receiver()
        if receiver is None:
            return False
        dialog = PairDialog(receiver, self.app.sender_name, self)
        paired = dialog.exec() == QDialog.Accepted
        self._update_device_button()
        return paired

    # ------------------------------------------------------------------ settings <-> UI
    def refresh_monitors(self) -> None:
        monitors = list_monitors()
        self.monitor_combo.blockSignals(True)
        self.monitor_combo.clear()
        for monitor in monitors:
            self.monitor_combo.addItem(monitor.label, monitor.device)
        index = self.monitor_combo.findData(self.app.monitor_device)
        self.monitor_combo.setCurrentIndex(max(0, index))
        self.monitor_combo.blockSignals(False)
        self._monitor_count = len(monitors)
        self._sunshine = sunshine.installed()
        self._update_mode_ui()

    def _apply_settings_to_ui(self) -> None:
        self.mode.set_value(self.app.mode)
        self.resolution.set_value(self.app.resolution)
        self.fps.set_value(self.app.fps)
        self.quality.set_value(self.app.quality)
        self.delay.set_value(self.app.delay)
        self.via.set_value(self.app.extend_via)
        self.extra_resolution.set_value(self.app.extra_resolution)
        self.extra_refresh.set_value(self.app.extra_refresh)
        self.bitrate_slider.blockSignals(True)
        self.bitrate_slider.setValue(self.app.bitrate_mbps)
        self.bitrate_slider.blockSignals(False)
        self.bitrate_label.setText(f"{self.app.bitrate_mbps} Mbit/s")
        self._update_picture_summary()
        self._update_mode_ui()

    def _update_picture_summary(self) -> None:
        if self.moonlight():
            self.picture_button.set_summary(f"{self.app.extra_resolution}  ·  {self.app.extra_refresh} Hz")
        else:
            self.picture_button.set_summary(
                f"{self.app.resolution}  ·  {self.app.fps} fps  ·  {self.app.bitrate_mbps} Mbit/s")

    def _settings_changed(self) -> None:
        self.app.resolution = self.resolution.value()
        self.app.fps = int(self.fps.value())
        self.app.quality = self.quality.value()
        self.app.delay = self.delay.value()
        self.app.extra_resolution = self.extra_resolution.value()
        self.app.extra_refresh = int(self.extra_refresh.value())
        self.app.monitor_device = self.monitor_combo.currentData() or ""
        settings_mod.save(self.app)
        self._update_picture_summary()
        self._sync_stage()

    def _bitrate_changed(self, value: int) -> None:
        self.app.bitrate_mbps = int(value)
        self.bitrate_label.setText(f"{value} Mbit/s")
        self._update_picture_summary()
        if not self.bitrate_slider.isSliderDown():
            settings_mod.save(self.app)

    def _toggle_picture(self) -> None:
        opened = not self.picture_panel.isVisible()
        self.picture_panel.setVisible(opened)
        self.picture_button.set_open(opened)

    def _mode_changed(self, _value=None) -> None:
        self.app.mode = self.mode.value()
        self._error_text = self._notice_text = ""     # they were about the other mode
        settings_mod.save(self.app)
        self._update_mode_ui()
        self._render_state(self.manager.state, self.manager.detail)

    def _via_changed(self, _value=None) -> None:
        self.app.extend_via = self.via.value()
        self._error_text = self._notice_text = ""
        settings_mod.save(self.app)
        self._update_mode_ui()
        self._render_state(self.manager.state, self.manager.detail)

    def _update_mode_ui(self) -> None:
        extend, moonlight = self.app.mode == "extend", self.moonlight()
        self.monitor_combo.setVisible(not extend and getattr(self, "_monitor_count", 1) > 1)
        self.via_row.setVisible(extend and self._sunshine)
        for for_moonlight, label, control in self._picture_rows:
            label.setVisible(for_moonlight == moonlight)
            control.setVisible(for_moonlight == moonlight)
        self.stage.set_mode(self.app.mode)
        self._update_picture_summary()
        self._update_device_button()           # also refreshes the stage
        self._refresh_notice()

    def _sync_stage(self) -> None:
        self.stage.set_labels("This PC", self.target_name() or "TV")
        live_source = self.manager.source_device if self.manager.state == STREAMING else ""
        if self.app.mode == "extend":
            self.stage.set_screens("", live_source)
        else:
            self.stage.set_screens(live_source or self.app.monitor_device, "")

    # ------------------------------------------------------------------ notices
    def _refresh_notice(self) -> None:
        if self._error_text and self.manager.error_kind == "firewall" and self.manager.state == ERROR:
            if self._firewall_rule_added:         # the rule is in place, so it is something else
                self.infobar.show_message(
                    "error", "The TV still can't reach AirBridge. Another firewall or security "
                             "app on this PC may be blocking incoming UDP.")
            else:
                self.infobar.show_message("error", self._firewall_text, "Allow", self._allow_firewall)
        elif self._error_text:
            self.infobar.show_message("error", self._error_text)
        elif self._notice_text:
            self.infobar.show_message("info", self._notice_text)
        elif self.manager.state == STREAMING and self.manager.detail == MOONLIGHT_READY:
            self.infobar.show_message(
                "info", "On the TV, open Moonlight, pick this PC and choose Desktop. This PC's sound "
                        "moves to the TV while it is connected.")
        elif self.manager.state == STREAMING and self.manager.detail == MOONLIGHT_STALE:
            self.infobar.show_message(
                "warn", "Moonlight connected before the extra screen was there, so it shows your main "
                        "screen. End the session on the TV and choose Desktop again.")
        elif self.app.mode == "extend" and self.manager.state == STREAMING and self._extend_hint:
            self.infobar.show_message("info", self._extend_hint)
        elif (self.app.mode == "extend" and self.manager.state in (IDLE, ERROR)
              and not vdisplay.driver_installed()):
            self.infobar.show_message(
                "warn", "Extend needs a small display driver (one-time, 0.5 MB, signed by Parsec).",
                "Install", self._install_driver)
            self.infobar.set_action_enabled(self._installer is None or not self._installer.isRunning())
        else:
            self.infobar.clear()

    def _show_error(self, text: str) -> None:
        self._error_text, self._notice_text = text, ""
        self._refresh_notice()

    def _show_notice(self, text: str) -> None:
        self._notice_text, self._error_text = text, ""
        self._refresh_notice()

    def _clear_messages(self) -> None:
        self._error_text = self._notice_text = ""
        self._refresh_notice()

    # ------------------------------------------------------------------ firewall
    def _allow_firewall(self) -> None:
        """Add the Windows Firewall rule (Windows asks for permission), then try again."""
        self.infobar.set_action_enabled(False)
        threading.Thread(target=lambda: self.bridge.firewall.emit(firewall.allow_through_firewall()),
                         name="airbridge-firewall", daemon=True).start()

    def _firewall_done(self, ok: bool) -> None:
        self.infobar.set_action_enabled(True)
        if ok:
            self._firewall_rule_added = True
            self._firewall_text = FIREWALL_BLOCKED
            self._error_handled = ""
            self._clear_messages()
            self.start()        # the TV may need up to half a minute before it answers again
        else:
            self._firewall_text = ("The firewall rule was not added. Choose Yes when Windows "
                                   "asks for permission.")
            self._refresh_notice()

    # ------------------------------------------------------------------ driver install
    def _install_driver(self) -> None:
        if self._installer is not None and self._installer.isRunning():
            return
        answer = QMessageBox.question(
            self, "Install display driver",
            f"AirBridge will download the {vdisplay.DRIVER_NAME} {vdisplay.DRIVER_VERSION} "
            f"(about 0.5 MB) from {vdisplay.DRIVER_PUBLISHER} (builds.parsec.app), verify it, "
            "and run its installer.\n\nWindows may ask for administrator permission. The driver "
            "only adds a virtual monitor while AirBridge is extending your desktop.\n\nContinue?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if answer != QMessageBox.Yes:
            return
        self._installer = DriverInstallWorker(self)
        self._installer.progress.connect(self._show_notice)
        self._installer.finished_install.connect(self._driver_installed)
        self._installer.start()

    def _driver_installed(self, ok: bool, message: str) -> None:
        if ok:
            self._clear_messages()
        else:
            self._show_error(message or "The display driver could not be installed.")

    # ------------------------------------------------------------------ start / stop
    def toggle(self) -> None:
        if self.manager.active:
            self.manager.stop()
        else:
            self.start()

    def start(self, mode: Optional[str] = None) -> None:
        if self.manager.active:
            return
        if mode in ("mirror", "extend") and mode != self.app.mode:
            self.mode.set_value(mode)
            self._mode_changed()
        receiver, moonlight = self.current_receiver(), self.moonlight()
        if self.app.extend_via == "moonlight" and not self._sunshine:
            self.app.extend_via = "airplay"       # Sunshine was uninstalled meanwhile
        if not moonlight:
            if receiver is None:
                self._show_error("No AirPlay device selected yet.")
                return
            if not load_credentials(receiver.address) and not self.pair_current():
                return
        if self.app.mode == "extend" and not vdisplay.driver_installed():
            self._clear_messages()
            return
        if moonlight and not sunshine.ready() and not self._confirm_sunshine():
            return
        self._error_handled = ""
        self._clear_messages()
        self._settings_changed()
        self.manager.start(receiver.address if receiver else "", self.app.mode, self.app)

    def _confirm_sunshine(self) -> bool:
        """The one-time change to Sunshine's settings; never made without asking."""
        answer = QMessageBox.question(
            self, "Set up Sunshine",
            "AirBridge will tell Sunshine to send the extra screen, and restart Sunshine (about half "
            "a minute). This is needed once.\n\nWhile the extra screen is off, Moonlight shows your "
            "main screen as before. Windows may ask for administrator permission.\n\nContinue?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        return answer == QMessageBox.Yes

    def stop(self) -> None:
        self.manager.stop()

    # ------------------------------------------------------------------ state display
    def _set_status(self, text: str, dot: str = "") -> None:
        text = html.escape(text)
        if dot:
            self.status.setText(f'<span style="color:{dot}">●</span>&nbsp;&nbsp;{text}')
        else:
            self.status.setText(f'<span style="color:{theme.TEXT_2}">{text}</span>')

    def _on_state(self, state: str, detail: str) -> None:
        if state == ERROR and detail:
            self._error_text = detail[:1].upper() + detail[1:]
        self._render_state(state, detail)
        if state == ERROR:
            self._handle_error()

    def _render_state(self, state: str, detail: str) -> None:
        receiver, moonlight = self.current_receiver(), self.moonlight()
        name = receiver.name if receiver and not moonlight else "the TV"
        extend = self.app.mode == "extend"
        idle_text = "Start extended display" if extend else "Start mirroring"
        waiting = state == STREAMING and detail in (MOONLIGHT_READY, MOONLIGHT_STALE)

        stage_state, tray = {
            IDLE: ("idle", "idle"), PREPARING: ("busy", "busy"), CONNECTING: ("busy", "busy"),
            STREAMING: ("live", "streaming"), STOPPING: ("busy", "busy"), ERROR: ("idle", "error"),
        }.get(state, ("idle", "idle"))
        self.stage.set_waiting(waiting)
        self.stage.set_state(stage_state)

        if state == STREAMING and not waiting:
            self._firewall_rule_added = False
            if not self._clock.isActive():
                self._live_since = time.monotonic()
                self._clock.start()
                self._extend_hint = self._describe_extra_screen(name) if extend else ""
            self._tick()
        else:
            self._extend_hint = ""
            self._clock.stop()
            self.telemetry.setText("")
            if waiting:
                stale = detail == MOONLIGHT_STALE
                self._set_status("Moonlight shows your main screen" if stale else "Extra screen ready",
                                 theme.WARN if stale else theme.ACCENT)
            elif state == PREPARING:
                self._set_status(detail or "Getting ready…", theme.ACCENT)
            elif state == CONNECTING and detail == "waiting":
                self._set_status(f"Waiting for {name} to respond…", theme.ACCENT)
            elif state == CONNECTING:
                self._set_status(f"Connecting to {name}…", theme.ACCENT)
            elif state == STOPPING:
                self._set_status("Stopping…", theme.TEXT_3)
            elif state == ERROR:
                self._set_status("Stopped", theme.LIVE)
            else:
                self._set_status("Ready")

        active = state in (PREPARING, CONNECTING, STREAMING)
        self.start_button.setText("Stop" if active else ("Stopping…" if state == STOPPING else idle_text))
        self.start_button.setEnabled(state != STOPPING)
        self.start_button.setProperty("live", "true" if active else "false")
        self.start_button.style().unpolish(self.start_button)
        self.start_button.style().polish(self.start_button)

        editable = state in (IDLE, ERROR)
        for widget in (self.mode, self.via, self.monitor_combo, self.resolution, self.fps, self.quality,
                       self.delay, self.bitrate_slider, self.extra_resolution, self.extra_refresh):
            widget.setEnabled(editable)
        self.device_button.setEnabled(editable and not moonlight)
        if state in (PREPARING, CONNECTING, STREAMING):
            self._error_text = self._notice_text = ""
        self._sync_stage()
        self._refresh_notice()
        self.state_changed.emit(tray)

    def _describe_extra_screen(self, name: str) -> str:
        """Extend shows an empty desktop at first, which is easily mistaken for a stuck picture."""
        side = side_of_primary(self.manager.source_device) if self.manager.source_device else ""
        where = {"right": "to the right of", "left": "to the left of", "above": "above",
                 "below": "below"}.get(side, "next to")
        return (f"{name[:1].upper() + name[1:]} is now an extra screen {where} this one. It is "
                "empty until you drag a window across or move the mouse over that edge.")

    def _tick(self) -> None:
        elapsed = int(time.monotonic() - self._live_since)
        target = self.target_name()
        where = f" on {target}" if target else ""
        self._set_status(f"Live{where}  ·  {elapsed // 60}:{elapsed % 60:02d}", theme.LIVE)

    def _handle_error(self) -> None:
        kind = self.manager.error_kind
        if not kind or kind == self._error_handled:
            return
        self._error_handled = kind
        receiver = self.current_receiver()
        if kind == "password" and receiver is not None:
            dialog = PasswordDialog(receiver.name, self)
            if dialog.exec() == QDialog.Accepted and dialog.password():
                store_password(receiver.address, dialog.password())
                self._error_handled = ""
                self.start()
        elif kind == "unpaired":
            if self.pair_current():
                self.start()
        elif kind == "driver":
            self._clear_messages()

    def _on_stats(self, stats: StreamStats) -> None:
        if self.manager.state != STREAMING:
            return
        self.telemetry.setText(
            f"{stats.fps:.0f} fps   {stats.bitrate_kbps / 1000:.1f} Mbit/s   {stats.latency_ms:.1f} ms")
        self.telemetry.setToolTip(
            f"{stats.width}×{stats.height} · frames per second · bitrate · "
            "delay from grabbing a frame to handing it to the network")

    # ------------------------------------------------------------------ window behaviour
    def prepare_quit(self) -> None:
        self._quitting = True
        settings_mod.save(self.app)
        self.manager.shutdown()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        if self._quitting:
            event.accept()
            return
        event.ignore()
        self.hide()
        self.hidden_to_tray.emit()


def log_file() -> str:
    return str(APP_DIR / "airbridge.log")

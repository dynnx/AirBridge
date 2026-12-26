"""A DeviceManager without devices, for building and testing the window."""
from __future__ import annotations

import dataclasses
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from airbridge.model import *  # noqa: E402,F403
from airbridge.model import (BALANCED, EXTEND, FAST, IPAD, LIVE, MIRROR, OFFLINE, READY, SHARP, TV,  # noqa: E402
                             Device, DeviceView, Found, Stats)


class FakePairing:
    name = "Kitchen iPad"

    def __init__(self, codes=("482913", "550172", "906331")):
        self.codes, self.tries = codes, 0        # every code is good for one try

    def start(self, on_ready, on_done, on_wrong=None):
        self.on_ready, self.on_done, self.on_wrong = on_ready, on_done, on_wrong
        on_ready()

    def submit(self, code):
        if code == self.codes[self.tries]:
            self.on_done(True, "")
            return
        self.tries += 1
        left = len(self.codes) - self.tries
        if self.on_wrong:
            self.on_wrong(left)
        if left:
            self.on_ready()
        else:
            self.on_done(False, "That code did not match. Try again with a new one.")

    def cancel(self):
        pass


class FakeManager:
    def __init__(self, app=None, on_change=lambda: None, on_message=lambda text: None):
        from airbridge.settings import AppSettings
        self.app = app or AppSettings()
        self.on_change, self.on_message = on_change, on_message
        self.scanning, self.paused = False, False
        self.calls = []
        self._views = [
            DeviceView(Device("ipad:1", IPAD, "Studio iPad", "iPad (A16)", show=EXTEND, picture=BALANCED, touch=True,
                              width=2360, height=1640), LIVE, route="Wi-Fi", can_share=True, screen=r"\\.\DISPLAY18",
                       stats=Stats(60, 14.2, 9.4, 2360, 1640, "H.264", "NVIDIA"), rect=(2560, 0, 2360, 1640),
                       live_since=time.monotonic() - 754),
            DeviceView(Device("ipad:2", IPAD, "Kitchen iPad", "iPad mini", picture=FAST, width=2266, height=1488),
                       READY, route="Cable"),
            DeviceView(Device("tv:192.168.1.50", TV, "Living Room", "Apple TV 4K (gen 3)", show=MIRROR, picture=SHARP),
                       LIVE, route="AirPlay", stats=Stats(60, 11.8, 1.3, 1920, 1080, "H.264", "NVIDIA"),
                       live_since=time.monotonic() - 90),
            DeviceView(Device("ipad:3", IPAD, "Old iPad", "iPad Air 2"), OFFLINE, "Open AirBridge on the iPad."),
        ]

    def start_services(self): self.calls.append("start_services")
    def shutdown(self): self.calls.append("shutdown")
    def views(self): return list(self._views)
    def view(self, id): return next((v for v in self._views if v.id == id), None)
    def found(self): return [Found("ipad:9", IPAD, "New iPad", "192.168.1.60", "iPad Pro"),
                             Found("tv:192.168.1.51", TV, "Bedroom", "192.168.1.51", "Apple TV 4K")]

    def _set(self, id, **changes):
        self._views = [dataclasses.replace(v, **changes) if v.id == id else v for v in self._views]
        self.on_change()

    def rescan(self): self.calls.append("rescan")
    def connect(self, id): self.calls.append(("connect", id)); self._set(id, state=LIVE, live_since=time.monotonic())
    def disconnect(self, id): self.calls.append(("disconnect", id)); self._set(id, state=READY, rect=None)
    def stop_all(self): [self.disconnect(v.id) for v in self._views if v.active]
    def pause_all(self, on): self.paused = on; self.calls.append(("pause", on)); self.on_change()

    def update(self, id, **changes):
        self.calls.append(("update", id, changes))
        self._set(id, device=dataclasses.replace(self.view(id).device, **changes))

    def forget(self, id):
        self.calls.append(("forget", id))
        self._views = [v for v in self._views if v.id != id]
        self.on_change()

    def pair_ipad(self, found_id): return FakePairing()
    def add_tv(self, address, name, model=""): self.calls.append(("add_tv", address))

    def update_app(self, **changes):
        self.calls.append(("update_app", changes))
        for key, value in changes.items():
            setattr(self.app, key, value)
        self.on_change()

    def browser_info(self):
        return ({"url": "http://192.168.1.20:47800/?k=demo", "address": "192.168.1.20:47800", "code": "482913"}
                if getattr(self.app, "browser_enabled", False) else None)

    def send_files(self, id, paths): self.calls.append(("send_files", id, list(paths)))
    def cancel_transfer(self, id, number): self.calls.append(("cancel_transfer", id, number))
    def clear_transfers(self, id): self.calls.append(("clear_transfers", id)); self._set(id, transfers=())
    def wants_clipboard(self): return False
    def copied(self, kind, make): self.calls.append(("copied", kind))

    def network_load(self): return 26.0, ""

"""Virtual monitor for "extend" mode, backed by the Parsec Virtual Display Driver.

Windows only puts a desktop on displays that exist, so extending onto the TV
needs a virtual monitor: an indirect-display driver that pretends a screen is
plugged in.  AirBridge then captures that virtual screen and mirrors it to the
receiver, which makes the TV behave like a second (wireless) monitor.

We drive Parsec's signed driver (free, one-time install) through its device
interface: add / remove a display, plus the keep-alive ping the driver expects
several times per second.  If AirBridge exits or crashes, the pings stop and the
driver unplugs the virtual monitor by itself - nothing is left behind.

The driver has a fixed list of sizes and reads up to five more from the registry, but only
when its adapter starts.  An iPad's own size is therefore added once, with administrator
rights: write the size, restart the (then unused) adapter.  A portrait screen is the
landscape size turned by Windows, so that every iPad needs only one of the five places.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import functools
import hashlib
import math
import os
import threading
import time
import urllib.request
import winreg
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, NamedTuple, Optional, Set, Tuple

from airbridge.displays import (LANDSCAPE, PORTRAIT, Monitor, arrange, extend_desktop, find_monitor,
                                list_modes, list_monitors, set_mode)
from airbridge.elevate import run_elevated
from airbridge.paths import APP_DIR

DRIVER_NAME = "Parsec Virtual Display Driver"
DRIVER_VERSION = "0.45.0.0"
DRIVER_URL = "https://builds.parsec.app/vdd/parsec-vdd-0.45.0.0.exe"
DRIVER_SHA256 = "e23332448fdaf5aa017cb308db5ef6855fac526a7ded05d80c039404126d5362"
DRIVER_PUBLISHER = "Parsec Cloud, Inc."

_IOCTL_ADD = 0x0022E004
_IOCTL_REMOVE = 0x0022A008
_IOCTL_UPDATE = 0x0022A00C
_IOCTL_VERSION = 0x0022E010
_REQUEST_TIMEOUT_MS = 8000
_STATUS_PENDING = 0x103

_DIGCF_PRESENT = 0x02
_DIGCF_DEVICEINTERFACE = 0x10
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_FILE_SHARE_RW = 0x01 | 0x02
_OPEN_EXISTING = 3
_FILE_FLAGS = 0x80 | 0x20000000 | 0x40000000 | 0x80000000   # NORMAL|NO_BUFFERING|OVERLAPPED|WRITE_THROUGH
_INVALID_HANDLE = ctypes.c_void_p(-1).value

_FIRST_CONNECTOR = 0x100       # Windows' number for the monitor with driver index 0
_POLL = 0.1

Mode = Tuple[int, int, int]    # width, height, refresh

# What driver 0.45 offers by itself.
_ALL_RATES, _FAST_RATES = (24, 30, 60, 144, 240), (60, 144, 240)
BUILT_IN_MODES: Set[Mode] = {
    (width, height, rate)
    for rates, sizes in (
        (_ALL_RATES, ((1600, 1200), (1920, 1080), (2560, 1080), (2560, 1440), (2560, 1600), (2880, 1620),
                      (3200, 1800), (3440, 1440), (3840, 1080), (3840, 1600), (3840, 2160), (4096, 2160))),
        (_FAST_RATES, ((1280, 720), (1280, 800), (1366, 768), (1440, 900), (1600, 900), (1680, 1050),
                       (1920, 1200), (2048, 1152))),
        ((60,), ((1800, 1200), (2256, 1504), (2496, 1664), (2736, 1824), (2880, 1800), (3000, 2000),
                 (3240, 2160))))
    for width, height in sizes for rate in rates}

MODES_KEY = r"SOFTWARE\Parsec\vdd"
MODE_SLOTS = 5
_OWN_VALUE = "AirBridge"       # marks places we filled, with the time; the driver ignores it
_ADAPTER_ID = r"Root\Parsec\VDA"

# One screen is plugged in or out at a time: overlapping changes make the driver stall.
_plugging = threading.RLock()
# Buffers of requests the driver never finished.  It may still write to them, so they must
# outlive the call; this list is all that keeps them from being freed.
_unfinished: list = []
# Screens this process has plugged in, and sizes in the registry the running driver does not know yet.
_plugged: Set["VirtualDisplay"] = set()
_not_loaded: Set[Mode] = set()


class VirtualDisplayError(Exception):
    """Raised with a user-presentable message when the virtual monitor is unavailable."""


class DriverMissing(VirtualDisplayError):
    """The virtual display driver is not installed."""


class NoLongerWanted(VirtualDisplayError):
    """The session was stopped before its screen was ready; nothing was left plugged in."""


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


class _InterfaceData(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("InterfaceClassGuid", _GUID), ("Flags", wt.DWORD),
                ("Reserved", ctypes.c_void_p)]


class _Overlapped(ctypes.Structure):
    _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                ("Offset", wt.DWORD), ("OffsetHigh", wt.DWORD), ("hEvent", ctypes.c_void_p)]


# {00b41627-04c4-429e-a26e-0265cf50c8fa}: device interface of the virtual display adapter
_ADAPTER_GUID = _GUID(0x00B41627, 0x04C4, 0x429E,
                      (ctypes.c_ubyte * 8)(0xA2, 0x6E, 0x02, 0x65, 0xCF, 0x50, 0xC8, 0xFA))


@functools.lru_cache(maxsize=1)                  # declared once: several threads call these
def _api():
    setupapi = ctypes.WinDLL("setupapi")
    kernel32 = ctypes.WinDLL("kernel32")
    setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    setupapi.SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(_GUID), wt.LPCWSTR, wt.HWND, wt.DWORD]
    setupapi.SetupDiEnumDeviceInterfaces.restype = wt.BOOL
    setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(_GUID), wt.DWORD,
        ctypes.POINTER(_InterfaceData)]
    setupapi.SetupDiGetDeviceInterfaceDetailW.restype = wt.BOOL
    setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_InterfaceData), ctypes.c_void_p, wt.DWORD,
        ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD,
                                     wt.DWORD, ctypes.c_void_p]
    kernel32.CreateEventW.restype = ctypes.c_void_p
    kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR]
    kernel32.DeviceIoControl.restype = wt.BOOL
    kernel32.DeviceIoControl.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, wt.DWORD,
                                         ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, ctypes.c_void_p]
    kernel32.GetOverlappedResultEx.restype = wt.BOOL
    kernel32.GetOverlappedResultEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                               ctypes.POINTER(wt.DWORD), wt.DWORD, wt.BOOL]
    kernel32.CancelIoEx.restype = wt.BOOL
    kernel32.CancelIoEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    return setupapi, kernel32


def _open_device() -> Optional[int]:
    """Handle to the virtual display adapter, or None when the driver is absent."""
    setupapi, kernel32 = _api()
    dev_info = setupapi.SetupDiGetClassDevsW(ctypes.byref(_ADAPTER_GUID), None, None,
                                             _DIGCF_PRESENT | _DIGCF_DEVICEINTERFACE)
    if not dev_info or dev_info == _INVALID_HANDLE:
        return None
    handle = None
    try:
        index = 0
        while True:
            data = _InterfaceData()
            data.cbSize = ctypes.sizeof(_InterfaceData)
            if not setupapi.SetupDiEnumDeviceInterfaces(dev_info, None, ctypes.byref(_ADAPTER_GUID),
                                                        index, ctypes.byref(data)):
                break
            index += 1
            needed = wt.DWORD(0)
            setupapi.SetupDiGetDeviceInterfaceDetailW(dev_info, ctypes.byref(data), None, 0,
                                                      ctypes.byref(needed), None)
            if needed.value < 8:
                continue
            buffer = ctypes.create_string_buffer(needed.value)
            ctypes.cast(buffer, ctypes.POINTER(wt.DWORD))[0] = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
            if not setupapi.SetupDiGetDeviceInterfaceDetailW(dev_info, ctypes.byref(data), buffer,
                                                             needed.value, ctypes.byref(needed), None):
                continue
            path = ctypes.wstring_at(ctypes.addressof(buffer) + 4)
            opened = kernel32.CreateFileW(path, _GENERIC_READ | _GENERIC_WRITE, _FILE_SHARE_RW, None,
                                          _OPEN_EXISTING, _FILE_FLAGS, None)
            if opened and opened != _INVALID_HANDLE:
                handle = opened
                break
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(dev_info)
    return handle


def driver_installed() -> bool:
    handle = _open_device()
    if handle is None:
        return False
    _api()[1].CloseHandle(handle)
    return True


# --------------------------------------------------------------------------- sizes
class Choice(NamedTuple):
    width: int                 # of the desktop, after turning
    height: int
    refresh: int
    turned: bool


@dataclass
class Slot:
    width: int
    height: int
    hz: int
    added: int = 0             # when AirBridge wrote it (unix time), 0 = somebody else did

    @property
    def mode(self) -> Mode:
        return self.width, self.height, self.hz


def _landscape(mode: Mode) -> Mode:
    width, height, hz = (int(value) for value in mode)
    return max(width, height), min(width, height), hz


def _covers(offered: Iterable[Mode], mode: Mode) -> bool:
    """True if a screen of this size can run at the refresh rate or a whole multiple of it."""
    width, height, hz = _landscape(mode)
    return any(_landscape(other)[:2] == (width, height) and other[2] % hz == 0 for other in offered)


def mode_choices(offered: Iterable[Mode], width: int, height: int, refresh: int) -> List[Choice]:
    """The offered modes from the best to the worst match, one refresh rate for each size."""
    rates: Dict[Tuple[int, int], Set[int]] = {}
    for w, h, hz in offered:
        if w > 0 and h > 0 and hz > 0:
            rates.setdefault((w, h), set()).add(hz)

    def difference(w: int, h: int) -> float:
        # The shape counts most (black bars), then the size; too small is worse than too large.
        shape = abs(math.log((w / h) / (width / height)))
        size = math.log((w * h) / (width * height))
        return 3 * shape + (size if size >= 0 else -1.3 * size)

    found = []
    for (w, h), offered_rates in rates.items():
        rate = min(offered_rates, key=lambda hz: (hz != refresh, hz % refresh != 0, hz < refresh,
                                                  abs(hz - refresh)))
        for choice in {Choice(w, h, rate, False), Choice(h, w, rate, True)}:
            found.append((difference(choice.width, choice.height), choice.turned, choice))
    return [choice for _, _, choice in sorted(found)]


def read_slots() -> Dict[int, Slot]:
    """The extra sizes stored in the registry."""
    slots: Dict[int, Slot] = {}
    for index in range(MODE_SLOTS):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, f"{MODES_KEY}\\{index}", 0,
                                winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
                size = [int(winreg.QueryValueEx(key, name)[0]) for name in ("width", "height", "hz")]
                try:
                    added = int(winreg.QueryValueEx(key, _OWN_VALUE)[0])
                except (OSError, ValueError, TypeError):
                    added = 0
        except (OSError, ValueError, TypeError):
            continue
        if all(value > 0 for value in size):
            slots[index] = Slot(size[0], size[1], size[2], added)
    return slots


def mode_possible(mode: Mode) -> bool:
    """Whether the driver could learn this size at all."""
    w, h, hz = _landscape(mode)
    return 640 <= w <= 8192 and 480 <= h <= 8192 and 24 <= hz <= 240 and w % 2 == 0 and h % 2 == 0


def modes_missing(modes: Iterable[Mode]) -> List[Mode]:
    """Those of ``modes`` a new screen could not have now.  Portrait and landscape are the same."""
    offered = BUILT_IN_MODES | {slot.mode for slot in read_slots().values()} - _not_loaded
    missing: List[Mode] = []
    for mode in modes:
        if not _covers(offered, mode) and not _covers(missing, mode):
            missing.append(mode)
    return missing


def screens_in_use() -> bool:
    """True while any virtual screen is plugged in, also by another program."""
    return bool(_plugged) or any(monitor.virtual for monitor in list_monitors())


def plan_slots(slots: Dict[int, Slot], wanted: Iterable[Mode], in_use: Iterable[Tuple[int, int]],
               now: int) -> Tuple[Dict[int, Slot], bool]:
    """Which of the five places to write, and whether every wanted size got one.

    In this order: our own place with the same size at a slower rate, a free place, the place
    we filled longest ago.  Never touched: places written by other programs, sizes on
    a screen right now, and the other wanted ones.
    """
    slots, writes, complete = dict(slots), {}, True
    wanted = [_landscape(mode) for mode in wanted]
    protected = {(max(size), min(size)) for size in in_use} | {mode[:2] for mode in wanted}
    for width, height, hz in wanted:
        if _covers([slot.mode for slot in slots.values()], (width, height, hz)):
            continue
        slower = [i for i, slot in slots.items()
                  if slot.added and _landscape(slot.mode)[:2] == (width, height) and hz % slot.hz == 0]
        free = [i for i in range(MODE_SLOTS) if i not in slots]
        old = sorted((slot.added, i) for i, slot in slots.items()
                     if slot.added and _landscape(slot.mode)[:2] not in protected)
        if slower or free or old:
            index = (slower or free or [old[0][1]])[0]
            slots[index] = writes[index] = Slot(width, height, hz, now)
        else:
            complete = False
    return writes, complete


def slot_commands(writes: Dict[int, Slot], restart: bool) -> str:
    """The (cmd.exe) command line that stores the sizes and makes the driver read them."""
    system = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    reg, pnputil = os.path.join(system, "reg.exe"), os.path.join(system, "pnputil.exe")
    commands = []
    for index, slot in sorted(writes.items()):
        for name, value in (("width", slot.width), ("height", slot.height), ("hz", slot.hz),
                            (_OWN_VALUE, slot.added)):
            commands.append(f'"{reg}" add "HKLM\\{MODES_KEY}\\{int(index)}" /v {name} /t REG_DWORD '
                            f'/d {int(value)} /f /reg:64')
    if restart:
        commands.append(f'"{pnputil}" /restart-device /deviceid "{_ADAPTER_ID}"')
    return " && ".join(commands)


def add_modes(modes: Iterable[Mode], timeout: float = 60.0) -> bool:
    """Teach the driver sizes it lacks; Windows asks for administrator permission once.

    True when new screens can have all of them now.  The driver only learns while no virtual
    screen is plugged in (it has to restart); otherwise the sizes are stored for
    the next time and the result is False.  Blocks while Windows asks.
    """
    wanted = [_landscape(mode) for mode in modes]
    if not all(mode_possible(mode) for mode in wanted):
        return False
    if not modes_missing(wanted):
        return True
    if not driver_installed():
        return False
    with _plugging:                              # nobody plugs a screen in while it restarts
        if not screens_in_use():
            return _store_modes(wanted, True, timeout)
    # Without the lock: screens must be able to go away while Windows waits for an answer.
    _store_modes(wanted, False, timeout)
    return False


def _store_modes(wanted: List[Mode], restart: bool, timeout: float) -> bool:
    missing = modes_missing(wanted)
    if not missing:                              # another device had the same wish just before
        return True
    in_use = [(monitor.width, monitor.height) for monitor in list_monitors() if monitor.virtual]
    # All wanted ones take part: a size that is there already must not be the one replaced.
    writes, complete = plan_slots(read_slots(), _need_place(wanted, missing), in_use, int(time.time()))
    if not writes and not (restart and any(_covers([mode], other) for mode in _not_loaded
                                           for other in missing)):
        return False                             # no place left, or stored already: do not ask in vain
    cmd = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe")
    code = run_elevated(cmd, f'/d /c "{slot_commands(writes, restart)}"', timeout)
    stored = {slot.mode for slot in read_slots().values()}
    if restart and code == 0:
        _not_loaded.clear()
        deadline = time.monotonic() + 10.0
        while not driver_installed() and time.monotonic() < deadline:
            time.sleep(_POLL)
        return complete and not modes_missing(wanted) and driver_installed()
    _not_loaded.update(slot.mode for slot in writes.values() if slot.mode in stored)
    return False


def _need_place(wanted: List[Mode], missing: List[Mode]) -> List[Mode]:
    """The wanted sizes that belong into a place: not those the driver has by itself."""
    return [mode for mode in wanted if mode in missing or not _covers(BUILT_IN_MODES, mode)]


class VirtualDisplay:
    """One virtual monitor; create() plugs it in, destroy() unplugs it."""

    def __init__(self) -> None:
        self._handle: Optional[int] = None
        self._index: Optional[int] = None
        self._lock = threading.Lock()
        self._succeeded = False
        self._alive = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.monitor: Optional[Monitor] = None

    # ------------------------------------------------------------------ driver I/O
    def _ioctl(self, code: int, payload: bytes = b"") -> int:
        _, kernel32 = _api()
        in_buffer = (ctypes.c_ubyte * 32)()
        for i, value in enumerate(payload[:32]):
            in_buffer[i] = value
        out = wt.DWORD(0)
        overlapped = _Overlapped()
        overlapped.hEvent = kernel32.CreateEventW(None, True, False, None)
        transferred = wt.DWORD(0)

        def finished(timeout_ms: int) -> bool:
            """Wait for the request; False only while the driver still owns the buffers."""
            self._succeeded = bool(kernel32.GetOverlappedResultEx(
                self._handle, ctypes.byref(overlapped), ctypes.byref(transferred), timeout_ms, False))
            return self._succeeded or overlapped.Internal != _STATUS_PENDING

        try:
            with self._lock:
                if self._handle is None:
                    raise VirtualDisplayError("virtual display driver is not open")
                kernel32.DeviceIoControl(self._handle, code, in_buffer, 32, ctypes.byref(out), 4,
                                         None, ctypes.byref(overlapped))
                done = finished(_REQUEST_TIMEOUT_MS)
                ok = done and self._succeeded
                if not done:
                    # Never just walk away: the driver writes to these buffers when it gets there.
                    kernel32.CancelIoEx(self._handle, ctypes.byref(overlapped))
                    if not finished(2000):
                        _unfinished.append((in_buffer, out, overlapped))
        finally:
            kernel32.CloseHandle(overlapped.hEvent)
        if not ok:
            raise VirtualDisplayError("the virtual display driver did not respond")
        return int(out.value)

    def _keep_alive(self) -> None:
        while self._alive.is_set():
            try:
                self._ioctl(_IOCTL_UPDATE)
            except VirtualDisplayError:
                pass
            time.sleep(0.1)

    # ------------------------------------------------------------------ public
    def create(self, width: int = 1920, height: int = 1080, refresh: int = 60,
               timeout: float = 10.0, wanted: Callable[[], bool] = lambda: True) -> Monitor:
        """Plug in a virtual monitor running ``width`` x ``height`` @ ``refresh``.

        If the driver does not have that size (see add_modes), the nearest one is used: look
        at the result.  The other monitors keep their places.

        ``wanted`` is asked before and after: when it says no, the screen is gone again before
        the next one can be created, and NoLongerWanted is raised.
        """
        with _plugging:
            if wanted():
                monitor = self._create(width, height, refresh, timeout)
                if wanted():
                    return monitor
                self._destroy()
            raise NoLongerWanted("stopped")

    def _create(self, width: int, height: int, refresh: int, timeout: float) -> Monitor:
        layout = list_monitors()
        known = {monitor.path or monitor.device for monitor in layout}
        self._handle = _open_device()
        if self._handle is None:
            raise DriverMissing("the virtual display driver is not installed")
        _plugged.add(self)
        self._alive.set()
        self._thread = threading.Thread(target=self._keep_alive, name="airbridge-vdd", daemon=True)
        self._thread.start()
        try:
            self._index = self._ioctl(_IOCTL_ADD)
            self._ioctl(_IOCTL_UPDATE)
            self.monitor = self._find_new(known, timeout)
            self.monitor = self._fit(self.monitor, width, height, refresh)
            _keep_places(layout)
            self.monitor = find_monitor(self.monitor.device) or self.monitor
            return self.monitor
        except Exception:
            self.destroy()
            raise

    def _find_new(self, known: Set[str], timeout: float) -> Monitor:
        """Wait for the monitor that belongs to our driver index.

        Its connector number says which one it is, also when another program plugs one in at
        the same moment; names like DISPLAY18 are reused and prove nothing.
        """
        connector = _FIRST_CONNECTOR + (int(self._index or 0) & 0xFFFF)
        start = time.monotonic()
        nudged = False
        while time.monotonic() - start < timeout:
            time.sleep(_POLL)
            present = [monitor for monitor in list_monitors() if monitor.virtual]
            # One that was just unplugged may linger for a moment under our number.
            known &= {monitor.path or monitor.device for monitor in present}
            new = [monitor for monitor in present if (monitor.path or monitor.device) not in known]
            waited = time.monotonic() - start
            for monitor in new:
                if monitor.connector == connector:
                    return monitor
            if waited > 2.0:
                for monitor in present:
                    if monitor.connector == connector:
                        return monitor
                if len(new) == 1 and new[0].connector < 0:
                    return new[0]                 # Windows did not say; there is only this one
            if not nudged and waited > 3.0:
                extend_desktop()                  # the new screen may have come up "duplicated"
                nudged = True
        raise VirtualDisplayError("Windows did not attach the virtual display")

    @staticmethod
    def _fit(monitor: Monitor, width: int, height: int, refresh: int) -> Monitor:
        """Give the screen the wanted size, or the nearest one Windows accepts."""
        offered = list_modes(monitor.device)
        for slot in read_slots().values():        # now we know what the driver has really read
            (_not_loaded.discard if slot.mode in offered else _not_loaded.add)(slot.mode)
        for choice in mode_choices(offered, width, height, refresh)[:6]:
            size = choice[:3]
            if (monitor.width, monitor.height, monitor.refresh) == size:
                return monitor
            if not set_mode(monitor.device, *size, PORTRAIT if choice.turned else LANDSCAPE):
                continue
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                now = find_monitor(monitor.device)
                if now is not None:
                    monitor = now
                    if (now.width, now.height) == size[:2]:
                        return now
                time.sleep(_POLL)
        return monitor

    def resize(self, width: int, height: int, refresh: int = 60) -> Monitor:
        """Another size or orientation for a plugged-in screen, e.g. after the iPad was turned."""
        with _plugging:
            if self.monitor is None:
                raise VirtualDisplayError("the virtual display is not plugged in")
            layout = [monitor for monitor in list_monitors() if monitor.device != self.monitor.device]
            self.monitor = self._fit(find_monitor(self.monitor.device) or self.monitor,
                                     width, height, refresh)
            _keep_places(layout)
            self.monitor = find_monitor(self.monitor.device) or self.monitor
            return self.monitor

    def destroy(self) -> None:
        """Unplug the virtual monitor and release the driver.  Harmless when already done."""
        with _plugging:
            self._destroy()

    def _destroy(self) -> None:
        gone = self.monitor
        layout = list_monitors() if gone is not None else []
        if self._handle is not None and self._index is not None:
            index = self._index & 0xFFFF
            for _ in range(2):             # the keep-alive of our other screens would keep a forgotten one
                try:
                    self._ioctl(_IOCTL_REMOVE, bytes([(index >> 8) & 0xFF, index & 0xFF]))
                    self._ioctl(_IOCTL_UPDATE)
                    break
                except VirtualDisplayError:
                    pass
        self._index = None
        self._alive.clear()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        self._thread = None
        if self._handle is not None:
            with self._lock:                   # not while a late keep-alive still uses it
                _api()[1].CloseHandle(self._handle)
                self._handle = None
        _plugged.discard(self)
        self.monitor = None
        if gone is not None:
            deadline = time.monotonic() + 3.0
            while find_monitor(gone.device) is not None and time.monotonic() < deadline:
                time.sleep(_POLL)
            left = [monitor for monitor in layout if monitor.device != gone.device]
            _keep_places(left)
            if any(monitor.virtual for monitor in left):
                time.sleep(0.3)                # Windows sometimes rearranges a moment later
                _keep_places(left)


def _keep_places(layout: List[Monitor]) -> None:
    """Put monitors back as they were in ``layout``; Windows moves and resizes them when one comes or goes."""
    now = {monitor.device: monitor for monitor in list_monitors()}
    main = next((monitor.device for monitor in layout if monitor.primary), None)
    if main is None or main not in now or not now[main].primary:
        return                                   # another main display: the old numbers mean nothing
    for monitor in layout:                       # Windows may also give our other screens another size
        have = now.get(monitor.device)
        if have is None or not monitor.virtual:
            continue
        if (have.width, have.height, have.refresh) != (monitor.width, monitor.height, monitor.refresh):
            upright = monitor.height > monitor.width
            set_mode(monitor.device, monitor.width, monitor.height, monitor.refresh,
                     PORTRAIT if upright else LANDSCAPE)
    now = {monitor.device: monitor for monitor in list_monitors()}
    moved = {monitor.device: (monitor.x, monitor.y) for monitor in layout
             if monitor.device in now
             and (now[monitor.device].x, now[monitor.device].y) != (monitor.x, monitor.y)}
    if moved:
        arrange(moved)


# --------------------------------------------------------------------------- installer
def driver_installer_path() -> Path:
    return APP_DIR / "drivers" / f"parsec-vdd-{DRIVER_VERSION}.exe"


def download_driver(progress=None) -> Path:
    """Download the official installer and verify its SHA-256.  Returns the file path."""
    target = driver_installer_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    if not (target.exists() and _sha256(target) == DRIVER_SHA256):
        request = urllib.request.Request(DRIVER_URL, headers={"User-Agent": "AirBridge"})
        with urllib.request.urlopen(request, timeout=60) as response, open(target, "wb") as out:
            total = int(response.headers.get("Content-Length") or 0)
            done = 0
            while True:
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
        if _sha256(target) != DRIVER_SHA256:
            target.unlink(missing_ok=True)
            raise VirtualDisplayError("the downloaded driver installer failed verification")
    return target


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def run_installer(path: Path) -> bool:
    """Start the installer elevated (Windows shows its own UAC prompt), if it is still the file that was checked."""
    if not path.exists() or _sha256(path) != DRIVER_SHA256:
        raise VirtualDisplayError("the driver installer is not the file that was checked")
    result = ctypes.windll.shell32.ShellExecuteW(None, "runas", str(path), "/S", None, 1)
    return int(result) > 32

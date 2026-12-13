"""Virtual monitor for "extend" mode, backed by the Parsec Virtual Display Driver.

Windows only puts a desktop on displays that exist, so extending onto the TV
needs a virtual monitor: an indirect-display driver that pretends a screen is
plugged in.  AirBridge then captures that virtual screen and mirrors it to the
receiver, which makes the TV behave like a second (wireless) monitor.

We drive Parsec's signed driver (free, one-time install) through its device
interface: add / remove a display, plus the keep-alive ping the driver expects
several times per second.  If AirBridge exits or crashes, the pings stop and the
driver unplugs the virtual monitor by itself - nothing is left behind.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import functools
import hashlib
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from airbridge.displays import Monitor, extend_desktop, list_monitors, set_mode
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

# One screen is plugged in or out at a time: overlapping changes make the driver stall.
_plugging = threading.RLock()
# Buffers of requests the driver never finished.  It may still write to them, so they must
# outlive the call; this list is all that keeps them from being freed.
_unfinished: list = []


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
        before = {m.device.lower() for m in list_monitors()}
        self._handle = _open_device()
        if self._handle is None:
            raise DriverMissing("the virtual display driver is not installed")
        self._alive.set()
        self._thread = threading.Thread(target=self._keep_alive, name="airbridge-vdd", daemon=True)
        self._thread.start()
        try:
            self._index = self._ioctl(_IOCTL_ADD)
            self._ioctl(_IOCTL_UPDATE)

            deadline = time.monotonic() + timeout
            nudged = False
            new: Optional[Monitor] = None
            while time.monotonic() < deadline and new is None:
                time.sleep(0.25)
                for monitor in list_monitors():
                    if monitor.device.lower() not in before:
                        new = monitor
                        break
                if new is None and not nudged and time.monotonic() > deadline - timeout + 3.0:
                    extend_desktop()          # the new screen may have come up "duplicated"
                    nudged = True
            if new is None:
                raise VirtualDisplayError("Windows did not attach the virtual display")

            if (new.width, new.height, new.refresh) != (width, height, refresh):
                if set_mode(new.device, width, height, refresh) or set_mode(new.device, width, height, 60):
                    time.sleep(0.6)
            for monitor in list_monitors():
                if monitor.device.lower() == new.device.lower():
                    new = monitor
                    break
            self.monitor = new
            return new
        except Exception:
            self.destroy()
            raise

    def destroy(self) -> None:
        """Unplug the virtual monitor and release the driver.  Harmless when already done."""
        with _plugging:
            self._destroy()

    def _destroy(self) -> None:
        if self._handle is not None and self._index is not None:
            try:
                index = self._index & 0xFFFF
                self._ioctl(_IOCTL_REMOVE, bytes([(index >> 8) & 0xFF, index & 0xFF]))
                self._ioctl(_IOCTL_UPDATE)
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
        self.monitor = None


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
    """Start the installer elevated (Windows shows its own UAC prompt)."""
    result = ctypes.windll.shell32.ShellExecuteW(None, "runas", str(path), "/S", None, 1)
    return int(result) > 32

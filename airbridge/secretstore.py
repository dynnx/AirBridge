"""Protect small secrets at rest with Windows DPAPI (current-user scope).

Used for the AirPlay password, which the sender needs on every session (HTTP
digest) when the Apple TV has "Require Password" switched on.
"""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _crypt32():
    lib = ctypes.windll.crypt32
    lib.CryptProtectData.argtypes = [
        ctypes.POINTER(_Blob), wt.LPCWSTR, ctypes.POINTER(_Blob), ctypes.c_void_p,
        ctypes.c_void_p, wt.DWORD, ctypes.POINTER(_Blob),
    ]
    lib.CryptProtectData.restype = wt.BOOL
    lib.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob), ctypes.c_void_p,
        ctypes.c_void_p, wt.DWORD, ctypes.POINTER(_Blob),
    ]
    lib.CryptUnprotectData.restype = wt.BOOL
    return lib


def _local_free(ptr) -> None:
    kernel32 = ctypes.windll.kernel32
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    kernel32.LocalFree(ctypes.cast(ptr, ctypes.c_void_p))


def _run(func, data: bytes) -> bytes:
    buf = (ctypes.c_ubyte * max(len(data), 1)).from_buffer_copy(data or b"\x00")
    blob_in = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    blob_out = _Blob()
    if not func(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise OSError(f"DPAPI call failed (error {ctypes.GetLastError()})")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        _local_free(blob_out.pbData)


def protect(text: str) -> str:
    """Encrypt ``text`` for the current Windows user; returns base64 text."""
    return base64.b64encode(_run(_crypt32().CryptProtectData, text.encode("utf-8"))).decode("ascii")


def unprotect(token: str) -> str:
    """Reverse of :func:`protect`."""
    return _run(_crypt32().CryptUnprotectData, base64.b64decode(token)).decode("utf-8")

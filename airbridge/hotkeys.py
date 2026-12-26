"""Keyboard shortcuts that work in every program (RegisterHotKey).

Windows delivers a shortcut to the thread that registered it, so one thread of our own does
both: it registers, waits for messages and calls ``on_press(action)``.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import queue
import threading
from typing import Callable, Dict, List, Optional, Tuple

from airbridge.text import tr

ACTIONS = ("connect_last", "pause", "stop_all", "send_window")

_ALT, _CTRL, _SHIFT, _WIN, _NO_REPEAT = 1, 2, 4, 8, 0x4000
_WM_QUIT, _WM_HOTKEY, _WM_CHANGE = 0x0012, 0x0312, 0x8000 + 1
_ANSWER_SECONDS = 3.0

_MODIFIERS = {"ctrl": _CTRL, "control": _CTRL, "strg": _CTRL, "alt": _ALT, "shift": _SHIFT, "win": _WIN,
              "windows": _WIN, "meta": _WIN}              # Qt calls the Windows key "Meta"
_NAMES = ((_CTRL, "Ctrl"), (_ALT, "Alt"), (_SHIFT, "Shift"), (_WIN, "Win"))
_KEYS = {"Space": 0x20, "PgUp": 0x21, "PgDown": 0x22, "End": 0x23, "Home": 0x24, "Left": 0x25, "Up": 0x26,
         "Right": 0x27, "Down": 0x28, "Ins": 0x2D, "Del": 0x2E, "Pause": 0x13}
_KEYS.update({chr(code): code for code in (*range(0x30, 0x3A), *range(0x41, 0x5B))})
_KEYS.update({f"F{number}": 0x6F + number for number in range(1, 25)})
_BY_NAME = {name.lower(): name for name in _KEYS}
_BY_NAME.update(insert="Ins", delete="Del", pageup="PgUp", pagedown="PgDown", pgdn="PgDown")
_RESERVED = {"Ctrl+Alt+Del", "Alt+F4", "Ctrl+F4"}         # Windows' own, or missed by everybody

log = logging.getLogger("airbridge.hotkeys")


def parse(text: str) -> Tuple[int, int, str]:
    """(modifiers, key, tidy name) of e.g. "ctrl + alt + a"; ValueError says what is wrong with it."""
    modifiers, key = 0, ""
    for part in (part.strip().lower() for part in text.split("+")):
        if part in _MODIFIERS:
            modifiers |= _MODIFIERS[part]
        elif part in _BY_NAME and not key:
            key = _BY_NAME[part]
        else:
            raise ValueError(tr("Use keys like Ctrl+Alt+A."))
    if not key:
        raise ValueError(tr("Add a letter, a number or an F key."))
    held = [name for flag, name in _NAMES if modifiers & flag]
    # a shortcut is taken away from every other program: never plain typing or Ctrl+C
    enough = 1 if key[0] == "F" and len(key) > 1 else 2
    if len(held) < enough or held == ["Shift"]:
        raise ValueError(tr("Hold two of Ctrl, Alt, Shift and Win with it, for example Ctrl+Alt+A."))
    name = "+".join([*held, key])
    if name in _RESERVED:
        raise ValueError(tr("Windows needs {keys} itself. Choose another one.", keys=name))
    return modifiers, _KEYS[key], name


def normalize(text: str) -> str:
    """The shortcut as it is shown, e.g. "Ctrl+Alt+A"; ValueError if it can't be used."""
    return parse(text)[2]


def _user32():
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, wt.UINT, wt.UINT]
    user32.UnregisterHotKey.argtypes = [wt.HWND, ctypes.c_int]
    user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
    user32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
    user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
    return user32


class Hotkeys:
    """``on_press`` is called on this object's thread and must return at once."""

    def __init__(self, on_press: Callable[[str], None],
                 register: Optional[Callable[[int, int, int], bool]] = None,
                 unregister: Optional[Callable[[int], object]] = None) -> None:
        self._on_press = on_press
        self._user32 = _user32()
        self._register = register or (lambda number, modifiers, key: bool(
            self._user32.RegisterHotKey(None, number, modifiers, key)))
        self._unregister = unregister or (lambda number: self._user32.UnregisterHotKey(None, number))
        self._changes: "queue.Queue[tuple]" = queue.Queue()
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._thread_id = 0
        self._closed = False

    def set(self, wanted: Dict[str, str]) -> List[str]:
        """Replace all shortcuts; returns the actions whose shortcut is refused (bad or taken).

        An empty shortcut means none and is not an error.
        """
        parsed, refused, used = {}, [], set()
        for action, text in wanted.items():
            if not text:
                continue
            try:
                modifiers, key, _ = parse(text)
            except (ValueError, AttributeError):
                refused.append(action)
                continue
            if action not in ACTIONS or (modifiers, key) in used:
                refused.append(action)
                continue
            used.add((modifiers, key))
            parsed[action] = (modifiers, key)
        with self._lock:
            if self._closed or (self._thread is None and not parsed):
                return refused
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="airbridge-hotkeys", daemon=True)
                self._thread.start()
                self._ready.wait(_ANSWER_SECONDS)
            answer: "queue.Queue[List[str]]" = queue.Queue()
            self._changes.put((parsed, answer))
            self._user32.PostThreadMessageW(self._thread_id, _WM_CHANGE, 0, 0)
            try:
                taken = answer.get(timeout=_ANSWER_SECONDS)
            except queue.Empty:
                log.warning("the shortcut thread does not answer")
                taken = list(parsed)
        return [action for action in wanted if action in refused or action in taken]

    def close(self) -> None:
        with self._lock:
            self._closed = True
            thread, self._thread = self._thread, None
            if thread is None:
                return
            self._user32.PostThreadMessageW(self._thread_id, _WM_QUIT, 0, 0)
        if thread is not threading.current_thread():
            thread.join(_ANSWER_SECONDS)

    def _run(self) -> None:
        message = wt.MSG()
        self._user32.PeekMessageW(ctypes.byref(message), None, 0, 0, 0)      # makes the message queue
        self._thread_id = ctypes.WinDLL("kernel32").GetCurrentThreadId()
        self._ready.set()
        active: Dict[int, str] = {}
        number = 0
        try:
            while self._user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                if message.message == _WM_HOTKEY:
                    action = active.get(int(message.wParam))
                    if action:
                        try:
                            self._on_press(action)
                        except Exception:  # noqa: BLE001 - the other shortcuts must keep working
                            log.exception("shortcut %s failed", action)
                elif message.message == _WM_CHANGE:
                    while not self._changes.empty():
                        wanted, answer = self._changes.get()
                        for old in active:
                            self._unregister(old)
                        active, taken = {}, []
                        for action, (modifiers, key) in wanted.items():
                            number = number % 0xBFFF + 1  # never reused at once: a press may come late
                            if self._register(number, modifiers | _NO_REPEAT, key):
                                active[number] = action
                            else:
                                taken.append(action)
                        answer.put(taken)
        finally:
            for old in active:
                self._unregister(old)

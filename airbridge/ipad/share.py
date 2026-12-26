"""The clipboard and files between this PC and iPads.  The messages are described in docs/APP-PROTOCOL.md.

Everything happens on one thread of its own, because disks can be slow; the hub's thread only hands
messages over.  Nothing moves unless the person switched that direction on for that iPad.  What an iPad
sends is written to a folder under a harmless new name, is marked as coming from elsewhere, never
replaces another file and is never opened.
"""
from __future__ import annotations

import os
import queue
import re
import secrets
import shutil
import struct
import threading
import time
import unicodedata
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, BinaryIO, Callable, Deque, Dict, List, Optional, Sequence, Tuple, Union

from airbridge.ipad.channel import Message, ProtocolError
from airbridge.ipad.protocol import ACCEPTS, CANCEL, CHUNK, GOT, OFFER, pack, pack_json
from airbridge.model import Transfer
from airbridge.text import tr

TEXT, IMAGE, FILE = "text", "image", "file"
LARGEST = {TEXT: 1 << 20, IMAGE: 32 << 20, FILE: 4 << 30}
PIECE = 32 << 10                     # bytes in one CHUNK
WINDOW = 4 * PIECE                   # sent but not yet confirmed: keeps the delay of the picture small
PATIENCE = 60.0                      # seconds without any progress before a transfer is given up
SPARE = 256 << 20                    # bytes that stay free on the disk
BACKLOG = 64                         # messages of one iPad that may wait for the disk
AT_ONCE = 200                        # files that may wait to be sent
REMEMBERED = 12                      # finished files shown for one iPad
REASONS = ("cancelled", "off", "too_big", "busy", "no_space", "failed")

_RESERVED = re.compile(r"(con|prn|aux|nul|conin\$|conout\$|clock\$|com[0-9¹²³]|lpt[0-9¹²³])", re.I)
# Windows looks into these by itself as soon as their folder is shown, some even at another computer
_ACTIVE = (".lnk", ".url", ".scf", ".library-ms", ".search-ms", ".searchconnector-ms", ".theme", ".themepack",
           ".pif", ".website")
_NAME, _NAME_BYTES = 120, 200         # characters, and what they take as UTF-8 (an iPad stores at most 255)


def safe_name(name: Any) -> str:
    """A name that Windows can store and that means nothing special to it."""
    text = name if isinstance(name, str) else ""
    text = re.split(r"[\\/]", text[:4096])[-1]
    text = "".join(" " if c in "\t\r\n" else c for c in text
                   if c in "\t\r\n" or unicodedata.category(c)[0] != "C")          # also what turns text around
    text = re.sub(r'[<>:"|?*]', "_", text)
    text = " ".join(text.split()).strip(" .")
    stem, dot, ending = text.rpartition(".")
    if not (dot and stem and len(ending) <= 16):
        stem, dot, ending = text, "", ""
    ending = dot + ending
    while len(stem + ending) > _NAME or len((stem + ending).encode("utf-8")) > _NAME_BYTES:
        stem = stem[:-1]
    text = stem.rstrip(" .") + ending
    if _RESERVED.fullmatch(text.partition(".")[0].strip()):
        text = "_" + text
    if text.lower().endswith(_ACTIVE) or text.lower() in ("desktop.ini", "autorun.inf"):
        text += ".txt"
    return text or "file"


def place(folder: Path, name: str, temporary: Path) -> Path:
    """Give the finished file its name, with a number if there is one already.  Nothing is ever replaced."""
    stem, dot, ending = name.rpartition(".")
    if not dot or not stem:
        stem, ending = name, ""
    for number in range(1, 10_000):
        path = folder / (name if number == 1 else f"{stem} ({number}){dot if ending else ''}{ending}")
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))          # ours from now on
        except FileExistsError:
            continue
        except PermissionError:                      # Windows says this when a folder has that name
            if path.exists():
                continue
            raise
        try:
            os.replace(temporary, path)
        except OSError:
            path.unlink(missing_ok=True)
            raise
        return path
    raise OSError("too many files with this name")


def mark(path: Path) -> None:
    """Windows then warns before it runs the file, as for a download."""
    if os.name == "nt":
        try:
            with open(f"{path}:Zone.Identifier", "w", encoding="ascii") as stream:
                stream.write("[ZoneTransfer]\r\nZoneId=3\r\n")
        except OSError:                              # a disk without such notes, e.g. FAT
            pass


@dataclass
class _Sending:
    number: int
    kind: str
    name: str
    size: int
    source: Union[bytes, BinaryIO]
    accepted: bool = False
    sent: int = 0
    got: int = 0
    moved: float = 0.0


@dataclass
class _Receiving:
    number: int
    kind: str
    name: str
    size: int
    target: Union[bytearray, BinaryIO]
    path: Optional[Path] = None
    got: int = 0
    told: int = 0
    moved: float = 0.0


@dataclass
class _Peer:
    """One iPad."""
    up: bool = False
    out: bool = False                        # the person lets this PC send to it
    into: bool = False                       # ... and it to this PC
    accepts: bool = False                    # it takes things, by the switch in its own app
    last: int = 0                            # the highest number it has used on this connection
    sending: Dict[bool, _Sending] = field(default_factory=dict)          # by "is a file"
    receiving: Dict[bool, _Receiving] = field(default_factory=dict)
    files: Deque[Tuple[int, Path]] = field(default_factory=deque)
    clip: Optional[Tuple[str, Callable[[], bytes]]] = None
    shown: Dict[int, Transfer] = field(default_factory=dict)


class Share:
    """``send(device id, message, bulk)`` goes to the iPad's connection; ``clip(device id, kind, bytes)`` gets
    what came for this PC's clipboard, ``arrived(device id, path)`` a file that was saved.  All methods may be called from any thread and return at once."""

    def __init__(self, send: Callable[[str, bytes, bool], None], folder: Callable[[], Path],
                 clip: Callable[[str, str, bytes], None], arrived: Callable[[str, Path], None], changed: Callable[[], None] = lambda: None,
                 log: Callable[[str], None] = lambda text: None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._send, self._folder, self._clip, self._arrived = send, folder, clip, arrived
        self._changed, self._log, self._clock = changed, log, clock
        self._peers: Dict[str, _Peer] = {}
        self._jobs: "queue.SimpleQueue[Optional[Callable[[], None]]]" = queue.SimpleQueue()
        self._waiting: Dict[str, int] = {}
        self._guard = threading.Lock()               # for _waiting and _views
        self._views: Dict[str, Tuple[Transfer, ...]] = {}
        self._number = 1                             # ours are odd, the app's even; never used twice
        self._swept, self._shown_at = False, -1.0
        self._thread = threading.Thread(target=self._run, name="airbridge-share", daemon=True)
        self._thread.start()

    # ------------------------------------------------------------------ any thread
    def close(self, wait: float = 3.0) -> None:
        self._jobs.put(None)
        self._thread.join(wait)

    def link(self, device_id: str, up: bool) -> None:
        """A connection begins or ends.  What was under way is lost with it."""
        self._jobs.put(lambda: self._link(device_id, up))

    def message(self, device_id: str, message: Message) -> bool:
        """False = the iPad sends more than was agreed, and the connection should end."""
        with self._guard:
            waiting = self._waiting.get(device_id, 0)
            if waiting >= BACKLOG:
                return False
            self._waiting[device_id] = waiting + 1

        def work() -> None:
            with self._guard:
                self._waiting[device_id] -= 1
            self._message(device_id, message)
        self._jobs.put(work)
        return True

    def allow(self, device_id: str, out: bool, into: bool) -> None:
        self._jobs.put(lambda: self._allow(device_id, out, into))

    def forget(self, device_id: str) -> None:
        def work() -> None:
            self._allow(device_id, False, False)
            self._peers.pop(device_id, None)
            self._show(device_id)
        self._jobs.put(work)

    def send_files(self, device_id: str, paths: Sequence[Union[str, Path]]) -> None:
        paths = [Path(path) for path in paths]
        self._jobs.put(lambda: self._add_files(device_id, paths))

    def send_clip(self, device_id: str, kind: str, make: Callable[[], bytes]) -> None:
        """``make`` runs on the thread here; a newer copy replaces one that has not left yet."""
        self._jobs.put(lambda: self._add_clip(device_id, kind, make))

    def cancel(self, device_id: str, number: int) -> None:
        self._jobs.put(lambda: self._cancel(device_id, number))

    def clear(self, device_id: str) -> None:
        """Take the finished ones off the list."""
        def work() -> None:
            peer = self._peer(device_id)
            peer.shown = {n: t for n, t in peer.shown.items() if t.state in ("waiting", "running")}
            self._show(device_id)
        self._jobs.put(work)

    def view(self, device_id: str) -> Tuple[Transfer, ...]:
        with self._guard:
            return self._views.get(device_id, ())

    # ------------------------------------------------------------------ the thread
    def _run(self) -> None:
        checked = self._clock()
        while True:
            try:
                job = self._jobs.get(timeout=1.0)
            except queue.Empty:
                job = lambda: None                   # noqa: E731
            if job is None:
                break
            began = self._clock()
            try:
                try:
                    job()
                finally:
                    self._forgive(self._clock() - began)
                if self._clock() - checked >= 1.0:
                    checked = self._clock()
                    self._give_up()
            except Exception as exc:  # noqa: BLE001  - one iPad's nonsense must not end it for the others
                self._log(f"sharing failed: {type(exc).__name__}: {exc}")
        for device_id in list(self._peers):
            self._link(device_id, False)

    def _forgive(self, seconds: float) -> None:
        """A slow drive held this thread up, and what the others sent meanwhile is still in the line."""
        if seconds > 1.0:
            for peer in self._peers.values():
                for moving in (*peer.sending.values(), *peer.receiving.values()):
                    moving.moved += seconds

    def _peer(self, device_id: str) -> _Peer:
        return self._peers.setdefault(device_id, _Peer())

    def _show(self, device_id: str, transfer: Optional[Transfer] = None) -> None:
        """Renew what the window reads."""
        peer = self._peers.get(device_id)
        if peer is not None and transfer is not None:
            peer.shown[transfer.number] = transfer
        if peer is not None:
            over = [n for n, t in peer.shown.items() if t.state not in ("waiting", "running")]
            for number in over[:-REMEMBERED]:
                del peer.shown[number]
        with self._guard:
            self._views[device_id] = tuple(peer.shown.values()) if peer is not None else ()
        now = self._clock()                          # a fast transfer has hundreds of steps a second
        if transfer is None or transfer.state != "running" or not transfer.done or now - self._shown_at >= 0.2:
            self._shown_at = now
            self._changed()

    def _progress(self, device_id: str, number: int, **changes) -> None:
        transfer = self._peer(device_id).shown.get(number)
        if transfer is not None:
            self._show(device_id, replace(transfer, **changes))

    def _tell_cancel(self, device_id: str, number: int, reason: str) -> None:
        self._send(device_id, pack_json(CANCEL, {"id": number, "reason": reason}), False)

    @staticmethod
    def _sentence(reason: str, out: bool) -> str:
        if reason == "cancelled":
            return tr("Cancelled")
        if reason == "off":
            return (tr("Turn on \"Clipboard and files\" in the AirBridge app on the iPad.") if out
                    else tr("Not allowed for this iPad."))
        return {"too_big": tr("Too large to send"), "busy": tr("Something else is being sent already."),
                "no_space": tr("Not enough free space"), "lost": tr("The connection was interrupted."),
                "folder": tr("Folders can't be sent. Put it in a ZIP file first."),
                "many": tr("Too many files at once")}.get(reason, tr("It could not be sent.") if out
                                                          else tr("It could not be saved."))

    def _over(self, device_id: str, number: int, reason: str, out: bool) -> None:
        self._progress(device_id, number, state="cancelled" if reason == "cancelled" else "failed",
                       detail=self._sentence(reason, out))

    # ---- ends
    def _drop_out(self, device_id: str, lane: bool, reason: str, tell: bool = True) -> None:
        sending = self._peer(device_id).sending.pop(lane, None)
        if sending is None:
            return
        if not isinstance(sending.source, bytes):
            sending.source.close()
        if tell:
            self._tell_cancel(device_id, sending.number, reason if reason in REASONS else "failed")
        self._over(device_id, sending.number, reason, True)

    def _drop_in(self, device_id: str, lane: bool, reason: str, tell: bool = True) -> None:
        receiving = self._peer(device_id).receiving.pop(lane, None)
        if receiving is None:
            return
        self._discard(receiving)
        if tell:
            self._tell_cancel(device_id, receiving.number, reason if reason in REASONS else "failed")
        self._over(device_id, receiving.number, reason, False)

    @staticmethod
    def _discard(receiving: _Receiving) -> None:
        if not isinstance(receiving.target, bytearray):
            try:
                receiving.target.close()
            except OSError:                          # a full disk: it still had something to write
                pass
        if receiving.path is not None:
            try:
                receiving.path.unlink(missing_ok=True)
            except OSError:
                pass

    def _stop_out(self, device_id: str, reason: str, tell: bool) -> None:
        peer = self._peer(device_id)
        for lane in (False, True):
            self._drop_out(device_id, lane, reason, tell)
        waiting, peer.clip = list(peer.files), None
        peer.files.clear()
        for number, _ in waiting:
            self._over(device_id, number, reason, True)

    def _link(self, device_id: str, up: bool) -> None:
        peer = self._peer(device_id)
        self._stop_out(device_id, "lost", False)
        for lane in (False, True):
            self._drop_in(device_id, lane, "lost", False)
        peer.up, peer.accepts, peer.last = up, False, 0

    def _allow(self, device_id: str, out: bool, into: bool) -> None:
        peer = self._peer(device_id)
        peer.out, peer.into = out, into
        if not out:
            self._stop_out(device_id, "cancelled", True)
        if not into:
            for lane in (False, True):
                self._drop_in(device_id, lane, "off")

    def _cancel(self, device_id: str, number: int) -> None:
        peer = self._peer(device_id)
        for lane, sending in list(peer.sending.items()):
            if sending.number == number:
                self._drop_out(device_id, lane, "cancelled")
                self._next(device_id)
        for lane, receiving in list(peer.receiving.items()):
            if receiving.number == number:
                self._drop_in(device_id, lane, "cancelled")
        if any(waiting == number for waiting, _ in peer.files):
            peer.files = deque(item for item in peer.files if item[0] != number)
            self._over(device_id, number, "cancelled", True)

    def _give_up(self) -> None:
        late = self._clock() - PATIENCE
        for device_id, peer in list(self._peers.items()):
            for lane, sending in list(peer.sending.items()):
                if sending.moved < late:
                    self._drop_out(device_id, lane, "lost")
                    self._next(device_id)
            for lane, receiving in list(peer.receiving.items()):
                if receiving.moved < late:
                    self._drop_in(device_id, lane, "lost")

    # ---- to the iPad
    def _new_number(self) -> int:
        number, self._number = self._number, self._number + 2
        return number

    def _add_files(self, device_id: str, paths: List[Path]) -> None:
        peer = self._peer(device_id)
        for path in paths:
            number = self._new_number()
            entry = Transfer(number, path.name or str(path), True, 0, 0, "waiting", "")
            reason = ("lost" if not peer.up else "off" if not (peer.out and peer.accepts) else
                      "many" if len(peer.files) >= AT_ONCE else "")
            if not reason:
                try:
                    if path.is_dir():
                        reason = "folder"
                    elif not path.is_file():         # a pipe or a device would never end
                        reason = "failed"
                    else:
                        size = path.stat().st_size
                        entry = replace(entry, size=size)
                        reason = "too_big" if size > LARGEST[FILE] else ""
                except OSError:
                    reason = "failed"
            self._show(device_id, entry)
            if reason:
                self._over(device_id, number, reason, True)
            else:
                peer.files.append((number, path))
        self._next(device_id)

    def _add_clip(self, device_id: str, kind: str, make: Callable[[], bytes]) -> None:
        peer = self._peer(device_id)
        if not (peer.up and peer.out and peer.accepts):
            return
        peer.clip = (kind, make)
        self._drop_out(device_id, False, "cancelled")            # an older one is of no use any more
        self._next(device_id)

    def _next(self, device_id: str) -> None:
        """Offer what waits, one file and one copy at a time."""
        peer = self._peer(device_id)
        if peer.clip is not None and False not in peer.sending:
            (kind, make), peer.clip = peer.clip, None
            data = make()
            if len(data) > LARGEST[kind]:
                number = self._new_number()
                self._show(device_id, Transfer(number, tr("Clipboard"), True, len(data), 0, "waiting", ""))
                self._over(device_id, number, "too_big", True)
            elif data:
                self._offer(device_id, _Sending(self._new_number(), kind, "", len(data), data))
        while peer.files and True not in peer.sending:
            number, path = peer.files.popleft()
            try:
                source = open(path, "rb")
                size = os.fstat(source.fileno()).st_size
            except OSError:
                self._over(device_id, number, "failed", True)
                continue
            self._progress(device_id, number, state="running", size=size)
            self._offer(device_id, _Sending(number, FILE, path.name, size, source))

    def _offer(self, device_id: str, sending: _Sending) -> None:
        sending.moved = self._clock()
        self._peer(device_id).sending[sending.kind == FILE] = sending
        self._send(device_id, pack_json(OFFER, {"id": sending.number, "kind": sending.kind, "size": sending.size,
                                                "name": sending.name}), False)

    def _pump(self, device_id: str, sending: _Sending) -> None:
        """As much as the other side has room for."""
        while sending.sent < sending.size and sending.sent - sending.got < WINDOW:
            count = min(PIECE, sending.size - sending.sent)
            if isinstance(sending.source, bytes):
                data = sending.source[sending.sent:sending.sent + count]
            else:
                data = sending.source.read(count)
                if len(data) != count:               # it became shorter meanwhile
                    raise OSError("the file has changed")
            sending.sent += count
            self._send(device_id, pack(CHUNK, struct.pack("<I", sending.number) + data), True)

    def _got(self, device_id: str, payload: bytes) -> None:
        if len(payload) != 12:
            raise ProtocolError("a GOT of the wrong size")
        number, got = struct.unpack("<IQ", payload)
        peer = self._peer(device_id)
        lane, sending = next(((lane, s) for lane, s in peer.sending.items() if s.number == number), (False, None))
        if sending is None:                          # cancelled here a moment ago
            return
        if not sending.got <= got <= sending.sent:
            self._drop_out(device_id, lane, "failed")
            self._next(device_id)
            return
        sending.accepted, sending.got, sending.moved = True, got, self._clock()
        if got == sending.size:
            del peer.sending[lane]
            if not isinstance(sending.source, bytes):
                sending.source.close()
            self._progress(device_id, number, done=got, state="done")
            self._next(device_id)
            return
        try:
            self._pump(device_id, sending)
        except OSError:
            self._drop_out(device_id, lane, "failed")
            self._next(device_id)
            return
        self._progress(device_id, number, done=got)

    # ---- from the iPad
    def _message(self, device_id: str, message: Message) -> None:
        peer = self._peer(device_id)
        if not peer.up:
            return
        try:
            if message.kind == ACCEPTS:
                peer.accepts = message.json().get("on") is True
                if not peer.accepts:
                    self._stop_out(device_id, "off", True)
            elif message.kind == OFFER:
                self._offered(device_id, message.json())
            elif message.kind == CHUNK:
                self._chunk(device_id, message.payload)
            elif message.kind == GOT:
                self._got(device_id, message.payload)
            elif message.kind == CANCEL:
                self._cancelled(device_id, message.json())
        except ProtocolError as exc:
            self._log(f"sharing: {exc}")

    def _cancelled(self, device_id: str, value: dict) -> None:
        peer, number, reason = self._peer(device_id), value.get("id"), value.get("reason")
        if type(number) is not int:
            return
        reason = reason if reason in REASONS else "failed"
        for lane, sending in list(peer.sending.items()):
            if sending.number == number:
                self._drop_out(device_id, lane, reason, tell=False)
                self._next(device_id)
        for lane, receiving in list(peer.receiving.items()):
            if receiving.number == number:
                self._drop_in(device_id, lane, reason if reason == "cancelled" else "failed", tell=False)

    def _offered(self, device_id: str, value: dict) -> None:
        peer = self._peer(device_id)
        number, kind, size = value.get("id"), value.get("kind"), value.get("size")
        if (type(number) is not int or number % 2 or not peer.last < number < 1 << 32
                or type(size) is not int or size < 0 or kind not in LARGEST):
            raise ProtocolError("an unusable offer")
        peer.last = number
        lane = kind == FILE
        name = safe_name(value.get("name")) if lane else tr("Clipboard")
        if not peer.into:
            return self._tell_cancel(device_id, number, "off")
        if lane in peer.receiving:
            return self._tell_cancel(device_id, number, "busy")
        reason, target, path = "", bytearray(), None
        if size > LARGEST[kind]:
            reason = "too_big"
        elif lane:
            try:
                folder = self._ready_folder()
                if shutil.disk_usage(folder).free < size + SPARE:
                    reason = "no_space"
                else:
                    path = folder / f".airbridge-{secrets.token_hex(8)}.part"
                    target = open(path, "xb")
            except OSError as exc:
                self._log(f"cannot save files from the iPad: {type(exc).__name__}")
                reason, path = "failed", None
        if lane:
            self._show(device_id, Transfer(number, name, False, size, 0, "running", ""))
        if reason:
            self._tell_cancel(device_id, number, reason)
            return self._over(device_id, number, reason, False)
        receiving = _Receiving(number, kind, name, size, target, path, moved=self._clock())
        peer.receiving[lane] = receiving
        if size:
            self._confirm(device_id, receiving)
        else:
            self._complete(device_id, lane, receiving)

    def _ready_folder(self) -> Path:
        folder = self._folder()
        folder.mkdir(parents=True, exist_ok=True)
        if not self._swept:                          # what a crash left behind
            self._swept = True
            for old in folder.glob(".airbridge-" + "[0-9a-f]" * 16 + ".part"):
                try:
                    old.unlink()
                except OSError:
                    pass
        return folder

    def _confirm(self, device_id: str, receiving: _Receiving) -> None:
        receiving.told = receiving.got
        self._send(device_id, pack(GOT, struct.pack("<IQ", receiving.number, receiving.got)), False)

    def _chunk(self, device_id: str, payload: bytes) -> None:
        if len(payload) < 5:
            raise ProtocolError("an empty piece")
        number, = struct.unpack_from("<I", payload)
        peer = self._peer(device_id)
        lane, receiving = next(((lane, r) for lane, r in peer.receiving.items() if r.number == number),
                               (False, None))
        if receiving is None:                        # cancelled here while it was on its way
            return
        data = payload[4:]
        if receiving.got + len(data) > receiving.size:
            return self._drop_in(device_id, lane, "failed")
        try:
            if isinstance(receiving.target, bytearray):
                receiving.target += data
            else:
                receiving.target.write(data)
        except OSError as exc:
            self._log(f"a file from the iPad could not be written: {type(exc).__name__}")
            return self._drop_in(device_id, lane, "failed")
        receiving.got += len(data)
        receiving.moved = self._clock()
        if receiving.got == receiving.size:
            return self._complete(device_id, lane, receiving)
        self._confirm(device_id, receiving)
        self._progress(device_id, number, done=receiving.got)

    def _complete(self, device_id: str, lane: bool, receiving: _Receiving) -> None:
        if isinstance(receiving.target, bytearray):
            del self._peer(device_id).receiving[lane]
            self._confirm(device_id, receiving)
            if receiving.got:
                self._clip(device_id, receiving.kind, bytes(receiving.target))
            return
        try:
            receiving.target.close()
            path = place(receiving.path.parent, receiving.name, receiving.path)
        except OSError as exc:
            self._log(f"a file from the iPad could not be saved: {type(exc).__name__}")
            return self._drop_in(device_id, lane, "failed")
        mark(path)
        del self._peer(device_id).receiving[lane]
        self._confirm(device_id, receiving)
        self._progress(device_id, receiving.number, done=receiving.got, state="done", name=path.name,
                       path=str(path))
        self._arrived(device_id, path)

"""What waits to be sent to one screen, kept short so that delay stays bounded.

Only touched on one event loop.  Order: control messages, sound, video.  When the video queue is
full it is emptied and the screen skips to a fresh key frame; sound that has waited is dropped.
Files only use the time between the pictures, with a small share for them when there is none left.
"""
from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Deque, Optional, Tuple

from airbridge.ipad.protocol import PING, pack

SOUND_PIECES = 10                    # 10 ms each
SOUND_AGE = 0.1                      # seconds that sound may wait before it is dropped
CONTROL_LIMIT = 64
BULK_TURN = 0.25                     # seconds after which a waiting piece of a file goes before a picture


def video_limit(fps: int) -> int:
    """Frames that may wait: a tenth of a second."""
    return max(3, fps // 10)


class Finished(Exception):
    """Everything has been sent and nothing more will come."""


class Outbox:
    def __init__(self, limit: int = 6) -> None:
        self._limit = limit
        self._control: Deque[bytes] = deque(maxlen=CONTROL_LIMIT)
        self._sound: Deque[Tuple[float, bytes]] = deque(maxlen=SOUND_PIECES)
        self._video: Deque[bytes] = deque()
        self._bulk: Deque[bytes] = deque()                  # its sender keeps it short
        self._bulk_at = 0.0
        self._more = asyncio.Event()
        self._finishing = False
        self.key_missing_since: Optional[float] = None      # None = the picture is complete

    @property
    def needs_key(self) -> bool:
        return self.key_missing_since is not None

    def _lost(self) -> None:
        if self.key_missing_since is None:
            self.key_missing_since = time.monotonic()

    def put(self, message: bytes) -> None:
        self._control.append(message)
        self._more.set()

    def put_bulk(self, message: bytes) -> None:
        if not self._bulk:
            self._bulk_at = time.monotonic()
        self._bulk.append(message)
        self._more.set()

    def configure(self, message: bytes, limit: Optional[int] = None) -> None:
        """A new picture format: frames of an earlier one are useless now."""
        self._limit = limit or self._limit
        self._video.clear()
        self._video.append(message)
        self._lost()
        self._more.set()

    def clear_video(self) -> None:
        self._video.clear()
        self._sound.clear()
        self._lost()

    def push(self, message: bytes, key: bool) -> bool:
        """Queue a frame.  False if the screen has fallen behind and needs a key frame."""
        if self.needs_key and not key:
            return True
        if len(self._video) >= self._limit:
            # Keep a configuration that has not left yet: without it the key frame is useless.
            waiting = [item for item in self._video if item[4] == 1]
            self._video.clear()
            self._video.extend(waiting[-1:])
            self._lost()
            if not key:
                return False
        self.key_missing_since = None
        self._video.append(message)
        self._more.set()
        return True

    def push_sound(self, message: bytes) -> None:
        self._sound.append((time.monotonic(), message))      # a full queue loses its oldest piece
        self._more.set()

    def finish(self) -> None:
        """Send the control messages that wait, then end the connection."""
        self._finishing = True
        self.clear_video()
        self._more.set()

    def _take(self) -> Optional[bytes]:
        if self._control:
            return self._control.popleft()
        if self._finishing:
            raise Finished
        oldest = time.monotonic() - SOUND_AGE
        while self._sound:
            since, message = self._sound.popleft()
            if since >= oldest:
                return message
        if self._bulk and (not self._video or time.monotonic() - self._bulk_at >= BULK_TURN):
            self._bulk_at = time.monotonic()
            return self._bulk.popleft()
        return self._video.popleft() if self._video else None

    async def next(self, quiet: float) -> bytes:
        """The next message, or PING if there is nothing to send for ``quiet`` seconds."""
        message = self._take()
        if message is not None:
            return message
        try:
            async with asyncio.timeout(quiet):
                # look again after every wake-up: the queue may have been emptied since
                while (message := self._take()) is None:
                    self._more.clear()
                    await self._more.wait()
                return message
        except TimeoutError:
            return pack(PING)

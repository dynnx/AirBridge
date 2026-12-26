"""One connection to the AirBridge app: whole messages in and out, encrypted once paired.

The bytes are described in docs/APP-PROTOCOL.md.  The same code serves either end, so the stand-in
app (scripts/fake_ipad.py) uses it too.  Nothing here ever logs a key or a payload.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import socket
import struct
from dataclasses import dataclass
from typing import Optional, Tuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from airbridge.ipad.protocol import HEADER, MAX_MESSAGE

SECRET_LENGTH = 32
TAG = 16
SMALL = 64 << 10                     # nothing that the app sends is bigger, so the PC accepts no more
SEND_BUFFER = 128 << 10              # what Windows may hold back: about 50 ms at 20 Mbit/s


class ProtocolError(Exception):
    """The other side sent something it must not send, or is not who it should be."""


class Closed(ProtocolError):
    """The other side closed the connection."""


@dataclass(frozen=True)
class Message:
    kind: int
    flags: int
    time_us: int
    payload: bytes

    def json(self) -> dict:
        try:
            value = json.loads(self.payload.decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            raise ProtocolError("unreadable JSON") from exc
        if not isinstance(value, dict):
            raise ProtocolError("unexpected JSON")
        return value


def hkdf(key: bytes, salt: bytes, info: str, length: int = 32) -> bytes:
    return HKDF(hashes.SHA256(), length, salt, info.encode("ascii")).derive(key)


def public_key(private: bytes) -> bytes:
    return X25519PrivateKey.from_private_bytes(private).public_key().public_bytes_raw()


def exchange(private: bytes, other_public: bytes) -> bytes:
    """What both sides can work out and nobody who only listens."""
    if hmac.compare_digest(other_public, public_key(private)):
        raise ProtocolError("our own key came back")
    try:
        shared = X25519PrivateKey.from_private_bytes(private).exchange(X25519PublicKey.from_public_bytes(other_public))
    except ValueError as exc:                    # raised for an all-zero result
        raise ProtocolError("unusable key") from exc
    if not any(shared):
        raise ProtocolError("unusable key")
    return shared


def derive(shared: bytes, secret: bytes, pc_public: bytes, app_public: bytes) -> Tuple[bytes, bytes]:
    """The keys of an ordinary connection: (PC to app, app to PC)."""
    key, salt = shared + secret, pc_public + app_public
    return hkdf(key, salt, "airbridge 2 pc to app"), hkdf(key, salt, "airbridge 2 app to pc")


async def read_exactly(reader: asyncio.StreamReader, size: int) -> bytes:
    try:
        return await reader.readexactly(size)
    except asyncio.IncompleteReadError as exc:
        raise Closed("the connection was closed") from exc
    except ConnectionError as exc:
        raise Closed("the connection was cut") from exc


async def read_record(reader: asyncio.StreamReader, largest: int = SMALL) -> Tuple[bytes, bytes]:
    """(the four length bytes, the ciphertext and tag); nothing is reserved for an impossible length."""
    length = await read_exactly(reader, 4)
    size, = struct.unpack("<I", length)
    if not HEADER.size + TAG <= size <= largest + HEADER.size + TAG:
        raise ProtocolError("a record has an impossible length")
    return length, await read_exactly(reader, size)


def tune(writer: asyncio.StreamWriter) -> None:
    """Stale video must not pile up on this side, and small messages must leave at once."""
    writer.transport.set_write_buffer_limits(high=32 << 10)
    sock = writer.get_extra_info("socket")
    if sock is not None:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER)
        except OSError:
            pass


class Channel:
    """Without keys the messages are plain; only pairing over the cable does that."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                 send_key: Optional[bytes] = None, receive_key: Optional[bytes] = None,
                 largest: int = SMALL) -> None:
        self._reader, self._writer = reader, writer
        self._seal = ChaCha20Poly1305(send_key) if send_key else None
        self._open = ChaCha20Poly1305(receive_key) if receive_key else None
        self._sent = self._received = 0
        self._largest = min(largest, MAX_MESSAGE)
        tune(writer)

    async def receive(self) -> Message:
        if self._open is None:
            header = await read_exactly(self._reader, HEADER.size)
            size = HEADER.unpack(header)[0]
            if size > self._largest:
                raise ProtocolError("a message is too long")
            return self._message(header, await read_exactly(self._reader, size) if size else b"")
        return self.open_record(*await read_record(self._reader, self._largest))

    def open_record(self, length: bytes, record: bytes) -> Message:
        nonce = struct.pack("<IQ", 0, self._received)
        self._received += 1
        try:
            plain = self._open.decrypt(nonce, record, length)
        except InvalidTag as exc:
            raise ProtocolError("a record could not be opened") from exc
        if HEADER.unpack_from(plain)[0] != len(plain) - HEADER.size:
            raise ProtocolError("a record does not hold exactly one message")
        return self._message(plain, plain[HEADER.size:])

    @staticmethod
    def _message(header: bytes, payload: bytes) -> Message:
        _, kind, flags, _, time_us = HEADER.unpack_from(header)
        return Message(kind, flags, time_us, payload)

    def seal(self, message: bytes) -> bytes:
        """The bytes for the wire.  Each call uses up one record number."""
        if self._seal is None:
            return message
        length = struct.pack("<I", len(message) + TAG)
        nonce = struct.pack("<IQ", 0, self._sent)
        self._sent += 1
        return length + self._seal.encrypt(nonce, message, length)

    async def send(self, message: bytes) -> None:
        """Returns once (nearly) everything has been taken over by Windows."""
        self._writer.write(self.seal(message))
        await self._writer.drain()

    def close(self) -> None:
        self._writer.close()

    def abort(self) -> None:
        """Close without waiting for what is still queued."""
        self._writer.transport.abort()

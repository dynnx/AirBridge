"""Write docs/protocol-vectors.json: fixed inputs and what both sides must make of them.

    .venv\\Scripts\\python.exe scripts\\make_vectors.py
"""
import hashlib
import json
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from airbridge.ipad import channel, pairing, share  # noqa: E402
from airbridge.ipad import protocol as p  # noqa: E402


# names of files as they may arrive, and what both sides store them as
NAMES = ["Notes.txt", "../../Windows/win.ini", "C:\\Users\\x\\a.txt", "..", "", "CON.txt", "com1", "a:b?.png", "end. . ",
         "photo\u202egnp.exe", "two\nlines.txt", "Zoë – 日本語.pdf", "shortcut.LNK", "desktop.ini", ".hidden",
         "x" * 300 + ".jpeg", "語" * 100 + ".png", "a.b.c", "tab\there", "~$draft.docx",
         "/\u200d../\u200dLibrary/\u200devil.plist", "a/\u0301b.txt", "..\\\ufe0f..\\\u200dx.dll"]


class _NoWriter:
    transport = property(lambda self: self)

    def set_write_buffer_limits(self, high):
        pass

    def get_extra_info(self, _name):
        return None


def records(key: bytes, messages) -> list:
    """The messages as consecutive records (counter 0, 1, ...) sealed with ``key``."""
    sealer = channel.Channel(None, _NoWriter(), key, key)
    return [{"counter": number, "message": message.hex(), "record": sealer.seal(message).hex()}
            for number, message in enumerate(messages)]


def vectors() -> dict:
    pc_id, app_id = "000102030405060708090a0b0c0d0e0f", "11111111-2222-3333-4444-555555555555"
    pc_hello = p.pack_json(p.HELLO, {"v": 2, "app": "2.2.0", "id": pc_id, "name": "DESKTOP-1", "share": 1})
    app_hello = p.pack_json(p.HELLO, {
        "v": 2, "app": "2.2.0", "id": app_id, "name": "Zoë's iPad", "model": "iPad15,7", "width": 2360,
        "height": 1640, "fps": 60, "hevc": True, "address": "192.168.1.20", "share": 1})
    down = [pc_hello, p.pack(p.FRAME, b"\x00\x00\x00\x02\x65\x88", 1234567, p.FLAG_KEY)]
    up = [app_hello, p.pack(p.SHOWN, b"", 1234567)]

    pc_private, app_private = bytes(range(1, 33)), bytes(range(101, 133))
    pc_public, app_public = channel.public_key(pc_private), channel.public_key(app_private)
    keys = pairing.agree(pc_private, app_public, pc_public, app_public)
    assert keys == pairing.agree(app_private, pc_public, pc_public, app_public)
    code, rounds = "482913", []
    for number, bit in enumerate(pairing.bits(code)):
        pc_nonce = hashlib.sha256(b"example pc nonce %d" % number).digest()
        app_nonce = hashlib.sha256(b"example app nonce %d" % number).digest()
        rounds.append({
            "i": number, "bit": bit, "pc_nonce": pc_nonce.hex(), "app_nonce": app_nonce.hex(),
            "pc_commitment": pairing.commitment(pc_nonce, b"pc", pc_public, app_public, number, bit).hex(),
            "app_commitment": pairing.commitment(app_nonce, b"app", pc_public, app_public, number, bit).hex()})

    secret, pc_wifi, app_wifi = bytes(range(32)), bytes(range(33, 65)), bytes(range(133, 165))
    pc_wifi_public, app_wifi_public = channel.public_key(pc_wifi), channel.public_key(app_wifi)
    shared = channel.exchange(pc_wifi, app_wifi_public)
    assert shared == channel.exchange(app_wifi, pc_wifi_public)
    to_app, to_pc = channel.derive(shared, secret, pc_wifi_public, app_wifi_public)
    return {
        "about": "Checks for docs/APP-PROTOCOL.md. Byte strings are hexadecimal. Made by scripts/make_vectors.py; "
                 "the private keys and secrets are examples and used nowhere.",
        "pairing": {
            "pc_private": pc_private.hex(), "pc_public": pc_public.hex(),
            "app_private": app_private.hex(), "app_public": app_public.hex(),
            "pc_sends_first": (p.MAGIC_PAIR + pc_public).hex(), "app_answers": (b"\x01" + app_public).hex(),
            "code": code, "rounds": rounds,
            "salt": hashlib.sha256(p.MAGIC_PAIR + pc_public + app_public).hexdigest(),
            "shared": channel.exchange(pc_private, app_public).hex(), "secret": keys.secret.hex(),
            "key_pc_to_app": keys.to_app.hex(), "key_app_to_pc": keys.to_pc.hex(),
            "records_pc_to_app": records(keys.to_app, [pc_hello, p.pack(p.PAIR_OK)]),
            "records_app_to_pc": records(keys.to_pc, [app_hello, p.pack(p.PAIR_OK)])},
        "wifi": {
            "secret": secret.hex(), "pc_id": pc_id,
            "pc_private": pc_wifi.hex(), "pc_public": pc_wifi_public.hex(),
            "app_private": app_wifi.hex(), "app_public": app_wifi_public.hex(), "shared": shared.hex(),
            "pc_sends_first": (p.MAGIC_WIFI + bytes.fromhex(pc_id) + pc_wifi_public).hex(),
            "app_answers": (b"\x01" + app_wifi_public).hex(),
            "key_pc_to_app": to_app.hex(), "key_app_to_pc": to_pc.hex(),
            "records_pc_to_app": records(to_app, down), "records_app_to_pc": records(to_pc, up)},
        "cable": {
            "pc_sends_first": (p.MAGIC_CABLE + pc_hello).hex(), "app_sends_first": app_hello.hex(),
            "app_sends_on_yes": p.pack(p.PAIR_OK).hex(), "pc_sends_then": p.pack(p.SECRET, secret).hex(),
            "app_sends_last": p.pack(p.SECRET_STORED).hex()},
        "sharing": {
            "offer": {"id": 2, "kind": "file", "size": 5, "name": "Notes.txt"},
            "accepted": p.pack(p.GOT, struct.pack("<IQ", 2, 0)).hex(),
            "piece": p.pack(p.CHUNK, struct.pack("<I", 2) + b"hello").hex(),
            "stored": p.pack(p.GOT, struct.pack("<IQ", 2, 5)).hex(),
            "names": [{"from": name, "to": share.safe_name(name)} for name in NAMES]},
    }


def main() -> int:
    path = ROOT / "docs" / "protocol-vectors.json"
    path.write_text(json.dumps(vectors(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

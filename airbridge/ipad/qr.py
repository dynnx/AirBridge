"""A minimal QR code encoder: byte mode, error correction level L, versions 1 to 5.

That covers up to 106 bytes, plenty for the address AirBridge shows, and all of these
versions use a single error-correction block, which keeps this short.
"""
from __future__ import annotations

from typing import List

_DATA = (19, 34, 55, 80, 108)          # data codewords per version, level L
_ECC = (7, 10, 15, 20, 26)
_REMAINDER = (0, 7, 7, 7, 7)

_EXP, _LOG = [0] * 512, [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i], _LOG[_x] = _x, _i
    _x = (_x << 1) ^ (0x11D if _x & 0x80 else 0)
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]

_MASKS = (
    lambda r, c: (r + c) % 2 == 0, lambda r, c: r % 2 == 0, lambda r, c: c % 3 == 0,
    lambda r, c: (r + c) % 3 == 0, lambda r, c: (r // 2 + c // 3) % 2 == 0,
    lambda r, c: r * c % 2 + r * c % 3 == 0, lambda r, c: (r * c % 2 + r * c % 3) % 2 == 0,
    lambda r, c: ((r + c) % 2 + r * c % 3) % 2 == 0,
)


def _ecc(data: List[int], count: int) -> List[int]:
    generator = [1]
    for i in range(count):
        generator = [(a and _EXP[_LOG[a] + i]) ^ b
                     for a, b in zip([0] + generator, generator + [0])]
    rest = [0] * count
    for byte in data:
        factor = byte ^ rest.pop(0)
        rest.append(0)
        if factor:
            rest = [r ^ (g and _EXP[_LOG[g] + _LOG[factor]]) for r, g in zip(rest, generator[1:])]
    return rest


def _format_bits(mask: int) -> int:
    data = 0b01 << 3 | mask                                  # 01 = level L
    rest = data << 10
    for i in range(4, -1, -1):
        if rest >> (i + 10) & 1:
            rest ^= 0b10100110111 << i
    return (data << 10 | rest) ^ 0b101010000010010


def _penalty(grid: List[List[bool]]) -> int:
    size, score = len(grid), 0
    for lines in (grid, [list(column) for column in zip(*grid)]):
        for line in lines:
            run = 1
            for a, b in zip(line, line[1:] + [None]):
                if a == b:
                    run += 1
                else:
                    score += run - 2 if run >= 5 else 0
                    run = 1
            text = "".join("1" if cell else "0" for cell in line)
            score += 40 * sum(text[i:i + 11] in ("10111010000", "00001011101") for i in range(size - 10))
    for r in range(size - 1):
        for c in range(size - 1):
            score += 3 * (grid[r][c] == grid[r][c + 1] == grid[r + 1][c] == grid[r + 1][c + 1])
    dark = sum(map(sum, grid)) * 100 / size ** 2
    return score + 10 * int(abs(dark - 50) // 5)


def encode(text: str) -> List[List[bool]]:
    """The code as rows of modules (True = dark), without the quiet zone."""
    raw = text.encode("utf-8")
    version = next((v for v in range(1, 6) if len(raw) + 2 <= _DATA[v - 1]), 0)
    if not version:
        raise ValueError("too long for a small QR code")
    capacity = _DATA[version - 1]
    bits = "0100" + f"{len(raw):08b}" + "".join(f"{byte:08b}" for byte in raw)
    bits += "0" * min(4, capacity * 8 - len(bits))
    bits += "0" * (-len(bits) % 8)
    words = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    words += [(0xEC, 0x11)[i % 2] for i in range(capacity - len(words))]
    words += _ecc(words, _ECC[version - 1])
    stream = "".join(f"{word:08b}" for word in words) + "0" * _REMAINDER[version - 1]

    size = 17 + 4 * version
    grid = [[False] * size for _ in range(size)]
    fixed = [[False] * size for _ in range(size)]

    def put(r: int, c: int, dark: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            grid[r][c], fixed[r][c] = bool(dark), True

    for i in range(size):                                    # timing patterns
        put(6, i, i % 2 == 0)
        put(i, 6, i % 2 == 0)
    for row, column in ((3, 3), (3, size - 4), (size - 4, 3)):     # finders and separators
        for dr in range(-4, 5):
            for dc in range(-4, 5):
                put(row + dr, column + dc, max(abs(dr), abs(dc)) not in (2, 4))
    if version > 1:                                          # alignment pattern
        for dr in range(-2, 3):
            for dc in range(-2, 3):
                put(size - 7 + dr, size - 7 + dc, max(abs(dr), abs(dc)) != 1)

    def put_format(mask: int) -> None:
        bits15 = _format_bits(mask)
        for i in range(15):
            dark = bits15 >> i & 1
            put(i if i < 6 else i + 1 if i < 8 else size - 15 + i, 8, dark)
            put(8, size - 1 - i if i < 8 else 7 if i == 8 else 14 - i, dark)
        put(size - 8, 8, True)

    put_format(0)                                            # reserves the modules
    path = iter(stream)
    column, upward = size - 1, True
    while column > 0:
        if column == 6:
            column -= 1
        for r in (range(size - 1, -1, -1) if upward else range(size)):
            for c in (column, column - 1):
                if not fixed[r][c]:
                    grid[r][c] = next(path) == "1"
        column, upward = column - 2, not upward

    best = None
    unmasked = [row[:] for row in grid]
    for mask, rule in enumerate(_MASKS):
        for r in range(size):
            for c in range(size):
                if not fixed[r][c]:
                    grid[r][c] = unmasked[r][c] ^ rule(r, c)
        put_format(mask)
        score = _penalty(grid)
        if best is None or score < best[0]:
            best = (score, [row[:] for row in grid])
    return best[1]

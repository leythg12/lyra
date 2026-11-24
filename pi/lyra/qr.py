"""Pure-python QR Code encoder (ISO/IEC 18004) → SVG. Stdlib only.

Scope: byte mode (UTF-8), error-correction level M, versions 1–10 (up to 213 bytes), automatic
mask selection using the standard penalty rules. That covers claim URLs
(``https://music.leyth.dev/devices/claim?code=XXXX-XXXX`` is version 4).

Structure follows the reference algorithm (as popularised by Project Nayuki's encoder):
data bits → codewords → Reed–Solomon EC per block (GF(256), poly 0x11D) → interleave →
function patterns → zig-zag placement → mask → format/version information.
"""
from __future__ import annotations

from typing import Sequence

# Per version for ECC level M: (ec codewords per block, [(block count, data codewords per block), ...])
_ECC_M: dict[int, tuple[int, list[tuple[int, int]]]] = {
    1: (10, [(1, 16)]),
    2: (16, [(1, 28)]),
    3: (26, [(1, 44)]),
    4: (18, [(2, 32)]),
    5: (24, [(2, 43)]),
    6: (16, [(4, 27)]),
    7: (18, [(4, 31)]),
    8: (22, [(2, 38), (2, 39)]),
    9: (22, [(3, 36), (2, 37)]),
    10: (26, [(4, 43), (1, 44)]),
}
_ALIGN: dict[int, list[int]] = {
    1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34],
    7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50],
}
MAX_VERSION = 10
_ECL_FORMAT_BITS = {"L": 1, "M": 0, "Q": 3, "H": 2}

# ---- GF(256) arithmetic ---------------------------------------------------------------------
_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def rs_generator(degree: int) -> list[int]:
    """Coefficients (highest first, leading 1 omitted) of prod_{i<degree} (x - α^i)."""
    g = [1]
    for i in range(degree):
        ng = [0] * (len(g) + 1)
        for j, c in enumerate(g):
            ng[j] ^= c
            ng[j + 1] ^= gf_mul(c, _EXP[i])
        g = ng
    return g[1:]


def rs_remainder(data: Sequence[int], degree: int) -> list[int]:
    gen = rs_generator(degree)
    rem = [0] * degree
    for b in data:
        factor = b ^ rem[0]
        rem = rem[1:] + [0]
        for i, g in enumerate(gen):
            rem[i] ^= gf_mul(g, factor)
    return rem


# ---- data encoding --------------------------------------------------------------------------
def data_capacity(version: int) -> int:
    _, groups = _ECC_M[version]
    return sum(n * k for n, k in groups)


def choose_version(nbytes: int) -> int:
    for v in range(1, MAX_VERSION + 1):
        count_bits = 8 if v < 10 else 16
        if 4 + count_bits + 8 * nbytes <= data_capacity(v) * 8:
            return v
    raise ValueError(f"data too long for a version ≤{MAX_VERSION} QR code ({nbytes} bytes)")


def encode_data(payload: bytes, version: int) -> list[int]:
    """Mode indicator + count + bytes + terminator + pad → data codewords."""
    bits: list[int] = []

    def put(val: int, n: int) -> None:
        bits.extend((val >> i) & 1 for i in range(n - 1, -1, -1))

    put(0b0100, 4)
    put(len(payload), 8 if version < 10 else 16)
    for b in payload:
        put(b, 8)
    cap = data_capacity(version) * 8
    if len(bits) > cap:
        raise ValueError("payload does not fit")
    put(0, min(4, cap - len(bits)))
    put(0, (-len(bits)) % 8)
    pad = 0xEC
    while len(bits) < cap:
        put(pad, 8)
        pad ^= 0xEC ^ 0x11
    return [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]


def add_ecc_and_interleave(data: list[int], version: int) -> list[int]:
    ec_len, groups = _ECC_M[version]
    blocks: list[list[int]] = []
    pos = 0
    for count, size in groups:
        for _ in range(count):
            blocks.append(data[pos:pos + size])
            pos += size
    ecs = [rs_remainder(b, ec_len) for b in blocks]
    out: list[int] = []
    for i in range(max(len(b) for b in blocks)):
        for b in blocks:
            if i < len(b):
                out.append(b[i])
    for i in range(ec_len):
        for e in ecs:
            out.append(e[i])
    return out


# ---- matrix ---------------------------------------------------------------------------------
def format_bits(ecl: str, mask: int) -> int:
    data = (_ECL_FORMAT_BITS[ecl] << 3) | mask
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return ((data << 10) | (rem & 0x3FF)) ^ 0x5412


def version_bits(version: int) -> int:
    rem = version
    for _ in range(12):
        rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
    return (version << 12) | (rem & 0xFFF)


_MASKS = [
    lambda r, c: (r + c) % 2 == 0,
    lambda r, c: r % 2 == 0,
    lambda r, c: c % 3 == 0,
    lambda r, c: (r + c) % 3 == 0,
    lambda r, c: (r // 2 + c // 3) % 2 == 0,
    lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
    lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
    lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0,
]


class QrCode:
    """A finished QR symbol. ``modules[row][col]`` is True for dark."""

    def __init__(self, version: int, mask: int, modules: list[list[bool]], is_function: list[list[bool]]):
        self.version = version
        self.mask = mask
        self.size = len(modules)
        self.modules = modules
        self.is_function = is_function

    def to_svg(self, border: int = 4, dark: str = "#000", light: str = "#fff") -> str:
        n = self.size + 2 * border
        parts = []
        for r in range(self.size):
            c = 0
            while c < self.size:
                if self.modules[r][c]:
                    start = c
                    while c < self.size and self.modules[r][c]:
                        c += 1
                    parts.append(f"M{start + border},{r + border}h{c - start}v1h-{c - start}z")
                else:
                    c += 1
        return ('<?xml version="1.0" encoding="UTF-8"?>\n'
                f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n} {n}" '
                f'width="{n * 8}" height="{n * 8}" shape-rendering="crispEdges">'
                f'<rect width="{n}" height="{n}" fill="{light}"/>'
                f'<path d="{"".join(parts)}" fill="{dark}"/></svg>\n')


def _function_patterns(version: int) -> tuple[list[list[bool]], list[list[bool]]]:
    size = 17 + 4 * version
    mods = [[False] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]

    def setf(x: int, y: int, dark: bool) -> None:
        mods[y][x] = dark
        func[y][x] = True

    for i in range(size):  # timing patterns
        setf(6, i, i % 2 == 0)
        setf(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):  # finders + separators
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    d = max(abs(dx), abs(dy))
                    setf(x, y, d not in (2, 4))
    align = _ALIGN[version]
    n = len(align)
    for i in range(n):
        for j in range(n):
            if (i == 0 and j == 0) or (i == 0 and j == n - 1) or (i == n - 1 and j == 0):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    setf(align[i] + dx, align[j] + dy, max(abs(dx), abs(dy)) != 1)
    # reserve format areas (filled later) + dark module
    for i in range(9):
        if i != 6:  # (8,6)/(6,8) belong to the timing patterns
            setf(8, i, False)
            setf(i, 8, False)
    for i in range(8):
        setf(size - 1 - i, 8, False)
        setf(8, size - 1 - i, False)
    setf(8, size - 8, True)
    if version >= 7:
        bits = version_bits(version)
        for i in range(18):
            bit = (bits >> i) & 1 == 1
            a, b = size - 11 + i % 3, i // 3
            setf(a, b, bit)
            setf(b, a, bit)
    return mods, func


def _draw_format(mods: list[list[bool]], mask: int) -> None:
    size = len(mods)
    bits = format_bits("M", mask)

    def bit(i: int) -> bool:
        return (bits >> i) & 1 == 1

    def set_(x: int, y: int, v: bool) -> None:
        mods[y][x] = v

    for i in range(6):
        set_(8, i, bit(i))
    set_(8, 7, bit(6))
    set_(8, 8, bit(7))
    set_(7, 8, bit(8))
    for i in range(9, 15):
        set_(14 - i, 8, bit(i))
    for i in range(8):
        set_(size - 1 - i, 8, bit(i))
    for i in range(8, 15):
        set_(8, size - 15 + i, bit(i))
    set_(8, size - 8, True)


def placement_order(size: int, func: list[list[bool]]) -> list[tuple[int, int]]:
    """(x, y) of every data module in the standard zig-zag order."""
    order = []
    right = size - 1
    while right >= 1:
        if right == 6:
            right = 5
        for vert in range(size):
            for j in range(2):
                x = right - j
                upward = ((right + 1) & 2) == 0
                y = size - 1 - vert if upward else vert
                if not func[y][x]:
                    order.append((x, y))
        right -= 2
    return order


def _penalty(m: list[list[bool]]) -> int:
    size = len(m)
    score = 0
    lines = [row for row in m] + [[m[r][c] for r in range(size)] for c in range(size)]
    pat1 = [True, False, True, True, True, False, True, False, False, False, False]
    pat2 = pat1[::-1]
    for line in lines:
        run, prev = 0, None
        for v in line:
            if v == prev:
                run += 1
            else:
                if run >= 5:
                    score += 3 + run - 5
                run, prev = 1, v
        if run >= 5:
            score += 3 + run - 5
        for i in range(size - 10):
            seg = line[i:i + 11]
            if seg == pat1 or seg == pat2:
                score += 40
    for r in range(size - 1):
        for c in range(size - 1):
            v = m[r][c]
            if v == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1]:
                score += 3
    dark = sum(sum(1 for v in row if v) for row in m)
    total = size * size
    k = (abs(dark * 20 - total * 10) + total - 1) // total - 1
    score += max(0, k) * 10
    return score


def encode(text: str | bytes, mask: int | None = None) -> QrCode:
    payload = text.encode("utf-8") if isinstance(text, str) else bytes(text)
    version = choose_version(len(payload))
    codewords = add_ecc_and_interleave(encode_data(payload, version), version)
    base, func = _function_patterns(version)
    size = len(base)
    order = placement_order(size, func)
    bits = [(codewords[i >> 3] >> (7 - (i & 7))) & 1 == 1 for i in range(len(codewords) * 8)]
    best = None
    for msk in ([mask] if mask is not None else range(8)):
        mods = [row[:] for row in base]
        fn = _MASKS[msk]
        for k, (x, y) in enumerate(order):
            v = bits[k] if k < len(bits) else False  # remainder bits are 0
            mods[y][x] = v ^ fn(y, x)
        _draw_format(mods, msk)
        p = _penalty(mods)
        if best is None or p < best[0]:
            best = (p, msk, mods)
    assert best is not None
    return QrCode(version, best[1], best[2], func)


def svg(text: str | bytes, border: int = 4) -> str:
    return encode(text).to_svg(border=border)

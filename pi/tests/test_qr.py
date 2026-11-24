"""QR encoder verification.

Level of verification (honest summary):
* Reed–Solomon output is checked against the published worked example (thonky.com QR tutorial,
  "HELLO WORLD" 1-M: data → EC codewords 196 35 39 119 235 215 231 226 93 23).
* Format-information strings for level M (all 8 masks) and L/mask 4, and the version-7
  information string, are checked against the ISO 18004 tables.
* Every generated symbol is structurally checked (finder/separator/timing/dark module, both
  format copies equal and decode to M + the chosen mask) and then *decoded* by an independent
  decoder in this file: unmask, read codewords in zig-zag order, de-interleave, verify the RS
  syndromes are zero with a separately built GF(256), parse byte mode and compare the payload.
* Not done here: scanning with a real camera/decoder library (none is installed offline). The
  module placement order is the one piece shared between encoder and test decoder.
"""
from __future__ import annotations

import unittest

from lyra import qr

# independent GF(256) for syndrome checks
EXP = [0] * 512
x = 1
for i in range(255):
    EXP[i] = x
    x <<= 1
    if x & 0x100:
        x ^= 0x11D
for i in range(255, 512):
    EXP[i] = EXP[i - 255]
LOG = {EXP[i]: i for i in range(255)}


def mul(a, b):
    return 0 if a == 0 or b == 0 else EXP[LOG[a] + LOG[b]]


def syndromes(codeword, n_ec):
    out = []
    for i in range(n_ec):
        a = EXP[i]
        s = 0
        for c in codeword:
            s = mul(s, a) ^ c
        out.append(s)
    return out


FORMAT_M = ["101010000010010", "101000100100101", "101111001111100", "101101101001011",
            "100010111111001", "100000011001110", "100111110010111", "100101010100000"]
REMAINDER_BITS = {1: 0, 2: 7, 3: 7, 4: 7, 5: 7, 6: 7, 7: 0, 8: 0, 9: 0, 10: 0}
TOTAL_CODEWORDS = {1: 26, 2: 44, 3: 70, 4: 100, 5: 134, 6: 172, 7: 196, 8: 242, 9: 292, 10: 346}


def read_format(m):
    size = len(m)
    a = [m[i][8] for i in range(6)] + [m[7][8], m[8][8], m[8][7]] + [m[8][14 - i] for i in range(9, 15)]
    b = [m[8][size - 1 - i] for i in range(8)] + [m[size - 15 + i][8] for i in range(8, 15)]
    to_int = lambda bits: sum(1 << i for i, v in enumerate(bits) if v)  # noqa: E731
    return to_int(a), to_int(b)


def decode(code):
    m, size, v = code.modules, code.size, code.version
    fa, fb = read_format(m)
    assert fa == fb, "format copies differ"
    fmt = format(fa, "015b")
    mask = FORMAT_M.index(fmt)  # raises if not a level-M format string
    masks = [lambda r, c: (r + c) % 2 == 0, lambda r, c: r % 2 == 0, lambda r, c: c % 3 == 0,
             lambda r, c: (r + c) % 3 == 0, lambda r, c: (r // 2 + c // 3) % 2 == 0,
             lambda r, c: (r * c) % 2 + (r * c) % 3 == 0, lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
             lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0]
    order = qr.placement_order(size, code.is_function)
    assert len(order) == TOTAL_CODEWORDS[v] * 8 + REMAINDER_BITS[v], "wrong number of data modules"
    bits = [m[y][xx] ^ masks[mask](y, xx) for (xx, y) in order]
    cws = [int("".join("1" if b else "0" for b in bits[i:i + 8]), 2) for i in range(0, TOTAL_CODEWORDS[v] * 8, 8)]
    ec_len, groups = qr._ECC_M[v]
    sizes = [k for n, k in groups for _ in range(n)]
    blocks = [[] for _ in sizes]
    pos = 0
    for i in range(max(sizes)):
        for bi, k in enumerate(sizes):
            if i < k:
                blocks[bi].append(cws[pos])
                pos += 1
    ecs = [[] for _ in sizes]
    for i in range(ec_len):
        for bi in range(len(sizes)):
            ecs[bi].append(cws[pos])
            pos += 1
    for bi in range(len(sizes)):
        assert syndromes(blocks[bi] + ecs[bi], ec_len) == [0] * ec_len, "RS syndrome non-zero"
    data = [b for blk in blocks for b in blk]
    dbits = "".join(format(b, "08b") for b in data)
    assert dbits[:4] == "0100", "not byte mode"
    nlen = 8 if v < 10 else 16
    n = int(dbits[4:4 + nlen], 2)
    start = 4 + nlen
    return bytes(int(dbits[start + 8 * i:start + 8 * i + 8], 2) for i in range(n)), mask


class QrTests(unittest.TestCase):
    def test_reed_solomon_known_vector(self):
        data = [32, 91, 11, 120, 209, 114, 220, 77, 67, 64, 236, 17, 236, 17, 236, 17]
        self.assertEqual(qr.rs_remainder(data, 10), [196, 35, 39, 119, 235, 215, 231, 226, 93, 23])

    def test_format_and_version_tables(self):
        self.assertEqual([format(qr.format_bits("M", k), "015b") for k in range(8)], FORMAT_M)
        self.assertEqual(format(qr.format_bits("L", 4), "015b"), "110011000101111")
        self.assertEqual(format(qr.version_bits(7), "018b"), "000111110010010100")

    def test_version_selection(self):
        self.assertEqual(qr.choose_version(14), 1)
        self.assertEqual(qr.choose_version(15), 2)
        self.assertEqual(qr.choose_version(62), 4)
        self.assertEqual(qr.choose_version(213), 10)
        with self.assertRaises(ValueError):
            qr.choose_version(214)

    def _structure(self, code):
        m, n = code.modules, code.size
        self.assertEqual(n, 17 + 4 * code.version)
        finder = ["1111111", "1000001", "1011101", "1011101", "1011101", "1000001", "1111111"]
        for (r0, c0) in ((0, 0), (0, n - 7), (n - 7, 0)):
            got = ["".join("1" if m[r0 + r][c0 + c] else "0" for c in range(7)) for r in range(7)]
            self.assertEqual(got, finder)
        for i in range(8):  # separators
            self.assertFalse(m[7][i])
            self.assertFalse(m[i][7])
            self.assertFalse(m[7][n - 1 - i])
            self.assertFalse(m[n - 8][i])
        for i in range(8, n - 8):  # timing
            self.assertEqual(m[6][i], i % 2 == 0)
            self.assertEqual(m[i][6], i % 2 == 0)
        self.assertTrue(m[n - 8][8])  # dark module

    def test_roundtrip_decode(self):
        samples = ["https://music.leyth.dev/devices/claim?code=ABCD-EFGH", "A", "HELLO WORLD",
                   "LYRA ✓ ünïcødé", "x" * 120, "y" * 213]
        for s in samples:
            code = qr.encode(s)
            self._structure(code)
            payload, mask = decode(code)
            self.assertEqual(payload.decode("utf-8"), s)
            self.assertEqual(mask, code.mask)
        for k in range(8):  # every mask decodes
            code = qr.encode("mask test", mask=k)
            self.assertEqual(decode(code), (b"mask test", k))

    def test_version_info_placed_for_v7_plus(self):
        code = qr.encode("z" * 130)
        self.assertGreaterEqual(code.version, 7)
        n = code.size
        bits = qr.version_bits(code.version)
        for i in range(18):
            a, b = n - 11 + i % 3, i // 3
            self.assertEqual(code.modules[b][a], bool((bits >> i) & 1))
            self.assertEqual(code.modules[a][b], bool((bits >> i) & 1))

    def test_svg(self):
        s = qr.svg("https://music.leyth.dev/devices/claim?code=ABCD-EFGH")
        self.assertTrue(s.startswith("<?xml"))
        self.assertIn('viewBox="0 0 41 41"', s)  # version 4 (33) + 2*4 border
        self.assertNotIn("<script", s)


if __name__ == "__main__":
    unittest.main()

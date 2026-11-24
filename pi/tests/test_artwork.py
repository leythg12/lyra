"""Embedded artwork extraction for music/local (stdlib ID3v2 / FLAC parsers) with synthetic files."""
from __future__ import annotations

import hashlib
import struct
import tempfile
import unittest
from pathlib import Path

from lyra.player import artwork as art

from tests.player_fixtures import Env

JPEG = b"\xff\xd8\xff\xe0" + b"\x00\x10JFIF\x00" + b"j" * 200 + b"\xff\xd9"
PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 120
WEBP = b"RIFF\x20\x00\x00\x00WEBPVP8 " + b"w" * 40
MP3_AUDIO = b"\xff\xfb\x90\x64" + b"\x00" * 400


def syncsafe(n: int) -> bytes:
    return bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])


def apic_body(img: bytes, ptype: int = 3, mime: bytes = b"image/jpeg", enc: int = 0, desc: bytes = b"cover") -> bytes:
    if enc in (1, 2):
        d = desc.decode().encode("utf-16-le") + b"\x00\x00"
    else:
        d = desc + b"\x00"
    return bytes([enc]) + mime + b"\x00" + bytes([ptype]) + d + img


def frame(fid: bytes, body: bytes, major: int = 3, flags: int = 0) -> bytes:
    size = syncsafe(len(body)) if major == 4 else len(body).to_bytes(4, "big")
    return fid + size + flags.to_bytes(2, "big") + body


def id3(frames: bytes, major: int = 3, flags: int = 0, padding: int = 32) -> bytes:
    body = frames + b"\x00" * padding
    return b"ID3" + bytes([major, 0, flags]) + syncsafe(len(body)) + body


def flac(pictures: list[tuple[int, bytes]], with_streaminfo: bool = True) -> bytes:
    blocks = []
    if with_streaminfo:
        blocks.append((0, b"\x00" * 34))
    blocks.append((4, b"\x05\x00\x00\x00lyra!\x00\x00\x00\x00"))  # vorbis comment
    for ptype, img in pictures:
        mime = b"image/png" if img.startswith(b"\x89PNG") else b"image/jpeg"
        body = struct.pack(">I", ptype) + struct.pack(">I", len(mime)) + mime + struct.pack(">I", 4) + b"desc" \
            + struct.pack(">IIII", 1, 1, 24, 0) + struct.pack(">I", len(img)) + img
        blocks.append((6, body))
    out = b"fLaC"
    for i, (t, body) in enumerate(blocks):
        last = 0x80 if i == len(blocks) - 1 else 0
        out += bytes([last | t]) + len(body).to_bytes(3, "big") + body
    return out + b"\xff\xf8" + b"\x00" * 100


class ExtractTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def put(self, name: str, data: bytes) -> Path:
        p = self.dir / name
        p.write_bytes(data)
        return p

    def x(self, name: str, data: bytes) -> bytes | None:
        return art.extract_artwork(self.put(name, data), use_mutagen=False)

    def test_id3v23_apic(self) -> None:
        tag = id3(frame(b"TIT2", b"\x00Song") + frame(b"APIC", apic_body(JPEG)))
        self.assertEqual(self.x("a.mp3", tag + MP3_AUDIO), JPEG)

    def test_id3v23_utf16_description_and_png(self) -> None:
        tag = id3(frame(b"APIC", apic_body(PNG, mime=b"image/png", enc=1, desc=b"Front")))
        self.assertEqual(self.x("a.mp3", tag + MP3_AUDIO), PNG)

    def test_id3v24_syncsafe_unsync_and_data_length(self) -> None:
        body = apic_body(JPEG)
        unsynced = body.replace(b"\xff", b"\xff\x00")
        payload = syncsafe(len(body)) + unsynced
        tag = id3(frame(b"TIT2", b"\x03Song", major=4) + frame(b"APIC", payload, major=4, flags=0x0003), major=4)
        self.assertEqual(self.x("a.mp3", tag + MP3_AUDIO), JPEG)

    def test_id3v23_tag_level_unsync(self) -> None:
        raw_frames = frame(b"APIC", apic_body(JPEG))
        tag = id3(raw_frames.replace(b"\xff", b"\xff\x00"), flags=0x80)
        self.assertEqual(self.x("a.mp3", tag + MP3_AUDIO), JPEG)

    def test_id3v22_pic(self) -> None:
        body = b"\x00" + b"PNG" + b"\x03" + b"d\x00" + PNG
        f = b"PIC" + len(body).to_bytes(3, "big") + body
        self.assertEqual(self.x("a.mp3", id3(f, major=2) + MP3_AUDIO), PNG)

    def test_front_cover_preferred(self) -> None:
        tag = id3(frame(b"APIC", apic_body(PNG, ptype=4, mime=b"image/png")) + frame(b"APIC", apic_body(JPEG, ptype=3)))
        self.assertEqual(self.x("a.mp3", tag + MP3_AUDIO), JPEG)
        tag = id3(frame(b"APIC", apic_body(PNG, ptype=4, mime=b"image/png")))
        self.assertEqual(self.x("b.mp3", tag + MP3_AUDIO), PNG)  # first valid when no front cover

    def test_flac_picture_block(self) -> None:
        self.assertEqual(self.x("a.flac", flac([(3, PNG)])), PNG)
        self.assertEqual(self.x("b.flac", flac([(0, JPEG), (3, PNG)])), PNG)
        self.assertIsNone(self.x("c.flac", flac([])))

    def test_flac_with_leading_id3_tag(self) -> None:
        tag = id3(frame(b"TIT2", b"\x00Song"))
        self.assertEqual(self.x("a.flac", tag + flac([(3, JPEG)])), JPEG)

    def test_webp_accepted(self) -> None:
        tag = id3(frame(b"APIC", apic_body(WEBP, mime=b"image/webp")))
        self.assertEqual(self.x("a.mp3", tag + MP3_AUDIO), WEBP)

    def test_rejects_non_images_and_oversized(self) -> None:
        gif = b"GIF89a" + b"g" * 50
        self.assertIsNone(self.x("a.mp3", id3(frame(b"APIC", apic_body(gif, mime=b"image/gif"))) + MP3_AUDIO))
        # MIME lies: says png, bytes are not an image
        self.assertIsNone(self.x("b.mp3", id3(frame(b"APIC", apic_body(b"<html>", mime=b"image/png"))) + MP3_AUDIO))
        big = b"\xff\xd8\xff" + b"\x00" * art.MAX_IMAGE_BYTES
        self.assertIsNone(self.x("c.flac", flac([(3, big)])))

    def test_malformed_files_never_raise(self) -> None:
        cases = {
            "empty.mp3": b"",
            "noid3.mp3": MP3_AUDIO,
            "trunc.mp3": id3(frame(b"APIC", apic_body(JPEG)))[:30],
            "badsize.mp3": b"ID3\x03\x00\x00\x7f\x7f\x7f\x7f" + b"APIC\xff\xff\xff\xff\x00\x00",
            "garbage.mp3": b"ID3\x03\x00\x00\x00\x00\x01\x00" + bytes(range(256)) * 2,
            "trunc.flac": flac([(3, PNG)])[:60],
            "huge-block.flac": b"fLaC\x86\xff\xff\xff" + b"\x00" * 20,
            "notflac.flac": b"OggS" + b"\x00" * 100,
        }
        for name, data in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.x(name, data))
        self.assertIsNone(art.extract_artwork(self.dir / "missing.mp3", use_mutagen=False))

    def test_parse_flac_picture_truncated(self) -> None:
        self.assertIsNone(art.parse_flac_picture(b"\x00\x00\x00\x03\x00\x00"))

    def test_store_is_content_addressed_and_idempotent(self) -> None:
        d = self.dir / "artwork"
        sha, rel = art.store_artwork(d, JPEG)
        self.assertEqual(sha, hashlib.sha256(JPEG).hexdigest())
        self.assertEqual(rel, f"artwork/{sha}.jpg")
        self.assertEqual((d / f"{sha}.jpg").read_bytes(), JPEG)
        self.assertEqual(art.store_artwork(d, JPEG), (sha, rel))
        self.assertEqual(sorted(p.name for p in d.iterdir()), [f"{sha}.jpg"])  # no temp leftovers
        with self.assertRaises(ValueError):
            art.store_artwork(d, b"not an image")


class ScanIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.env = Env()
        self.lib = self.env.library
        self.loc = self.env.paths.music_local

    def tearDown(self) -> None:
        self.env.close()

    def by_title(self) -> dict:
        items, _ = self.lib.tracks()
        return {t["title"]: t for t in items}

    def test_scan_extracts_artwork_and_dedupes(self) -> None:
        (self.loc / "Band - With Cover.mp3").write_bytes(id3(frame(b"APIC", apic_body(JPEG))) + MP3_AUDIO)
        (self.loc / "Album").mkdir()
        (self.loc / "Album" / "01 Band - Same Cover.flac").write_bytes(flac([(3, JPEG)]))
        (self.loc / "Band - No Cover.mp3").write_bytes(MP3_AUDIO + b"x")
        self.assertEqual(self.lib.scan_local()["added"], 3)
        t = self.by_title()
        self.assertTrue(t["With Cover"]["has_artwork"])
        self.assertTrue(t["Same Cover"]["has_artwork"])
        self.assertFalse(t["No Cover"]["has_artwork"])
        p = self.lib.artwork_file(t["With Cover"]["id"])
        self.assertIsNotNone(p)
        self.assertEqual(p.read_bytes(), JPEG)
        self.assertEqual(p, self.lib.artwork_file(t["Same Cover"]["id"]))
        self.assertEqual(len(list(self.env.paths.artwork.glob("*.jpg"))), 1)  # content addressed
        row = self.env.db.one("SELECT artwork_sha256, artwork_path FROM tracks WHERE id=?", (t["With Cover"]["id"],))
        self.assertEqual(row["artwork_sha256"], hashlib.sha256(JPEG).hexdigest())
        self.assertEqual(row["artwork_path"], f"artwork/{row['artwork_sha256']}.jpg")

    def test_changed_file_updates_artwork(self) -> None:
        f = self.loc / "Band - Song.mp3"
        f.write_bytes(id3(frame(b"APIC", apic_body(JPEG))) + MP3_AUDIO)
        self.lib.scan_local()
        tid = self.by_title()["Song"]["id"]
        f.write_bytes(id3(frame(b"APIC", apic_body(PNG, mime=b"image/png"))) + MP3_AUDIO + b"longer")
        self.assertEqual(self.lib.scan_local()["updated"], 1)
        self.assertEqual(self.lib.artwork_file(tid).read_bytes(), PNG)
        f.write_bytes(MP3_AUDIO + b"no art any more, different size")
        self.lib.scan_local()
        self.assertIsNone(self.lib.artwork_file(tid))

    def test_backfills_tracks_scanned_before_artwork_support(self) -> None:
        f = self.loc / "Band - Old.mp3"
        f.write_bytes(id3(frame(b"APIC", apic_body(JPEG))) + MP3_AUDIO)
        self.lib.scan_local()
        tid = self.by_title()["Old"]["id"]
        self.env.db.execute("UPDATE tracks SET artwork_sha256=NULL, artwork_path=NULL WHERE id=?", (tid,))
        fresh = type(self.lib)(self.env.db, self.env.paths)  # new process: backfill once
        fresh.scan_local()
        self.assertIsNotNone(fresh.artwork_file(tid))
        # files without artwork are not re-parsed on every rescan within the same process
        (self.loc / "Band - Plain.mp3").write_bytes(MP3_AUDIO + b"plain")
        fresh.scan_local()
        self.assertIn("local/Band - Plain.mp3", fresh._art_tried)
        self.assertEqual(fresh.scan_local()["updated"], 0)


if __name__ == "__main__":
    unittest.main()

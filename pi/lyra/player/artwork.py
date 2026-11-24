"""Embedded cover art for files in ``music/local/`` (stdlib only; mutagen used when installed).

Supported without dependencies:
* ID3v2.2 ``PIC`` and ID3v2.3 / v2.4 ``APIC`` frames (MP3, and FLAC/WAV files with a leading ID3
  tag), including tag-level (v2.3) and frame-level (v2.4) unsynchronisation and the v2.4 data
  length indicator. Compressed or encrypted frames are skipped.
* FLAC ``METADATA_BLOCK_PICTURE`` (block type 6). Blocks are walked with seeks, so only the
  picture itself is read into memory.
With ``python3-mutagen`` also: MP4/M4A ``covr`` atoms and Ogg/Opus ``METADATA_BLOCK_PICTURE``.

Only JPEG, PNG and WebP images up to :data:`MAX_IMAGE_BYTES` are accepted. The format is decided
by the magic bytes, never by the MIME string in the file. Pictures are stored content-addressed
as ``artwork/<sha256>.<ext>`` (same layout as artwork synced from the cloud), written atomically.
A front cover (picture type 3) is preferred; otherwise the first valid picture wins.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import struct
from pathlib import Path
from typing import BinaryIO, Iterator

log = logging.getLogger("lyra.player.artwork")

MAX_IMAGE_BYTES = 5 * 1024 * 1024      # same limit as cloud artwork uploads
MAX_ID3_TAG_BYTES = 8 * 1024 * 1024    # larger tags are skipped (bounded memory during scans)
MAX_FLAC_BLOCKS = 128
FRONT_COVER = 3


def sniff_image(data: bytes) -> str | None:
    """File extension for JPEG/PNG/WebP magic bytes, else None."""
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def _ok(data: bytes | None) -> bool:
    return bool(data) and len(data) <= MAX_IMAGE_BYTES and sniff_image(data) is not None  # type: ignore[arg-type]


def _syncsafe(b: bytes) -> int:
    return (b[0] & 0x7F) << 21 | (b[1] & 0x7F) << 14 | (b[2] & 0x7F) << 7 | (b[3] & 0x7F)


def _deunsync(b: bytes) -> bytes:
    return b.replace(b"\xff\x00", b"\xff")


def _skip_text(body: bytes, pos: int, encoding: int) -> int:
    """Index just after the NUL terminator of a string starting at ``pos``."""
    if encoding in (1, 2):  # UTF-16: two-byte aligned terminator
        i = pos
        while i + 1 < len(body):
            if body[i] == 0 and body[i + 1] == 0:
                return i + 2
            i += 2
        return len(body)
    end = body.find(b"\x00", pos)
    return len(body) if end < 0 else end + 1


def _apic(body: bytes, v22: bool) -> tuple[int, bytes] | None:
    if len(body) < 6:
        return None
    enc = body[0]
    if v22:
        pos = 4  # 3-char image format ("JPG"/"PNG")
    else:
        end = body.find(b"\x00", 1)
        if end < 0:
            return None
        pos = end + 1
    if pos >= len(body):
        return None
    ptype = body[pos]
    pos = _skip_text(body, pos + 1, enc)
    return ptype, body[pos:]


def _id3_frames(tag: bytes, major: int) -> Iterator[tuple[int, bytes]]:
    """(picture_type, image bytes) for every picture frame in an ID3v2 tag body."""
    pos, n = 0, len(tag)
    hdr = 6 if major == 2 else 10
    while pos + hdr <= n:
        if major == 2:
            fid, size, flags = tag[pos:pos + 3], int.from_bytes(tag[pos + 3:pos + 6], "big"), 0
        else:
            fid = tag[pos:pos + 4]
            raw = tag[pos + 4:pos + 8]
            size = _syncsafe(raw) if major == 4 else int.from_bytes(raw, "big")
            flags = int.from_bytes(tag[pos + 8:pos + 10], "big")
        if not fid.strip(b"\x00") or size <= 0:
            return  # padding
        if not fid.isalnum():
            return  # garbage: stop rather than misparse
        body = tag[pos + hdr:pos + hdr + size]
        pos += hdr + size
        if fid not in (b"APIC", b"PIC"):
            continue
        if major == 4:
            if flags & 0x000C:  # compression / encryption
                continue
            if flags & 0x0002:
                body = _deunsync(body)
            if flags & 0x0001:  # data length indicator
                body = body[4:]
        elif major == 3:
            if flags & 0x00C0:  # compression / encryption
                continue
            if flags & 0x0020:  # grouping identity byte
                body = body[1:]
        pic = _apic(body, major == 2)
        if pic is not None:
            yield pic


def _read_id3(f: BinaryIO) -> tuple[list[tuple[int, bytes]], int]:
    """Pictures of an ID3v2 tag at the current position and the tag's total length (0 if none)."""
    start = f.tell()
    head = f.read(10)
    if len(head) < 10 or head[:3] != b"ID3" or head[3] not in (2, 3, 4) or head[3] == 0xFF:
        f.seek(start)
        return [], 0
    major, flags = head[3], head[5]
    size = _syncsafe(head[6:10])
    total = 10 + size + (10 if major == 4 and flags & 0x10 else 0)  # v2.4 footer
    if size > MAX_ID3_TAG_BYTES:
        log.debug("ID3 tag of %d bytes skipped", size)
        return [], total
    tag = f.read(size)
    if flags & 0x80 and major in (2, 3):
        tag = _deunsync(tag)
    if flags & 0x40 and major in (3, 4) and len(tag) >= 4:  # extended header
        if major == 3:
            tag = tag[4 + int.from_bytes(tag[:4], "big"):]
        else:
            tag = tag[_syncsafe(tag[:4]):]
    return list(_id3_frames(tag, major)), total


def parse_flac_picture(block: bytes) -> tuple[int, bytes] | None:
    """Parse a FLAC PICTURE block body (also the base64 payload of Ogg METADATA_BLOCK_PICTURE)."""
    try:
        ptype, mlen = struct.unpack_from(">II", block, 0)
        pos = 8 + mlen
        (dlen,) = struct.unpack_from(">I", block, pos)
        pos += 4 + dlen + 16
        (size,) = struct.unpack_from(">I", block, pos)
        pos += 4
    except struct.error:
        return None
    data = block[pos:pos + size]
    return (ptype, data) if len(data) == size else None


def _read_flac(f: BinaryIO) -> list[tuple[int, bytes]]:
    if f.read(4) != b"fLaC":
        return []
    pics: list[tuple[int, bytes]] = []
    for _ in range(MAX_FLAC_BLOCKS):
        h = f.read(4)
        if len(h) < 4:
            break
        last, btype, length = h[0] & 0x80, h[0] & 0x7F, int.from_bytes(h[1:4], "big")
        if btype == 6 and length <= MAX_IMAGE_BYTES + 64 * 1024:
            pic = parse_flac_picture(f.read(length))
            if pic is not None:
                pics.append(pic)
        else:
            f.seek(length, os.SEEK_CUR)
        if last:
            break
    return pics


def _mutagen_pictures(path: Path) -> list[tuple[int, bytes]]:
    try:
        import mutagen  # type: ignore
    except Exception:  # noqa: BLE001 - optional dependency
        return []
    pics: list[tuple[int, bytes]] = []
    try:
        f = mutagen.File(str(path))
        if f is None:
            return []
        for p in getattr(f, "pictures", None) or []:  # FLAC
            pics.append((int(getattr(p, "type", 0)), bytes(p.data)))
        tags = getattr(f, "tags", None)
        if tags is not None and hasattr(tags, "get"):
            for c in tags.get("covr") or []:  # MP4
                pics.append((FRONT_COVER, bytes(c)))
            for b64 in tags.get("metadata_block_picture") or []:  # Ogg Vorbis / Opus
                try:
                    pic = parse_flac_picture(base64.b64decode(b64))
                except (ValueError, TypeError):
                    pic = None
                if pic is not None:
                    pics.append(pic)
            if hasattr(tags, "getall"):  # ID3 (mutagen.id3)
                for fr in tags.getall("APIC"):
                    pics.append((int(getattr(fr, "type", 0)), bytes(fr.data)))
    except Exception as e:  # noqa: BLE001 - mutagen raises many types on bad files
        log.debug("mutagen artwork failed on %s: %s", path.name, e)
    return pics


def _best(pics: list[tuple[int, bytes]]) -> bytes | None:
    valid = [(t, d) for t, d in pics if _ok(d)]
    for t, d in valid:
        if t == FRONT_COVER:
            return d
    return valid[0][1] if valid else None


def extract_artwork(path: str | os.PathLike[str], use_mutagen: bool = True) -> bytes | None:
    """Embedded cover image bytes of an audio file, or None. Never raises on bad input."""
    p = Path(path)
    pics: list[tuple[int, bytes]] = []
    try:
        with open(p, "rb") as f:
            pics, tag_len = _read_id3(f)
            if not _best(pics):
                f.seek(tag_len)
                pics = pics + _read_flac(f)
    except OSError as e:
        log.debug("cannot read artwork from %s: %s", p.name, e)
        return None
    except Exception as e:  # noqa: BLE001 - malformed files must never break a scan
        log.debug("artwork parse failed on %s: %s", p.name, e)
        pics = []
    best = _best(pics)
    if best is None and use_mutagen:
        best = _best(_mutagen_pictures(p))
    return best


def store_artwork(artwork_dir: Path, data: bytes) -> tuple[str, str]:
    """Write ``data`` to ``artwork_dir/<sha256>.<ext>`` (no-op if present).
    Returns ``(sha256, path relative to LYRA_ROOT)`` e.g. ``("ab..", "artwork/ab...jpg")``."""
    ext = sniff_image(data)
    if ext is None or len(data) > MAX_IMAGE_BYTES:
        raise ValueError("unsupported artwork")
    sha = hashlib.sha256(data).hexdigest()
    artwork_dir.mkdir(parents=True, exist_ok=True)
    dest = artwork_dir / f"{sha}.{ext}"
    if not dest.is_file():
        tmp = artwork_dir / f".{sha}.{os.getpid()}.tmp"
        try:
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, dest)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
    return sha, f"artwork/{sha}.{ext}"

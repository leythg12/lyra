import type { AudioFormat } from "@lyra/api-types";

// Magic-byte sniffing for audio (upload completion) and images (artwork).

function ascii(b: Uint8Array, off: number, s: string): boolean {
  if (b.length < off + s.length) return false;
  for (let i = 0; i < s.length; i++) if (b[off + i] !== s.charCodeAt(i)) return false;
  return true;
}

/** Size of an ID3v2 tag at offset 0 (header + body + optional footer), or 0. */
function id3Size(b: Uint8Array): number {
  if (!ascii(b, 0, "ID3") || b.length < 10) return 0;
  const flags = b[5];
  const size = ((b[6] & 0x7f) << 21) | ((b[7] & 0x7f) << 14) | ((b[8] & 0x7f) << 7) | (b[9] & 0x7f);
  return 10 + size + (flags & 0x10 ? 10 : 0);
}

function frameSync(b: Uint8Array, off: number): "mpeg" | "adts" | null {
  if (b.length < off + 2) return null;
  if (b[off] !== 0xff || (b[off + 1] & 0xe0) !== 0xe0) return null;
  const layer = (b[off + 1] >> 1) & 0x03;
  if ((b[off + 1] & 0xf0) === 0xf0 && layer === 0) return "adts"; // 12-bit sync, layer 00
  const version = (b[off + 1] >> 3) & 0x03;
  if (layer !== 0 && version !== 1) return "mpeg"; // layer I/II/III, version != reserved
  return null;
}

/**
 * Detect the container/codec from the first bytes of a file.
 * Returns null when the bytes match no supported format.
 */
export function sniffAudio(head: Uint8Array): AudioFormat | null {
  const skip = id3Size(head);
  if (skip > 0) {
    // ID3v2 prefix: look at what follows if we have it, otherwise assume MP3 (by far the common case).
    if (head.length <= skip + 4) return "mp3";
    const rest = head.subarray(skip);
    if (ascii(rest, 0, "fLaC")) return "flac";
    const fs = frameSync(rest, 0);
    if (fs === "adts") return "aac";
    return "mp3"; // ID3 + MPEG frames (or padding before the first frame)
  }
  if (ascii(head, 0, "fLaC")) return "flac";
  if (ascii(head, 0, "RIFF") && ascii(head, 8, "WAVE")) return "wav";
  if (ascii(head, 0, "RF64") && ascii(head, 8, "WAVE")) return "wav";
  if (ascii(head, 4, "ftyp")) return "aac";
  if (ascii(head, 0, "OggS")) return "ogg";
  const fs = frameSync(head, 0);
  if (fs === "adts") return "aac";
  if (fs === "mpeg") return "mp3";
  return null;
}

export type ImageMime = "image/jpeg" | "image/png" | "image/webp";

export function sniffImage(head: Uint8Array): ImageMime | null {
  if (head.length >= 3 && head[0] === 0xff && head[1] === 0xd8 && head[2] === 0xff) return "image/jpeg";
  if (head.length >= 8 && head[0] === 0x89 && ascii(head, 1, "PNG") && head[4] === 0x0d && head[5] === 0x0a && head[6] === 0x1a && head[7] === 0x0a) {
    return "image/png";
  }
  if (ascii(head, 0, "RIFF") && ascii(head, 8, "WEBP")) return "image/webp";
  return null;
}

export const IMAGE_EXT: Record<ImageMime, string> = { "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp" };

export const FORMAT_MIME: Record<string, string> = {
  mp3: "audio/mpeg",
  flac: "audio/flac",
  wav: "audio/wav",
  m4a: "audio/mp4",
  aac: "audio/aac",
  ogg: "audio/ogg",
  oga: "audio/ogg",
  opus: "audio/ogg",
};

// ---- video (v0.4) -----------------------------------------------------------------------------

export type VideoContainer = "isobmff" | "ebml";

/** ISO-BMFF / QuickTime top-level atoms a file may start with (old .mov files lack `ftyp`). */
const QT_ATOMS = ["ftyp", "moov", "mdat", "wide", "free", "skip", "pnot"];

/**
 * Container family from magic bytes: ISO-BMFF/QuickTime (mp4, mov: `ftyp` box at offset 4) or
 * EBML (mkv, webm: 1A 45 DF A3). Codec support is the device's business (it transcodes).
 */
export function sniffVideo(head: Uint8Array): VideoContainer | null {
  if (head.length >= 4 && head[0] === 0x1a && head[1] === 0x45 && head[2] === 0xdf && head[3] === 0xa3) return "ebml";
  if (ascii(head, 4, "ftyp")) return "isobmff";
  if (head.length >= 8 && QT_ATOMS.some((a) => ascii(head, 4, a))) {
    // QuickTime without ftyp: box size must be plausible (>= 8, or 0/1 = to-EOF / 64-bit size).
    const size = ((head[0] << 24) | (head[1] << 16) | (head[2] << 8) | head[3]) >>> 0;
    if (size === 0 || size === 1 || size >= 8) return "isobmff";
  }
  return null;
}

export const VIDEO_CONTAINER: Record<"mp4" | "mov" | "mkv" | "webm", VideoContainer> = {
  mp4: "isobmff", mov: "isobmff", mkv: "ebml", webm: "ebml",
};

export const VIDEO_MIME: Record<"mp4" | "mov" | "mkv" | "webm", string> = {
  mp4: "video/mp4", mov: "video/quicktime", mkv: "video/x-matroska", webm: "video/webm",
};

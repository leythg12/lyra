import { ALLOWED_EXTENSIONS, type TrackMetadata } from "@lyra/api-types";

export const DEFAULT_MAX_UPLOAD_BYTES = 1024 * 1024 * 1024; // 1 GiB, matches MAX_UPLOAD_BYTES default

const MIME_BY_EXT: Record<string, string> = {
  mp3: "audio/mpeg", flac: "audio/flac", wav: "audio/wav", m4a: "audio/mp4", aac: "audio/aac",
  ogg: "audio/ogg", oga: "audio/ogg", opus: "audio/ogg",
};

export function extensionOf(name: string): string {
  const i = name.lastIndexOf(".");
  return i === -1 ? "" : name.slice(i + 1).toLowerCase();
}

export function isAllowedFile(name: string): boolean {
  return extensionOf(name) in ALLOWED_EXTENSIONS;
}

/** Returns an error message, or null when the file can be uploaded. */
export function validateFile(file: { name: string; size: number }, maxBytes = DEFAULT_MAX_UPLOAD_BYTES): string | null {
  const ext = extensionOf(file.name);
  if (!(ext in ALLOWED_EXTENSIONS)) {
    return `Unsupported file type${ext ? ` “.${ext}”` : ""}. Allowed: ${Object.keys(ALLOWED_EXTENSIONS).map((e) => `.${e}`).join(" ")}`;
  }
  if (file.size <= 0) return "File is empty.";
  if (file.size > maxBytes) return `File is larger than the ${Math.round(maxBytes / 1024 / 1024)} MB limit.`;
  return null;
}

export function guessMime(file: { name: string; type?: string }): string {
  if (file.type && file.type.startsWith("audio/")) return file.type;
  return MIME_BY_EXT[extensionOf(file.name)] ?? "application/octet-stream";
}

/** Best-effort metadata from a filename like "01 - Artist - Title.flac". */
export function fallbackMetadata(filename: string): TrackMetadata {
  const base = filename.replace(/\.[^.]+$/, "").replace(/_/g, " ").trim();
  let rest = base;
  let track_number: number | null = null;
  const num = /^(\d{1,3})[\s.\-_]+(.*)$/.exec(rest);
  if (num) { track_number = Number(num[1]); rest = num[2]; }
  const parts = rest.split(/\s+-\s+/);
  const title = (parts.length > 1 ? parts.slice(1).join(" - ") : rest).trim() || base || "Untitled";
  const artist = parts.length > 1 ? parts[0].trim() : "Unknown Artist";
  return {
    title, artist, album: "Unknown Album", album_artist: null, track_number,
    disc_number: null, year: null, genre: null, duration_ms: null,
  };
}

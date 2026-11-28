import {
  VIDEO_EXTENSIONS, VIDEO_PIN_HEADER,
  type CreateVideoUploadResponse, type PartUrl, type Upload, type Video, type VideoListResponse, type VideoLockResponse,
} from "@lyra/api-types";
import { http } from "@/api/client";
import type { CreateResult, UploadApi } from "@/upload/types";

// Client for the hidden videos section (docs/API.md "Videos (hidden section)").
// The section PIN lives in memory only (this tab); it is sent as X-Lyra-Videos-Pin.

let pin: string | null = null;
export const videoPin = {
  get: () => pin,
  set: (p: string | null) => { pin = p; },
};

function opts() {
  return pin ? { headers: { [VIDEO_PIN_HEADER]: pin } } : {};
}
const enc = encodeURIComponent;

export const videosApi = {
  lock: () => http.get<VideoLockResponse>("/videos/lock"),
  setPin: (newPin: string | null, current_pin?: string) =>
    http.post<VideoLockResponse>("/videos/pin", current_pin ? { pin: newPin, current_pin } : { pin: newPin }),
  list: () => http.get<VideoListResponse>("/videos", opts()),
  rename: (id: string, title: string) => http.patch<{ video: Video }>(`/videos/${enc(id)}`, { title }, opts()).then((r) => r.video),
  remove: (id: string) => http.del(`/videos/${enc(id)}`, opts()),
  createUpload: (body: { filename: string; size_bytes: number; sha256: string; mime?: string; title?: string }) =>
    http.post<CreateVideoUploadResponse>("/videos/uploads", body, opts()),
  getUpload: (id: string) => http.get<{ upload: Upload }>(`/videos/uploads/${enc(id)}`, opts()).then((r) => r.upload),
  parts: (id: string, part_numbers: number[]) =>
    http.post<{ parts: PartUrl[] }>(`/videos/uploads/${enc(id)}/parts`, { part_numbers }, opts()).then((r) => r.parts),
  recordPart: (id: string, n: number, etag: string, size_bytes: number) =>
    http.post<void>(`/videos/uploads/${enc(id)}/parts/${n}`, { etag, size_bytes }, opts()),
  complete: (id: string) => http.post<{ video: Video }>(`/videos/uploads/${enc(id)}/complete`, undefined, opts()).then((r) => r.video),
  abort: (id: string) => http.del(`/videos/uploads/${enc(id)}`, opts()),
};

/** Adapter: the generic upload engine speaks "track"; for videos the stored item is a Video. */
export const videoUploadApi: UploadApi<Video> = {
  async create(req): Promise<CreateResult<Video>> {
    const r = await videosApi.createUpload({ filename: req.filename, size_bytes: req.size_bytes, sha256: req.sha256, mime: req.mime });
    return r.duplicate ? { duplicate: true, track: r.video } : r;
  },
  parts: videosApi.parts,
  recordPart: videosApi.recordPart,
  complete: videosApi.complete,
  abort: (id) => videosApi.abort(id),
};

export const DEFAULT_VIDEO_MAX_BYTES = 4 * 1024 * 1024 * 1024;

export function videoExtension(name: string): string {
  const i = name.lastIndexOf(".");
  return i === -1 ? "" : name.slice(i + 1).toLowerCase();
}

export function validateVideoFile(file: { name: string; size: number }, maxBytes = DEFAULT_VIDEO_MAX_BYTES): string | null {
  const ext = videoExtension(file.name);
  if (!(ext in VIDEO_EXTENSIONS)) {
    return `Unsupported file type${ext ? ` ".${ext}"` : ""}. Allowed: ${Object.keys(VIDEO_EXTENSIONS).map((e) => `.${e}`).join(" ")}`;
  }
  if (file.size <= 0) return "File is empty.";
  if (file.size > maxBytes) return `File is larger than the ${Math.round(maxBytes / 1024 / 1024 / 1024)} GB limit.`;
  return null;
}

const VIDEO_MIME: Record<string, string> = {
  mp4: "video/mp4", m4v: "video/mp4", mov: "video/quicktime", mkv: "video/x-matroska", webm: "video/webm",
};

export function videoMime(file: { name: string; type?: string }): string {
  if (file.type && file.type.startsWith("video/")) return file.type;
  return VIDEO_MIME[videoExtension(file.name)] ?? "application/octet-stream";
}

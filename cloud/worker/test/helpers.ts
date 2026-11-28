import { createExecutionContext, waitOnExecutionContext } from "cloudflare:test";
import { env } from "cloudflare:workers";
import worker from "../src/index";
import type { Env } from "../src/env";

export const BASE = "http://lyra.test";

const TABLES = [
  "playlist_tracks", "upload_parts", "uploads", "device_commands", "sync_reports", "play_history", "changes",
  "change_retention", "playlists", "tracks", "devices", "sessions", "users", "rate_limits", "server_keys",
  "releases", "videos", "video_settings",
];

/** Wipe all rows (schema stays) so each test starts from an empty instance. */
export async function resetDb(): Promise<void> {
  await env.DB.batch(TABLES.map((t) => env.DB.prepare(`DELETE FROM ${t}`)));
}

let ipCounter = 1;
/** Unique client IP per call site so per-IP limits do not leak between tests. */
export function freshIp(): string {
  ipCounter++;
  return `10.0.${(ipCounter >> 8) & 255}.${ipCounter & 255}`;
}

export interface CallOpts {
  method?: string;
  body?: unknown;
  raw?: BodyInit | null;
  headers?: Record<string, string>;
  env?: Partial<Env>;
  csrf?: boolean;
  ip?: string;
}

export async function call(path: string, opts: CallOpts = {}): Promise<Response> {
  const headers = new Headers(opts.headers ?? {});
  const method = opts.method ?? (opts.body !== undefined ? "POST" : "GET");
  if (opts.body !== undefined) headers.set("Content-Type", "application/json");
  if (opts.csrf !== false && !headers.has("X-Lyra-Client")) headers.set("X-Lyra-Client", "web");
  headers.set("CF-Connecting-IP", opts.ip ?? "10.255.0.1");
  const url = path.startsWith("http") ? path : `${BASE}${path}`;
  const req = new Request(url, {
    method,
    headers,
    body: opts.body !== undefined ? JSON.stringify(opts.body) : opts.raw ?? undefined,
  });
  const ctx = createExecutionContext();
  const res = await worker.fetch(req, { ...env, ...opts.env } as Env, ctx);
  await waitOnExecutionContext(ctx);
  return res;
}

/** A browser-like client holding the session cookie. */
export class Client {
  cookie: string | null = null;
  constructor(public ip = freshIp(), public envOverride: Partial<Env> = {}) {}

  async req(path: string, opts: CallOpts = {}): Promise<Response> {
    const headers = { ...(opts.headers ?? {}) };
    if (this.cookie) headers.Cookie = this.cookie;
    const res = await call(path, { ip: this.ip, ...opts, headers, env: { ...this.envOverride, ...opts.env } });
    const set = res.headers.get("Set-Cookie");
    if (set) {
      const m = /lyra_session=([^;]*)/.exec(set);
      if (m) this.cookie = m[1] ? `lyra_session=${m[1]}` : null;
    }
    return res;
  }

  async json<T = any>(path: string, opts: CallOpts = {}, expectStatus?: number): Promise<T> {
    const res = await this.req(path, opts);
    const text = await res.text();
    if (expectStatus !== undefined && res.status !== expectStatus) {
      throw new Error(`${opts.method ?? (opts.body !== undefined ? "POST" : "GET")} ${path}: expected ${expectStatus}, got ${res.status}: ${text}`);
    }
    return (text ? JSON.parse(text) : null) as T;
  }
}

export async function signup(email: string, opts: { name?: string; env?: Partial<Env> } = {}): Promise<Client> {
  const c = new Client(freshIp(), opts.env ?? {});
  await c.json("/api/v1/auth/signup", { body: { email, password: "correct horse battery", name: opts.name ?? email.split("@")[0] }, env: { ALLOW_SIGNUP: "true", ...opts.env } }, 201);
  return c;
}

// ---- audio fixtures ------------------------------------------------------------------------

export function bytes(n: number, fill = 0x55): Uint8Array {
  return new Uint8Array(n).fill(fill);
}

/** Minimal file that sniffs as the requested format, padded to `size` bytes. */
export function audioFile(format: "mp3" | "flac" | "wav" | "m4a" | "ogg", size: number, seed = 0): Uint8Array {
  const b = new Uint8Array(size);
  for (let i = 0; i < size; i++) b[i] = (i * 31 + seed * 7) & 0xff;
  const put = (off: number, s: string) => { for (let i = 0; i < s.length; i++) b[off + i] = s.charCodeAt(i); };
  switch (format) {
    case "mp3": put(0, "ID3"); b[3] = 4; b[4] = 0; b[5] = 0; b[6] = 0; b[7] = 0; b[8] = 0; b[9] = 10; b[20] = 0xff; b[21] = 0xfb; break;
    case "flac": put(0, "fLaC"); break;
    case "wav": put(0, "RIFF"); put(8, "WAVE"); break;
    case "m4a": b[0] = 0; b[1] = 0; b[2] = 0; b[3] = 0x20; put(4, "ftypM4A "); break;
    case "ogg": put(0, "OggS"); break;
  }
  return b;
}

export async function sha256(data: Uint8Array): Promise<string> {
  const d = await crypto.subtle.digest("SHA-256", data);
  return [...new Uint8Array(d)].map((x) => x.toString(16).padStart(2, "0")).join("");
}

export const META = {
  title: "Song", artist: "Artist", album: "Album", album_artist: null as string | null, track_number: 1, disc_number: 1, year: 2020, genre: "Rock", duration_ms: 180000,
};

/** Full binding-mode upload: create â†’ part URLs â†’ PUT parts â†’ record â†’ complete. Returns the track. */
export async function uploadTrack(
  c: Client,
  opts: { filename?: string; data?: Uint8Array; metadata?: Partial<typeof META>; format?: "mp3" | "flac" | "wav" | "m4a" | "ogg"; seed?: number } = {},
): Promise<any> {
  const format = opts.format ?? "flac";
  const data = opts.data ?? audioFile(format, 4096, opts.seed ?? Math.floor(Math.random() * 1e9));
  const filename = opts.filename ?? `track-${Math.random().toString(36).slice(2)}.${format}`;
  const created = await c.json("/api/v1/uploads", {
    body: { filename, size_bytes: data.byteLength, mime: "audio/flac", sha256: await sha256(data), metadata: { ...META, ...opts.metadata } },
  });
  if (created.duplicate) return created.track;
  const up = created.upload;
  const nums = Array.from({ length: up.part_count }, (_, i) => i + 1);
  const { parts } = await c.json(`/api/v1/uploads/${up.id}/parts`, { body: { part_numbers: nums } }, 200);
  for (const p of parts) {
    const start = (p.part_number - 1) * up.part_size;
    const chunk = data.slice(start, Math.min(start + up.part_size, data.byteLength));
    const put = await call(p.url, { method: "PUT", raw: chunk, csrf: false, headers: { "Content-Length": String(chunk.byteLength) } });
    if (put.status !== 200) throw new Error(`part PUT failed ${put.status}: ${await put.text()}`);
    const { etag } = (await put.json()) as { etag: string };
    await c.json(`/api/v1/uploads/${up.id}/parts/${p.part_number}`, { body: { etag, size_bytes: chunk.byteLength } }, 204);
  }
  const done = await c.json(`/api/v1/uploads/${up.id}/complete`, { body: {} }, 200);
  return done.track;
}

// ---- devices ----------------------------------------------------------------------------------

export function newDeviceId(): string {
  const hex = (n: number) => Array.from(crypto.getRandomValues(new Uint8Array(n)), (b) => b.toString(16).padStart(2, "0")).join("").toUpperCase();
  const h = hex(16);
  return `LYRA-${h.slice(0, 8)}-${h.slice(8, 12)}-4${h.slice(13, 16)}-8${h.slice(17, 20)}-${h.slice(20, 32)}`;
}

export class Device {
  id = newDeviceId();
  secret = Array.from(crypto.getRandomValues(new Uint8Array(32)), (b) => b.toString(16).padStart(2, "0")).join("");
  ip = freshIp();

  get auth(): Record<string, string> {
    return { Authorization: `Bearer ${this.id}.${this.secret}` };
  }

  async register(): Promise<any> {
    const res = await call("/api/v1/device/register", {
      body: { device_id: this.id, device_secret: this.secret, info: { hostname: "lyra", version: "1.0.0", model: "Raspberry Pi 4 Model B" } },
      csrf: false,
      ip: this.ip,
    });
    return { status: res.status, body: await res.json() };
  }

  req(path: string, opts: CallOpts = {}): Promise<Response> {
    return call(`/api/v1/device${path}`, { csrf: false, ip: this.ip, ...opts, headers: { ...this.auth, ...(opts.headers ?? {}) } });
  }

  async json<T = any>(path: string, opts: CallOpts = {}, expectStatus = 200): Promise<T> {
    const res = await this.req(path, opts);
    const text = await res.text();
    if (res.status !== expectStatus) throw new Error(`device ${path}: expected ${expectStatus}, got ${res.status}: ${text}`);
    return (text ? JSON.parse(text) : null) as T;
  }

  heartbeat(extra: Record<string, unknown> = {}): Promise<any> {
    return this.json("/heartbeat", { body: { state: SAMPLE_STATE, recent_plays: [], ...extra } });
  }
}

export const SAMPLE_STATE = {
  playback: { state: "paused", track_id: null, position_ms: 0, duration_ms: null, volume: 50, shuffle: false, repeat: "off", context: null },
  audio: { output: "analog", bluetooth: null },
  storage: { total_bytes: 64e9, free_bytes: 32e9, music_bytes: 1e9 },
  system: { cpu_temp_c: 45.2, mem_used_bytes: 200e6, mem_total_bytes: 4e9, uptime_s: 1000, load_1m: 0.1 },
  sync: { last_sync_at: null, last_result: "never", pending_downloads: 0, cursor: 0, errors: [] },
  errors: [],
};

/** Register a device and claim it for `user`. */
export async function claimedDevice(user: Client, name = "Living room"): Promise<Device> {
  const d = new Device();
  const r = await d.register();
  if (r.status !== 201) throw new Error(`register failed: ${JSON.stringify(r.body)}`);
  await user.json("/api/v1/devices/claim", { body: { claim_code: r.body.claim_code, name } }, 200);
  return d;
}

// ---- videos (v0.4) ---------------------------------------------------------------------------

/** Minimal file that sniffs as the requested container, padded to `size` bytes. */
export function videoFile(kind: "mp4" | "mov" | "mkv" | "webm" | "junk", size: number, seed = 0): Uint8Array {
  const b = new Uint8Array(size);
  for (let i = 0; i < size; i++) b[i] = (i * 13 + seed * 5 + 1) & 0xff;
  const put = (off: number, s: string) => { for (let i = 0; i < s.length; i++) b[off + i] = s.charCodeAt(i); };
  if (kind === "mp4" || kind === "mov") { b[0] = 0; b[1] = 0; b[2] = 0; b[3] = 0x18; put(4, kind === "mp4" ? "ftypisom" : "ftypqt  "); }
  if (kind === "mkv" || kind === "webm") { b[0] = 0x1a; b[1] = 0x45; b[2] = 0xdf; b[3] = 0xa3; put(8, kind === "mkv" ? "matroska" : "webm"); }
  if (kind === "junk") { b[0] = 0; b[4] = 0x7f; }
  return b;
}

/** Full binding-mode video upload. Returns `{ status, body }` of the complete call (or create duplicate). */
export async function uploadVideo(
  c: Client,
  opts: { filename?: string; data?: Uint8Array; title?: string; pin?: string; env?: Partial<Env> } = {},
): Promise<{ status: number; body: any; upload?: any }> {
  const data = opts.data ?? videoFile("mp4", 5000, Math.floor(Math.random() * 1e9));
  const filename = opts.filename ?? `clip-${Math.random().toString(36).slice(2)}.mp4`;
  const headers: Record<string, string> = opts.pin ? { "X-Lyra-Videos-Pin": opts.pin } : {};
  const env = opts.env;
  const created = await c.json("/api/v1/videos/uploads", { body: { filename, size_bytes: data.byteLength, sha256: await sha256(data), title: opts.title }, headers, env });
  if (created.error) return { status: 0, body: created };
  if (created.duplicate) return { status: 200, body: created };
  const up = created.upload;
  const nums = Array.from({ length: up.part_count }, (_, i) => i + 1);
  const { parts } = await c.json(`/api/v1/videos/uploads/${up.id}/parts`, { body: { part_numbers: nums }, headers, env }, 200);
  for (const p of parts) {
    const start = (p.part_number - 1) * up.part_size;
    const chunk = data.slice(start, Math.min(start + up.part_size, data.byteLength));
    const put = await call(p.url, { method: "PUT", raw: chunk, csrf: false, headers: { "Content-Length": String(chunk.byteLength) }, env });
    if (put.status !== 200) throw new Error(`part PUT failed ${put.status}: ${await put.text()}`);
    const { etag } = (await put.json()) as { etag: string };
    await c.json(`/api/v1/videos/uploads/${up.id}/parts/${p.part_number}`, { body: { etag, size_bytes: chunk.byteLength }, headers, env }, 204);
  }
  const res = await c.req(`/api/v1/videos/uploads/${up.id}/complete`, { body: {}, headers, env });
  return { status: res.status, body: await res.json(), upload: up };
}

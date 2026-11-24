import { render } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { vi } from "vitest";
import type { Device, Playlist, Track, User } from "@lyra/api-types";
import { AppRoutes, Providers } from "@/App";

export interface MockCall { method: string; path: string; query: URLSearchParams; body: unknown; headers: Record<string, string> }
type Reply = Record<string, unknown> | unknown[] | string | number | boolean | null | undefined | { __status: number; body?: unknown };
type Handler = (call: MockCall) => Reply | Promise<Reply>;

export const reply = (status: number, body?: unknown) => ({ __status: status, body });

/**
 * Stub global fetch with a route table: keys "GET /tracks" (path relative to /api/v1, no query).
 * Path params may be written as ":id". Unmatched routes return 404 (and are recorded).
 */
export function mockApi(routes: Record<string, Reply | Handler>) {
  const calls: MockCall[] = [];
  const table = Object.entries(routes).map(([k, v]) => {
    const [method, pattern] = k.split(" ");
    const re = new RegExp("^" + pattern.replace(/:[a-z_]+/g, "[^/]+") + "$");
    return { method, re, v };
  });
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://localhost");
    const path = url.pathname.replace(/^\/api\/v1/, "");
    const method = (init?.method ?? "GET").toUpperCase();
    const headers = (init?.headers ?? {}) as Record<string, string>;
    let body: unknown = init?.body;
    if (typeof body === "string") { try { body = JSON.parse(body); } catch { /* raw */ } }
    const call = { method, path, query: url.searchParams, body, headers };
    calls.push(call);
    const route = table.find((r) => r.method === method && r.re.test(path));
    let out: unknown = route ? (typeof route.v === "function" ? await (route.v as Handler)(call) : route.v) : reply(404, { error: { code: "not_found", message: `No mock for ${method} ${path}` } });
    let status = 200;
    if (out && typeof out === "object" && "__status" in (out as object)) { status = (out as { __status: number }).__status; out = (out as { body?: unknown }).body; }
    return new Response(out === undefined || status === 204 ? null : JSON.stringify(out), { status, headers: { "Content-Type": "application/json" } });
  });
  vi.stubGlobal("fetch", fetchMock);
  return { calls, fetchMock };
}

export function renderApp(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
      <Providers><AppRoutes /></Providers>
    </MemoryRouter>,
  );
}

// ---- fixtures -------------------------------------------------------------------------------
export const user: User = { id: "usr_1", email: "ada@example.com", name: "Ada Lovelace", created_at: "2026-01-01T00:00:00.000Z", is_owner: true };

export function track(i: number, over: Partial<Track> = {}): Track {
  return {
    id: `trk_${i}`, title: `Song ${i}`, artist: `Artist ${i % 3}`, album: `Album ${i % 2}`, album_artist: null, track_number: i,
    disc_number: 1, year: 2020, genre: "Pop", duration_ms: 180000 + i * 1000, format: i % 2 ? "flac" : "mp3", mime: "audio/flac",
    size_bytes: 10_000_000 + i, sha256: "a".repeat(64), has_artwork: false, artwork_url: null, status: "ready",
    created_at: "2026-11-20T10:00:00.000Z", updated_at: "2026-11-20T10:00:00.000Z", ...over,
  };
}

export function device(over: Partial<Device> = {}): Device {
  return {
    id: "LYRA-7F29A8D4-9C21-4B61-8E3A-1C2D3E4F5A6B", short_id: "LYRA-7F29A8D4-9C21-4B61", name: "Living room", status: "online",
    last_seen_at: new Date().toISOString(), claimed_at: "2026-11-01T00:00:00.000Z", deletion_policy: "keep", version: "1.0.0",
    state: {
      playback: { state: "playing", track_id: "trk_1", position_ms: 30000, duration_ms: 181000, volume: 60, shuffle: false, repeat: "off", context: "library" },
      audio: { output: "analog", bluetooth: null },
      storage: { total_bytes: 32e9, free_bytes: 20e9, music_bytes: 10e9 },
      system: { cpu_temp_c: 48.2, mem_used_bytes: 300e6, mem_total_bytes: 4e9, uptime_s: 90000, load_1m: 0.12 },
      sync: { last_sync_at: new Date().toISOString(), last_result: "ok", pending_downloads: 2, cursor: 42, errors: [] },
      errors: [],
    },
    ...over,
  };
}

export function playlist(over: Partial<Playlist> = {}): Playlist {
  const tracks = [track(1), track(2), track(3)];
  return {
    id: "pl_1", name: "Road trip", description: "Long drives", artwork_url: null, track_count: 3, duration_ms: 549000, smart_rules: null,
    created_at: "2026-11-01T00:00:00.000Z", updated_at: "2026-11-01T00:00:00.000Z", track_ids: tracks.map((t) => t.id), tracks, ...over,
  };
}

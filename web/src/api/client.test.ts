import { describe, expect, it, vi } from "vitest";
import { ApiError, buildUrl, errorMessage, request, setUnauthorizedHandler } from "./client";
import { mockApi, reply } from "@/test/utils";

describe("api client", () => {
  it("sends credentials same-origin and no CSRF header on GET", async () => {
    const { fetchMock } = mockApi({ "GET /library/stats": { track_count: 1 } });
    await request("GET", "/library/stats");
    const init = fetchMock.mock.calls[0][1]!;
    expect(init.credentials).toBe("same-origin");
    expect((init.headers as Record<string, string>)["X-Lyra-Client"]).toBeUndefined();
  });

  it("adds X-Lyra-Client: web and JSON body on non-GET", async () => {
    const { calls } = mockApi({ "POST /playlists": reply(201, { playlist: { id: "pl_1" } }), "DELETE /playlists/pl_1": reply(204) });
    const r = await request<{ playlist: { id: string } }>("POST", "/playlists", { body: { name: "x" } });
    expect(r.playlist.id).toBe("pl_1");
    expect(calls[0].headers["X-Lyra-Client"]).toBe("web");
    expect(calls[0].headers["Content-Type"]).toBe("application/json");
    expect(calls[0].body).toEqual({ name: "x" });
    await expect(request("DELETE", "/playlists/pl_1")).resolves.toBeUndefined();
    expect(calls[1].headers["X-Lyra-Client"]).toBe("web");
  });

  it("maps error JSON to a typed ApiError", async () => {
    mockApi({ "POST /devices/claim": reply(409, { error: { code: "conflict", message: "Already claimed" } }) });
    const e = await request("POST", "/devices/claim", { body: {} }).catch((x) => x);
    expect(e).toBeInstanceOf(ApiError);
    expect(e).toMatchObject({ status: 409, code: "conflict", message: "Already claimed" });
  });

  it("falls back to a status-derived code for non-JSON errors and reads Retry-After", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response("oops", { status: 429, headers: { "Retry-After": "7" } })));
    const e = (await request("GET", "/tracks").catch((x) => x)) as ApiError;
    expect(e.code).toBe("rate_limited");
    expect(e.retryAfter).toBe(7);
    expect(errorMessage(e)).toMatch(/7s/);
  });

  it("maps network failures to code 'network'", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("Failed to fetch"); }));
    const e = (await request("GET", "/tracks").catch((x) => x)) as ApiError;
    expect(e.code).toBe("network");
    expect(e.status).toBe(0);
  });

  it("invokes the 401 handler, except when skipAuthRedirect is set", async () => {
    mockApi({ "GET /tracks": reply(401, { error: { code: "unauthorized", message: "Sign in" } }), "GET /auth/me": reply(401) });
    const handler = vi.fn();
    const restore = setUnauthorizedHandler(handler);
    await expect(request("GET", "/tracks")).rejects.toMatchObject({ status: 401, code: "unauthorized" });
    expect(handler).toHaveBeenCalledWith("/tracks");
    await expect(request("GET", "/auth/me", { skipAuthRedirect: true })).rejects.toBeInstanceOf(ApiError);
    expect(handler).toHaveBeenCalledTimes(1);
    restore();
  });

  it("builds URLs, dropping empty query values", () => {
    expect(buildUrl("/tracks", { q: "a b", artist: undefined, limit: 10, album: "" })).toBe("/api/v1/tracks?q=a+b&limit=10");
    expect(buildUrl("/api/v1/uploads/x/parts/1/data?token=t")).toBe("/api/v1/uploads/x/parts/1/data?token=t");
  });
});

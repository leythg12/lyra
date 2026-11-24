import { env } from "cloudflare:workers";
import { beforeEach, describe, expect, it } from "vitest";
import { clientIp } from "../src/lib/http";
import { LIMITS } from "../src/lib/ratelimit";
import { call, Client, resetDb, signup } from "./helpers";

// Regression tests for the security audit (see SECURITY.md, findings table).

beforeEach(resetDb);

const PW = "correct horse battery";

describe("security audit regressions", () => {
  it("SEC-01: client IP comes only from CF-Connecting-IP (X-Real-IP / X-Forwarded-For ignored)", () => {
    const spoof = new Request("http://x/", { headers: { "X-Real-IP": "1.2.3.4", "X-Forwarded-For": "5.6.7.8" } });
    expect(clientIp(spoof)).toBe("unknown");
    const cf = new Request("http://x/", { headers: { "CF-Connecting-IP": "9.9.9.9", "X-Real-IP": "1.2.3.4" } });
    expect(clientIp(cf)).toBe("9.9.9.9");
  });

  it("SEC-02: login is rate limited per account across IPs (raw email not stored)", async () => {
    await signup("owner@x.io");
    const minute = Math.floor(Date.now() / 60_000);
    // One real attempt creates the per-account key, then fill the current + next window.
    expect((await new Client().req("/api/v1/auth/login", { body: { email: "owner@x.io", password: "wrong password!!" } })).status).toBe(401);
    const keys = await env.DB.prepare("SELECT DISTINCT key FROM rate_limits WHERE key LIKE 'login:%'").all<{ key: string }>();
    expect(keys.results.length).toBe(1);
    const key = keys.results[0].key;
    expect(key).not.toContain("@");
    await env.DB.batch([minute, minute + 1].map((m) =>
      env.DB.prepare("INSERT INTO rate_limits (key, window_start, count) VALUES (?1, ?2, ?3) ON CONFLICT (key, window_start) DO UPDATE SET count = ?3").bind(key, m, LIMITS.login)));
    // a fresh IP (per-IP limit untouched) and even the right password: blocked for this window
    const blocked = await new Client().req("/api/v1/auth/login", { body: { email: "OWNER@x.io", password: PW } });
    expect(blocked.status).toBe(429);
    expect(blocked.headers.get("Retry-After")).toBeTruthy();
    // other accounts are unaffected
    expect((await new Client().req("/api/v1/auth/login", { body: { email: "other@x.io", password: PW } })).status).toBe(401);
  });

  it("SEC-03: device claim attempts are rate limited per user", async () => {
    const a = await signup("a@x.io");
    const me = await a.json("/api/v1/auth/me", {}, 200);
    const minute = Math.floor(Date.now() / 60_000);
    await env.DB.batch([minute, minute + 1].map((m) =>
      env.DB.prepare("INSERT INTO rate_limits (key, window_start, count) VALUES (?1, ?2, ?3)").bind(`claim:${me.user.id}`, m, LIMITS.claim)));
    const r = await a.req("/api/v1/devices/claim", { body: { claim_code: "ABCD-EFGH" } });
    expect(r.status).toBe(429);
  });

  it("SEC-04: API responses carry a restrictive CSP and nosniff", async () => {
    const r = await call("/api/v1/auth/me");
    expect(r.status).toBe(401);
    expect(r.headers.get("Content-Security-Policy")).toContain("default-src 'none'");
    expect(r.headers.get("Content-Security-Policy")).toContain("sandbox");
    expect(r.headers.get("X-Content-Type-Options")).toBe("nosniff");
  });

  it("SEC-05: playlist import bounds entry count and echoed labels", async () => {
    const a = await signup("a@x.io");
    const many = Array.from({ length: 10_001 }, (_, i) => `f${i}.mp3`).join("\n");
    const r = await a.req("/api/v1/playlists/import", { body: { format: "m3u8", content: many } });
    expect(r.status).toBe(422);
    const long = "x".repeat(5000) + ".mp3\n";
    const ok = await a.json("/api/v1/playlists/import", { body: { format: "m3u8", content: long } }, 201);
    expect(ok.unmatched[0].length).toBeLessThanOrEqual(300);
  });

  it("device register with an existing id and a different secret is rejected (no hijack)", async () => {
    const id = "LYRA-7F29A8D4-9C21-4B61-8A12-0123456789AB";
    const reg = (secret: string) => call("/api/v1/device/register", { body: { device_id: id, device_secret: secret }, csrf: false, ip: `10.77.0.${secret.length}` });
    expect((await reg("s".repeat(43))).status).toBe(201);
    expect((await reg("t".repeat(44))).status).toBe(409);
  });

  it("binding-mode part data URL rejects missing/forged tokens", async () => {
    const forged = await call("/api/v1/uploads/upl_aaaaaaaaaaaaaaaaaaaa/parts/1/data?token=9999999999.AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", { method: "PUT", raw: "x", csrf: false });
    expect(forged.status).toBe(403);
    const none = await call("/api/v1/uploads/upl_aaaaaaaaaaaaaaaaaaaa/parts/1/data", { method: "PUT", raw: "x", csrf: false });
    expect(none.status).toBe(403);
  });
});

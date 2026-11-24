import { env } from "cloudflare:workers";
import { beforeEach, describe, expect, it } from "vitest";
import { call, Client, freshIp, resetDb, signup } from "./helpers";

beforeEach(resetDb);

const PW = "correct horse battery";

describe("auth", () => {
  it("first user can sign up even when ALLOW_SIGNUP=false and becomes owner", async () => {
    const c = new Client();
    const r = await c.json("/api/v1/auth/signup", { body: { email: "Owner@Example.com", password: PW, name: "Owner" } }, 201);
    expect(r.user).toMatchObject({ email: "owner@example.com", name: "Owner", is_owner: true });
    expect(r.user.id).toMatch(/^usr_[a-z2-7]{20}$/);
    const me = await c.json("/api/v1/auth/me", {}, 200);
    expect(me.user.id).toBe(r.user.id);
  });

  it("session cookie is HttpOnly/Secure/SameSite=Lax and stored hashed", async () => {
    const res = await call("/api/v1/auth/signup", { body: { email: "a@x.io", password: PW, name: "A" }, ip: freshIp() });
    const cookie = res.headers.get("Set-Cookie")!;
    expect(cookie).toMatch(/^lyra_session=[A-Za-z0-9_-]{43};/);
    expect(cookie).toContain("HttpOnly");
    expect(cookie).toContain("Secure");
    expect(cookie).toContain("SameSite=Lax");
    const token = /lyra_session=([^;]+)/.exec(cookie)![1];
    const rows = await env.DB.prepare("SELECT token_hash FROM sessions").all<{ token_hash: string }>();
    expect(rows.results).toHaveLength(1);
    expect(rows.results[0].token_hash).not.toBe(token);
    expect(rows.results[0].token_hash).toMatch(/^[0-9a-f]{64}$/);
    const u = await env.DB.prepare("SELECT password_hash FROM users").first<{ password_hash: string }>();
    expect(u!.password_hash).toMatch(/^pbkdf2-sha256\$100000\$/);
  });

  it("signup policy: second user rejected unless ALLOW_SIGNUP=true", async () => {
    await new Client().json("/api/v1/auth/signup", { body: { email: "a@x.io", password: PW, name: "A" } }, 201);
    const r = await new Client().json("/api/v1/auth/signup", { body: { email: "b@x.io", password: PW, name: "B" } }, 403);
    expect(r.error.code).toBe("signup_disabled");
    const ok = await new Client().json("/api/v1/auth/signup", { body: { email: "b@x.io", password: PW, name: "B" }, env: { ALLOW_SIGNUP: "true" } }, 201);
    expect(ok.user.is_owner).toBe(false);
    const dup = await new Client().json("/api/v1/auth/signup", { body: { email: "B@x.io", password: PW, name: "B" }, env: { ALLOW_SIGNUP: "true" } }, 409);
    expect(dup.error.code).toBe("conflict");
  });

  it("validates signup input", async () => {
    const c = new Client();
    expect((await c.json("/api/v1/auth/signup", { body: { email: "nope", password: PW, name: "A" } }, 422)).error.code).toBe("validation_failed");
    expect((await c.json("/api/v1/auth/signup", { body: { email: "a@x.io", password: "short", name: "A" } }, 422)).error.code).toBe("validation_failed");
    expect((await c.req("/api/v1/auth/signup", { raw: "{not json", headers: { "Content-Type": "application/json" }, method: "POST" })).status).toBe(400);
  });

  it("login / logout / wrong credentials", async () => {
    await signup("a@x.io");
    const c = new Client();
    const bad = await c.json("/api/v1/auth/login", { body: { email: "a@x.io", password: "wrong password!!" } }, 401);
    const unknown = await c.json("/api/v1/auth/login", { body: { email: "nobody@x.io", password: PW } }, 401);
    expect(bad.error.message).toBe(unknown.error.message);
    await c.json("/api/v1/auth/login", { body: { email: "A@X.io", password: PW } }, 200);
    await c.json("/api/v1/auth/me", {}, 200);
    const out = await c.req("/api/v1/auth/logout", { method: "POST" });
    expect(out.status).toBe(204);
    expect(out.headers.get("Set-Cookie")).toContain("Max-Age=0");
    expect(c.cookie).toBeNull();
    expect((await c.req("/api/v1/auth/me")).status).toBe(401);
  });

  it("rejects requests without a session", async () => {
    const r = await call("/api/v1/tracks");
    expect(r.status).toBe(401);
    expect(await r.json()).toEqual({ error: { code: "unauthorized", message: expect.any(String) } });
    expect(r.headers.get("X-Content-Type-Options")).toBe("nosniff");
    expect(r.headers.get("Cache-Control")).toBe("no-store");
  });

  it("expired sessions are rejected", async () => {
    const c = await signup("a@x.io");
    await env.DB.prepare("UPDATE sessions SET expires_at = '2000-01-01T00:00:00.000Z'").run();
    expect((await c.req("/api/v1/auth/me")).status).toBe(401);
  });

  it("sliding expiry refreshes stale sessions", async () => {
    const c = await signup("a@x.io");
    await env.DB.prepare("UPDATE sessions SET last_used_at = '2020-01-01T00:00:00.000Z', expires_at = ?1").bind(new Date(Date.now() + 86400e3).toISOString()).run();
    const res = await c.req("/api/v1/auth/me");
    expect(res.status).toBe(200);
    expect(res.headers.get("Set-Cookie")).toContain("lyra_session=");
    const s = await env.DB.prepare("SELECT expires_at FROM sessions").first<{ expires_at: string }>();
    expect(Date.parse(s!.expires_at)).toBeGreaterThan(Date.now() + 29 * 86400e3);
  });

  it("CSRF: non-GET without X-Lyra-Client is forbidden", async () => {
    const c = await signup("a@x.io");
    const r = await c.req("/api/v1/playlists", { body: { name: "x" }, csrf: false });
    expect(r.status).toBe(403);
    expect(((await r.json()) as any).error.code).toBe("forbidden");
    const r2 = await c.req("/api/v1/auth/login", { body: { email: "a@x.io", password: PW }, csrf: false });
    expect(r2.status).toBe(403);
    expect((await c.req("/api/v1/playlists", { csrf: false })).status).toBe(200); // GET is fine
  });

  it("PATCH /auth/me and password change revokes other sessions", async () => {
    const a = await signup("a@x.io");
    const other = new Client();
    await other.json("/api/v1/auth/login", { body: { email: "a@x.io", password: PW } }, 200);
    expect((await a.json("/api/v1/auth/me", { method: "PATCH", body: { name: "Renamed" } }, 200)).user.name).toBe("Renamed");
    await a.json("/api/v1/auth/password", { body: { current_password: "wrong wrong wrong", new_password: "another long pass" } }, 401);
    await a.json("/api/v1/auth/password", { body: { current_password: PW, new_password: "another long pass" } }, 204);
    expect((await a.req("/api/v1/auth/me")).status).toBe(200);
    expect((await other.req("/api/v1/auth/me")).status).toBe(401);
    await new Client().json("/api/v1/auth/login", { body: { email: "a@x.io", password: "another long pass" } }, 200);
  });

  it("rate limits login to 10/min per IP with Retry-After", async () => {
    const c = new Client("10.9.9.9");
    for (let i = 0; i < 3; i++) await c.json("/api/v1/auth/login", { body: { email: "x@x.io", password: "whatever12345" } }, 401);
    const rows = await env.DB.prepare("SELECT count FROM rate_limits WHERE key = 'auth:10.9.9.9'").all<{ count: number }>();
    expect(rows.results.reduce((s, r) => s + r.count, 0)).toBe(3);
    // Fill the current and next fixed window to the limit so the test cannot straddle a minute boundary.
    const minute = Math.floor(Date.now() / 60_000);
    await env.DB.batch([minute, minute + 1].map((m) =>
      env.DB.prepare("INSERT INTO rate_limits (key, window_start, count) VALUES ('auth:10.9.9.9', ?1, 10) ON CONFLICT (key, window_start) DO UPDATE SET count = 10").bind(m)));
    const r = await c.req("/api/v1/auth/login", { body: { email: "x@x.io", password: "whatever12345" } });
    expect(r.status).toBe(429);
    expect(Number(r.headers.get("Retry-After"))).toBeGreaterThan(0);
    expect(((await r.json()) as any).error.code).toBe("rate_limited");
    // another IP is unaffected
    expect((await new Client("10.9.9.10").req("/api/v1/auth/login", { body: { email: "x@x.io", password: "whatever12345" } })).status).toBe(401);
  });

  it("unknown API routes return JSON 404", async () => {
    const c = await signup("a@x.io");
    const r = await c.req("/api/v1/nope");
    expect(r.status).toBe(404);
    expect(((await r.json()) as any).error.code).toBe("not_found");
  });
});

import { env } from "cloudflare:workers";
import { beforeEach, describe, expect, it } from "vitest";
import { compare, compareStrings, parseLoose, parseStrict } from "../src/lib/semver";
import { call, claimedDevice, Device, freshIp, resetDb, sha256, signup } from "./helpers";

beforeEach(resetDb);

const TOKEN = "test-release-admin-token-0123456789abcdef";
const ADMIN_ENV = { RELEASE_ADMIN_TOKEN: TOKEN };

function bundle(n: number, seed = 1): Uint8Array {
  const b = new Uint8Array(n);
  for (let i = 0; i < n; i++) b[i] = (i * 7 + seed) & 0xff;
  b[0] = 0x1f; b[1] = 0x8b; // gzip magic, for realism
  return b;
}

function adminCall(path: string, opts: { method?: string; body?: unknown; raw?: Uint8Array; token?: string | null; ip?: string; env?: Record<string, string> } = {}) {
  const headers: Record<string, string> = {};
  if (opts.token !== null) headers.Authorization = `Bearer ${opts.token ?? TOKEN}`;
  if (opts.raw) headers["Content-Length"] = String(opts.raw.byteLength);
  return call(`/api/v1/admin${path}`, {
    method: opts.method, body: opts.body, raw: opts.raw, headers, csrf: false, ip: opts.ip ?? freshIp(), env: opts.env ?? ADMIN_ENV,
  });
}

async function publish(version: string, o: { channel?: "stable" | "beta"; min?: string; reboot?: boolean; data?: Uint8Array } = {}) {
  const data = o.data ?? bundle(3000, version.length + Number(version.replace(/\D/g, "")));
  const put = await adminCall(`/releases/${version}/bundle`, { method: "PUT", raw: data });
  expect(put.status).toBe(201);
  const { sha256: sha } = (await put.json()) as { sha256: string };
  const res = await adminCall(`/releases/${version}`, {
    body: { channel: o.channel ?? "stable", min_compatible_version: o.min ?? "0.0.0", requires_reboot: o.reboot ?? false, changelog: `Changes in ${version}`, sha256: sha },
  });
  expect(res.status).toBe(201);
  return { sha, data };
}

describe("semver", () => {
  it("parses and orders versions per SemVer 2.0", () => {
    expect(parseStrict("0.4.0")).toEqual({ major: 0, minor: 4, patch: 0, pre: [] });
    for (const bad of ["0.4", "01.2.3", "1.2.3-beta", "v1.2.3", "1.2.3.4", ""]) expect(parseStrict(bad)).toBeNull();
    expect(parseLoose("v0.4.0-dev+abc")).toEqual({ major: 0, minor: 4, patch: 0, pre: ["dev"] });
    const order = ["0.3.9", "0.4.0-alpha", "0.4.0-alpha.1", "0.4.0-alpha.beta", "0.4.0-beta.2", "0.4.0-beta.11", "0.4.0", "0.4.1", "0.10.0", "1.0.0"];
    for (let i = 0; i + 1 < order.length; i++) expect(compareStrings(order[i], order[i + 1])).toBe(-1);
    expect(compare(parseLoose("1.0.0+build")!, parseLoose("1.0.0")!)).toBe(0);
  });
});

describe("admin releases API", () => {
  it("answers 404 for everything when RELEASE_ADMIN_TOKEN is unset", async () => {
    for (const [m, p] of [["GET", "/releases"], ["PUT", "/releases/0.4.0/bundle"], ["POST", "/releases/0.4.0"], ["DELETE", "/releases/0.4.0"]]) {
      const r = await adminCall(p, { method: m, env: {}, raw: m === "PUT" ? bundle(10) : undefined });
      expect(r.status).toBe(404);
      expect(await r.json()).toEqual({ error: { code: "not_found", message: "No such API endpoint" } });
    }
  });

  it("rejects a missing or wrong token (401) and rate limits per IP", async () => {
    expect((await adminCall("/releases", { token: null })).status).toBe(401);
    expect((await adminCall("/releases", { token: "nope" })).status).toBe(401);
    expect((await adminCall("/releases", { token: TOKEN + "x" })).status).toBe(401);
    // a session cookie is not an admin credential
    const a = await signup("a@x.io");
    expect((await a.req("/api/v1/admin/releases", { env: ADMIN_ENV })).status).toBe(401);
    const ip = freshIp();
    const codes: number[] = [];
    for (let i = 0; i < 32; i++) codes.push((await adminCall("/releases", { token: "nope", ip })).status);
    expect(codes.slice(0, 30).every((s) => s === 401)).toBe(true);
    expect(codes.slice(30)).toEqual([429, 429]);
  });

  it("streams the bundle to R2 while hashing, enforces limits, publishes only with the matching sha256", async () => {
    const data = bundle(200_000, 3);
    const expected = await sha256(data);
    const put = await adminCall("/releases/0.4.1/bundle", { method: "PUT", raw: data });
    expect(put.status).toBe(201);
    expect(await put.json()).toEqual({ sha256: expected, size_bytes: data.byteLength });
    const obj = await env.MUSIC.get("releases/0.4.1/lyra-0.4.1.tar.gz");
    expect(new Uint8Array(await obj!.arrayBuffer())).toEqual(data);

    // Not visible to devices until published.
    const a = await signup("a@x.io");
    const d = await claimedDevice(a);
    expect(await d.json("/updates/latest?channel=stable&current=0.4.0")).toEqual({ available: false, release: null });
    expect((await d.req("/updates/0.4.1/bundle")).status).toBe(404);

    // Bad inputs
    expect((await adminCall("/releases/0.4/bundle", { method: "PUT", raw: data })).status).toBe(400);
    // > 90 MB is refused from Content-Length before a single byte is read.
    const tooBig = await call("/api/v1/admin/releases/0.4.2/bundle", {
      method: "PUT", raw: new ReadableStream({ pull(ctl) { ctl.close(); } }), csrf: false, env: ADMIN_ENV,
      headers: { Authorization: `Bearer ${TOKEN}`, "Content-Length": String(90 * 1024 * 1024 + 1) },
    });
    expect(tooBig.status).toBe(413);
    expect(await env.DB.prepare("SELECT COUNT(*) AS n FROM releases WHERE version = '0.4.2'").first("n")).toBe(0);
    const pub = (sha: string, extra: Record<string, unknown> = {}) =>
      adminCall("/releases/0.4.1", { body: { channel: "stable", min_compatible_version: "0.3.0", requires_reboot: true, changelog: "Fixes", sha256: sha, ...extra } });
    expect((await pub("0".repeat(64))).status).toBe(409);
    expect((await pub(expected, { min_compatible_version: "0.5.0" })).status).toBe(422);
    expect((await pub(expected, { channel: "nightly" })).status).toBe(422);
    expect((await adminCall("/releases/0.9.9", { body: { channel: "stable", min_compatible_version: "0.0.0", requires_reboot: false, changelog: "", sha256: expected } })).status).toBe(404);

    const ok = await pub(expected.toUpperCase());
    expect(ok.status).toBe(201);
    const { release } = (await ok.json()) as any;
    expect(release).toMatchObject({ version: "0.4.1", channel: "stable", min_compatible_version: "0.3.0", requires_reboot: true, changelog: "Fixes", sha256: expected, size_bytes: data.byteLength, published: true });
    expect(release.published_at).toEqual(expect.any(String));

    // A published bundle is immutable.
    expect((await adminCall("/releases/0.4.1/bundle", { method: "PUT", raw: bundle(100) })).status).toBe(409);

    const list = (await (await adminCall("/releases")).json()) as any;
    expect(list.items.map((r: any) => r.version)).toEqual(["0.4.1"]);

    // Unpublish hides it again; purge removes the bundle.
    expect((await adminCall("/releases/0.4.1", { method: "DELETE" })).status).toBe(200);
    expect((await d.json("/updates/latest?channel=stable&current=0.4.0")).available).toBe(false);
    const purge = await adminCall("/releases/0.4.1?purge=1", { method: "DELETE" });
    expect(((await purge.json()) as any).purged).toBe(true);
    expect(await env.MUSIC.head("releases/0.4.1/lyra-0.4.1.tar.gz")).toBeNull();
  });
});

describe("device update endpoints", () => {
  it("latest: semver order, channel semantics, min_compatible_version", async () => {
    await publish("0.4.0");
    await publish("0.10.0", { min: "0.4.0" }); // numeric (not lexical) comparison
    await publish("0.5.0");
    await publish("0.11.0", { channel: "beta" });
    await publish("0.12.0", { channel: "beta", min: "0.11.0" });
    const a = await signup("a@x.io");
    const d = await claimedDevice(a);
    const latest = (q: string) => d.json(`/updates/latest?${q}`);

    const s = await latest("channel=stable&current=0.4.0");
    expect(s.available).toBe(true);
    expect(s.release).toMatchObject({ version: "0.10.0", channel: "stable", min_compatible_version: "0.4.0", requires_reboot: false, url: "/api/v1/device/updates/0.10.0/bundle" });
    expect(Object.keys(s.release).sort()).toEqual(["changelog", "channel", "min_compatible_version", "published_at", "requires_reboot", "sha256", "size_bytes", "url", "version"]);

    // 0.3.0 is too old for 0.10.0 (min 0.4.0): the newest compatible step is offered instead.
    expect((await latest("channel=stable&current=0.3.0")).release.version).toBe("0.5.0");
    expect(await latest("channel=stable&current=0.10.0")).toEqual({ available: false, release: null });
    expect((await latest("current=0.4.0")).release.version).toBe("0.10.0"); // channel defaults to stable

    // beta gets beta releases and newer stable ones
    expect((await latest("channel=beta&current=0.10.0")).release.version).toBe("0.11.0");
    expect((await latest("channel=beta&current=0.11.0")).release.version).toBe("0.12.0");
    expect((await latest("channel=beta&current=0.4.0")).release.version).toBe("0.11.0");
    await publish("0.13.0");
    expect((await latest("channel=beta&current=0.12.0")).release).toMatchObject({ version: "0.13.0", channel: "stable" });
    // pre-release current < release
    expect((await latest("channel=stable&current=0.13.0-dev")).release.version).toBe("0.13.0");

    expect((await d.req("/updates/latest?channel=nightly&current=0.4.0")).status).toBe(422);
    expect((await d.req("/updates/latest?channel=stable")).status).toBe(400);
    expect((await d.req("/updates/latest?channel=stable&current=banana")).status).toBe(400);
  });

  it("requires device auth and a claimed device", async () => {
    await publish("0.4.1");
    expect((await call("/api/v1/device/updates/latest?current=0.4.0", { csrf: false })).status).toBe(401);
    expect((await call("/api/v1/device/updates/0.4.1/bundle", { csrf: false })).status).toBe(401);
    const u = new Device();
    await u.register();
    expect((await u.req("/updates/latest?current=0.4.0")).status).toBe(403);
    expect((await u.req("/updates/0.4.1/bundle")).status).toBe(403);
    // user cookies are not device credentials
    const a = await signup("a@x.io");
    expect((await a.req("/api/v1/device/updates/latest?current=0.4.0")).status).toBe(401);
  });

  it("bundle download streams with ETag, Range/206, If-None-Match", async () => {
    const { sha, data } = await publish("0.4.1", { data: bundle(10_000, 9) });
    const a = await signup("a@x.io");
    const d = await claimedDevice(a);
    const full = await d.req("/updates/0.4.1/bundle");
    expect(full.status).toBe(200);
    expect(full.headers.get("ETag")).toBe(`"${sha}"`);
    expect(full.headers.get("Content-Length")).toBe("10000");
    expect(full.headers.get("Accept-Ranges")).toBe("bytes");
    expect(full.headers.get("Content-Type")).toBe("application/gzip");
    expect(full.headers.get("X-Content-Sha256")).toBe(sha);
    expect(new Uint8Array(await full.arrayBuffer())).toEqual(data);

    const part = await d.req("/updates/0.4.1/bundle", { headers: { Range: "bytes=4000-", "If-Range": `"${sha}"` } });
    expect(part.status).toBe(206);
    expect(part.headers.get("Content-Range")).toBe("bytes 4000-9999/10000");
    expect(new Uint8Array(await part.arrayBuffer())).toEqual(data.slice(4000));
    expect((await d.req("/updates/0.4.1/bundle", { headers: { Range: "bytes=20000-" } })).status).toBe(416);
    expect((await d.req("/updates/0.4.1/bundle", { headers: { "If-None-Match": `"${sha}"` } })).status).toBe(304);
    expect((await d.req("/updates/9.9.9/bundle")).status).toBe(404);
  });
});

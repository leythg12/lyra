import { env } from "cloudflare:workers";
import { beforeEach, describe, expect, it } from "vitest";
import { call, claimedDevice, Device, resetDb, SAMPLE_STATE, signup, uploadTrack } from "./helpers";

beforeEach(resetDb);

describe("device registration and claim", () => {
  it("register → claim code → claim → heartbeat reports claimed", async () => {
    const user = await signup("a@x.io", { name: "Alice" });
    const d = new Device();
    const r = await d.register();
    expect(r.status).toBe(201);
    expect(r.body.status).toBe("unclaimed");
    expect(r.body.claim_code).toMatch(/^[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}$/);
    expect(r.body.claim_url).toBe(`https://music.leyth.dev/devices/claim?code=${r.body.claim_code}`);
    const ttl = Date.parse(r.body.claim_expires_at) - Date.now();
    expect(ttl).toBeGreaterThan(29 * 60e3);
    expect(ttl).toBeLessThanOrEqual(30 * 60e3);
    const row = await env.DB.prepare("SELECT secret_hash FROM devices WHERE id = ?1").bind(d.id).first<{ secret_hash: string }>();
    expect(row!.secret_hash).toMatch(/^[0-9a-f]{64}$/);
    expect(row!.secret_hash).not.toBe(d.secret);

    // re-register with same secret: 200, same code
    const again = await d.register();
    expect(again.status).toBe(200);
    expect(again.body.claim_code).toBe(r.body.claim_code);

    const hb0 = await d.heartbeat();
    expect(hb0).toMatchObject({ claimed: false, owner_name: null, claim_code: r.body.claim_code, commands: [], library_revision: 0, heartbeat_interval_s: 15, sync_interval_s: 300 });

    // claim with lowercase / no dash / O instead of 0 normalisation
    const code = r.body.claim_code.replace("-", "").toLowerCase();
    const claimed = await user.json("/api/v1/devices/claim", { body: { claim_code: code, name: "Kitchen" } }, 200);
    expect(claimed.device).toMatchObject({ id: d.id, name: "Kitchen", short_id: d.id.split("-").slice(0, 4).join("-"), deletion_policy: "keep" });
    expect(claimed.device.claimed_at).toBeTruthy();

    const hb = await d.heartbeat();
    expect(hb).toMatchObject({ claimed: true, owner_name: "Alice", claim_code: null, claim_expires_at: null, settings: { deletion_policy: "keep", device_name: "Kitchen" } });
    expect((await d.register()).body).toEqual({ status: "claimed" });
    expect((await d.req("/claim-code", { method: "POST" })).status).toBe(409);

    // code is single-use
    expect((await user.json("/api/v1/devices/claim", { body: { claim_code: r.body.claim_code } }, 404)).error.code).toBe("not_found");
  });

  it("register validation and secret conflicts", async () => {
    const d = new Device();
    const bad = (body: unknown) => call("/api/v1/device/register", { body, csrf: false, ip: d.ip });
    expect((await bad({ device_id: "LYRA-123", device_secret: d.secret })).status).toBe(422);
    expect((await bad({ device_id: d.id.toLowerCase(), device_secret: d.secret })).status).toBe(422);
    expect((await bad({ device_id: d.id, device_secret: "short" })).status).toBe(422);
    expect((await d.register()).status).toBe(201);
    const r = await bad({ device_id: d.id, device_secret: "x".repeat(40) });
    expect(r.status).toBe(409);
  });

  it("register is rate limited to 5/min per IP", async () => {
    const ip = "10.77.0.1";
    for (let i = 0; i < 2; i++) {
      const d = new Device();
      d.ip = ip;
      expect((await d.register()).status).toBe(201);
    }
    // Saturate the current and next fixed window (avoids flakiness at a minute boundary).
    const minute = Math.floor(Date.now() / 60_000);
    await env.DB.batch([minute, minute + 1].map((m) =>
      env.DB.prepare(`INSERT INTO rate_limits (key, window_start, count) VALUES ('register:${ip}', ?1, 5) ON CONFLICT (key, window_start) DO UPDATE SET count = 5`).bind(m)));
    const d = new Device();
    d.ip = ip;
    expect((await d.register()).status).toBe(429);
  });

  it("heartbeat keeps additive system fields such as throttled", async () => {
    const user = await signup("throttle@example.com", { name: "Tess" });
    const d = await claimedDevice(user);
    await d.heartbeat({ state: { ...SAMPLE_STATE, system: { ...SAMPLE_STATE.system, cpu_temp_c: 78.5, throttled: true } } });
    const got = await user.json(`/api/v1/devices/${d.id}`);
    expect(got.device.state.system).toMatchObject({ cpu_temp_c: 78.5, throttled: true });
  });

  it("expired claim codes are rejected and renewed on heartbeat", async () => {
    const user = await signup("a@x.io");
    const d = new Device();
    const r = await d.register();
    await env.DB.prepare("UPDATE devices SET claim_expires_at = '2000-01-01T00:00:00.000Z'").run();
    await user.json("/api/v1/devices/claim", { body: { claim_code: r.body.claim_code } }, 404);
    const hb = await d.heartbeat();
    expect(hb.claim_code).not.toBe(r.body.claim_code);
    expect(Date.parse(hb.claim_expires_at)).toBeGreaterThan(Date.now());
    const cc = await d.json("/claim-code", { method: "POST" });
    expect(cc.claim_code).not.toBe(hb.claim_code);
    await user.json("/api/v1/devices/claim", { body: { claim_code: cc.claim_code } }, 200);
  });

  it("device auth rejects wrong secrets", async () => {
    const d = new Device();
    await d.register();
    const r = await call("/api/v1/device/heartbeat", { body: { state: SAMPLE_STATE }, csrf: false, headers: { Authorization: `Bearer ${d.id}.${"y".repeat(64)}` } });
    expect(r.status).toBe(401);
    expect((await call("/api/v1/device/heartbeat", { body: { state: SAMPLE_STATE }, csrf: false })).status).toBe(401);
  });
});

describe("devices (user side)", () => {
  it("list/online status, patch, recent syncs, delete revokes", async () => {
    const a = await signup("a@x.io");
    const d = await claimedDevice(a);
    let list = await a.json("/api/v1/devices");
    expect(list.items).toHaveLength(1);
    expect(list.items[0].status).toBe("offline");
    await d.heartbeat();
    list = await a.json("/api/v1/devices");
    expect(list.items[0].status).toBe("online");
    expect(list.items[0].state.playback.volume).toBe(50);
    expect((await a.json("/api/v1/library/stats")).online_device_count).toBe(1);
    await env.DB.prepare("UPDATE devices SET last_seen_at = ?1").bind(new Date(Date.now() - 46_000).toISOString()).run();
    expect((await a.json("/api/v1/devices")).items[0].status).toBe("offline");

    const p = await a.json(`/api/v1/devices/${d.id}`, { method: "PATCH", body: { name: "Bedroom", deletion_policy: "mirror" } }, 200);
    expect(p.device).toMatchObject({ name: "Bedroom", deletion_policy: "mirror" });
    await a.json(`/api/v1/devices/${d.id}`, { method: "PATCH", body: { deletion_policy: "nuke" } }, 422);
    expect((await d.heartbeat()).settings).toEqual({ deletion_policy: "mirror", device_name: "Bedroom" });

    await d.json("/sync/report", { body: { started_at: new Date().toISOString(), finished_at: new Date().toISOString(), result: "ok", downloaded: 3, deleted: 0, bytes: 1000, errors: [], cursor: 5 } }, 204);
    const det = await a.json(`/api/v1/devices/${d.id}`);
    expect(det.recent_syncs).toHaveLength(1);
    expect(det.recent_syncs[0]).toMatchObject({ result: "ok", downloaded: 3, bytes: 1000, cursor: 5, errors: [] });

    expect((await a.req(`/api/v1/devices/${d.id}`, { method: "DELETE" })).status).toBe(204);
    expect((await d.req("/heartbeat", { body: { state: SAMPLE_STATE } })).status).toBe(401);
    // the device re-registers automatically and gets a new claim code
    const re = await d.register();
    expect(re.status).toBe(201);
    expect(re.body.status).toBe("unclaimed");
  });

  it("commands: validation, offline 409, delivery, ack, expiry, history", async () => {
    const a = await signup("a@x.io");
    const d = await claimedDevice(a);
    const cmd = (body: unknown, status: number) => a.json(`/api/v1/devices/${d.id}/commands`, { body }, status);
    expect((await cmd({ type: "pause", payload: {} }, 409)).error.code).toBe("device_offline");
    await d.heartbeat();
    await cmd({ type: "explode", payload: {} }, 422);
    await cmd({ type: "set_volume", payload: { volume: 101 } }, 422);
    await cmd({ type: "set_volume", payload: {} }, 422);
    await cmd({ type: "pause", payload: { x: 1 } }, 422);
    await cmd({ type: "seek", payload: { position_ms: -1 } }, 422);
    await cmd({ type: "set_repeat", payload: { repeat: "sometimes" } }, 422);
    await cmd({ type: "set_output", payload: { output: "bluetooth", address: "nope" } }, 422);
    await cmd({ type: "play_playlist", payload: { playlist_id: "pl_doesnotexist" } }, 422);
    const { playlist } = await a.json("/api/v1/playlists", { body: { name: "P" } }, 201);

    const c1 = (await cmd({ type: "set_volume", payload: { volume: 30 } }, 201)).command;
    expect(c1).toMatchObject({ type: "set_volume", payload: { volume: 30 }, status: "pending", error: null });
    expect(c1.id).toMatch(/^cmd_/);
    const c2 = (await cmd({ type: "play_playlist", payload: { playlist_id: playlist.id, shuffle: true, start_index: 0 } }, 201)).command;
    const c3 = (await cmd({ type: "set_output", payload: { output: "bluetooth", address: "aa:bb:cc:dd:ee:ff" } }, 201)).command;
    expect(c3.payload.address).toBe("AA:BB:CC:DD:EE:FF");
    // a stale command is expired, not delivered
    await env.DB.prepare("UPDATE device_commands SET created_at = ?2 WHERE id = ?1").bind(c3.id, new Date(Date.now() - 61_000).toISOString()).run();

    const hb = await d.heartbeat();
    expect(hb.commands.map((c: any) => c.id)).toEqual([c1.id, c2.id]);
    expect(hb.commands.every((c: any) => c.status === "delivered")).toBe(true);
    expect((await d.heartbeat()).commands).toEqual([]);

    await d.json(`/commands/${c1.id}/ack`, { body: { status: "done" } }, 204);
    await d.json(`/commands/${c1.id}/ack`, { body: { status: "done" } }, 204); // idempotent
    await d.json(`/commands/${c1.id}/ack`, { body: { status: "failed" } }, 409);
    await d.json(`/commands/${c2.id}/ack`, { body: { status: "failed", error: "playlist empty" } }, 204);
    await d.json(`/commands/${c2.id}/ack`, { body: { status: "maybe" } }, 422);

    const other = await claimedDevice(a, "Other");
    await other.json(`/commands/${c1.id}/ack`, { body: { status: "done" } }, 404);

    const hist = await a.json(`/api/v1/devices/${d.id}/commands`);
    const byId = Object.fromEntries(hist.items.map((c: any) => [c.id, c]));
    expect(byId[c1.id].status).toBe("done");
    expect(byId[c2.id]).toMatchObject({ status: "failed", error: "playlist empty" });
    expect(byId[c3.id].status).toBe("expired");
  });

  it("heartbeat records plays only for the owner's tracks", async () => {
    const a = await signup("a@x.io");
    const b = await signup("b@x.io");
    const ta = await uploadTrack(a);
    const tb = await uploadTrack(b);
    const d = await claimedDevice(a);
    const at = new Date(Date.now() - 1000).toISOString();
    const plays = [
      { track_id: ta.id, played_at: at, duration_played_ms: 60000 },
      { track_id: ta.id, played_at: at, duration_played_ms: 60000 }, // duplicate ignored
      { track_id: tb.id, played_at: at, duration_played_ms: 60000 }, // other user's track ignored
      { track_id: "trk_x", played_at: "garbage", duration_played_ms: 1 },
    ];
    await d.heartbeat({ recent_plays: plays });
    await d.heartbeat({ recent_plays: plays });
    const recent = await a.json("/api/v1/library/recent");
    expect(recent.played).toHaveLength(1);
    expect(recent.played[0]).toMatchObject({ track: { id: ta.id }, device_id: d.id });
    expect((await b.json("/api/v1/library/recent")).played).toEqual([]);
  });

  it("cross-user isolation for devices", async () => {
    const a = await signup("a@x.io");
    const b = await signup("b@x.io");
    const d = await claimedDevice(a);
    await d.heartbeat();
    for (const [method, path, body] of [
      ["GET", `/api/v1/devices/${d.id}`],
      ["PATCH", `/api/v1/devices/${d.id}`, { name: "x" }],
      ["DELETE", `/api/v1/devices/${d.id}`],
      ["POST", `/api/v1/devices/${d.id}/commands`, { type: "pause", payload: {} }],
      ["GET", `/api/v1/devices/${d.id}/commands`],
    ] as [string, string, unknown?][]) {
      expect((await b.req(path, { method, body })).status, `${method} ${path}`).toBe(404);
    }
    expect((await b.json("/api/v1/devices")).items).toEqual([]);
    // B cannot steal a claimed device; B cannot use A's playlist in a command to B's device
    const { playlist } = await a.json("/api/v1/playlists", { body: { name: "A's" } }, 201);
    const db = await claimedDevice(b);
    await db.heartbeat();
    await b.json(`/api/v1/devices/${db.id}/commands`, { body: { type: "play_playlist", payload: { playlist_id: playlist.id } } }, 422);
  });
});

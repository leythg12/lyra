import { COMMAND_TYPES, type CommandType } from "@lyra/api-types";
import { Hono } from "hono";
import type { AppEnv } from "../env";
import { newId, normalizeClaimCode } from "../lib/crypto";
import { ApiError, json, noContent, readJson } from "../lib/http";
import { LIMITS, rateLimit } from "../lib/ratelimit";
import type { CommandRow, DeviceRow, SyncReportRow } from "../lib/rows";
import { commandOut, deviceOut, isOnline, syncReportOut } from "../lib/serialize";
import { isoAgo, nowIso } from "../lib/time";
import { fail, isObject, optBool, reqBool, reqEnum, reqInt, reqString } from "../lib/validate";

export const devices = new Hono<AppEnv>();

export const COMMAND_TTL_MS = 60_000;

async function getOwnedDevice(db: D1Database, userId: string, id: string): Promise<DeviceRow> {
  const d = await db.prepare("SELECT * FROM devices WHERE id = ?1 AND user_id = ?2").bind(id, userId).first<DeviceRow>();
  if (!d) throw new ApiError("not_found", "Device not found");
  return d;
}

devices.get("/", async (c) => {
  const r = await c.env.DB.prepare("SELECT * FROM devices WHERE user_id = ?1 ORDER BY claimed_at, id").bind(c.get("user").id).all<DeviceRow>();
  const now = Date.now();
  return json({ items: r.results.map((d) => deviceOut(d, now)) });
});

devices.post("/claim", async (c) => {
  const user = c.get("user");
  // Dedicated, tight limit for claim attempts (claim codes are 40-bit and expire after 30 min;
  // this makes online guessing hopeless even for a signed-in attacker).
  await rateLimit(c.env.DB, `claim:${user.id}`, LIMITS.claim);
  const body = await readJson(c);
  const code = normalizeClaimCode(reqString(body.claim_code, "claim_code", { min: 1, max: 32 }));
  const name = body.name === undefined || body.name === null ? undefined : reqString(body.name, "name", { min: 1, max: 64 });
  if (!/^[0-9A-Z]{8}$/.test(code)) throw new ApiError("not_found", "Invalid or expired claim code");
  const d = await c.env.DB.prepare("SELECT * FROM devices WHERE claim_code = ?1").bind(code).first<DeviceRow>();
  if (!d || !d.claim_expires_at || Date.parse(d.claim_expires_at) <= Date.now()) throw new ApiError("not_found", "Invalid or expired claim code");
  if (d.user_id) throw new ApiError("conflict", "Device is already claimed");
  const now = nowIso();
  // Conditional update guards against two users racing for the same code. sync_cursor = -1 forces
  // the device's next sync to be a full snapshot of its new owner's library.
  const res = await c.env.DB
    .prepare(
      `UPDATE devices SET user_id = ?2, claim_code = NULL, claim_expires_at = NULL, claimed_at = ?3, name = COALESCE(?4, name),
         sync_cursor = -1, updated_at = ?3
       WHERE id = ?1 AND user_id IS NULL AND claim_code = ?5`,
    )
    .bind(d.id, user.id, now, name ?? null, code)
    .run();
  if (!res.meta.changes) throw new ApiError("conflict", "Device is already claimed");
  return json({ device: deviceOut((await getOwnedDevice(c.env.DB, user.id, d.id))) });
});

devices.get("/:id", async (c) => {
  const d = await getOwnedDevice(c.env.DB, c.get("user").id, c.req.param("id"));
  const r = await c.env.DB.prepare("SELECT * FROM sync_reports WHERE device_id = ?1 ORDER BY finished_at DESC LIMIT 10").bind(d.id).all<SyncReportRow>();
  return json({ device: deviceOut(d), recent_syncs: r.results.map(syncReportOut) });
});

devices.patch("/:id", async (c) => {
  const uid = c.get("user").id;
  const d = await getOwnedDevice(c.env.DB, uid, c.req.param("id"));
  const body = await readJson(c);
  const name = body.name === undefined ? undefined : reqString(body.name, "name", { min: 1, max: 64 });
  const policy = body.deletion_policy === undefined ? undefined : reqEnum(body.deletion_policy, "deletion_policy", ["keep", "mirror"] as const);
  if (name !== undefined || policy !== undefined) {
    await c.env.DB
      .prepare("UPDATE devices SET name = COALESCE(?2, name), deletion_policy = COALESCE(?3, deletion_policy), updated_at = ?4 WHERE id = ?1")
      .bind(d.id, name ?? null, policy ?? null, nowIso())
      .run();
  }
  return json({ device: deviceOut(await getOwnedDevice(c.env.DB, uid, d.id)) });
});

devices.delete("/:id", async (c) => {
  const uid = c.get("user").id;
  const d = await getOwnedDevice(c.env.DB, uid, c.req.param("id"));
  // Row deletion revokes the device secret; device_commands and sync_reports cascade.
  await c.env.DB.batch([
    c.env.DB.prepare("DELETE FROM device_commands WHERE device_id = ?1").bind(d.id),
    c.env.DB.prepare("DELETE FROM sync_reports WHERE device_id = ?1").bind(d.id),
    c.env.DB.prepare("DELETE FROM devices WHERE id = ?1 AND user_id = ?2").bind(d.id, uid),
  ]);
  return noContent();
});

const MAC_RE = /^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$/;

/** Validate a command payload per type; returns the normalized payload. */
async function validateCommand(db: D1Database, userId: string, type: CommandType, payload: unknown): Promise<Record<string, unknown>> {
  const p = payload === undefined || payload === null ? {} : payload;
  if (!isObject(p)) fail("payload must be an object");
  const only = (keys: string[]) => {
    const extra = Object.keys(p).filter((k) => !keys.includes(k));
    if (extra.length) fail(`Unexpected payload fields for ${type}: ${extra.join(", ")}`);
  };
  switch (type) {
    case "play": case "pause": case "toggle": case "stop": case "next": case "previous": case "sync_now":
      only([]);
      return {};
    case "set_volume":
      only(["volume"]);
      return { volume: reqInt(p.volume, "payload.volume", { min: 0, max: 100 }) };
    case "seek":
      only(["position_ms"]);
      return { position_ms: reqInt(p.position_ms, "payload.position_ms", { min: 0, max: 100 * 3600 * 1000 }) };
    case "play_playlist": {
      only(["playlist_id", "shuffle", "start_index"]);
      const playlist_id = reqString(p.playlist_id, "payload.playlist_id", { min: 1, max: 64 });
      const owned = await db.prepare("SELECT 1 AS x FROM playlists WHERE id = ?1 AND user_id = ?2").bind(playlist_id, userId).first();
      if (!owned) fail("payload.playlist_id does not reference one of your playlists");
      const out: Record<string, unknown> = { playlist_id };
      const shuffle = optBool(p.shuffle, "payload.shuffle");
      if (shuffle !== undefined) out.shuffle = shuffle;
      if (p.start_index !== undefined) out.start_index = reqInt(p.start_index, "payload.start_index", { min: 0, max: 4999 });
      return out;
    }
    case "set_shuffle":
      only(["shuffle"]);
      return { shuffle: reqBool(p.shuffle, "payload.shuffle") };
    case "set_repeat":
      only(["repeat"]);
      return { repeat: reqEnum(p.repeat, "payload.repeat", ["off", "all", "one"] as const) };
    case "set_output": {
      only(["output", "address"]);
      const out: Record<string, unknown> = { output: reqEnum(p.output, "payload.output", ["analog", "bluetooth"] as const) };
      if (p.address !== undefined) {
        const a = reqString(p.address, "payload.address");
        if (!MAC_RE.test(a)) fail("payload.address must be a Bluetooth MAC address");
        out.address = a.toUpperCase();
      }
      return out;
    }
  }
}

devices.post("/:id/commands", async (c) => {
  const uid = c.get("user").id;
  const d = await getOwnedDevice(c.env.DB, uid, c.req.param("id"));
  const body = await readJson(c);
  const type = reqEnum(body.type, "type", COMMAND_TYPES);
  const payload = await validateCommand(c.env.DB, uid, type, body.payload);
  if (!isOnline(d)) throw new ApiError("device_offline", "Device is offline (no heartbeat in the last 45 s)");
  const now = nowIso();
  const row: CommandRow = {
    id: newId("cmd"), device_id: d.id, user_id: uid, type, payload: JSON.stringify(payload), status: "pending", error: null, created_at: now, updated_at: now,
  };
  await c.env.DB
    .prepare("INSERT INTO device_commands (id, device_id, user_id, type, payload, status, error, created_at, updated_at) VALUES (?1, ?2, ?3, ?4, ?5, 'pending', NULL, ?6, ?6)")
    .bind(row.id, row.device_id, row.user_id, row.type, row.payload, now)
    .run();
  return json({ command: commandOut(row) }, 201);
});

devices.get("/:id/commands", async (c) => {
  const d = await getOwnedDevice(c.env.DB, c.get("user").id, c.req.param("id"));
  const now = nowIso();
  // Lazily expire undelivered commands so the history is accurate between heartbeats.
  const [, r] = await c.env.DB.batch<CommandRow>([
    c.env.DB.prepare("UPDATE device_commands SET status = 'expired', updated_at = ?3 WHERE device_id = ?1 AND status = 'pending' AND created_at < ?2").bind(d.id, isoAgo(COMMAND_TTL_MS), now),
    c.env.DB.prepare("SELECT * FROM device_commands WHERE device_id = ?1 ORDER BY created_at DESC, id DESC LIMIT 50").bind(d.id),
  ]);
  return json({ items: r.results.map(commandOut) });
});

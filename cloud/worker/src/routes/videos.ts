import { VIDEO_EXTENSIONS, type VideoListResponse } from "@lyra/api-types";
import { Hono } from "hono";
import { videoMaxBytes, type AppEnv } from "../env";
import { newId } from "../lib/crypto";
import { ApiError, json, noContent, readJson } from "../lib/http";
import { changeStmt } from "../lib/library";
import type { UploadRow, VideoRow } from "../lib/rows";
import { uploadOut, videoOut } from "../lib/serialize";
import { sniffVideo, VIDEO_CONTAINER, VIDEO_MIME } from "../lib/sniff";
import { nowIso } from "../lib/time";
import {
  abortUpload, assertPending, buildPartUrls, completeMultipart, createUploadRow, expectedPartSize, getUploadOf, partNumberParam,
  recordPart, rejectCompletedUpload, requireAllParts, uploadParts,
} from "../lib/uploads";
import { fail, reqInt, reqString, SHA256_RE } from "../lib/validate";
import { checkPin, PIN_RE, requireVideosPin, setPin, videoPinHash } from "../lib/videopin";

/**
 * Videos (v0.4). This section is intentionally hidden in LYRA Web (no navigation, no listing);
 * see docs/API.md "Videos (hidden section)". Same multipart protocol as music uploads; the
 * binding-mode part data route is the shared /api/v1/uploads/:id/parts/:n/data.
 */
export const videos = new Hono<AppEnv>();

videos.use("*", requireVideosPin);

const SNIFF_BYTES = 4096;
const TITLE_MAX = 300;

function extOf(filename: string): string {
  const i = filename.lastIndexOf(".");
  return i < 0 ? "" : filename.slice(i + 1).toLowerCase();
}

async function getVideo(db: D1Database, userId: string, id: string): Promise<VideoRow> {
  const v = await db.prepare("SELECT * FROM videos WHERE id = ?1 AND user_id = ?2").bind(id, userId).first<VideoRow>();
  if (!v) throw new ApiError("not_found", "Video not found");
  return v;
}

const getUpload = (db: D1Database, userId: string, id: string) => getUploadOf(db, userId, id, "video");

// ---- lock / PIN --------------------------------------------------------------------------------

videos.get("/lock", async (c) => {
  return json({ pin_enabled: (await videoPinHash(c.env.DB, c.get("user").id)) !== null });
});

videos.post("/pin", async (c) => {
  const uid = c.get("user").id;
  const body = await readJson(c, 4096);
  let pin: string | null;
  if (body.pin === null) pin = null;
  else {
    pin = reqString(body.pin, "pin", { trim: false });
    if (!PIN_RE.test(pin)) fail("pin must be 4 to 8 digits");
  }
  const current = await videoPinHash(c.env.DB, uid);
  if (current) {
    const cur = body.current_pin === undefined || body.current_pin === null ? null : reqString(body.current_pin, "current_pin", { max: 16, trim: false });
    await checkPin(c.env, uid, current, cur);
  }
  await setPin(c.env, uid, pin, nowIso());
  return json({ pin_enabled: pin !== null });
});

// ---- list / get / rename / delete -----------------------------------------------------------------

videos.get("/", async (c) => {
  const uid = c.get("user").id;
  const db = c.env.DB;
  const [list, agg, devs] = await db.batch<Record<string, unknown>>([
    db
      .prepare(
        `SELECT v.*, (SELECT MAX(seq) FROM changes ch WHERE ch.user_id = v.user_id AND ch.entity = 'video' AND ch.entity_id = v.id) AS change_seq
         FROM videos v WHERE v.user_id = ?1 ORDER BY v.created_at DESC, v.id DESC`,
      )
      .bind(uid),
    db.prepare("SELECT COUNT(*) AS n, COALESCE(SUM(size_bytes), 0) AS bytes FROM videos WHERE user_id = ?1").bind(uid),
    db.prepare("SELECT sync_cursor FROM devices WHERE user_id = ?1").bind(uid),
  ]);
  // A device has a video once its acknowledged sync cursor passed the video's last change.
  const cursors = (devs.results as { sync_cursor: number }[]).map((d) => d.sync_cursor);
  const resp: VideoListResponse = {
    items: (list.results as unknown as (VideoRow & { change_seq: number | null })[]).map((v) => ({
      ...videoOut(v),
      sync: { devices: cursors.length, synced: cursors.filter((cur) => cur >= 0 && cur >= (v.change_seq ?? 0)).length },
    })),
    count: agg.results[0].n as number,
    total_bytes: agg.results[0].bytes as number,
    max_bytes: videoMaxBytes(c.env),
  };
  return json(resp);
});

// ---- multipart upload (same protocol as /api/v1/uploads) ------------------------------------------

videos.post("/uploads", async (c) => {
  const user = c.get("user");
  const env = c.env;
  const body = await readJson(c);
  const filename = reqString(body.filename, "filename", { min: 1, max: 255 }).replace(/[\\/]/g, "_");
  const format = VIDEO_EXTENSIONS[extOf(filename)];
  if (!format) throw new ApiError("unsupported_media_type", "Unsupported video type (allowed: .mp4 .m4v .mov .mkv .webm)");
  const size = reqInt(body.size_bytes, "size_bytes", { min: 1 });
  const max = videoMaxBytes(env);
  if (size > max) throw new ApiError("payload_too_large", `Video exceeds the maximum size of ${max} bytes`);
  if (body.mime !== undefined) reqString(body.mime, "mime", { max: 100 });
  const sha = reqString(body.sha256, "sha256").toLowerCase();
  if (!SHA256_RE.test(sha)) fail("sha256 must be 64 hex characters");
  const base = filename.replace(/\.[^.]+$/, "").trim() || "Untitled";
  const title = body.title === undefined || body.title === null || (typeof body.title === "string" && body.title.trim() === "")
    ? base.slice(0, TITLE_MAX)
    : reqString(body.title, "title", { max: TITLE_MAX });

  const existing = await env.DB.prepare("SELECT * FROM videos WHERE user_id = ?1 AND sha256 = ?2").bind(user.id, sha).first<VideoRow>();
  if (existing) return json({ duplicate: true, video: videoOut(existing) }, 200);

  const pending = await env.DB
    .prepare("SELECT * FROM uploads WHERE user_id = ?1 AND sha256 = ?2 AND status = 'pending' AND expires_at > ?3 AND size_bytes = ?4 AND kind = 'video' ORDER BY created_at DESC LIMIT 1")
    .bind(user.id, sha, nowIso(), size)
    .first<UploadRow>();
  if (pending) return json({ duplicate: false, upload: uploadOut(pending, await uploadParts(env.DB, pending.id)) }, 200);

  const row = await createUploadRow(env, {
    userId: user.id, kind: "video", filename, size, mime: VIDEO_MIME[format], sha256: sha, format,
    metadata: JSON.stringify({ title }), key: `u/${user.id}/v/${sha}.${format}`,
  });
  return json({ duplicate: false, upload: uploadOut(row, []) }, 201);
});

videos.get("/uploads/:id", async (c) => {
  const u = await getUpload(c.env.DB, c.get("user").id, c.req.param("id"));
  return json({ upload: uploadOut(u, await uploadParts(c.env.DB, u.id)) });
});

videos.post("/uploads/:id/parts", async (c) => {
  const u = await getUpload(c.env.DB, c.get("user").id, c.req.param("id"));
  assertPending(u);
  const body = await readJson(c);
  if (!Array.isArray(body.part_numbers) || body.part_numbers.length === 0) fail("part_numbers must be a non-empty array");
  if (body.part_numbers.length > 100) fail("part_numbers must have at most 100 entries");
  const nums = [...new Set(body.part_numbers.map((n: unknown) => reqInt(n, "part_numbers[]", { min: 1, max: u.part_count })))] as number[];
  return json({ parts: await buildPartUrls(c.env, u, nums, new URL(c.req.url).origin) });
});

videos.post("/uploads/:id/parts/:n", async (c) => {
  const u = await getUpload(c.env.DB, c.get("user").id, c.req.param("id"));
  assertPending(u);
  const n = partNumberParam(c.req.param("n"), u);
  const body = await readJson(c);
  const etag = reqString(body.etag, "etag", { min: 1, max: 200 }).replace(/^W\//, "").replace(/^"|"$/g, "");
  if (!etag) fail("etag must not be empty");
  const size = reqInt(body.size_bytes, "size_bytes", { min: 1 });
  if (size !== expectedPartSize(u, n)) fail(`size_bytes for part ${n} must be ${expectedPartSize(u, n)}`);
  await recordPart(c.env.DB, u.id, n, etag, size);
  return noContent();
});

videos.post("/uploads/:id/complete", async (c) => {
  const uid = c.get("user").id;
  const env = c.env;
  const u = await getUpload(env.DB, uid, c.req.param("id"));
  if (u.status === "completed" && u.video_id) {
    const v = await env.DB.prepare("SELECT * FROM videos WHERE id = ?1 AND user_id = ?2").bind(u.video_id, uid).first<VideoRow>();
    if (v) return json({ video: videoOut(v) });
  }
  assertPending(u);
  const parts = await requireAllParts(env.DB, u);
  await completeMultipart(env, u, parts);

  // Size and magic bytes from a ranged read of the first 4 KiB (never the whole file).
  const head = await env.MUSIC.get(u.r2_key, { range: { offset: 0, length: SNIFF_BYTES } });
  const headBytes = head ? new Uint8Array(await head.arrayBuffer()) : new Uint8Array();
  const format = u.format as VideoRow["format"];
  if (!head || head.size !== u.size_bytes) {
    await rejectCompletedUpload(env, u, "validation_failed", `Uploaded size ${head?.size ?? 0} does not match declared size ${u.size_bytes}`);
  }
  const container = sniffVideo(headBytes);
  if (container !== VIDEO_CONTAINER[format]) {
    await rejectCompletedUpload(env, u, "unsupported_media_type", `File content is ${container ?? "not a supported video container"}, expected ${format}`);
  }

  const now = nowIso();
  let title = u.filename;
  try {
    title = (JSON.parse(u.metadata) as { title?: string }).title || title;
  } catch {
    /* keep filename */
  }
  const finish = (id: string) => [
    env.DB.prepare("UPDATE uploads SET status = 'completed', video_id = ?2 WHERE id = ?1").bind(u.id, id),
    env.DB.prepare("DELETE FROM upload_parts WHERE upload_id = ?1").bind(u.id),
  ];
  let videoId = newId("vid");
  try {
    await env.DB.batch([
      env.DB
        .prepare(
          `INSERT INTO videos (id, user_id, title, filename, format, mime, size_bytes, sha256, r2_key, created_at, updated_at)
           VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?10)`,
        )
        .bind(videoId, uid, title, u.filename, format, u.mime, u.size_bytes, u.sha256, u.r2_key, now),
      ...finish(videoId),
      changeStmt(env.DB, uid, "video", videoId, "upsert", now),
    ]);
  } catch (e) {
    if (!String(e).includes("UNIQUE")) throw e;
    // A concurrent upload of the same file won: point at it (same R2 key, same bytes).
    const winner = await env.DB.prepare("SELECT * FROM videos WHERE user_id = ?1 AND sha256 = ?2").bind(uid, u.sha256).first<VideoRow>();
    if (!winner) throw e;
    videoId = winner.id;
    await env.DB.batch(finish(videoId));
  }
  return json({ video: videoOut(await getVideo(env.DB, uid, videoId)) });
});

videos.delete("/uploads/:id", async (c) => {
  const u = await getUpload(c.env.DB, c.get("user").id, c.req.param("id"));
  if (u.status === "pending") await abortUpload(c.env, u);
  return noContent();
});

videos.get("/:id", async (c) => {
  return json({ video: videoOut(await getVideo(c.env.DB, c.get("user").id, c.req.param("id"))) });
});

videos.patch("/:id", async (c) => {
  const uid = c.get("user").id;
  const v = await getVideo(c.env.DB, uid, c.req.param("id"));
  const body = await readJson(c);
  const title = reqString(body.title, "title", { min: 1, max: TITLE_MAX });
  const now = nowIso();
  if (title !== v.title) {
    await c.env.DB.batch([
      c.env.DB.prepare("UPDATE videos SET title = ?2, updated_at = ?3 WHERE id = ?1").bind(v.id, title, now),
      changeStmt(c.env.DB, uid, "video", v.id, "upsert", now),
    ]);
  }
  return json({ video: videoOut(await getVideo(c.env.DB, uid, v.id)) });
});

videos.delete("/:id", async (c) => {
  const uid = c.get("user").id;
  const v = await getVideo(c.env.DB, uid, c.req.param("id"));
  await c.env.DB.batch([
    c.env.DB.prepare("DELETE FROM videos WHERE id = ?1").bind(v.id),
    changeStmt(c.env.DB, uid, "video", v.id, "delete", nowIso()),
  ]);
  await c.env.MUSIC.delete(v.r2_key); // key is per user + sha256 and unique among the user's videos
  return noContent();
});

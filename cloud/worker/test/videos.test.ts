import { env } from "cloudflare:workers";
import { beforeEach, describe, expect, it } from "vitest";
import { sniffVideo } from "../src/lib/sniff";
import { call, claimedDevice, resetDb, sha256, signup, uploadTrack, uploadVideo, videoFile } from "./helpers";

beforeEach(resetDb);

const MiB = 1024 * 1024;

describe("video sniffing", () => {
  it("recognises ISO-BMFF/QuickTime and EBML containers", () => {
    expect(sniffVideo(videoFile("mp4", 64))).toBe("isobmff");
    expect(sniffVideo(videoFile("mov", 64))).toBe("isobmff");
    expect(sniffVideo(videoFile("mkv", 64))).toBe("ebml");
    expect(sniffVideo(videoFile("webm", 64))).toBe("ebml");
    const oldMov = new Uint8Array(64);
    oldMov.set([0, 0, 0, 0x20, ...[..."moov"].map((c) => c.charCodeAt(0))]);
    expect(sniffVideo(oldMov)).toBe("isobmff");
    expect(sniffVideo(videoFile("junk", 64))).toBeNull();
    expect(sniffVideo(new Uint8Array([0x49, 0x44, 0x33, 4, 0, 0, 0, 0]))).toBeNull(); // ID3 (mp3)
  });
});

describe("videos (binding mode)", () => {
  it("multi-part upload, list with storage accounting, dedupe, rename, delete, change log", async () => {
    const a = await signup("a@x.io");
    const uid = (await a.json("/api/v1/auth/me")).user.id;
    const data = videoFile("mkv", 8 * MiB + 777, 1);
    const sha = await sha256(data);
    const r = await uploadVideo(a, { filename: "Holiday 2026.mkv", data });
    expect(r.status).toBe(200);
    expect(r.upload).toMatchObject({ part_count: 2, part_size: 8 * MiB, mode: "binding" });
    // binding-mode part URLs are the shared upload data route (no "videos" in the URL)
    const v = r.body.video;
    expect(v).toMatchObject({ title: "Holiday 2026", filename: "Holiday 2026.mkv", format: "mkv", mime: "video/x-matroska", size_bytes: data.byteLength, sha256: sha });
    expect(v.id).toMatch(/^vid_/);
    const obj = await env.MUSIC.head(`u/${uid}/v/${sha}.mkv`);
    expect(obj!.size).toBe(data.byteLength);

    // idempotent complete + duplicate detection
    expect((await a.json(`/api/v1/videos/uploads/${r.upload.id}/complete`, { body: {} }, 200)).video.id).toBe(v.id);
    expect(await a.json("/api/v1/videos/uploads", { body: { filename: "copy.mkv", size_bytes: data.byteLength, sha256: sha } }, 200)).toEqual({ duplicate: true, video: v });
    // music endpoints never see video uploads
    expect((await a.req(`/api/v1/uploads/${r.upload.id}`)).status).toBe(404);

    const t = await uploadTrack(a);
    const list = await a.json("/api/v1/videos", {}, 200);
    expect(list).toMatchObject({ count: 1, total_bytes: data.byteLength, max_bytes: 4 * 1024 * MiB });
    expect(list.items).toEqual([{ ...v, sync: { devices: 0, synced: 0 } }]);
    const stats = await a.json("/api/v1/library/stats", {}, 200);
    expect(stats.total_bytes).toBe(t.size_bytes); // music stats unchanged
    expect(stats.storage_bytes).toBe(t.size_bytes + data.byteLength);

    const renamed = await a.json(`/api/v1/videos/${v.id}`, { method: "PATCH", body: { title: "  Summer  " } }, 200);
    expect(renamed.video.title).toBe("Summer");
    expect((await a.req(`/api/v1/videos/${v.id}`, { method: "PATCH", body: { title: "" } })).status).toBe(422);

    expect((await a.req(`/api/v1/videos/${v.id}`, { method: "DELETE" })).status).toBe(204);
    expect(await env.MUSIC.head(`u/${uid}/v/${sha}.mkv`)).toBeNull();
    expect((await a.req(`/api/v1/videos/${v.id}`, { method: "DELETE" })).status).toBe(404);
    const ch = await env.DB.prepare("SELECT entity, entity_id, op FROM changes WHERE entity = 'video' ORDER BY seq").all();
    expect(ch.results).toEqual([
      { entity: "video", entity_id: v.id, op: "upsert" },
      { entity: "video", entity_id: v.id, op: "upsert" },
      { entity: "video", entity_id: v.id, op: "delete" },
    ]);
  });

  it("validates type, size limit (VIDEO_MAX_BYTES) and magic bytes", async () => {
    const a = await signup("a@x.io");
    const sha = "a".repeat(64);
    expect((await a.json("/api/v1/videos/uploads", { body: { filename: "x.avi", size_bytes: 10, sha256: sha } })).error.code).toBe("unsupported_media_type");
    expect((await a.json("/api/v1/videos/uploads", { body: { filename: "x.mp3", size_bytes: 10, sha256: sha } })).error.code).toBe("unsupported_media_type");
    const big = await a.req("/api/v1/videos/uploads", { body: { filename: "x.mp4", size_bytes: 4 * 1024 * MiB + 1, sha256: sha } });
    expect(big.status).toBe(413);
    const ok = await a.req("/api/v1/videos/uploads", { body: { filename: "x.mp4", size_bytes: 4 * 1024 * MiB, sha256: sha } });
    expect(ok.status).toBe(201);
    expect(((await ok.json()) as any).upload.part_count).toBe(512);
    const small = await a.req("/api/v1/videos/uploads", { body: { filename: "y.mp4", size_bytes: 2000, sha256: "b".repeat(64) }, env: { VIDEO_MAX_BYTES: "1000" } });
    expect(small.status).toBe(413);

    // content does not match the extension: rejected at completion, object deleted
    const uid = (await a.json("/api/v1/auth/me")).user.id;
    const webmAsMp4 = videoFile("webm", 3000, 4);
    const r = await uploadVideo(a, { filename: "clip.mp4", data: webmAsMp4 });
    expect(r.status).toBe(415);
    expect(r.body.error.code).toBe("unsupported_media_type");
    expect(await env.MUSIC.head(`u/${uid}/v/${await sha256(webmAsMp4)}.mp4`)).toBeNull();
    expect((await a.json(`/api/v1/videos/uploads/${r.upload.id}`)).upload.status).toBe("aborted");
    const junk = await uploadVideo(a, { filename: "clip.webm", data: videoFile("junk", 3000, 5) });
    expect(junk.status).toBe(415);
    // every accepted container
    for (const k of ["mp4", "mov", "webm"] as const) expect((await uploadVideo(a, { filename: `ok.${k}`, data: videoFile(k, 1500, k.length) })).status).toBe(200);
    expect((await a.json("/api/v1/videos")).count).toBe(3);
  });

  it("isolates users", async () => {
    const a = await signup("a@x.io");
    const b = await signup("b@x.io");
    const { body } = await uploadVideo(a);
    const v = body.video;
    expect((await b.json("/api/v1/videos")).items).toEqual([]);
    expect((await b.req(`/api/v1/videos/${v.id}`)).status).toBe(404);
    expect((await b.req(`/api/v1/videos/${v.id}`, { method: "PATCH", body: { title: "mine" } })).status).toBe(404);
    expect((await b.req(`/api/v1/videos/${v.id}`, { method: "DELETE" })).status).toBe(404);
    const pending = await a.json("/api/v1/videos/uploads", { body: { filename: "p.mp4", size_bytes: 100, sha256: "c".repeat(64) } }, 201);
    expect((await b.req(`/api/v1/videos/uploads/${pending.upload.id}`)).status).toBe(404);
    expect((await b.req(`/api/v1/videos/uploads/${pending.upload.id}/complete`, { body: {} })).status).toBe(404);
    // b's devices cannot fetch a's video
    const db = await claimedDevice(b);
    expect((await db.req(`/videos/${v.id}/file`)).status).toBe(404);
    expect((await db.json("/sync/changes?since=0")).videos).toEqual([]);
    expect((await a.json("/api/v1/videos")).count).toBe(1);
  });

  it("requires a session and the CSRF header", async () => {
    expect((await call("/api/v1/videos")).status).toBe(401);
    const a = await signup("a@x.io");
    expect((await a.req("/api/v1/videos/uploads", { body: { filename: "a.mp4", size_bytes: 1, sha256: "a".repeat(64) }, csrf: false })).status).toBe(403);
  });
});

describe("device video feed", () => {
  it("full snapshot after tracks/playlists, incremental upserts/deletes, Range download", async () => {
    const a = await signup("a@x.io");
    const t = await uploadTrack(a);
    const v1 = (await uploadVideo(a, { title: "One" })).body.video;
    const data2 = videoFile("mov", 6000, 7);
    const v2 = (await uploadVideo(a, { filename: "two.mov", data: data2 })).body.video;
    const d = await claimedDevice(a);
    const rev = (await d.heartbeat()).library_revision;
    expect((await a.json("/api/v1/videos")).items.map((x: any) => x.sync)).toEqual([{ devices: 1, synced: 0 }, { devices: 1, synced: 0 }]);

    // limit=1 pages: track | (no playlists) video | video
    const pages: any[] = [];
    let cur: string | null = null;
    do {
      const r: any = await d.json(`/sync/changes?since=0&limit=1${cur ? `&cursor=${cur}` : ""}`);
      pages.push(r);
      cur = r.next_cursor;
    } while (cur);
    expect(pages.flatMap((p) => p.tracks).map((x: any) => x.id)).toEqual([t.id]);
    const vids = pages.flatMap((p) => p.videos);
    expect(vids.map((x: any) => x.id).sort()).toEqual([v1.id, v2.id].sort());
    expect(pages[0].videos).toEqual([]); // tracks first
    expect(vids.find((x: any) => x.id === v2.id)).toEqual({
      id: v2.id, title: "two", filename: "two.mov", format: "mov", size_bytes: 6000, sha256: v2.sha256, created_at: v2.created_at, updated_at: v2.updated_at,
    });
    expect(pages.every((p) => Array.isArray(p.deleted_video_ids) && p.full === true)).toBe(true);
    // existing keys are unchanged; the new ones are added
    expect(Object.keys(pages[0]).sort()).toEqual(["cursor", "deleted_playlist_ids", "deleted_track_ids", "deleted_video_ids", "full", "has_more", "next_cursor", "playlists", "tracks", "videos"]);

    await d.json(`/sync/changes?since=${rev}`); // device acknowledges `rev`
    expect((await a.json("/api/v1/videos")).items.map((x: any) => x.sync)).toEqual([{ devices: 1, synced: 1 }, { devices: 1, synced: 1 }]);
    await a.json(`/api/v1/videos/${v1.id}`, { method: "PATCH", body: { title: "Uno" } }, 200);
    expect((await a.json("/api/v1/videos")).items.find((x: any) => x.id === v1.id).sync).toEqual({ devices: 1, synced: 0 });
    await a.req(`/api/v1/videos/${v2.id}`, { method: "DELETE" });
    const inc = await d.json(`/sync/changes?since=${rev}`);
    expect(inc).toMatchObject({ full: false, tracks: [], deleted_track_ids: [], playlists: [], deleted_playlist_ids: [], deleted_video_ids: [v2.id] });
    expect(inc.videos.map((x: any) => [x.id, x.title])).toEqual([[v1.id, "Uno"]]);

    // Range download of a video
    const v3data = videoFile("mp4", 9000, 8);
    const v3 = (await uploadVideo(a, { data: v3data })).body.video;
    const full = await d.req(`/videos/${v3.id}/file`);
    expect(full.status).toBe(200);
    expect(full.headers.get("ETag")).toBe(`"${v3.sha256}"`);
    expect(full.headers.get("Content-Type")).toBe("video/mp4");
    expect(new Uint8Array(await full.arrayBuffer())).toEqual(v3data);
    const part = await d.req(`/videos/${v3.id}/file`, { headers: { Range: "bytes=100-199" } });
    expect(part.status).toBe(206);
    expect(part.headers.get("Content-Range")).toBe("bytes 100-199/9000");
    expect(new Uint8Array(await part.arrayBuffer())).toEqual(v3data.slice(100, 200));
    expect((await d.req(`/videos/${v2.id}/file`)).status).toBe(404);
  });

  it("an account without videos pages exactly as before", async () => {
    const a = await signup("a@x.io");
    await uploadTrack(a);
    await uploadTrack(a);
    const d = await claimedDevice(a);
    // limit=2 with 2 tracks: page 1 = the tracks, page 2 = (empty) playlists, then done; no extra video page
    const p1 = await d.json("/sync/changes?since=0&limit=2");
    expect(p1).toMatchObject({ has_more: true, videos: [], deleted_video_ids: [] });
    expect(p1.tracks).toHaveLength(2);
    const p2 = await d.json(`/sync/changes?since=0&limit=2&cursor=${p1.next_cursor}`);
    expect(p2).toMatchObject({ has_more: false, next_cursor: null, tracks: [], playlists: [], videos: [] });
  });
});

describe("videos PIN", () => {
  it("set, require, verify, change and remove the PIN; wrong PINs are rate limited", async () => {
    const a = await signup("a@x.io");
    const { body } = await uploadVideo(a);
    expect(await a.json("/api/v1/videos/lock")).toEqual({ pin_enabled: false });
    expect((await a.req("/api/v1/videos/pin", { body: { pin: "12a4" } })).status).toBe(422);
    expect((await a.req("/api/v1/videos/pin", { body: { pin: "123" } })).status).toBe(422);
    expect(await a.json("/api/v1/videos/pin", { body: { pin: "2468" } }, 200)).toEqual({ pin_enabled: true });
    expect(await a.json("/api/v1/videos/lock")).toEqual({ pin_enabled: true });
    const row = await env.DB.prepare("SELECT pin_hash FROM video_settings").first<{ pin_hash: string }>();
    expect(row!.pin_hash).toMatch(/^pbkdf2-sha256\$/);

    // every video endpoint now needs the header
    expect((await a.req("/api/v1/videos")).status).toBe(403);
    expect((await a.req(`/api/v1/videos/${body.video.id}`, { method: "DELETE" })).status).toBe(403);
    expect((await a.req("/api/v1/videos/uploads", { body: { filename: "a.mp4", size_bytes: 1, sha256: "a".repeat(64) } })).status).toBe(403);
    const ok = await a.json("/api/v1/videos", { headers: { "X-Lyra-Videos-Pin": "2468" } }, 200);
    expect(ok.count).toBe(1);
    expect((await uploadVideo(a, { pin: "2468" })).status).toBe(200);

    // changing the PIN requires the current one
    expect((await a.req("/api/v1/videos/pin", { body: { pin: "1357" } })).status).toBe(403);
    expect(await a.json("/api/v1/videos/pin", { body: { pin: "1357", current_pin: "2468" } }, 200)).toEqual({ pin_enabled: true });
    expect((await a.req("/api/v1/videos", { headers: { "X-Lyra-Videos-Pin": "2468" } })).status).toBe(403);

    // 5 wrong PINs per minute (the stale PIN above was one), then 429
    await env.DB.prepare("DELETE FROM rate_limits WHERE key LIKE 'vpin:%'").run();
    const codes: number[] = [];
    for (let i = 0; i < 6; i++) codes.push((await a.req("/api/v1/videos", { headers: { "X-Lyra-Videos-Pin": `000${i}` } })).status);
    expect(codes).toEqual([403, 403, 403, 403, 403, 429]);
    const limited = await a.req("/api/v1/videos", { headers: { "X-Lyra-Videos-Pin": "1357" } });
    // the right PIN may still pass from the per-isolate cache of verified PINs; never with a wrong one
    expect([200, 429]).toContain(limited.status);
    expect((await a.req("/api/v1/videos/pin", { body: { pin: null, current_pin: "9999" } })).status).toBe(429);
    await env.DB.prepare("DELETE FROM rate_limits").run();

    // the PIN of one user does not affect another
    const b = await signup("b@x.io");
    expect((await b.json("/api/v1/videos", {}, 200)).count).toBe(0);

    expect(await a.json("/api/v1/videos/pin", { body: { pin: null, current_pin: "1357" } }, 200)).toEqual({ pin_enabled: false });
    expect((await a.json("/api/v1/videos", {}, 200)).count).toBe(2);
  });

  it("does not gate the device feed (device auth only)", async () => {
    const a = await signup("a@x.io");
    const v = (await uploadVideo(a)).body.video;
    await a.json("/api/v1/videos/pin", { body: { pin: "2468" } }, 200);
    const d = await claimedDevice(a);
    expect((await d.json("/sync/changes?since=0")).videos.map((x: any) => x.id)).toEqual([v.id]);
    expect((await d.req(`/videos/${v.id}/file`)).status).toBe(200);
  });
});

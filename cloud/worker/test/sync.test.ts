import { createExecutionContext, createScheduledController, waitOnExecutionContext } from "cloudflare:test";
import { env } from "cloudflare:workers";
import { beforeEach, describe, expect, it } from "vitest";
import { runCleanup } from "../src/cron";
import worker from "../src/index";
import { audioFile, claimedDevice, Device, resetDb, signup, uploadTrack } from "./helpers";

beforeEach(resetDb);

const PNG = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 7, 7, 7]);

/** Follow full-snapshot pagination to the end. */
async function fullSnapshot(d: Device, limit: number) {
  const pages: any[] = [];
  let page: string | null = null;
  do {
    const q: string = page ? `/sync/changes?since=0&limit=${limit}&cursor=${page}` : `/sync/changes?since=0&limit=${limit}`;
    const r = await d.json(q);
    pages.push(r);
    page = r.next_cursor;
    expect(r.has_more).toBe(page !== null);
  } while (page);
  return pages;
}

describe("sync changes", () => {
  it("unclaimed device is forbidden", async () => {
    const d = new Device();
    await d.register();
    expect((await d.req("/sync/changes?since=0")).status).toBe(403);
    expect((await d.req("/tracks/trk_x/file")).status).toBe(403);
  });

  it("full snapshot (paginated, tracks then playlists) then incremental with dedupe and tombstones", async () => {
    const a = await signup("a@x.io");
    const t1 = await uploadTrack(a, { metadata: { title: "one" } });
    const t2 = await uploadTrack(a, { metadata: { title: "two" } });
    const t3 = await uploadTrack(a, { metadata: { title: "three" } });
    const { playlist: p1 } = await a.json("/api/v1/playlists", { body: { name: "P1", track_ids: [t3.id, t1.id, t3.id] } }, 201);
    const { playlist: p2 } = await a.json("/api/v1/playlists", { body: { name: "P2" } }, 201);
    const d = await claimedDevice(a);
    const rev = (await d.heartbeat()).library_revision;
    expect(rev).toBeGreaterThan(0);

    const pages = await fullSnapshot(d, 2);
    expect(pages.length).toBe(3); // 2 tracks | 1 track + 1 playlist | 1 playlist
    expect(pages.every((p) => p.full === true && p.cursor === rev)).toBe(true);
    const tracks = pages.flatMap((p) => p.tracks);
    const pls = pages.flatMap((p) => p.playlists);
    expect(tracks.map((t: any) => t.id).sort()).toEqual([t1.id, t2.id, t3.id].sort());
    expect(tracks[0].artwork_url).toBeNull();
    expect(pls.map((p: any) => p.id).sort()).toEqual([p1.id, p2.id].sort());
    expect(pls.find((p: any) => p.id === p1.id)).toMatchObject({ name: "P1", track_ids: [t3.id, t1.id, t3.id], artwork_sha256: null });
    expect(pages[0].playlists).toEqual([]); // tracks first

    // nothing new
    const none = await d.json(`/sync/changes?since=${rev}`);
    expect(none).toMatchObject({ cursor: rev, has_more: false, full: false, tracks: [], playlists: [], deleted_track_ids: [], deleted_playlist_ids: [] });

    // mutations: t1 edited twice (deduped), t2 deleted, p2 deleted, artwork on t3
    await a.json(`/api/v1/tracks/${t1.id}`, { method: "PATCH", body: { title: "uno" } }, 200);
    await a.json(`/api/v1/tracks/${t1.id}`, { method: "PATCH", body: { title: "uno!" } }, 200);
    await a.req(`/api/v1/tracks/${t2.id}`, { method: "DELETE" });
    await a.req(`/api/v1/playlists/${p2.id}`, { method: "DELETE" });
    await a.json(`/api/v1/tracks/${t3.id}/artwork`, { method: "PUT", raw: PNG, headers: { "Content-Type": "image/png" } }, 200);

    const inc = await d.json(`/sync/changes?since=${rev}`);
    expect(inc.full).toBe(false);
    expect(inc.has_more).toBe(false);
    expect(inc.tracks.map((t: any) => t.id).sort()).toEqual([t1.id, t3.id].sort());
    expect(inc.tracks.find((t: any) => t.id === t1.id).title).toBe("uno!");
    const art = inc.tracks.find((t: any) => t.id === t3.id);
    expect(art.artwork_sha256).toMatch(/^[0-9a-f]{64}$/);
    expect(inc.tracks.find((t: any) => t.id === t1.id).artwork_sha256).toBeNull();
    expect(art.artwork_url).toMatch(new RegExp(`^/api/v1/device/tracks/${t3.id}/artwork\\?v=`));
    expect(inc.deleted_track_ids).toEqual([t2.id]);
    expect(inc.deleted_playlist_ids).toEqual([p2.id]);
    expect(inc.cursor).toBe((await d.heartbeat()).library_revision);

    // pagination of incremental changes
    const p1page = await d.json(`/sync/changes?since=${rev}&limit=1`);
    expect(p1page.has_more).toBe(true);
    expect(p1page.cursor).toBeGreaterThan(rev);
    expect(p1page.tracks.map((t: any) => t.id)).toEqual([t1.id]);
    expect(typeof p1page.next_cursor).toBe("string");
    expect(inc.next_cursor).toBeNull();
    expect(none.next_cursor).toBeNull();

    // contract: same `since` + &cursor=<next_cursor> until has_more=false
    const collect = async (step: (prev: any) => string) => {
      const seen = new Set<string>();
      let pg = p1page;
      let pagesN = 1;
      pg.tracks.forEach((t: any) => seen.add(t.id));
      while (pg.has_more) {
        pg = await d.json(step(pg));
        expect(pg.full).toBe(false);
        pagesN++;
        pg.tracks.forEach((t: any) => seen.add(t.id));
        pg.deleted_track_ids.forEach((id: string) => seen.add(`-${id}`));
        pg.deleted_playlist_ids.forEach((id: string) => seen.add(`-${id}`));
      }
      expect(pg.next_cursor).toBeNull();
      expect(pg.cursor).toBe(inc.cursor);
      return { seen, pagesN };
    };
    const viaToken = await collect((pg) => `/sync/changes?since=${rev}&limit=1&cursor=${pg.next_cursor}`);
    expect(viaToken.seen.has(t3.id) && viaToken.seen.has(`-${t2.id}`) && viaToken.seen.has(`-${p2.id}`)).toBe(true);
    // the legacy style (since=<cursor>) still works
    const viaSince = await collect((pg) => `/sync/changes?since=${pg.cursor}&limit=1`);
    expect([...viaSince.seen].sort()).toEqual([...viaToken.seen].sort());
    expect((await d.req(`/sync/changes?since=${rev}&cursor=garbage`)).status).toBe(400);
  });

  it("falls back to a full snapshot after retention pruning or with a foreign cursor", async () => {
    const a = await signup("a@x.io");
    await uploadTrack(a);
    const d = await claimedDevice(a);
    // claim sets cursor -1: even a non-zero since is answered with a snapshot until one completes
    expect((await d.json("/sync/changes?since=1")).full).toBe(true);
    const rev = (await d.heartbeat()).library_revision;
    expect((await d.json(`/sync/changes?since=${rev}`)).full).toBe(false);
    expect((await d.json(`/sync/changes?since=${rev + 1000}`)).full).toBe(true);
    await env.DB.prepare("INSERT INTO change_retention (user_id, pruned_through) SELECT user_id, ?1 FROM changes LIMIT 1").bind(rev).run();
    expect((await d.json(`/sync/changes?since=${rev - 1}`)).full).toBe(true);
    expect((await d.json(`/sync/changes?since=${rev}`)).full).toBe(false);
  });

  it("file download: Range/206/ETag streaming, ownership enforced", async () => {
    const a = await signup("a@x.io");
    const b = await signup("b@x.io");
    const data = audioFile("flac", 10000, 5);
    const t = await uploadTrack(a, { data });
    const tb = await uploadTrack(b);
    const d = await claimedDevice(a);

    const full = await d.req(`/tracks/${t.id}/file`);
    expect(full.status).toBe(200);
    expect(full.headers.get("ETag")).toBe(`"${t.sha256}"`);
    expect(full.headers.get("Content-Length")).toBe("10000");
    expect(full.headers.get("Accept-Ranges")).toBe("bytes");
    expect(new Uint8Array(await full.arrayBuffer())).toEqual(data);

    const part = await d.req(`/tracks/${t.id}/file`, { headers: { Range: "bytes=4000-" } });
    expect(part.status).toBe(206);
    expect(part.headers.get("Content-Range")).toBe("bytes 4000-9999/10000");
    expect(part.headers.get("Content-Length")).toBe("6000");
    expect(new Uint8Array(await part.arrayBuffer())).toEqual(data.slice(4000));

    const suffix = await d.req(`/tracks/${t.id}/file`, { headers: { Range: "bytes=-10" } });
    expect(new Uint8Array(await suffix.arrayBuffer())).toEqual(data.slice(-10));
    expect((await d.req(`/tracks/${t.id}/file`, { headers: { Range: "bytes=10000-" } })).status).toBe(416);
    expect((await d.req(`/tracks/${t.id}/file`, { headers: { "If-None-Match": `"${t.sha256}"` } })).status).toBe(304);
    // stale If-Range => full body
    expect((await d.req(`/tracks/${t.id}/file`, { headers: { Range: "bytes=0-1", "If-Range": '"other"' } })).status).toBe(200);

    // other user's track: 404, same for artwork
    expect((await d.req(`/tracks/${tb.id}/file`)).status).toBe(404);
    expect((await d.req(`/tracks/${tb.id}/artwork`)).status).toBe(404);

    // artwork endpoints
    await a.json(`/api/v1/tracks/${t.id}/artwork`, { method: "PUT", raw: PNG, headers: { "Content-Type": "image/png" } }, 200);
    const art = await d.req(`/tracks/${t.id}/artwork`);
    expect(art.status).toBe(200);
    expect(art.headers.get("X-Artwork-Sha256")).toMatch(/^[0-9a-f]{64}$/);
    const { playlist } = await a.json("/api/v1/playlists", { body: { name: "P" } }, 201);
    expect((await d.req(`/playlists/${playlist.id}/artwork`)).status).toBe(404);
    await a.json(`/api/v1/playlists/${playlist.id}/artwork`, { method: "PUT", raw: PNG, headers: { "Content-Type": "image/png" } }, 200);
    expect((await d.req(`/playlists/${playlist.id}/artwork`)).status).toBe(200);
  });

  it("sync report marks corrupt tracks and logs a change", async () => {
    const a = await signup("a@x.io");
    const b = await signup("b@x.io");
    const t = await uploadTrack(a);
    const tb = await uploadTrack(b);
    const d = await claimedDevice(a);
    const rev = (await d.heartbeat()).library_revision;
    const now = new Date().toISOString();
    await d.json("/sync/report", { body: { started_at: now, finished_at: now, result: "partial", downloaded: 0, deleted: 0, bytes: 0, errors: ["sha mismatch"], cursor: rev, corrupt_track_ids: [t.id, tb.id] } }, 204);
    expect((await a.json(`/api/v1/tracks/${t.id}`)).track.status).toBe("corrupt");
    expect((await b.json(`/api/v1/tracks/${tb.id}`)).track.status).toBe("ready");
    const inc = await d.json(`/sync/changes?since=${rev}`);
    expect(inc.tracks.map((x: any) => [x.id, x.status])).toEqual([[t.id, "corrupt"]]);
    await d.json("/sync/report", { body: { started_at: "x", finished_at: now, result: "ok" } }, 422);

    // re-uploading the same file repairs the corrupt track in place
    const created = await a.json("/api/v1/uploads", { body: { filename: "re.flac", size_bytes: t.size_bytes, mime: "audio/flac", sha256: t.sha256, metadata: {} } }, 201);
    expect(created.duplicate).toBe(false);
  });
});

describe("cron cleanup", () => {
  it("expires claim codes/commands, aborts stale uploads, deletes sessions, prunes rate limits and changes", async () => {
    const a = await signup("a@x.io");
    const d = await claimedDevice(a);
    const unclaimed = new Device();
    await unclaimed.register();
    await d.heartbeat();
    const { command } = await a.json(`/api/v1/devices/${d.id}/commands`, { body: { type: "pause", payload: {} } }, 201);
    const { upload } = await a.json("/api/v1/uploads", { body: { filename: "a.flac", size_bytes: 100, mime: "audio/flac", sha256: "e".repeat(64), metadata: {} } }, 201);
    const old = new Date(Date.now() - 100 * 86400e3).toISOString();
    await env.DB.batch([
      env.DB.prepare("UPDATE devices SET claim_expires_at = '2000-01-01T00:00:00.000Z' WHERE id = ?1").bind(unclaimed.id),
      env.DB.prepare("UPDATE device_commands SET created_at = ?1").bind(old),
      env.DB.prepare("UPDATE uploads SET expires_at = ?1").bind(old),
      env.DB.prepare("INSERT INTO sessions (id, user_id, token_hash, created_at, expires_at, last_used_at) SELECT 'ses_old', id, 'h', ?1, ?1, ?1 FROM users").bind(old),
      env.DB.prepare("INSERT INTO rate_limits (key, window_start, count) VALUES ('x', 1, 1)"),
    ]);
    // old changes: two tracks, device cursor sits between them
    const t1 = await uploadTrack(a);
    const t2 = await uploadTrack(a);
    const seqs = (await env.DB.prepare("SELECT seq FROM changes ORDER BY seq").all<{ seq: number }>()).results.map((r) => r.seq);
    await env.DB.prepare("UPDATE changes SET created_at = ?1").bind(old).run();
    await env.DB.prepare("UPDATE devices SET sync_cursor = ?2 WHERE id = ?1").bind(d.id, seqs[0]).run();

    // run through the real scheduled() handler
    const ctx = createExecutionContext();
    await worker.scheduled(createScheduledController({ cron: "*/15 * * * *" }), env, ctx);
    await waitOnExecutionContext(ctx);

    const dev = await env.DB.prepare("SELECT claim_code FROM devices WHERE id = ?1").bind(unclaimed.id).first<{ claim_code: string | null }>();
    expect(dev!.claim_code).toBeNull();
    expect((await env.DB.prepare("SELECT status FROM device_commands WHERE id = ?1").bind(command.id).first<{ status: string }>())!.status).toBe("expired");
    expect((await a.json(`/api/v1/uploads/${upload.id}`)).upload.status).toBe("aborted");
    expect(await env.DB.prepare("SELECT 1 FROM sessions WHERE id = 'ses_old'").first()).toBeNull();
    expect(await env.DB.prepare("SELECT 1 FROM rate_limits WHERE key = 'x'").first()).toBeNull();
    // only changes <= the device cursor are pruned
    const left = (await env.DB.prepare("SELECT seq FROM changes ORDER BY seq").all<{ seq: number }>()).results.map((r) => r.seq);
    expect(left).toEqual(seqs.slice(1));
    expect((await env.DB.prepare("SELECT pruned_through FROM change_retention").first<{ pruned_through: number }>())!.pruned_through).toBe(seqs[0]);
    // revision never goes backwards; device with cursor still syncs incrementally
    expect((await d.heartbeat()).library_revision).toBe(seqs.at(-1));
    expect((await d.json(`/sync/changes?since=${seqs[0]}`)).full).toBe(false);

    // with the device caught up, everything old is pruned but the revision stays
    await env.DB.prepare("UPDATE devices SET sync_cursor = ?2 WHERE id = ?1").bind(d.id, seqs.at(-1)).run();
    const s = await runCleanup(env);
    expect(s.changes_pruned).toBe(seqs.length - 1);
    expect((await d.heartbeat()).library_revision).toBe(seqs.at(-1));
    expect((await d.json(`/sync/changes?since=${seqs.at(-1)}`)).full).toBe(false);
    expect((await d.json(`/sync/changes?since=${seqs[0]}`)).full).toBe(true);
    void t1;
    void t2;
  });
});

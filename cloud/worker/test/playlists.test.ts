import { env } from "cloudflare:workers";
import { beforeEach, describe, expect, it } from "vitest";
import { resetDb, signup, uploadTrack, type Client } from "./helpers";

beforeEach(resetDb);

async function lib(a: Client) {
  const t1 = await uploadTrack(a, { metadata: { title: "A1", artist: "Band", album: "First", track_number: 2, disc_number: 1, year: 2001, genre: "Rock" } });
  const t2 = await uploadTrack(a, { metadata: { title: "A2", artist: "Band", album: "First", track_number: 1, disc_number: 1, year: 2001, genre: "Rock" } });
  const t3 = await uploadTrack(a, { metadata: { title: "B1", artist: "Solo", album: "Second", track_number: 1, year: 2010, genre: "Jazz" }, format: "mp3" });
  return [t1, t2, t3];
}

const PNG = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 9, 9, 9, 9]);

describe("playlists", () => {
  it("create keeps exact order including duplicates; replace, insert, delete", async () => {
    const a = await signup("a@x.io");
    const [t1, t2, t3] = await lib(a);
    const order = [t3.id, t1.id, t3.id, t2.id];
    const { playlist } = await a.json("/api/v1/playlists", { body: { name: "Mix", description: "d", track_ids: order } }, 201);
    expect(playlist.id).toMatch(/^pl_/);
    expect(playlist.track_ids).toEqual(order);
    expect(playlist.tracks.map((t: any) => t.id)).toEqual(order);
    expect(playlist).toMatchObject({ name: "Mix", description: "d", track_count: 4, duration_ms: 4 * 180000, smart_rules: null });

    const reordered = [t2.id, t2.id, t1.id];
    expect((await a.json(`/api/v1/playlists/${playlist.id}/tracks`, { method: "PUT", body: { track_ids: reordered } }, 200)).playlist.track_ids).toEqual(reordered);
    const ins = await a.json(`/api/v1/playlists/${playlist.id}/tracks`, { body: { track_ids: [t3.id, t3.id], position: 1 } }, 200);
    expect(ins.playlist.track_ids).toEqual([t2.id, t3.id, t3.id, t2.id, t1.id]);
    const app = await a.json(`/api/v1/playlists/${playlist.id}/tracks`, { body: { track_ids: [t1.id] } }, 200);
    expect(app.playlist.track_ids.at(-1)).toBe(t1.id);
    const pos = await env.DB.prepare("SELECT position FROM playlist_tracks WHERE playlist_id = ?1 ORDER BY position").bind(playlist.id).all<{ position: number }>();
    expect(pos.results.map((r) => r.position)).toEqual([0, 1, 2, 3, 4, 5]);

    // Deleting a track removes every occurrence and keeps positions contiguous.
    await a.req(`/api/v1/tracks/${t3.id}`, { method: "DELETE" });
    const after = await a.json(`/api/v1/playlists/${playlist.id}`);
    expect(after.playlist.track_ids).toEqual([t2.id, t2.id, t1.id, t1.id]);
    const pos2 = await env.DB.prepare("SELECT position FROM playlist_tracks WHERE playlist_id = ?1 ORDER BY position").bind(playlist.id).all<{ position: number }>();
    expect(pos2.results.map((r) => r.position)).toEqual([0, 1, 2, 3]);

    const list = await a.json("/api/v1/playlists");
    expect(list.items).toHaveLength(1);
    expect(list.items[0]).toMatchObject({ id: playlist.id, track_count: 4 });
    expect(list.items[0].track_ids).toBeUndefined();

    expect((await a.json(`/api/v1/playlists/${playlist.id}`, { method: "PATCH", body: { name: "Renamed", description: "" } }, 200)).playlist.name).toBe("Renamed");
    expect((await a.req(`/api/v1/playlists/${playlist.id}`, { method: "DELETE" })).status).toBe(204);
    expect((await a.req(`/api/v1/playlists/${playlist.id}`)).status).toBe(404);
  });

  it("validation: unknown/foreign track ids and bad names are 422", async () => {
    const a = await signup("a@x.io");
    const b = await signup("b@x.io");
    const [t1] = await lib(a);
    expect((await b.json("/api/v1/playlists", { body: { name: "x", track_ids: [t1.id] } }, 422)).error.code).toBe("validation_failed");
    expect((await a.json("/api/v1/playlists", { body: { name: "" } }, 422)).error.code).toBe("validation_failed");
    expect((await a.json("/api/v1/playlists", { body: { name: "x".repeat(121) } }, 422)).error.code).toBe("validation_failed");
    const { playlist } = await a.json("/api/v1/playlists", { body: { name: "ok" } }, 201);
    await a.json(`/api/v1/playlists/${playlist.id}/tracks`, { method: "PUT", body: { track_ids: ["trk_nope"] } }, 422);
  });

  it("duplicate, from album/artist, artwork", async () => {
    const a = await signup("a@x.io");
    const [t1, t2, t3] = await lib(a);
    const fromAlbum = await a.json("/api/v1/playlists/from", { body: { source: "album", album: "first" } }, 201);
    expect(fromAlbum.playlist.name).toBe("First");
    expect(fromAlbum.playlist.track_ids).toEqual([t2.id, t1.id]); // by track number
    const fromArtist = await a.json("/api/v1/playlists/from", { body: { source: "artist", artist: "Solo", name: "Solo hits" } }, 201);
    expect(fromArtist.playlist).toMatchObject({ name: "Solo hits", track_ids: [t3.id] });
    await a.json("/api/v1/playlists/from", { body: { source: "album", album: "Nope" } }, 404);

    const art = await a.json(`/api/v1/playlists/${fromAlbum.playlist.id}/artwork`, { method: "PUT", raw: PNG, headers: { "Content-Type": "image/png" } }, 200);
    expect(art.playlist.artwork_url).toMatch(/^\/api\/v1\/playlists\/pl_\w+\/artwork\?v=/);
    expect((await a.req(`/api/v1/playlists/${fromAlbum.playlist.id}/artwork`)).status).toBe(200);

    const dup = await a.json(`/api/v1/playlists/${fromAlbum.playlist.id}/duplicate`, { body: {} }, 201);
    expect(dup.playlist).toMatchObject({ name: "First (copy)", track_ids: [t2.id, t1.id] });
    expect(dup.playlist.id).not.toBe(fromAlbum.playlist.id);
    expect(dup.playlist.artwork_url).not.toBeNull();
    // Shared artwork object survives deleting one of the playlists.
    await a.req(`/api/v1/playlists/${fromAlbum.playlist.id}`, { method: "DELETE" });
    expect((await a.req(`/api/v1/playlists/${dup.playlist.id}/artwork`)).status).toBe(200);
    expect((await a.json(`/api/v1/playlists/${dup.playlist.id}/artwork`, { method: "DELETE" }, 200)).playlist.artwork_url).toBeNull();
  });

  it("smart playlists materialize server-side and follow library changes", async () => {
    const a = await signup("a@x.io");
    const [t1, t2, t3] = await lib(a);
    const rules = { match: "all", rules: [{ field: "genre", op: "eq", value: "rock" }], sort: "title", limit: null };
    const { playlist } = await a.json("/api/v1/playlists", { body: { name: "Rock", smart_rules: rules } }, 201);
    expect(playlist.smart_rules).toEqual(rules);
    expect(playlist.track_ids).toEqual([t1.id, t2.id]);
    // manual edits are refused for smart playlists
    expect((await a.json(`/api/v1/playlists/${playlist.id}/tracks`, { method: "PUT", body: { track_ids: [] } }, 409)).error.code).toBe("conflict");

    // editing a track re-materializes
    await a.json(`/api/v1/tracks/${t3.id}`, { method: "PATCH", body: { genre: "Rock", title: "0 first" } }, 200);
    expect((await a.json(`/api/v1/playlists/${playlist.id}`)).playlist.track_ids).toEqual([t3.id, t1.id, t2.id]);
    // uploading a matching track re-materializes
    const t4 = await uploadTrack(a, { metadata: { title: "Z", genre: "ROCK" } });
    expect((await a.json(`/api/v1/playlists/${playlist.id}`)).playlist.track_ids).toEqual([t3.id, t1.id, t2.id, t4.id]);
    // deleting
    await a.req(`/api/v1/tracks/${t1.id}`, { method: "DELETE" });
    expect((await a.json(`/api/v1/playlists/${playlist.id}`)).playlist.track_ids).toEqual([t3.id, t2.id, t4.id]);

    // any + gte + limit
    const p2 = await a.json("/api/v1/playlists", {
      body: { name: "Recent", smart_rules: { match: "any", rules: [{ field: "year", op: "gte", value: 2005 }, { field: "title", op: "contains", value: "a2" }], sort: "title", limit: 1 } },
    }, 201);
    expect(p2.playlist.track_ids).toEqual([t3.id]);
    const refreshed = await a.json(`/api/v1/playlists/${p2.playlist.id}/refresh`, { body: {} }, 200);
    expect(refreshed.playlist.track_ids).toEqual([t3.id]);
    // convert to manual keeps tracks
    const manual = await a.json(`/api/v1/playlists/${p2.playlist.id}`, { method: "PATCH", body: { smart_rules: null } }, 200);
    expect(manual.playlist).toMatchObject({ smart_rules: null, track_ids: [t3.id] });
    await a.json(`/api/v1/playlists/${p2.playlist.id}/refresh`, { body: {} }, 409);

    // random sort is stable across unrelated library changes
    const rnd = await a.json("/api/v1/playlists", { body: { name: "Shuffle", smart_rules: { match: "all", rules: [], sort: "random", limit: null } } }, 201);
    expect([...rnd.playlist.track_ids].sort()).toEqual([t2.id, t3.id, t4.id].sort());
    await a.json(`/api/v1/tracks/${t2.id}`, { method: "PATCH", body: { year: 1990 } }, 200);
    expect((await a.json(`/api/v1/playlists/${rnd.playlist.id}`)).playlist.track_ids).toEqual(rnd.playlist.track_ids);

    await a.json("/api/v1/playlists", { body: { name: "bad", smart_rules: { match: "all", rules: [{ field: "bpm", op: "eq", value: 1 }], sort: "title" } } }, 422);
  });

  it("export m3u8/json and import", async () => {
    const a = await signup("a@x.io");
    const [t1, t2, t3] = await lib(a);
    const { playlist } = await a.json("/api/v1/playlists", { body: { name: "Road trip", track_ids: [t1.id, t3.id, t1.id] } }, 201);
    const m3u = await a.req(`/api/v1/playlists/${playlist.id}/export?format=m3u8`);
    expect(m3u.status).toBe(200);
    expect(m3u.headers.get("Content-Disposition")).toBe('attachment; filename="Road trip.m3u8"');
    const text = await m3u.text();
    expect(text.split("\n").slice(0, 4)).toEqual(["#EXTM3U", "#PLAYLIST:Road trip", "#EXTINF:180,Band - A1", expect.stringMatching(/\.flac$/)]);

    const jsonRes = await a.req(`/api/v1/playlists/${playlist.id}/export?format=json`);
    const exported = (await jsonRes.json()) as any;
    expect(exported.tracks.map((t: any) => t.sha256)).toEqual([t1.sha256, t3.sha256, t1.sha256]);

    const imp = await a.json("/api/v1/playlists/import", { body: { format: "m3u8", content: text + "#EXTINF:10,Nobody - Missing\nmissing.mp3\nsolo - b1.mp3\n" } }, 201);
    expect(imp.playlist.name).toBe("Road trip");
    expect(imp.playlist.track_ids).toEqual([t1.id, t3.id, t1.id, t3.id]);
    expect(imp.unmatched).toEqual(["Nobody - Missing"]);

    const imp2 = await a.json("/api/v1/playlists/import", { body: { format: "json", content: JSON.stringify(exported), name: "Copy" } }, 201);
    expect(imp2.playlist).toMatchObject({ name: "Copy", track_ids: [t1.id, t3.id, t1.id] });
    const imp3 = await a.json("/api/v1/playlists/import", { body: { format: "json", content: JSON.stringify([{ artist: "band", title: "a2" }, { title: "???" }]) } }, 201);
    expect(imp3.playlist.track_ids).toEqual([t2.id]);
    expect(imp3.unmatched).toEqual(["???"]);
    await a.json("/api/v1/playlists/import", { body: { format: "json", content: "{bad" } }, 422);
  });

  it("every playlist mutation is logged in the change log", async () => {
    const a = await signup("a@x.io");
    const [t1] = await lib(a);
    const { playlist } = await a.json("/api/v1/playlists", { body: { name: "P", track_ids: [t1.id] } }, 201);
    await a.json(`/api/v1/playlists/${playlist.id}`, { method: "PATCH", body: { name: "Q" } }, 200);
    await a.json(`/api/v1/playlists/${playlist.id}/tracks`, { method: "PUT", body: { track_ids: [] } }, 200);
    await a.req(`/api/v1/playlists/${playlist.id}`, { method: "DELETE" });
    const r = await env.DB.prepare("SELECT op FROM changes WHERE entity = 'playlist' AND entity_id = ?1 ORDER BY seq").bind(playlist.id).all<{ op: string }>();
    expect(r.results.map((x) => x.op)).toEqual(["upsert", "upsert", "upsert", "delete"]);
  });

  it("cross-user isolation for playlists", async () => {
    const a = await signup("a@x.io");
    const b = await signup("b@x.io");
    const { playlist } = await a.json("/api/v1/playlists", { body: { name: "secret" } }, 201);
    for (const [method, path, body] of [
      ["GET", `/api/v1/playlists/${playlist.id}`],
      ["PATCH", `/api/v1/playlists/${playlist.id}`, { name: "x" }],
      ["PUT", `/api/v1/playlists/${playlist.id}/tracks`, { track_ids: [] }],
      ["POST", `/api/v1/playlists/${playlist.id}/tracks`, { track_ids: [] }],
      ["POST", `/api/v1/playlists/${playlist.id}/duplicate`, {}],
      ["GET", `/api/v1/playlists/${playlist.id}/export?format=json`],
      ["DELETE", `/api/v1/playlists/${playlist.id}`],
    ] as [string, string, unknown?][]) {
      expect((await b.req(path, { method, body })).status, `${method} ${path}`).toBe(404);
    }
    expect((await b.json("/api/v1/playlists")).items).toEqual([]);
    expect((await a.json(`/api/v1/playlists/${playlist.id}`)).playlist.name).toBe("secret");
  });
});

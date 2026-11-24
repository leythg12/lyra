import { env } from "cloudflare:workers";
import { beforeEach, describe, expect, it } from "vitest";
import { audioFile, call, META, resetDb, sha256, signup, uploadTrack } from "./helpers";

beforeEach(resetDb);

const MiB = 1024 * 1024;
const PNG = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0, 0, 0, 13, 1, 2, 3, 4, 5, 6, 7, 8]);

describe("uploads (binding mode)", () => {
  it("end-to-end multi-part upload, duplicate detection, change log", async () => {
    const a = await signup("a@x.io");
    const data = audioFile("flac", 8 * MiB + 1234, 1);
    const sha = await sha256(data);
    const created = await a.json("/api/v1/uploads", { body: { filename: "My Song.flac", size_bytes: data.byteLength, mime: "audio/flac", sha256: sha, metadata: META } }, 201);
    expect(created.duplicate).toBe(false);
    const up = created.upload;
    expect(up).toMatchObject({ status: "pending", part_size: 8 * MiB, part_count: 2, mode: "binding", uploaded_parts: [] });
    expect(up.id).toMatch(/^upl_/);

    const { parts } = await a.json(`/api/v1/uploads/${up.id}/parts`, { body: { part_numbers: [1, 2] } }, 200);
    expect(parts).toHaveLength(2);
    expect(parts[0].url).toMatch(new RegExp(`^http://lyra.test/api/v1/uploads/${up.id}/parts/1/data\\?token=`));
    expect(Date.parse(parts[0].expires_at) - Date.now()).toBeLessThanOrEqual(15 * 60e3 + 1000);

    // Part 1 only, then resume: same sha256 returns the pending upload with part 1 recorded.
    const p1 = data.slice(0, 8 * MiB);
    const put1 = await call(parts[0].url, { method: "PUT", raw: p1, csrf: false, headers: { "Content-Length": String(p1.byteLength) } });
    expect(put1.status).toBe(200);
    const { etag } = (await put1.json()) as any;
    await a.json(`/api/v1/uploads/${up.id}/parts/1`, { body: { etag, size_bytes: p1.byteLength } }, 204);
    const resumed = await a.json("/api/v1/uploads", { body: { filename: "My Song.flac", size_bytes: data.byteLength, mime: "audio/flac", sha256: sha, metadata: META } }, 200);
    expect(resumed.duplicate).toBe(false);
    expect(resumed.upload.id).toBe(up.id);
    expect(resumed.upload.uploaded_parts).toEqual([{ part_number: 1, etag, size_bytes: 8 * MiB }]);

    // Completing early fails (part 2 missing).
    expect((await a.json(`/api/v1/uploads/${up.id}/complete`, { body: {} }, 422)).error.message).toContain("Missing parts: 2");

    // Wrong-size part is rejected.
    const bad = await call(parts[1].url, { method: "PUT", raw: data.slice(8 * MiB, 8 * MiB + 10), csrf: false, headers: { "Content-Length": "10" } });
    expect(bad.status).toBe(422);
    // Tampered token is rejected.
    expect((await call(parts[1].url.replace(/token=\d+/, "token=1"), { method: "PUT", raw: data.slice(8 * MiB), csrf: false, headers: { "Content-Length": "1234" } })).status).toBe(403);

    const put2 = await call(parts[1].url, { method: "PUT", raw: data.slice(8 * MiB), csrf: false, headers: { "Content-Length": "1234" } });
    expect(put2.status).toBe(200);
    const done = await a.json(`/api/v1/uploads/${up.id}/complete`, { body: {} }, 200);
    expect(done.track).toMatchObject({ title: "Song", artist: "Artist", format: "flac", mime: "audio/flac", size_bytes: data.byteLength, sha256: sha, status: "ready", has_artwork: false });
    expect((await a.json(`/api/v1/uploads/${up.id}`)).upload.status).toBe("completed");
    // Idempotent complete
    expect((await a.json(`/api/v1/uploads/${up.id}/complete`, { body: {} }, 200)).track.id).toBe(done.track.id);

    const obj = await env.MUSIC.head(`u/${(await a.json("/api/v1/auth/me")).user.id}/t/${sha}.flac`);
    expect(obj!.size).toBe(data.byteLength);

    const dup = await a.json("/api/v1/uploads", { body: { filename: "copy.flac", size_bytes: data.byteLength, mime: "audio/flac", sha256: sha, metadata: META } }, 200);
    expect(dup).toEqual({ duplicate: true, track: done.track });

    const ch = await env.DB.prepare("SELECT entity, entity_id, op FROM changes").all();
    expect(ch.results).toEqual([{ entity: "track", entity_id: done.track.id, op: "upsert" }]);
  });

  it("rejects bad magic bytes with 415 and deletes the object", async () => {
    const a = await signup("a@x.io");
    const data = audioFile("ogg", 3000, 2); // OggS content declared as .mp3
    const sha = await sha256(data);
    const { upload } = await a.json("/api/v1/uploads", { body: { filename: "x.mp3", size_bytes: data.byteLength, mime: "audio/mpeg", sha256: sha, metadata: META } }, 201);
    const { parts } = await a.json(`/api/v1/uploads/${upload.id}/parts`, { body: { part_numbers: [1] } }, 200);
    const put = await call(parts[0].url, { method: "PUT", raw: data, csrf: false, headers: { "Content-Length": String(data.byteLength) } });
    const { etag } = (await put.json()) as any;
    await a.json(`/api/v1/uploads/${upload.id}/parts/1`, { body: { etag, size_bytes: data.byteLength } }, 204);
    const r = await a.json(`/api/v1/uploads/${upload.id}/complete`, { body: {} }, 415);
    expect(r.error.code).toBe("unsupported_media_type");
    expect(await env.MUSIC.head(upload.id)).toBeNull();
    const uid = (await a.json("/api/v1/auth/me")).user.id;
    expect(await env.MUSIC.head(`u/${uid}/t/${sha}.mp3`)).toBeNull();
    expect((await a.json(`/api/v1/uploads/${upload.id}`)).upload.status).toBe("aborted");
    expect((await env.DB.prepare("SELECT COUNT(*) AS n FROM tracks").first<{ n: number }>())!.n).toBe(0);
  });

  it("sniffs every supported format", async () => {
    const a = await signup("a@x.io");
    for (const f of ["mp3", "flac", "wav", "m4a", "ogg"] as const) {
      const t = await uploadTrack(a, { format: f, metadata: { title: f } });
      expect(t.format).toBe(f === "m4a" ? "aac" : f);
    }
  });

  it("validates size limit, extension and sha256", async () => {
    const a = await signup("a@x.io");
    const base = { filename: "a.flac", size_bytes: 100, mime: "audio/flac", sha256: "a".repeat(64), metadata: META };
    expect((await a.json("/api/v1/uploads", { body: { ...base, size_bytes: 2 * 1024 ** 3 } }, 413)).error.code).toBe("payload_too_large");
    expect((await a.json("/api/v1/uploads", { body: { ...base, size_bytes: 2000 }, env: { MAX_UPLOAD_BYTES: "1000" } }, 413)).error.code).toBe("payload_too_large");
    expect((await a.json("/api/v1/uploads", { body: { ...base, filename: "a.exe" } }, 415)).error.code).toBe("unsupported_media_type");
    expect((await a.json("/api/v1/uploads", { body: { ...base, sha256: "xyz" } }, 422)).error.code).toBe("validation_failed");
    const { upload } = await a.json("/api/v1/uploads", { body: base }, 201);
    expect((await a.json(`/api/v1/uploads/${upload.id}/parts`, { body: { part_numbers: [2] } }, 422)).error.code).toBe("validation_failed");
    await a.json(`/api/v1/uploads/${upload.id}/parts/1`, { body: { etag: "x", size_bytes: 99 } }, 422);
  });

  it("abort", async () => {
    const a = await signup("a@x.io");
    const { upload } = await a.json("/api/v1/uploads", { body: { filename: "a.flac", size_bytes: 100, mime: "audio/flac", sha256: "b".repeat(64), metadata: META } }, 201);
    expect((await a.req(`/api/v1/uploads/${upload.id}`, { method: "DELETE" })).status).toBe(204);
    expect((await a.json(`/api/v1/uploads/${upload.id}`)).upload.status).toBe("aborted");
    expect((await a.json(`/api/v1/uploads/${upload.id}/parts`, { body: { part_numbers: [1] } }, 409)).error.code).toBe("conflict");
  });

  it("presigned mode returns signed R2 S3 URLs when secrets are set", async () => {
    const secrets = { R2_ACCOUNT_ID: "acc123", R2_ACCESS_KEY_ID: "AKIDEXAMPLE", R2_SECRET_ACCESS_KEY: "secretsecret" };
    const a = await signup("a@x.io", { env: secrets });
    const { upload } = await a.json("/api/v1/uploads", { body: { filename: "a b.flac", size_bytes: 17 * MiB, mime: "audio/flac", sha256: "c".repeat(64), metadata: META } }, 201);
    expect(upload.mode).toBe("presigned");
    expect(upload.part_count).toBe(3);
    const { parts } = await a.json(`/api/v1/uploads/${upload.id}/parts`, { body: { part_numbers: [1, 3] } }, 200);
    expect(parts.map((p: any) => p.part_number)).toEqual([1, 3]);
    const u = new URL(parts[1].url);
    expect(u.origin).toBe("https://acc123.r2.cloudflarestorage.com");
    expect(u.pathname).toMatch(/^\/lyra-music\/u\/usr_[a-z2-7]+\/t\/c{64}\.flac$/);
    expect(u.searchParams.get("partNumber")).toBe("3");
    expect(u.searchParams.get("uploadId")).toBeTruthy();
    expect(u.searchParams.get("X-Amz-Algorithm")).toBe("AWS4-HMAC-SHA256");
    expect(u.searchParams.get("X-Amz-Expires")).toBe("900");
    expect(u.searchParams.get("X-Amz-Credential")).toMatch(/^AKIDEXAMPLE\/\d{8}\/auto\/s3\/aws4_request$/);
    expect(u.searchParams.get("X-Amz-Signature")).toMatch(/^[0-9a-f]{64}$/);
    expect(parts[1]).toMatchObject({ method: "PUT", headers: {} });
  });
});

describe("tracks", () => {
  it("list with search, filters, sort and pagination", async () => {
    const a = await signup("a@x.io");
    await uploadTrack(a, { metadata: { title: "Alpha", artist: "Zed", album: "One" } });
    await uploadTrack(a, { metadata: { title: "Bravo", artist: "Yan", album: "Two" }, format: "mp3" });
    await uploadTrack(a, { metadata: { title: "Charlie", artist: "Zed", album: "Two" } });
    const all = await a.json("/api/v1/tracks?sort=title&limit=2");
    expect(all.total).toBe(3);
    expect(all.items.map((t: any) => t.title)).toEqual(["Alpha", "Bravo"]);
    const next = await a.json(`/api/v1/tracks?sort=title&limit=2&cursor=${all.next_cursor}`);
    expect(next.items.map((t: any) => t.title)).toEqual(["Charlie"]);
    expect(next.next_cursor).toBeNull();
    expect((await a.json("/api/v1/tracks?q=ARL")).items.map((t: any) => t.title)).toEqual(["Charlie"]);
    expect((await a.json("/api/v1/tracks?artist=zed")).total).toBe(2);
    expect((await a.json("/api/v1/tracks?format=mp3")).items[0].title).toBe("Bravo");
    expect((await a.json("/api/v1/tracks?sort=title&order=desc")).items[0].title).toBe("Charlie");
    expect((await a.req("/api/v1/tracks?sort=bogus")).status).toBe(400);
  });

  it("patch, artwork, stream with Range, delete", async () => {
    const a = await signup("a@x.io");
    const data = audioFile("flac", 5000, 9);
    const t = await uploadTrack(a, { data, filename: "x.flac" });
    const p = await a.json(`/api/v1/tracks/${t.id}`, { method: "PATCH", body: { title: "New", year: 1999, genre: null } }, 200);
    expect(p.track).toMatchObject({ title: "New", year: 1999, genre: null });
    expect((await a.json(`/api/v1/tracks/${t.id}`, { method: "PATCH", body: { sha256: "x" } }, 422)).error.code).toBe("validation_failed");

    // artwork
    expect((await a.req(`/api/v1/tracks/${t.id}/artwork`, { method: "PUT", raw: PNG, headers: { "Content-Type": "image/jpeg" } })).status).toBe(415);
    expect((await a.req(`/api/v1/tracks/${t.id}/artwork`, { method: "PUT", raw: new Uint8Array(5 * MiB + 1), headers: { "Content-Type": "image/png" } })).status).toBe(413);
    const art = await a.json(`/api/v1/tracks/${t.id}/artwork`, { method: "PUT", raw: PNG, headers: { "Content-Type": "image/png" } }, 200);
    expect(art.track.has_artwork).toBe(true);
    expect(art.track.artwork_url).toMatch(new RegExp(`^/api/v1/tracks/${t.id}/artwork\\?v=[0-9a-f]{12}$`));
    const img = await a.req(`/api/v1/tracks/${t.id}/artwork`);
    expect(img.status).toBe(200);
    expect(img.headers.get("Content-Type")).toBe("image/png");
    expect(img.headers.get("Cache-Control")).toBe("private, max-age=86400");
    expect(new Uint8Array(await img.arrayBuffer())).toEqual(PNG);

    // stream
    const full = await a.req(`/api/v1/tracks/${t.id}/stream`);
    expect(full.status).toBe(200);
    expect(full.headers.get("Content-Length")).toBe("5000");
    expect(new Uint8Array(await full.arrayBuffer())).toEqual(data);
    const part = await a.req(`/api/v1/tracks/${t.id}/stream`, { headers: { Range: "bytes=100-199" } });
    expect(part.status).toBe(206);
    expect(part.headers.get("Content-Range")).toBe("bytes 100-199/5000");
    expect(new Uint8Array(await part.arrayBuffer())).toEqual(data.slice(100, 200));
    expect((await a.req(`/api/v1/tracks/${t.id}/stream`, { headers: { Range: "bytes=9000-" } })).status).toBe(416);

    // delete artwork then track
    expect((await a.json(`/api/v1/tracks/${t.id}/artwork`, { method: "DELETE" }, 200)).track.has_artwork).toBe(false);
    expect((await a.req(`/api/v1/tracks/${t.id}`, { method: "DELETE" })).status).toBe(204);
    expect((await a.req(`/api/v1/tracks/${t.id}`)).status).toBe(404);
    expect(await env.MUSIC.head(`u/${(await a.json("/api/v1/auth/me")).user.id}/t/${t.sha256}.flac`)).toBeNull();
    const ops = await env.DB.prepare("SELECT op FROM changes WHERE entity_id = ?1 ORDER BY seq").bind(t.id).all<{ op: string }>();
    expect(ops.results.map((r) => r.op).at(-1)).toBe("delete");
  });

  it("library stats, artists, albums, duplicates, recent", async () => {
    const a = await signup("a@x.io");
    await uploadTrack(a, { metadata: { title: "Same", artist: "X", album: "A1", duration_ms: 200000 } });
    await uploadTrack(a, { metadata: { title: "same", artist: "x", album: "A2", duration_ms: 201500 }, format: "mp3" });
    await uploadTrack(a, { metadata: { title: "Other", artist: "Y", album: "A1", album_artist: "X", duration_ms: 1000 } });
    const stats = await a.json("/api/v1/library/stats");
    expect(stats).toMatchObject({ track_count: 3, playlist_count: 0, device_count: 0, online_device_count: 0, formats: { flac: 2, mp3: 1 } });
    expect(stats.total_bytes).toBe(3 * 4096);
    expect(stats.format_bytes).toEqual({ flac: 2 * 4096, mp3: 4096 }); // CR-WEB-1
    const artists = await a.json("/api/v1/library/artists");
    expect(artists.items).toEqual([{ artist: "X", track_count: 3, album_count: 2 }]);
    const albums = await a.json("/api/v1/library/albums?artist=X");
    expect(albums.items.map((x: any) => x.album)).toEqual(["A1", "A2"]);
    expect(albums.items[0]).toMatchObject({ track_count: 2, duration_ms: 201000, year: 2020 });
    const dups = await a.json("/api/v1/library/duplicates");
    expect(dups.groups).toHaveLength(1);
    expect(dups.groups[0].reason).toBe("same_metadata");
    expect(dups.groups[0].tracks).toHaveLength(2);
    const recent = await a.json("/api/v1/library/recent");
    expect(recent.uploaded).toHaveLength(3);
    expect(recent.played).toEqual([]);
  });

  it("cross-user isolation: user B cannot read or modify user A's tracks/uploads", async () => {
    const a = await signup("a@x.io");
    const b = await signup("b@x.io");
    const t = await uploadTrack(a);
    for (const [method, path, body] of [
      ["GET", `/api/v1/tracks/${t.id}`],
      ["PATCH", `/api/v1/tracks/${t.id}`, { title: "pwn" }],
      ["DELETE", `/api/v1/tracks/${t.id}`],
      ["GET", `/api/v1/tracks/${t.id}/stream`],
      ["GET", `/api/v1/tracks/${t.id}/artwork`],
    ] as [string, string, unknown?][]) {
      const r = await b.req(path, { method, body });
      expect(r.status, `${method} ${path}`).toBe(404);
    }
    expect((await b.json("/api/v1/tracks")).total).toBe(0);
    // B uploading the same file is NOT a duplicate (per-user dedupe)
    const { upload } = await a.json("/api/v1/uploads", { body: { filename: "a.flac", size_bytes: 100, mime: "audio/flac", sha256: "d".repeat(64), metadata: META } }, 201);
    expect((await b.req(`/api/v1/uploads/${upload.id}`)).status).toBe(404);
    expect((await b.req(`/api/v1/uploads/${upload.id}/parts`, { body: { part_numbers: [1] } })).status).toBe(404);
    expect((await a.json("/api/v1/tracks/" + t.id)).track.title).toBe("Song");
  });
});

import { describe, expect, it, vi } from "vitest";
import type { CreateUploadRequest, PartUrl, Track, Upload, UploadPartRecord } from "@lyra/api-types";
import { UploadEngine, aggregateProgress, splitParts } from "./engine";
import { createMemoryStore } from "./store";
import { extractEtag, normalizeEtag } from "./transport";
import { TransportError, type PartPutRequest, type PartTransport, type UploadApi } from "./types";
import { fallbackMetadata, validateFile } from "./validate";
import { sha256File } from "./hash";

const MiB = 1024 * 1024;
const PART = 8 * MiB;

function file(size: number, name = "Artist - Song.flac") {
  return new File([new Uint8Array(size)], name, { type: "audio/flac" });
}

function track(id = "trk_1"): Track {
  return {
    id, title: "Song", artist: "Artist", album: "Album", album_artist: null, track_number: null, disc_number: null,
    year: null, genre: null, duration_ms: 1000, format: "flac", mime: "audio/flac", size_bytes: 1, sha256: "x",
    has_artwork: false, artwork_url: null, status: "ready", created_at: "", updated_at: "",
  };
}

interface FakeServerOpts {
  mode?: Upload["mode"];
  duplicate?: boolean;
  existing?: UploadPartRecord[];
}

/** In-memory fake of the upload endpoints, recording calls. */
function fakeServer(opts: FakeServerOpts = {}) {
  const recorded = new Map<number, UploadPartRecord>((opts.existing ?? []).map((p) => [p.part_number, p]));
  const calls = { create: [] as CreateUploadRequest[], parts: [] as number[][], record: [] as number[], complete: 0, abort: 0, artwork: 0 };
  let upload: Upload | null = null;
  const api: UploadApi = {
    async create(req) {
      calls.create.push(req);
      if (opts.duplicate) return { duplicate: true, track: track("trk_dup") };
      upload = {
        id: "upl_1", filename: req.filename, size_bytes: req.size_bytes, sha256: req.sha256, status: "pending",
        part_size: PART, part_count: Math.ceil(req.size_bytes / PART), uploaded_parts: [...recorded.values()],
        mode: opts.mode ?? "binding", expires_at: new Date(Date.now() + 86400e3).toISOString(), created_at: "",
      };
      return { duplicate: false, upload };
    },
    async parts(id, nums) {
      calls.parts.push(nums);
      return nums.map((n): PartUrl => ({
        part_number: n, url: `/api/v1/uploads/${id}/parts/${n}/data?token=t`, method: "PUT", headers: {},
        expires_at: new Date(Date.now() + 900e3).toISOString(),
      }));
    },
    async recordPart(_id, n, etag, size) { calls.record.push(n); recorded.set(n, { part_number: n, etag, size_bytes: size }); },
    async complete() { calls.complete++; return track(); },
    async abort() { calls.abort++; },
    async putArtwork() { calls.artwork++; return {}; },
  };
  return { api, calls, recorded };
}

/** Transport that resolves on demand and tracks concurrency. */
function fakeTransport(behaviour?: (req: PartPutRequest, n: number) => Promise<string> | string) {
  let active = 0;
  const stats = { maxActive: 0, puts: [] as { part: number; size: number }[] };
  const transport: PartTransport = {
    async put(req) {
      const n = Number(/parts\/(\d+)/.exec(req.url)![1]);
      active++;
      stats.maxActive = Math.max(stats.maxActive, active);
      try {
        await new Promise((r) => setTimeout(r, 2));
        req.onProgress(req.body.size / 2);
        await new Promise((r) => setTimeout(r, 2));
        if (req.signal.aborted) throw Object.assign(new Error("aborted"), { name: "AbortError" });
        const etag = behaviour ? await behaviour(req, n) : `etag-${n}`;
        req.onProgress(req.body.size);
        stats.puts.push({ part: n, size: req.body.size });
        return etag;
      } finally {
        active--;
      }
    },
  };
  return { transport, stats };
}

const hasher = vi.fn(async (f: Blob, onP: (n: number) => void) => { onP(f.size); return "a".repeat(64); });

function engine(api: UploadApi, transport: PartTransport, extra: Partial<ConstructorParameters<typeof UploadEngine>[0]> = {}) {
  return new UploadEngine({ api, transport, store: createMemoryStore(), hasher, sleep: async () => {}, retryBaseMs: 0, ...extra });
}

describe("splitParts", () => {
  it("splits into 8 MiB parts with a smaller last part", () => {
    const parts = splitParts(2 * PART + 100, PART);
    expect(parts.map((p) => p.size)).toEqual([PART, PART, 100]);
    expect(parts.map((p) => p.partNumber)).toEqual([1, 2, 3]);
    expect(parts[2].start).toBe(2 * PART);
    expect(splitParts(PART, PART)).toHaveLength(1);
    expect(splitParts(5, PART)[0]).toMatchObject({ start: 0, end: 5, size: 5 });
  });
});

describe("UploadEngine", () => {
  it("uploads all parts with 3 concurrent PUTs, records each, completes", async () => {
    const { api, calls } = fakeServer();
    const { transport, stats } = fakeTransport();
    const e = engine(api, transport);
    const [item] = e.add([file(5 * PART + 10)]);
    await e.idle();
    const done = e.get(item.id)!;
    expect(done.status).toBe("done");
    expect(stats.puts.map((p) => p.part).sort()).toEqual([1, 2, 3, 4, 5, 6]);
    expect(stats.puts.find((p) => p.part === 6)!.size).toBe(10);
    expect(stats.puts.find((p) => p.part === 1)!.size).toBe(PART);
    expect(stats.maxActive).toBe(3);
    expect(calls.record.sort()).toEqual([1, 2, 3, 4, 5, 6]);
    expect(calls.parts).toHaveLength(1); // one batched URL request shared by the workers
    expect(calls.complete).toBe(1);
    expect(calls.create[0]).toMatchObject({ filename: "Artist - Song.flac", sha256: "a".repeat(64), size_bytes: 5 * PART + 10 });
    expect(calls.create[0].metadata).toMatchObject({ title: "Song", artist: "Artist" });
    expect(done.uploadedBytes).toBe(5 * PART + 10);
  });

  it("short-circuits duplicates without uploading", async () => {
    const { api, calls } = fakeServer({ duplicate: true });
    const { transport, stats } = fakeTransport();
    const e = engine(api, transport);
    const [item] = e.add([file(PART)]);
    await e.idle();
    expect(e.get(item.id)!.status).toBe("duplicate");
    expect(e.get(item.id)!.track!.id).toBe("trk_dup");
    expect(stats.puts).toHaveLength(0);
    expect(calls.complete).toBe(0);
    expect(aggregateProgress(e.getSnapshot()).duplicates).toBe(1);
  });

  it("resumes a pending upload by skipping parts the server already has", async () => {
    const { api, calls } = fakeServer({ existing: [{ part_number: 1, etag: "e1", size_bytes: PART }, { part_number: 3, etag: "e3", size_bytes: PART }] });
    const { transport, stats } = fakeTransport();
    const e = engine(api, transport);
    const [item] = e.add([file(4 * PART)]);
    await e.idle();
    expect(e.get(item.id)!.status).toBe("done");
    expect(e.get(item.id)!.resumed).toBe(true);
    expect(stats.puts.map((p) => p.part).sort()).toEqual([2, 4]);
    expect(calls.parts[0].sort()).toEqual([2, 4]);
  });

  it("resumes from IndexedDB state: re-records locally known parts instead of re-uploading", async () => {
    const { api, calls } = fakeServer();
    const store = createMemoryStore([{
      sha256: "a".repeat(64), uploadId: "upl_1", filename: "x.flac", size: 3 * PART, partSize: PART,
      parts: [{ part_number: 2, etag: "local-2", size_bytes: PART }], updatedAt: 0,
    }]);
    const { transport, stats } = fakeTransport();
    const e = engine(api, transport, { store });
    const [item] = e.add([file(3 * PART)]);
    await e.idle();
    expect(e.get(item.id)!.status).toBe("done");
    expect(stats.puts.map((p) => p.part).sort()).toEqual([1, 3]);
    expect(calls.record).toContain(2);
    expect(store.data.size).toBe(0); // cleaned after completion
  });

  it("persists completed parts while uploading (resume after reload)", async () => {
    const { api } = fakeServer();
    const store = createMemoryStore();
    const snapshots: number[] = [];
    const orig = store.put.bind(store);
    store.put = async (rec) => { snapshots.push(rec.parts.length); await orig(rec); };
    const { transport } = fakeTransport();
    const e = engine(api, transport, { store });
    e.add([file(3 * PART)]);
    await e.idle();
    expect(snapshots[0]).toBe(0);
    expect(Math.max(...snapshots)).toBe(3);
  });

  it("retries a failed part with backoff and then succeeds", async () => {
    const { api } = fakeServer();
    let failures = 0;
    const { transport, stats } = fakeTransport((_req, n) => {
      if (n === 2 && failures < 2) { failures++; throw new TransportError(503, "busy"); }
      return `etag-${n}`;
    });
    const sleep = vi.fn(async () => {});
    const e = engine(api, transport, { sleep });
    const [item] = e.add([file(3 * PART)]);
    await e.idle();
    expect(e.get(item.id)!.status).toBe("done");
    expect(failures).toBe(2);
    expect(sleep).toHaveBeenCalledTimes(2);
    expect(stats.puts.filter((p) => p.part === 2)).toHaveLength(1);
  });

  it("fails the item after exhausting retries, and retry() resumes it", async () => {
    const { api } = fakeServer();
    let broken = true;
    const { transport } = fakeTransport((_req, n) => {
      if (n === 1 && broken) throw new TransportError(0, "offline");
      return `etag-${n}`;
    });
    const e = engine(api, transport, { maxRetries: 2 });
    const [item] = e.add([file(2 * PART)]);
    await e.idle();
    expect(e.get(item.id)!.status).toBe("error");
    expect(e.get(item.id)!.error).toMatch(/network/i);
    broken = false;
    e.retry(item.id);
    await e.idle();
    expect(e.get(item.id)!.status).toBe("done");
    expect(hasher).toHaveBeenCalled();
  });

  it("does not retry non-retryable errors (4xx from the API)", async () => {
    const { api } = fakeServer();
    api.recordPart = async () => { throw Object.assign(new Error("gone"), { status: 404, code: "not_found" }); };
    const { transport, stats } = fakeTransport();
    const e = engine(api, transport, { concurrency: 1 });
    const [item] = e.add([file(2 * PART)]);
    await e.idle();
    expect(e.get(item.id)!.status).toBe("error");
    expect(stats.puts).toHaveLength(1);
  });

  it("pause aborts in-flight parts; resume continues where it stopped", async () => {
    const { api, calls } = fakeServer();
    let e!: UploadEngine;
    let itemId = "";
    let paused = false;
    const { transport, stats } = fakeTransport(async (_req, n) => {
      if (n === 2 && !paused) {
        paused = true;
        e.pause(itemId);
        throw Object.assign(new Error("aborted"), { name: "AbortError" });
      }
      return `etag-${n}`;
    });
    e = engine(api, transport, { concurrency: 1 });
    itemId = e.add([file(3 * PART)])[0].id;
    await e.idle();
    expect(e.get(itemId)!.status).toBe("paused");
    expect(e.get(itemId)!.uploadedBytes).toBe(PART);
    e.resume(itemId);
    await e.idle();
    expect(e.get(itemId)!.status).toBe("done");
    expect(calls.create).toHaveLength(2); // second POST /uploads returned the pending upload
    expect(stats.puts.map((p) => p.part)).toEqual([1, 2, 3]);
    expect(hasher).toHaveBeenCalled();
  });

  it("cancel aborts the server upload and clears resume state", async () => {
    const { api, calls } = fakeServer();
    const store = createMemoryStore();
    let e!: UploadEngine;
    let id = "";
    const { transport } = fakeTransport(async (_req, n) => {
      if (n === 1) { void e.cancel(id); throw Object.assign(new Error("aborted"), { name: "AbortError" }); }
      return `etag-${n}`;
    });
    e = engine(api, transport, { store, concurrency: 1 });
    id = e.add([file(2 * PART)])[0].id;
    await e.idle();
    await new Promise((r) => setTimeout(r, 5));
    expect(e.get(id)!.status).toBe("canceled");
    expect(calls.abort).toBe(1);
    expect(store.data.size).toBe(0);
  });

  it("rejects invalid files client-side", () => {
    const { api } = fakeServer();
    const e = engine(api, fakeTransport().transport, { maxFileBytes: 10 });
    const items = e.add([new File(["x"], "notes.txt"), file(11, "big.mp3"), new File([], "empty.mp3")]);
    expect(items.map((i) => i.status)).toEqual(["invalid", "invalid", "invalid"]);
    expect(items[0].error).toMatch(/Unsupported/);
    expect(items[1].error).toMatch(/larger/);
    expect(items[2].error).toMatch(/empty/);
  });

  it("uploads embedded artwork after completion", async () => {
    const { api, calls } = fakeServer();
    const e = engine(api, fakeTransport().transport, {
      extractMetadata: async (f) => ({ metadata: fallbackMetadata(f.name), cover: { data: new Blob([new Uint8Array(10)], { type: "image/jpeg" }), mime: "image/jpeg" } }),
    });
    const [item] = e.add([file(10)]);
    await e.idle();
    expect(e.get(item.id)!.status).toBe("done");
    expect(calls.artwork).toBe(1);
  });

  it("aggregates progress across files", () => {
    const base = { error: null, warning: null, sha256: null, hashedBytes: 0, partCount: 0, partsDone: 0, eta: null, metadata: null, coverUrl: null, uploadId: null, resumed: false, track: null, attempts: 0, file: file(1), name: "a" };
    const s = aggregateProgress([
      { ...base, id: "1", size: 100, status: "done", uploadedBytes: 0, speed: 0 },
      { ...base, id: "2", size: 300, status: "uploading", uploadedBytes: 100, speed: 50 },
      { ...base, id: "3", size: 1000, status: "duplicate", uploadedBytes: 0, speed: 0 },
      { ...base, id: "4", size: 100, status: "queued", uploadedBytes: 0, speed: 0 },
    ]);
    expect(s.totalBytes).toBe(500);
    expect(s.uploadedBytes).toBe(200);
    expect(s.fraction).toBeCloseTo(0.4);
    expect(s.speed).toBe(50);
    expect(s.eta).toBe(6);
    expect(s.duplicates).toBe(1);
  });

  it("reports in-flight progress while uploading", async () => {
    const { api } = fakeServer();
    const { transport } = fakeTransport();
    const e = engine(api, transport, { concurrency: 1 });
    const seen = new Set<number>();
    e.subscribe(() => { const it = e.getSnapshot()[0]; if (it?.status === "uploading") seen.add(it.uploadedBytes); });
    e.add([file(2 * PART)]);
    await e.idle();
    expect(seen.has(PART / 2)).toBe(true);
    expect(seen.has(PART + PART / 2)).toBe(true);
  });
});

describe("etag handling", () => {
  it("presigned mode reads the ETag header (quotes stripped)", () => {
    expect(extractEtag("presigned", '"abc123"', "")).toBe("abc123");
    expect(extractEtag("presigned", null, '{"etag":"fromjson"}')).toBe("fromjson");
  });
  it("binding mode reads {etag} JSON", () => {
    expect(extractEtag("binding", null, '{"etag":"xyz"}')).toBe("xyz");
    expect(extractEtag("binding", '"hdr"', "not json")).toBe("hdr");
    expect(extractEtag("binding", null, "")).toBeNull();
  });
  it("normalizes weak etags", () => {
    expect(normalizeEtag('W/"a"')).toBe("a");
  });
});

describe("validation + hashing", () => {
  it("validates extension and size", () => {
    expect(validateFile({ name: "a.MP3", size: 5 })).toBeNull();
    expect(validateFile({ name: "a.opus", size: 5 })).toBeNull();
    expect(validateFile({ name: "a.wma", size: 5 })).toMatch(/Unsupported/);
  });
  it("derives metadata from the filename", () => {
    expect(fallbackMetadata("03 - Daft Punk - One More Time.mp3")).toMatchObject({ track_number: 3, artist: "Daft Punk", title: "One More Time" });
  });
  it("computes streaming sha256", async () => {
    const progress: number[] = [];
    const h = await sha256File(new Blob(["abc"]), (n) => progress.push(n), new AbortController().signal);
    expect(h).toBe("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
    expect(progress).toEqual([3]);
  });
});

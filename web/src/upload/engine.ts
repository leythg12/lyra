import { UPLOAD_PART_SIZE, type PartUrl, type Track, type TrackMetadata, type Upload, type UploadPartRecord } from "@lyra/api-types";
import {
  ACTIVE_STATUSES, TERMINAL_STATUSES, TransportError,
  type ExtractedMetadata, type Hasher, type MetadataExtractor, type PartTransport, type UploadApi,
  type UploadItem, type UploadStore,
} from "./types";
import { guessMime, validateFile, fallbackMetadata } from "./validate";

export interface EngineOptions<R = Track> {
  api: UploadApi<R>;
  transport: PartTransport;
  store: UploadStore;
  hasher: Hasher;
  extractMetadata?: MetadataExtractor;
  /** Concurrent part PUTs per file (default 3). */
  concurrency?: number;
  /** Files processed at the same time (default 1). */
  fileConcurrency?: number;
  /** Retries per part after the first attempt (default 4). */
  maxRetries?: number;
  retryBaseMs?: number;
  retryMaxMs?: number;
  maxFileBytes?: number;
  sleep?: (ms: number, signal: AbortSignal) => Promise<void>;
  now?: () => number;
  createObjectURL?: (b: Blob) => string | null;
  /** File acceptance check (default: music extensions + maxFileBytes). Returns an error or null. */
  validate?: (file: { name: string; size: number }, maxBytes: number) => string | null;
  /** MIME sent on create (default: audio guess from the extension). */
  mime?: (file: File) => string;
}

export interface PartRange { partNumber: number; start: number; end: number; size: number }

/** Split a file into 1-based parts of `partSize` bytes (last part may be smaller). */
export function splitParts(size: number, partSize = UPLOAD_PART_SIZE): PartRange[] {
  if (size <= 0) return [{ partNumber: 1, start: 0, end: 0, size: 0 }];
  const count = Math.ceil(size / partSize);
  const out: PartRange[] = [];
  for (let i = 0; i < count; i++) {
    const start = i * partSize;
    const end = Math.min(size, start + partSize);
    out.push({ partNumber: i + 1, start, end, size: end - start });
  }
  return out;
}

export function backoffDelay(attempt: number, base = 1000, max = 30000): number {
  const exp = Math.min(max, base * 2 ** attempt);
  // Â±20 % jitter, deterministic enough for tests when base=0
  return Math.round(exp * (0.8 + Math.random() * 0.4));
}

/** Errors worth retrying: network, timeouts, rate limits, expired presigned URL (403), 5xx. */
export function isRetryable(e: unknown): boolean {
  const status = (e as { status?: number })?.status;
  const code = (e as { code?: string })?.code;
  if (code === "aborted") return false;
  if (code === "network") return true;
  if (typeof status !== "number") return true; // unknown error: be optimistic
  return status === 0 || status === 403 || status === 408 || status === 429 || status >= 500;
}

export interface ProgressSummary {
  totalBytes: number;
  uploadedBytes: number;
  fraction: number;
  speed: number;
  eta: number | null;
  active: number;
  queued: number;
  done: number;
  duplicates: number;
  failed: number;
  count: number;
}

/** Aggregate progress over all items that will actually transfer bytes. */
export function aggregateProgress(items: readonly UploadItem<unknown>[]): ProgressSummary {
  let totalBytes = 0, uploadedBytes = 0, speed = 0, active = 0, queued = 0, done = 0, duplicates = 0, failed = 0;
  for (const it of items) {
    if (it.status === "duplicate") { duplicates++; continue; }
    if (it.status === "invalid" || it.status === "canceled") { if (it.status === "invalid") failed++; continue; }
    totalBytes += it.size;
    uploadedBytes += it.status === "done" ? it.size : Math.min(it.size, it.uploadedBytes);
    if (ACTIVE_STATUSES.includes(it.status)) { active++; speed += it.speed; }
    if (it.status === "queued" || it.status === "paused") queued++;
    if (it.status === "done") done++;
    if (it.status === "error") failed++;
  }
  const remaining = totalBytes - uploadedBytes;
  return {
    totalBytes, uploadedBytes,
    fraction: totalBytes ? uploadedBytes / totalBytes : items.length && items.every((i) => TERMINAL_STATUSES.includes(i.status)) ? 1 : 0,
    speed, eta: speed > 0 ? remaining / speed : null,
    active, queued, done, duplicates, failed, count: items.length,
  };
}

const defaultSleep = (ms: number, signal: AbortSignal) =>
  new Promise<void>((resolve, reject) => {
    if (signal.aborted) return reject(abortError());
    const t = setTimeout(() => { signal.removeEventListener("abort", onAbort); resolve(); }, ms);
    const onAbort = () => { clearTimeout(t); reject(abortError()); };
    signal.addEventListener("abort", onAbort, { once: true });
  });

function abortError() {
  return Object.assign(new Error("aborted"), { name: "AbortError", code: "aborted" });
}
function isAbort(e: unknown) {
  return (e as { name?: string })?.name === "AbortError" || (e as { code?: string })?.code === "aborted";
}

interface Runtime {
  controller: AbortController | null;
  stopReason: "pause" | "cancel" | null;
  extracted: ExtractedMetadata | null;
  completed: Map<number, UploadPartRecord>;
  inflight: Map<number, number>;
  samples: { t: number; bytes: number }[];
  transferred: number;
}

let localIds = 0;

export class UploadEngine<R = Track> {
  private items = new Map<string, UploadItem<R>>();
  private order: string[] = [];
  private rt = new Map<string, Runtime>();
  private listeners = new Set<() => void>();
  private snap: UploadItem<R>[] = [];
  private readonly o: Required<Omit<EngineOptions<R>, "extractMetadata" | "createObjectURL">> & Pick<EngineOptions<R>, "extractMetadata" | "createObjectURL">;

  constructor(opts: EngineOptions<R>) {
    this.o = {
      concurrency: 3, fileConcurrency: 1, maxRetries: 4, retryBaseMs: 1000, retryMaxMs: 30000,
      maxFileBytes: 1024 * 1024 * 1024, sleep: defaultSleep, validate: validateFile, mime: guessMime,
      now: () => (typeof performance !== "undefined" ? performance.now() : Date.now()),
      ...opts,
    };
  }

  // ---- observable ------------------------------------------------------------------------
  subscribe = (fn: () => void) => { this.listeners.add(fn); return () => { this.listeners.delete(fn); }; };
  getSnapshot = (): UploadItem<R>[] => this.snap;
  get(id: string) { return this.items.get(id); }

  private emit() {
    this.snap = this.order.map((id) => this.items.get(id)!).filter(Boolean);
    this.listeners.forEach((l) => l());
  }
  private patch(id: string, p: Partial<UploadItem<R>>) {
    const cur = this.items.get(id);
    if (!cur) return;
    this.items.set(id, { ...cur, ...p });
    this.emit();
  }

  // ---- commands --------------------------------------------------------------------------
  add(files: Iterable<File>): UploadItem<R>[] {
    const added: UploadItem<R>[] = [];
    for (const file of files) {
      const err = this.o.validate(file, this.o.maxFileBytes);
      const item: UploadItem<R> = {
        id: `u${++localIds}`, file, name: file.name, size: file.size,
        status: err ? "invalid" : "queued", error: err, warning: null, sha256: null,
        hashedBytes: 0, uploadedBytes: 0, partCount: 0, partsDone: 0, speed: 0, eta: null,
        metadata: null, coverUrl: null, uploadId: null, resumed: false, track: null, attempts: 0,
      };
      this.items.set(item.id, item);
      this.order.push(item.id);
      this.rt.set(item.id, { controller: null, stopReason: null, extracted: null, completed: new Map(), inflight: new Map(), samples: [], transferred: 0 });
      added.push(item);
    }
    this.emit();
    this.pump();
    return added;
  }

  pause(id: string) {
    const it = this.items.get(id);
    const rt = this.rt.get(id);
    if (!it || !rt) return;
    if (it.status === "queued") { this.patch(id, { status: "paused", speed: 0, eta: null }); return; }
    if (!ACTIVE_STATUSES.includes(it.status) || it.status === "completing" || it.status === "artwork") return;
    rt.stopReason = "pause";
    rt.controller?.abort();
    this.patch(id, { status: "paused", speed: 0, eta: null, uploadedBytes: this.completedBytes(rt) });
  }

  resume(id: string) {
    const it = this.items.get(id);
    if (!it || (it.status !== "paused" && it.status !== "error")) return;
    this.patch(id, { status: "queued", error: null });
    this.pump();
  }
  retry(id: string) { this.resume(id); }

  pauseAll() { for (const id of this.order) this.pause(id); }
  resumeAll() { for (const id of this.order) { const s = this.items.get(id)?.status; if (s === "paused" || s === "error") this.patch(id, { status: "queued", error: null }); } this.pump(); }

  async cancel(id: string) {
    const it = this.items.get(id);
    const rt = this.rt.get(id);
    if (!it || !rt || TERMINAL_STATUSES.includes(it.status)) return;
    rt.stopReason = "cancel";
    rt.controller?.abort();
    this.patch(id, { status: "canceled", speed: 0, eta: null });
    if (it.uploadId) await this.o.api.abort(it.uploadId).catch(() => {});
    if (it.sha256) await this.o.store.delete(it.sha256).catch(() => {});
    this.pump();
  }

  remove(id: string) {
    const it = this.items.get(id);
    if (!it) return;
    if (!TERMINAL_STATUSES.includes(it.status) && it.status !== "error" && it.status !== "paused") return;
    this.items.delete(id);
    this.rt.delete(id);
    this.order = this.order.filter((x) => x !== id);
    this.emit();
  }

  clearFinished() {
    for (const id of [...this.order]) {
      const s = this.items.get(id)?.status;
      if (s && TERMINAL_STATUSES.includes(s)) this.remove(id);
    }
  }

  /** Resolves once nothing is active or queued (handy in tests). */
  idle(): Promise<void> {
    return new Promise((resolve) => {
      const check = () => {
        const busy = this.snap.some((i) => i.status === "queued" || ACTIVE_STATUSES.includes(i.status));
        if (!busy) { unsub(); resolve(); }
      };
      const unsub = this.subscribe(check);
      check();
    });
  }

  // ---- scheduling ------------------------------------------------------------------------
  private pump() {
    let active = this.snap.filter((i) => ACTIVE_STATUSES.includes(i.status)).length;
    for (const id of this.order) {
      if (active >= this.o.fileConcurrency) break;
      if (this.items.get(id)?.status !== "queued") continue;
      active++;
      void this.run(id);
    }
  }

  private completedBytes(rt: Runtime) {
    let n = 0;
    rt.completed.forEach((p) => { n += p.size_bytes; });
    return n;
  }

  private progress(id: string, rt: Runtime) {
    const it = this.items.get(id);
    if (!it) return;
    let inflight = 0;
    rt.inflight.forEach((v) => { inflight += v; });
    const uploaded = Math.min(it.size, this.completedBytes(rt) + inflight);
    const t = this.o.now();
    rt.samples.push({ t, bytes: rt.transferred });
    while (rt.samples.length > 2 && t - rt.samples[0].t > 5000) rt.samples.shift();
    const first = rt.samples[0];
    const dt = (t - first.t) / 1000;
    const speed = dt > 0.2 ? (rt.transferred - first.bytes) / dt : it.speed;
    this.patch(id, { uploadedBytes: uploaded, speed, eta: speed > 0 ? (it.size - uploaded) / speed : null, partsDone: rt.completed.size });
  }

  private async run(id: string) {
    const rt = this.rt.get(id)!;
    const controller = new AbortController();
    rt.controller = controller;
    rt.stopReason = null;
    rt.inflight.clear();
    rt.samples = [];
    const signal = controller.signal;
    const { api, store } = this.o;

    try {
      let item = this.items.get(id)!;
      this.patch(id, { attempts: item.attempts + 1 });

      // 1. hash + metadata (in parallel)
      if (!item.sha256 || !rt.extracted) {
        this.patch(id, { status: "hashing", hashedBytes: 0 });
        const [sha, extracted] = await Promise.all([
          item.sha256 ? Promise.resolve(item.sha256) : this.o.hasher(item.file, (n) => this.patch(id, { hashedBytes: n }), signal),
          rt.extracted ? Promise.resolve(rt.extracted) : this.extract(item.file),
        ]);
        rt.extracted = extracted;
        let coverUrl: string | null = null;
        if (extracted.cover && this.o.createObjectURL) {
          try { coverUrl = this.o.createObjectURL(extracted.cover.data); } catch { coverUrl = null; }
        }
        this.patch(id, { sha256: sha, hashedBytes: item.size, metadata: extracted.metadata, coverUrl });
      }
      if (signal.aborted) throw abortError();
      item = this.items.get(id)!;
      const sha256 = item.sha256!;

      // 2. create (or resume) the upload â€” duplicate short-circuits
      this.patch(id, { status: "preparing" });
      const res = await api.create({
        filename: item.name, size_bytes: item.size, mime: this.o.mime(item.file), sha256, metadata: item.metadata!,
      });
      if (signal.aborted) throw abortError();
      if (res.duplicate) {
        await store.delete(sha256).catch(() => {});
        this.patch(id, { status: "duplicate", track: res.track, uploadedBytes: 0, speed: 0, eta: null });
        return;
      }
      const upload: Upload = res.upload;
      if (upload.status !== "pending") throw new Error(`Upload is ${upload.status}`);
      const partSize = upload.part_size || UPLOAD_PART_SIZE;
      const parts = splitParts(item.size, partSize);

      // 3. reconcile completed parts: server state âˆª locally persisted (same upload id)
      rt.completed.clear();
      for (const p of upload.uploaded_parts) rt.completed.set(p.part_number, p);
      const persisted = await store.get(sha256).catch(() => undefined);
      if (persisted && persisted.uploadId === upload.id) {
        for (const p of persisted.parts) {
          if (rt.completed.has(p.part_number) || !parts[p.part_number - 1]) continue;
          try {
            await api.recordPart(upload.id, p.part_number, p.etag, p.size_bytes);
            rt.completed.set(p.part_number, p);
          } catch { /* the part will simply be uploaded again */ }
        }
      }
      const resumed = rt.completed.size > 0;
      const persist = () => store.put({
        sha256, uploadId: upload.id, filename: item.name, size: item.size, partSize,
        parts: [...rt.completed.values()], updatedAt: Date.now(),
      }).catch(() => {});
      await persist();

      this.patch(id, {
        status: "uploading", uploadId: upload.id, resumed, partCount: parts.length, partsDone: rt.completed.size,
        uploadedBytes: this.completedBytes(rt),
      });

      // 4. upload remaining parts with a small worker pool
      const remaining = parts.filter((p) => !rt.completed.has(p.partNumber));
      const urls = new Map<number, PartUrl>();
      const queue = remaining.slice();
      // Part URLs are requested in batches (â‰¤100); concurrent workers share one in-flight batch.
      let batchInflight: Promise<void> | null = null;
      const valid = (u: PartUrl | undefined): u is PartUrl => !!u && !(Date.parse(u.expires_at) - 30_000 <= Date.now());
      const getUrl = async (n: number, fresh: boolean): Promise<PartUrl> => {
        if (fresh) urls.delete(n);
        while (batchInflight && !valid(urls.get(n))) await batchInflight.catch(() => {});
        const cached = urls.get(n);
        if (valid(cached)) return cached;
        const batch = [n, ...queue.map((p) => p.partNumber).filter((x) => x !== n && !valid(urls.get(x)))].slice(0, 100);
        const pr = api.parts(upload.id, batch).then((got) => { for (const u of got) urls.set(u.part_number, u); });
        batchInflight = pr;
        try { await pr; } finally { if (batchInflight === pr) batchInflight = null; }
        const u = urls.get(n);
        if (!u) throw new Error(`No URL returned for part ${n}`);
        return u;
      };

      const uploadPart = async (p: PartRange) => {
        for (let attempt = 0; ; attempt++) {
          if (signal.aborted) throw abortError();
          try {
            const u = await getUrl(p.partNumber, attempt > 0);
            let last = 0;
            const etag = await this.o.transport.put({
              url: u.url, method: "PUT", headers: u.headers ?? {}, body: item.file.slice(p.start, p.end),
              mode: upload.mode, signal,
              onProgress: (loaded) => {
                const l = Math.min(loaded, p.size);
                rt.transferred += Math.max(0, l - last);
                last = l;
                rt.inflight.set(p.partNumber, l);
                this.progress(id, rt);
              },
            });
            rt.transferred += Math.max(0, p.size - last);
            await api.recordPart(upload.id, p.partNumber, etag, p.size);
            rt.inflight.delete(p.partNumber);
            rt.completed.set(p.partNumber, { part_number: p.partNumber, etag, size_bytes: p.size });
            await persist();
            this.progress(id, rt);
            return;
          } catch (e) {
            rt.inflight.delete(p.partNumber);
            if (isAbort(e) || signal.aborted) throw abortError();
            if (attempt >= this.o.maxRetries || !isRetryable(e)) throw e;
            this.patch(id, { warning: `Part ${p.partNumber} failed, retrying (${attempt + 1}/${this.o.maxRetries})â€¦` });
            await this.o.sleep(backoffDelay(attempt, this.o.retryBaseMs, this.o.retryMaxMs), signal);
          }
        }
      };

      const worker = async () => {
        while (queue.length) {
          const p = queue.shift()!;
          await uploadPart(p);
        }
      };
      const workers = Array.from({ length: Math.min(this.o.concurrency, Math.max(1, remaining.length)) }, worker);
      try {
        await Promise.all(workers.map((w) => w.catch((e) => { controller.abort(); throw e; })));
      } catch (e) {
        // if a sibling's abort raced the real error, surface the real one
        const settled = await Promise.allSettled(workers);
        const real = settled.find((s) => s.status === "rejected" && !isAbort(s.reason));
        throw real && real.status === "rejected" ? real.reason : e;
      }
      if (signal.aborted) throw abortError();

      // 5. complete
      this.patch(id, { status: "completing", warning: null, uploadedBytes: item.size, speed: 0, eta: 0 });
      const track = await api.complete(upload.id);
      await store.delete(sha256).catch(() => {});

      // 6. artwork (non-fatal)
      const cover = rt.extracted?.cover;
      const putArtwork = api.putArtwork;
      const trackId = (track as { id?: unknown } | null)?.id;
      if (cover && putArtwork && typeof trackId === "string") {
        const mime = normalizeImageMime(cover.mime);
        if (mime && cover.data.size <= 5 * 1024 * 1024) {
          this.patch(id, { status: "artwork", track });
          try { await putArtwork(trackId, cover.data, mime); }
          catch { this.patch(id, { warning: "Uploaded, but the embedded artwork was rejected." }); }
        }
      }
      this.patch(id, { status: "done", track, uploadedBytes: item.size, speed: 0, eta: null });
    } catch (e) {
      // A newer run (resume after pause) owns the item now â€” don't clobber its status.
      if (rt.controller !== controller) return;
      const reason = rt.stopReason;
      if (reason === "pause") {
        this.patch(id, { status: "paused", speed: 0, eta: null, uploadedBytes: this.completedBytes(rt) });
      } else if (reason === "cancel") {
        /* status already set by cancel() */
      } else {
        this.patch(id, { status: "error", error: describeError(e), speed: 0, eta: null, uploadedBytes: this.completedBytes(rt) });
      }
    } finally {
      rt.inflight.clear();
      if (rt.controller === controller) rt.controller = null;
      this.pump();
    }
  }

  private async extract(file: File): Promise<ExtractedMetadata> {
    if (!this.o.extractMetadata) return { metadata: fallbackMetadata(file.name), cover: null };
    try {
      return await this.o.extractMetadata(file);
    } catch {
      return { metadata: fallbackMetadata(file.name), cover: null };
    }
  }
}

function normalizeImageMime(m: string): "image/jpeg" | "image/png" | "image/webp" | null {
  const t = m.toLowerCase();
  if (t === "image/jpeg" || t === "image/jpg") return "image/jpeg";
  if (t === "image/png") return "image/png";
  if (t === "image/webp") return "image/webp";
  return null;
}

function describeError(e: unknown): string {
  if (e instanceof TransportError) {
    if (e.status === 0) return "Network error while uploading. Retry when you're back online.";
    return `Storage rejected a part (HTTP ${e.status}).`;
  }
  const code = (e as { code?: string })?.code;
  const msg = (e as { message?: string })?.message;
  if (code === "network") return "Can't reach LYRA Cloud.";
  if (code === "unsupported_media_type") return msg || "The file content doesn't match a supported audio format.";
  if (code === "payload_too_large") return msg || "File is too large.";
  return msg || "Upload failed";
}

export type { TrackMetadata };

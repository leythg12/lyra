import { ApiError, SECURITY_HEADERS } from "./http";
import { sniffImage, type ImageMime } from "./sniff";

export interface ByteRange { offset: number; length: number }

/**
 * Parse a single-range `Range` header against a known size.
 * Returns null for "no range / ignore", "unsatisfiable" when it cannot be served.
 */
export function parseRange(header: string | null, size: number): ByteRange | null | "unsatisfiable" {
  if (!header) return null;
  const m = /^bytes=(\d*)-(\d*)$/.exec(header.trim());
  if (!m || (m[1] === "" && m[2] === "")) return null; // malformed or multi-range: serve the whole body
  if (m[1] === "") {
    const suffix = Number(m[2]);
    if (suffix === 0) return "unsatisfiable";
    const len = Math.min(suffix, size);
    return { offset: size - len, length: len };
  }
  const start = Number(m[1]);
  if (start >= size) return "unsatisfiable";
  const end = m[2] === "" ? size - 1 : Math.min(Number(m[2]), size - 1);
  if (end < start) return "unsatisfiable";
  return { offset: start, length: end - start + 1 };
}

/**
 * Stream an R2 object with Range/206, ETag and conditional-request support.
 * The body is the R2 stream itself; nothing is buffered in the Worker.
 */
export async function streamObject(
  bucket: R2Bucket,
  key: string,
  req: Request,
  opts: { etag: string; contentType: string; cacheControl: string; size?: number; extraHeaders?: Record<string, string> },
): Promise<Response> {
  let size = opts.size;
  if (size === undefined) {
    // Only needed when D1 does not know the size (artwork); audio rows always carry size_bytes.
    const head = await bucket.head(key);
    if (!head) throw new ApiError("not_found", "File not found in storage");
    size = head.size;
  }
  const etag = `"${opts.etag}"`;
  const headers = new Headers({
    ...SECURITY_HEADERS,
    "Content-Type": opts.contentType,
    "Cache-Control": opts.cacheControl,
    ETag: etag,
    "Accept-Ranges": "bytes",
    ...opts.extraHeaders,
  });

  const inm = req.headers.get("if-none-match");
  if (inm && (inm === "*" || inm.split(",").some((t) => t.trim().replace(/^W\//, "") === etag))) {
    return new Response(null, { status: 304, headers });
  }

  let range = parseRange(req.headers.get("range"), size);
  const ifRange = req.headers.get("if-range");
  if (range && ifRange && ifRange.trim() !== etag) range = null; // validator changed: full body

  if (range === "unsatisfiable") {
    headers.set("Content-Range", `bytes */${size}`);
    headers.set("Content-Type", "application/json; charset=utf-8");
    return new Response(JSON.stringify({ error: { code: "bad_request", message: "Range not satisfiable" } }), { status: 416, headers });
  }

  if (req.method === "HEAD") {
    headers.set("Content-Length", String(range ? range.length : size));
    if (range) headers.set("Content-Range", `bytes ${range.offset}-${range.offset + range.length - 1}/${size}`);
    return new Response(null, { status: range ? 206 : 200, headers });
  }

  const obj = await bucket.get(key, range ? { range } : undefined);
  if (!obj || !("body" in obj)) throw new ApiError("not_found", "File not found in storage");
  if (range) {
    headers.set("Content-Range", `bytes ${range.offset}-${range.offset + range.length - 1}/${size}`);
    headers.set("Content-Length", String(range.length));
    return new Response(obj.body, { status: 206, headers });
  }
  headers.set("Content-Length", String(size));
  return new Response(obj.body, { status: 200, headers });
}

export const MAX_ARTWORK_BYTES = 5 * 1024 * 1024;

/** Read and validate a raw artwork request body (≤ 5 MiB, declared type must match magic bytes). */
export async function readArtworkBody(req: Request): Promise<{ bytes: Uint8Array; mime: ImageMime }> {
  const declared = (req.headers.get("content-type") ?? "").split(";")[0].trim().toLowerCase();
  if (!["image/jpeg", "image/png", "image/webp"].includes(declared)) {
    throw new ApiError("unsupported_media_type", "Artwork must be image/jpeg, image/png or image/webp");
  }
  const len = Number(req.headers.get("content-length") ?? "0");
  if (len > MAX_ARTWORK_BYTES) throw new ApiError("payload_too_large", "Artwork must be at most 5 MiB");
  if (!req.body) throw new ApiError("bad_request", "Missing artwork body");
  // Read with a hard cap (Content-Length may be absent with chunked encoding).
  const reader = req.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > MAX_ARTWORK_BYTES) {
      await reader.cancel();
      throw new ApiError("payload_too_large", "Artwork must be at most 5 MiB");
    }
    chunks.push(value);
  }
  if (total === 0) throw new ApiError("bad_request", "Empty artwork body");
  const bytes = new Uint8Array(total);
  let off = 0;
  for (const c of chunks) {
    bytes.set(c, off);
    off += c.byteLength;
  }
  const sniffed = sniffImage(bytes.subarray(0, 16));
  if (!sniffed || sniffed !== declared) throw new ApiError("unsupported_media_type", "Artwork content does not match its Content-Type");
  return { bytes, mime: sniffed };
}

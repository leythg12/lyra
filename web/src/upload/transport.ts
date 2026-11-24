import { TransportError, type PartPutRequest, type PartTransport } from "./types";

/** Strip quotes and weak prefix: R2/S3 return `"abc123"`. */
export function normalizeEtag(raw: string | null | undefined): string | null {
  if (!raw) return null;
  const v = raw.trim().replace(/^W\//, "").replace(/^"(.*)"$/, "$1");
  return v || null;
}

/**
 * Presigned mode: R2 returns the ETag as a response header (bucket CORS must expose it).
 * Binding mode: the Worker answers `200 {"etag": "..."}`. Either way we fall back to the other source.
 */
export function extractEtag(mode: PartPutRequest["mode"], headerEtag: string | null, bodyText: string | null): string | null {
  const fromBody = () => {
    if (!bodyText) return null;
    try {
      const j = JSON.parse(bodyText) as { etag?: unknown };
      return typeof j?.etag === "string" ? normalizeEtag(j.etag) : null;
    } catch {
      return null;
    }
  };
  const fromHeader = () => normalizeEtag(headerEtag);
  return mode === "binding" ? fromBody() ?? fromHeader() : fromHeader() ?? fromBody();
}

export function isSameOrigin(url: string): boolean {
  if (typeof window === "undefined") return url.startsWith("/");
  try {
    return new URL(url, window.location.href).origin === window.location.origin;
  } catch {
    return false;
  }
}

/** XMLHttpRequest transport — used instead of fetch because it reports upload progress. */
export function createXhrTransport(XHR: typeof XMLHttpRequest = XMLHttpRequest): PartTransport {
  return {
    put(req) {
      return new Promise<string>((resolve, reject) => {
        if (req.signal.aborted) return reject(Object.assign(new Error("aborted"), { name: "AbortError" }));
        const xhr = new XHR();
        xhr.open(req.method, req.url, true);
        for (const [k, v] of Object.entries(req.headers)) xhr.setRequestHeader(k, v);
        // Binding-mode part URLs are a same-origin Worker route: add the CSRF header there only.
        // (Never on presigned R2 URLs — it is not covered by the signature/CORS policy.)
        if (isSameOrigin(req.url)) xhr.setRequestHeader("X-Lyra-Client", "web");
        xhr.upload.onprogress = (e) => { if (e.lengthComputable || e.loaded) req.onProgress(e.loaded); };
        const onAbort = () => xhr.abort();
        req.signal.addEventListener("abort", onAbort, { once: true });
        const done = () => req.signal.removeEventListener("abort", onAbort);
        xhr.onload = () => {
          done();
          if (xhr.status >= 200 && xhr.status < 300) {
            let body: string | null = null;
            try { body = xhr.responseText; } catch { body = null; }
            const etag = extractEtag(req.mode, xhr.getResponseHeader("ETag"), body);
            if (!etag) return reject(new TransportError(0, "Storage did not return an ETag (check bucket CORS ExposeHeaders: ETag)"));
            req.onProgress(req.body.size);
            resolve(etag);
          } else {
            reject(new TransportError(xhr.status, `Part upload failed (HTTP ${xhr.status})`));
          }
        };
        xhr.onerror = () => { done(); reject(new TransportError(0, "Network error")); };
        xhr.ontimeout = () => { done(); reject(new TransportError(408, "Part upload timed out")); };
        xhr.onabort = () => { done(); reject(Object.assign(new Error("aborted"), { name: "AbortError" })); };
        xhr.send(req.body);
      });
    },
  };
}

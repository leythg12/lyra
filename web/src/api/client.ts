import type { ErrorCode } from "@lyra/api-types";

export const API_BASE = "/api/v1";

/** Typed error for every non-2xx response (and network failures, code `network`). */
export class ApiError extends Error {
  readonly status: number;
  readonly code: ErrorCode | "network" | "aborted";
  readonly retryAfter: number | null;

  constructor(status: number, code: ApiError["code"], message: string, retryAfter: number | null = null) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.retryAfter = retryAfter;
  }

  get isUnauthorized() { return this.status === 401; }
  get isNetwork() { return this.code === "network"; }
}

export function isApiError(e: unknown): e is ApiError {
  return e instanceof ApiError;
}

/** Human-readable message for any thrown value. */
export function errorMessage(e: unknown, fallback = "Something went wrong"): string {
  if (isApiError(e)) {
    if (e.code === "network") return "Can't reach LYRA Cloud. Check your connection.";
    if (e.code === "rate_limited") return `Too many requests. Try again${e.retryAfter ? ` in ${e.retryAfter}s` : " shortly"}.`;
    return e.message || fallback;
  }
  if (e instanceof Error && e.message) return e.message;
  return fallback;
}

const DEFAULT_MESSAGES: Record<number, ErrorCode> = {
  400: "bad_request", 401: "unauthorized", 403: "forbidden", 404: "not_found", 409: "conflict",
  413: "payload_too_large", 415: "unsupported_media_type", 422: "validation_failed", 429: "rate_limited",
};

export type QueryValue = string | number | boolean | null | undefined;

export interface RequestOptions {
  query?: Record<string, QueryValue>;
  /** JSON-serialisable body, or a raw BodyInit (Blob, ArrayBuffer…) when `rawBody` is set. */
  body?: unknown;
  rawBody?: BodyInit;
  headers?: Record<string, string>;
  signal?: AbortSignal;
  /** Don't invoke the global 401 handler (used by /auth/me and /auth/login). */
  skipAuthRedirect?: boolean;
  /** Return the raw Response instead of parsing JSON. */
  raw?: boolean;
}

type UnauthorizedHandler = (path: string) => void;

function defaultUnauthorized() {
  if (typeof window === "undefined") return;
  const { pathname, search } = window.location;
  if (pathname.startsWith("/login") || pathname.startsWith("/signup")) return;
  window.location.assign(`/login?next=${encodeURIComponent(pathname + search)}`);
}

let unauthorizedHandler: UnauthorizedHandler = defaultUnauthorized;

/** Install the app-wide 401 handler (the auth provider routes to /login). Returns a restore fn. */
export function setUnauthorizedHandler(fn: UnauthorizedHandler | null): () => void {
  const prev = unauthorizedHandler;
  unauthorizedHandler = fn ?? defaultUnauthorized;
  return () => { unauthorizedHandler = prev; };
}

export function buildUrl(path: string, query?: Record<string, QueryValue>): string {
  const url = path.startsWith("http") || path.startsWith("/api/") ? path : `${API_BASE}${path}`;
  if (!query) return url;
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(query)) {
    if (v === undefined || v === null || v === "") continue;
    params.set(k, String(v));
  }
  const qs = params.toString();
  return qs ? `${url}${url.includes("?") ? "&" : "?"}${qs}` : url;
}

async function parseError(res: Response): Promise<ApiError> {
  let code: ApiError["code"] = DEFAULT_MESSAGES[res.status] ?? "internal";
  let message = res.statusText || `Request failed (${res.status})`;
  try {
    const text = await res.text();
    if (text) {
      const data = JSON.parse(text) as { error?: { code?: string; message?: string } };
      if (data?.error?.code) code = data.error.code as ErrorCode;
      if (data?.error?.message) message = data.error.message;
    }
  } catch {
    /* non-JSON error body: keep defaults */
  }
  const ra = res.headers.get("Retry-After");
  return new ApiError(res.status, code, message, ra ? Number(ra) || null : null);
}

export async function request<T>(method: string, path: string, opts: RequestOptions = {}): Promise<T> {
  const m = method.toUpperCase();
  const headers: Record<string, string> = { Accept: "application/json", ...opts.headers };
  // CSRF defence: every non-GET/HEAD user request must carry this header.
  if (m !== "GET" && m !== "HEAD") headers["X-Lyra-Client"] = "web";

  let body: BodyInit | undefined;
  if (opts.rawBody !== undefined) {
    body = opts.rawBody;
  } else if (opts.body !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(opts.body);
  }

  let res: Response;
  try {
    res = await fetch(buildUrl(path, opts.query), {
      method: m,
      headers,
      body,
      credentials: "same-origin",
      signal: opts.signal,
    });
  } catch (e) {
    if (e instanceof DOMException && e.name === "AbortError") throw new ApiError(0, "aborted", "Request cancelled");
    throw new ApiError(0, "network", e instanceof Error ? e.message : "Network error");
  }

  if (!res.ok) {
    const err = await parseError(res);
    if (res.status === 401 && !opts.skipAuthRedirect) unauthorizedHandler(path);
    throw err;
  }
  if (opts.raw) return res as unknown as T;
  if (res.status === 204) return undefined as T;
  const text = await res.text();
  if (!text) return undefined as T;
  try {
    return JSON.parse(text) as T;
  } catch {
    throw new ApiError(res.status, "internal", "Invalid JSON from server");
  }
}

export const http = {
  get: <T>(path: string, opts?: RequestOptions) => request<T>("GET", path, opts),
  post: <T>(path: string, body?: unknown, opts?: RequestOptions) => request<T>("POST", path, { ...opts, body }),
  put: <T>(path: string, body?: unknown, opts?: RequestOptions) => request<T>("PUT", path, { ...opts, body }),
  patch: <T>(path: string, body?: unknown, opts?: RequestOptions) => request<T>("PATCH", path, { ...opts, body }),
  del: <T = void>(path: string, opts?: RequestOptions) => request<T>("DELETE", path, opts),
};

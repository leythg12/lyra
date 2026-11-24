import type { ErrorCode } from "@lyra/api-types";
import type { Context } from "hono";

const STATUS: Record<ErrorCode, number> = {
  bad_request: 400,
  validation_failed: 422,
  unauthorized: 401,
  forbidden: 403,
  not_found: 404,
  conflict: 409,
  duplicate: 409,
  payload_too_large: 413,
  unsupported_media_type: 415,
  rate_limited: 429,
  device_offline: 409,
  signup_disabled: 403,
  internal: 500,
};

/** Throw from any handler; converted to `{"error":{code,message}}` by the app error handler. */
export class ApiError extends Error {
  readonly status: number;
  readonly headers: Record<string, string>;
  constructor(readonly code: ErrorCode, message: string, opts: { status?: number; headers?: Record<string, string> } = {}) {
    super(message);
    this.status = opts.status ?? STATUS[code];
    this.headers = opts.headers ?? {};
  }
}

export const SECURITY_HEADERS: Record<string, string> = {
  "X-Content-Type-Options": "nosniff",
  "X-Frame-Options": "DENY",
  "Referrer-Policy": "no-referrer",
  "Cross-Origin-Resource-Policy": "same-origin",
  "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
  // API responses are data, never documents: even if one is opened directly it cannot run script
  // or be framed (defence in depth against stored-XSS via user-supplied content).
  "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; sandbox",
};

export function errorResponse(err: ApiError): Response {
  const headers = new Headers({ "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store", ...err.headers });
  return new Response(JSON.stringify({ error: { code: err.code, message: err.message } }), { status: err.status, headers });
}

export function json(data: unknown, status = 200, extra: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store", ...extra },
  });
}

export function noContent(extra: Record<string, string> = {}): Response {
  return new Response(null, { status: 204, headers: { "Cache-Control": "no-store", ...extra } });
}

/** Parse a JSON request body with a size cap. Non-object bodies are rejected. */
export async function readJson<T = Record<string, unknown>>(c: Context, maxBytes = 1024 * 1024): Promise<T> {
  const len = Number(c.req.header("content-length") ?? "0");
  if (len > maxBytes) throw new ApiError("payload_too_large", `JSON body exceeds ${maxBytes} bytes`);
  const ct = c.req.header("content-type") ?? "";
  if (ct && !ct.toLowerCase().includes("application/json")) {
    throw new ApiError("unsupported_media_type", "Content-Type must be application/json");
  }
  let text: string;
  try {
    text = await c.req.text();
  } catch {
    throw new ApiError("bad_request", "Could not read request body");
  }
  if (text.length > maxBytes) throw new ApiError("payload_too_large", `JSON body exceeds ${maxBytes} bytes`);
  if (text.trim() === "") return {} as T;
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    throw new ApiError("bad_request", "Malformed JSON body");
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new ApiError("bad_request", "JSON body must be an object");
  }
  return parsed as T;
}

/**
 * Client IP for rate limiting and `last_ip`. Only `CF-Connecting-IP` is trusted: Cloudflare sets
 * (and overwrites) it on every request that reaches the Worker. Client-controlled headers such as
 * X-Forwarded-For / X-Real-IP are never consulted (they would allow rate-limit bypass).
 */
export function clientIp(req: Request): string {
  const ip = req.headers.get("cf-connecting-ip")?.trim();
  return ip && ip.length <= 64 ? ip : "unknown";
}

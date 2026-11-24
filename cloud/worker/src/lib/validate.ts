import { ApiError } from "./http";

// Minimal hand-written validators (no runtime deps). All throw 422 validation_failed.

export function fail(message: string): never {
  throw new ApiError("validation_failed", message);
}

export function isObject(v: unknown): v is Record<string, unknown> {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}

export function reqString(v: unknown, name: string, opts: { min?: number; max?: number; trim?: boolean } = {}): string {
  if (typeof v !== "string") fail(`${name} must be a string`);
  const s = opts.trim === false ? v : v.trim();
  if (s.length < (opts.min ?? 0)) fail(`${name} must be at least ${opts.min} characters`);
  if (opts.max !== undefined && s.length > opts.max) fail(`${name} must be at most ${opts.max} characters`);
  return s;
}

export function optString(v: unknown, name: string, opts: { min?: number; max?: number } = {}): string | undefined {
  if (v === undefined) return undefined;
  return reqString(v, name, opts);
}

/** string | null | undefined; empty string becomes null. */
export function nullableString(v: unknown, name: string, max: number): string | null | undefined {
  if (v === undefined) return undefined;
  if (v === null) return null;
  const s = reqString(v, name, { max });
  return s === "" ? null : s;
}

export function reqInt(v: unknown, name: string, opts: { min?: number; max?: number } = {}): number {
  if (typeof v !== "number" || !Number.isInteger(v)) fail(`${name} must be an integer`);
  if (opts.min !== undefined && v < opts.min) fail(`${name} must be >= ${opts.min}`);
  if (opts.max !== undefined && v > opts.max) fail(`${name} must be <= ${opts.max}`);
  return v;
}

export function nullableInt(v: unknown, name: string, opts: { min?: number; max?: number } = {}): number | null | undefined {
  if (v === undefined) return undefined;
  if (v === null) return null;
  return reqInt(v, name, opts);
}

export function reqBool(v: unknown, name: string): boolean {
  if (typeof v !== "boolean") fail(`${name} must be a boolean`);
  return v;
}

export function optBool(v: unknown, name: string): boolean | undefined {
  return v === undefined ? undefined : reqBool(v, name);
}

export function reqEnum<T extends string>(v: unknown, name: string, values: readonly T[]): T {
  if (typeof v !== "string" || !(values as readonly string[]).includes(v)) fail(`${name} must be one of ${values.join(", ")}`);
  return v as T;
}

export function stringArray(v: unknown, name: string, opts: { max: number; itemMax?: number }): string[] {
  if (!Array.isArray(v)) fail(`${name} must be an array`);
  if (v.length > opts.max) fail(`${name} must have at most ${opts.max} entries`);
  for (const x of v) {
    if (typeof x !== "string" || x.length === 0 || x.length > (opts.itemMax ?? 64)) fail(`${name} must contain non-empty strings`);
  }
  return v as string[];
}

/** Parse a query-string integer with bounds and default. */
export function queryInt(v: string | undefined, name: string, def: number, min: number, max: number): number {
  if (v === undefined || v === "") return def;
  if (!/^-?\d+$/.test(v)) throw new ApiError("bad_request", `${name} must be an integer`);
  const n = Number(v);
  if (n < min) throw new ApiError("bad_request", `${name} must be >= ${min}`);
  return Math.min(n, max);
}

export const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
export const SHA256_RE = /^[0-9a-f]{64}$/;

import type { DeviceRow, SessionRow, UserRow } from "./lib/rows";

export interface Env {
  DB: D1Database;
  MUSIC: R2Bucket;
  ASSETS?: Fetcher;

  // vars
  ALLOW_SIGNUP?: string;
  MAX_UPLOAD_BYTES?: string;
  PUBLIC_URL?: string;
  R2_BUCKET_NAME?: string;
  VIDEO_MAX_BYTES?: string;

  // secrets
  R2_ACCOUNT_ID?: string;
  R2_ACCESS_KEY_ID?: string;
  R2_SECRET_ACCESS_KEY?: string;
  UPLOAD_TOKEN_SECRET?: string;
  /** Bearer token for /api/v1/admin/* (release publishing). Unset = admin API answers 404. */
  RELEASE_ADMIN_TOKEN?: string;
}

export interface Vars {
  user: UserRow;
  session: SessionRow;
  device: DeviceRow;
}

export type AppEnv = { Bindings: Env; Variables: Vars };

export const DEFAULT_MAX_UPLOAD_BYTES = 1024 * 1024 * 1024;

export function maxUploadBytes(env: Env): number {
  const n = Number(env.MAX_UPLOAD_BYTES);
  return Number.isFinite(n) && n > 0 ? Math.floor(n) : DEFAULT_MAX_UPLOAD_BYTES;
}

export const DEFAULT_VIDEO_MAX_BYTES = 4 * 1024 * 1024 * 1024;

export function videoMaxBytes(env: Env): number {
  const n = Number(env.VIDEO_MAX_BYTES);
  return Number.isFinite(n) && n > 0 ? Math.floor(n) : DEFAULT_VIDEO_MAX_BYTES;
}

export function publicUrl(env: Env): string {
  return (env.PUBLIC_URL || "https://music.leyth.dev").replace(/\/+$/, "");
}

export function presignedMode(env: Env): boolean {
  return Boolean(env.R2_ACCOUNT_ID && env.R2_ACCESS_KEY_ID && env.R2_SECRET_ACCESS_KEY);
}

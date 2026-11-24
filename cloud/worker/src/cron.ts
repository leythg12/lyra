import type { Env } from "./env";
import type { UploadRow } from "./lib/rows";
import { DAY, HOUR } from "./lib/time";
import { abortUpload } from "./routes/uploads";
import { COMMAND_TTL_MS } from "./routes/devices";

export const CHANGE_RETENTION_MS = 90 * DAY;
const DELIVERED_TTL_MS = HOUR; // delivered but never acknowledged
const SYNC_REPORTS_KEPT = 50;
const MAX_UPLOADS_PER_RUN = 10;
const MAX_USERS_PER_RUN = 10;

export interface CleanupStats {
  claim_codes: number;
  commands: number;
  uploads_aborted: number;
  sessions: number;
  rate_limits: number;
  changes_pruned: number;
}

/**
 * Scheduled cleanup (every 15 min). Keeps the number of D1 statements per run bounded
 * (free plan: 50 queries per invocation).
 */
export async function runCleanup(env: Env, nowMs = Date.now()): Promise<CleanupStats> {
  const db = env.DB;
  const now = new Date(nowMs).toISOString();
  const ago = (ms: number) => new Date(nowMs - ms).toISOString();
  const minute = Math.floor(nowMs / 60_000);

  const res = await db.batch([
    db.prepare("UPDATE devices SET claim_code = NULL, claim_expires_at = NULL WHERE claim_code IS NOT NULL AND claim_expires_at < ?1").bind(now),
    db.prepare("UPDATE device_commands SET status = 'expired', updated_at = ?1 WHERE status = 'pending' AND created_at < ?2").bind(now, ago(COMMAND_TTL_MS)),
    db.prepare("UPDATE device_commands SET status = 'expired', updated_at = ?1 WHERE status = 'delivered' AND updated_at < ?2").bind(now, ago(DELIVERED_TTL_MS)),
    db.prepare("DELETE FROM sessions WHERE expires_at < ?1").bind(now),
    db.prepare("DELETE FROM rate_limits WHERE window_start < ?1").bind(minute - 5),
    db.prepare("DELETE FROM uploads WHERE status != 'pending' AND created_at < ?1").bind(ago(30 * DAY)),
    db
      .prepare(
        `DELETE FROM sync_reports WHERE id IN (
           SELECT id FROM (SELECT id, ROW_NUMBER() OVER (PARTITION BY device_id ORDER BY finished_at DESC) AS rn FROM sync_reports)
           WHERE rn > ?1)`,
      )
      .bind(SYNC_REPORTS_KEPT),
  ]);
  const stats: CleanupStats = {
    claim_codes: res[0].meta.changes ?? 0,
    commands: (res[1].meta.changes ?? 0) + (res[2].meta.changes ?? 0),
    sessions: res[3].meta.changes ?? 0,
    rate_limits: res[4].meta.changes ?? 0,
    uploads_aborted: 0,
    changes_pruned: 0,
  };

  // Abort multipart uploads that stayed pending past their 7-day expiry (frees R2 parts).
  const stale = await db.prepare("SELECT * FROM uploads WHERE status = 'pending' AND expires_at < ?1 ORDER BY expires_at LIMIT ?2").bind(now, MAX_UPLOADS_PER_RUN).all<UploadRow>();
  for (const u of stale.results) {
    await abortUpload(env, u);
    stats.uploads_aborted++;
  }

  // Prune change-log rows older than 90 days, but never beyond the lowest cursor of any of the
  // user's devices that sync incrementally (cursor >= 0). Devices with cursor -1 will take a full
  // snapshot anyway. The watermark lets /device/sync/changes detect a too-old `since`.
  const users = await db
    .prepare("SELECT user_id, MAX(seq) AS max_old FROM changes WHERE created_at < ?1 GROUP BY user_id LIMIT ?2")
    .bind(ago(CHANGE_RETENTION_MS), MAX_USERS_PER_RUN)
    .all<{ user_id: string; max_old: number }>();
  for (const u of users.results) {
    const dev = await db.prepare("SELECT MIN(sync_cursor) AS min_cursor FROM devices WHERE user_id = ?1 AND sync_cursor >= 0").bind(u.user_id).first<{ min_cursor: number | null }>();
    const through = dev?.min_cursor === null || dev?.min_cursor === undefined ? u.max_old : Math.min(u.max_old, dev.min_cursor);
    if (through <= 0) continue;
    const r = await db.batch([
      db.prepare("DELETE FROM changes WHERE user_id = ?1 AND seq <= ?2").bind(u.user_id, through),
      db
        .prepare(
          `INSERT INTO change_retention (user_id, pruned_through) VALUES (?1, ?2)
           ON CONFLICT (user_id) DO UPDATE SET pruned_through = MAX(pruned_through, excluded.pruned_through)`,
        )
        .bind(u.user_id, through),
    ]);
    stats.changes_pruned += r[0].meta.changes ?? 0;
  }
  return stats;
}

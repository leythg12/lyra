-- LYRA Cloud D1 schema v3 (v0.4.0, additive for existing data). See docs/CLOUD.md "Schema additions".
-- 1. OTA releases  2. videos (+ per-user section PIN)  3. uploads.kind  4. changes.entity += 'video'

-- ---- 1. OTA releases ----------------------------------------------------------------------------
-- A row is created when the bundle is uploaded (PUT .../bundle) and becomes visible to devices
-- only once published (POST ...). Versions are strict SemVer MAJOR.MINOR.PATCH.
CREATE TABLE releases (
  version                TEXT PRIMARY KEY,
  channel                TEXT NOT NULL DEFAULT 'stable' CHECK (channel IN ('stable','beta')),
  sha256                 TEXT NOT NULL,          -- computed by the Worker while streaming the bundle to R2
  size_bytes             INTEGER NOT NULL,
  r2_key                 TEXT NOT NULL,          -- releases/<version>/lyra-<version>.tar.gz
  min_compatible_version TEXT NOT NULL DEFAULT '0.0.0',
  requires_reboot        INTEGER NOT NULL DEFAULT 0,
  changelog              TEXT NOT NULL DEFAULT '',
  published              INTEGER NOT NULL DEFAULT 0,
  created_at             TEXT NOT NULL,
  updated_at             TEXT NOT NULL,
  published_at           TEXT
);
CREATE INDEX idx_releases_published ON releases(published, channel);

-- ---- 2. videos ----------------------------------------------------------------------------------
CREATE TABLE videos (
  id          TEXT PRIMARY KEY,                  -- vid_...
  user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  title       TEXT NOT NULL,
  filename    TEXT NOT NULL,                     -- original file name (sanitized)
  format      TEXT NOT NULL CHECK (format IN ('mp4','mov','mkv','webm')),
  mime        TEXT NOT NULL,
  size_bytes  INTEGER NOT NULL,
  sha256      TEXT NOT NULL,
  r2_key      TEXT NOT NULL,                     -- u/<user_id>/v/<sha256>.<ext>
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL,
  UNIQUE (user_id, sha256)
);
CREATE INDEX idx_videos_user_created ON videos(user_id, created_at);

-- Optional section PIN per user ("pbkdf2-sha256$<iter>$<salt>$<hash>", NULL = no PIN).
CREATE TABLE video_settings (
  user_id    TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  pin_hash   TEXT,
  updated_at TEXT NOT NULL
);

-- ---- 3. uploads: shared multipart machinery for tracks and videos --------------------------------
ALTER TABLE uploads ADD COLUMN kind TEXT NOT NULL DEFAULT 'track' CHECK (kind IN ('track','video'));
ALTER TABLE uploads ADD COLUMN video_id TEXT;

-- ---- 4. changes: allow entity 'video' (SQLite cannot alter a CHECK: rebuild the table) -----------
CREATE TABLE changes_v3 (
  seq        INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id    TEXT NOT NULL,
  entity     TEXT NOT NULL CHECK (entity IN ('track','playlist','video')),
  entity_id  TEXT NOT NULL,
  op         TEXT NOT NULL CHECK (op IN ('upsert','delete')),
  created_at TEXT NOT NULL
);
INSERT INTO changes_v3 (seq, user_id, entity, entity_id, op, created_at)
  SELECT seq, user_id, entity, entity_id, op, created_at FROM changes ORDER BY seq;
-- Keep the AUTOINCREMENT high-water mark: pruned rows may have been the newest ones, and change
-- seqs must never be reused (library revisions only grow). A sentinel row at the old maximum
-- (max seq, max retention watermark) raises sqlite_sequence; deleting it does not lower it.
INSERT OR IGNORE INTO changes_v3 (seq, user_id, entity, entity_id, op, created_at)
  SELECT m, '', 'track', '', 'delete', '' FROM (
    SELECT MAX(COALESCE((SELECT MAX(seq) FROM changes), 0),
               COALESCE((SELECT MAX(pruned_through) FROM change_retention), 0)) AS m)
  WHERE m > 0;
DELETE FROM changes_v3 WHERE user_id = '' AND entity_id = '' AND created_at = '';
DROP TABLE changes;
ALTER TABLE changes_v3 RENAME TO changes;
CREATE INDEX idx_changes_user_seq ON changes(user_id, seq);
CREATE INDEX idx_changes_created ON changes(created_at);

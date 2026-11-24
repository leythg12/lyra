-- LYRA Cloud D1 schema v1. Source of truth for the cloud data model.
-- Timestamps: ISO-8601 UTC TEXT. Booleans: INTEGER 0/1.

CREATE TABLE users (
  id            TEXT PRIMARY KEY,
  email         TEXT NOT NULL UNIQUE COLLATE NOCASE,
  name          TEXT NOT NULL,
  password_hash TEXT NOT NULL,           -- "pbkdf2-sha256$<iter>$<salt b64>$<hash b64>"
  is_owner      INTEGER NOT NULL DEFAULT 0,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

CREATE TABLE sessions (
  id           TEXT PRIMARY KEY,          -- ses_...
  user_id      TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  token_hash   TEXT NOT NULL UNIQUE,      -- sha256 hex of cookie token
  created_at   TEXT NOT NULL,
  expires_at   TEXT NOT NULL,
  last_used_at TEXT NOT NULL,
  user_agent   TEXT
);
CREATE INDEX idx_sessions_user ON sessions(user_id);

CREATE TABLE devices (
  id               TEXT PRIMARY KEY,      -- LYRA-<UUID>
  user_id          TEXT REFERENCES users(id) ON DELETE SET NULL,  -- NULL = unclaimed
  name             TEXT NOT NULL DEFAULT 'LYRA',
  secret_hash      TEXT NOT NULL,         -- sha256 hex of device secret
  claim_code       TEXT UNIQUE,           -- normalized, no dash; NULL when claimed/expired
  claim_expires_at TEXT,
  claimed_at       TEXT,
  deletion_policy  TEXT NOT NULL DEFAULT 'keep' CHECK (deletion_policy IN ('keep','mirror')),
  hostname         TEXT,
  model            TEXT,
  version          TEXT,
  state_json       TEXT,                  -- last DeviceState
  sync_cursor      INTEGER NOT NULL DEFAULT 0,
  last_seen_at     TEXT,
  last_ip          TEXT,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);
CREATE INDEX idx_devices_user ON devices(user_id);

CREATE TABLE tracks (
  id              TEXT PRIMARY KEY,       -- trk_...
  user_id         TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  title           TEXT NOT NULL,
  artist          TEXT NOT NULL DEFAULT 'Unknown Artist',
  album           TEXT NOT NULL DEFAULT 'Unknown Album',
  album_artist    TEXT,
  track_number    INTEGER,
  disc_number     INTEGER,
  year            INTEGER,
  genre           TEXT,
  duration_ms     INTEGER,
  format          TEXT NOT NULL CHECK (format IN ('mp3','flac','wav','aac','ogg')),
  mime            TEXT NOT NULL,
  size_bytes      INTEGER NOT NULL,
  sha256          TEXT NOT NULL,
  r2_key          TEXT NOT NULL,          -- u/<user_id>/t/<sha256>.<ext>
  artwork_r2_key  TEXT,
  artwork_sha256  TEXT,
  artwork_mime    TEXT,
  original_filename TEXT,
  status          TEXT NOT NULL DEFAULT 'ready' CHECK (status IN ('ready','corrupt')),
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL,
  UNIQUE (user_id, sha256)
);
CREATE INDEX idx_tracks_user_created ON tracks(user_id, created_at);
CREATE INDEX idx_tracks_user_artist ON tracks(user_id, artist);
CREATE INDEX idx_tracks_user_album ON tracks(user_id, album);

CREATE TABLE playlists (
  id              TEXT PRIMARY KEY,       -- pl_...
  user_id         TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name            TEXT NOT NULL,
  description     TEXT NOT NULL DEFAULT '',
  artwork_r2_key  TEXT,
  artwork_sha256  TEXT,
  artwork_mime    TEXT,
  smart_rules     TEXT,                   -- JSON SmartRules or NULL
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL
);
CREATE INDEX idx_playlists_user ON playlists(user_id, updated_at);

CREATE TABLE playlist_tracks (
  playlist_id TEXT NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
  position    INTEGER NOT NULL,           -- 0-based, contiguous
  track_id    TEXT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
  PRIMARY KEY (playlist_id, position)
);
CREATE INDEX idx_playlist_tracks_track ON playlist_tracks(track_id);

CREATE TABLE uploads (
  id           TEXT PRIMARY KEY,          -- upl_...
  user_id      TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  filename     TEXT NOT NULL,
  size_bytes   INTEGER NOT NULL,
  mime         TEXT NOT NULL,
  sha256       TEXT NOT NULL,
  format       TEXT NOT NULL,
  metadata     TEXT NOT NULL,             -- JSON
  r2_key       TEXT NOT NULL,
  r2_upload_id TEXT NOT NULL,
  part_size    INTEGER NOT NULL,
  part_count   INTEGER NOT NULL,
  status       TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','completed','aborted')),
  mode         TEXT NOT NULL CHECK (mode IN ('presigned','binding')),
  track_id     TEXT,
  created_at   TEXT NOT NULL,
  expires_at   TEXT NOT NULL
);
CREATE INDEX idx_uploads_user_sha ON uploads(user_id, sha256, status);

CREATE TABLE upload_parts (
  upload_id   TEXT NOT NULL REFERENCES uploads(id) ON DELETE CASCADE,
  part_number INTEGER NOT NULL,
  etag        TEXT NOT NULL,
  size_bytes  INTEGER NOT NULL,
  PRIMARY KEY (upload_id, part_number)
);

-- Append-only change log driving incremental device sync.
CREATE TABLE changes (
  seq        INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id    TEXT NOT NULL,
  entity     TEXT NOT NULL CHECK (entity IN ('track','playlist')),
  entity_id  TEXT NOT NULL,
  op         TEXT NOT NULL CHECK (op IN ('upsert','delete')),
  created_at TEXT NOT NULL
);
CREATE INDEX idx_changes_user_seq ON changes(user_id, seq);

CREATE TABLE device_commands (
  id          TEXT PRIMARY KEY,           -- cmd_...
  device_id   TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
  user_id     TEXT NOT NULL,
  type        TEXT NOT NULL,
  payload     TEXT NOT NULL DEFAULT '{}',
  status      TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','delivered','done','failed','expired')),
  error       TEXT,
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);
CREATE INDEX idx_commands_device_status ON device_commands(device_id, status, created_at);

CREATE TABLE sync_reports (
  id          TEXT PRIMARY KEY,
  device_id   TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
  started_at  TEXT NOT NULL,
  finished_at TEXT NOT NULL,
  result      TEXT NOT NULL CHECK (result IN ('ok','partial','failed')),
  downloaded  INTEGER NOT NULL DEFAULT 0,
  deleted     INTEGER NOT NULL DEFAULT 0,
  bytes       INTEGER NOT NULL DEFAULT 0,
  errors      TEXT NOT NULL DEFAULT '[]',
  cursor      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX idx_sync_reports_device ON sync_reports(device_id, finished_at);

CREATE TABLE play_history (
  id                 INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id            TEXT NOT NULL,
  device_id          TEXT,
  track_id           TEXT NOT NULL,
  played_at          TEXT NOT NULL,
  duration_played_ms INTEGER,
  UNIQUE (device_id, track_id, played_at)
);
CREATE INDEX idx_play_history_user ON play_history(user_id, played_at);

CREATE TABLE rate_limits (
  key          TEXT NOT NULL,             -- e.g. "login:<ip>"
  window_start INTEGER NOT NULL,          -- unix minute
  count        INTEGER NOT NULL,
  PRIMARY KEY (key, window_start)
);

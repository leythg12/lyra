-- LYRA OS local SQLite schema, version 1. Applied by lyra.db.migrate().
-- Booleans are INTEGER 0/1; timestamps ISO-8601 UTC TEXT.

CREATE TABLE IF NOT EXISTS tracks (
  id            TEXT PRIMARY KEY,          -- cloud: trk_...; local: loc_<sha256[:20]>
  source        TEXT NOT NULL CHECK (source IN ('cloud','local')),
  sha256        TEXT,                      -- NULL only for local files not yet hashed
  rel_path      TEXT,                      -- relative to <root>/music, e.g. cloud/ab/ab12...flac; NULL until downloaded
  size_bytes    INTEGER,
  format        TEXT,
  title         TEXT NOT NULL,
  artist        TEXT NOT NULL DEFAULT 'Unknown Artist',
  album         TEXT NOT NULL DEFAULT 'Unknown Album',
  album_artist  TEXT,
  track_number  INTEGER,
  disc_number   INTEGER,
  year          INTEGER,
  genre         TEXT,
  duration_ms   INTEGER,
  artwork_sha256 TEXT,                     -- file at artwork/<sha256>.<ext>
  artwork_path  TEXT,                      -- relative to <root>
  available     INTEGER NOT NULL DEFAULT 0, -- 1 = file present and verified
  missing       INTEGER NOT NULL DEFAULT 0, -- file expected but not found at startup scan
  corrupt       INTEGER NOT NULL DEFAULT 0, -- hash mismatch or MPD decode error
  cloud_deleted INTEGER NOT NULL DEFAULT 0, -- deleted in cloud but kept (deletion_policy=keep)
  cloud_updated_at TEXT,
  added_at      TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tracks_artist ON tracks(artist);
CREATE INDEX IF NOT EXISTS idx_tracks_album ON tracks(album);
CREATE INDEX IF NOT EXISTS idx_tracks_sha ON tracks(sha256);

CREATE TABLE IF NOT EXISTS playlists (
  id            TEXT PRIMARY KEY,          -- cloud: pl_...; local: lpl_<random>
  source        TEXT NOT NULL CHECK (source IN ('cloud','local')),
  name          TEXT NOT NULL,
  description   TEXT NOT NULL DEFAULT '',
  artwork_sha256 TEXT,
  artwork_path  TEXT,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS playlist_tracks (
  playlist_id TEXT NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
  position    INTEGER NOT NULL,            -- 0-based, identical to cloud order
  track_id    TEXT NOT NULL,               -- may reference a track not yet downloaded
  PRIMARY KEY (playlist_id, position)
);

CREATE TABLE IF NOT EXISTS play_history (
  id                 INTEGER PRIMARY KEY AUTOINCREMENT,
  track_id           TEXT NOT NULL,
  played_at          TEXT NOT NULL,
  duration_played_ms INTEGER NOT NULL DEFAULT 0,
  context            TEXT,
  reported           INTEGER NOT NULL DEFAULT 0  -- 1 once sent to cloud in a heartbeat
);
CREATE INDEX IF NOT EXISTS idx_history_played ON play_history(played_at);
CREATE INDEX IF NOT EXISTS idx_history_reported ON play_history(reported);

CREATE TABLE IF NOT EXISTS favorites (
  track_id TEXT PRIMARY KEY,
  added_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (        -- JSON values; see lyra.config.DEFAULT_SETTINGS
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_state (      -- cursor, last_sync_at, last_result, claimed, ...
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS download_queue (
  item_id       TEXT PRIMARY KEY,          -- "audio:<track_id>" | "art:<sha256>"
  kind          TEXT NOT NULL CHECK (kind IN ('audio','track_art','playlist_art')),
  ref_id        TEXT NOT NULL,             -- track id or playlist id
  sha256        TEXT,
  size_bytes    INTEGER,
  attempts      INTEGER NOT NULL DEFAULT 0,
  next_attempt_at TEXT NOT NULL,
  last_error    TEXT,
  created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bt_devices (
  address           TEXT PRIMARY KEY,      -- AA:BB:CC:DD:EE:FF (the *speaker's* address, not ours)
  name              TEXT NOT NULL,
  paired            INTEGER NOT NULL DEFAULT 0,
  trusted           INTEGER NOT NULL DEFAULT 0,
  last_connected_at TEXT,
  preferred         INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS schema_version (
  version INTEGER NOT NULL
);

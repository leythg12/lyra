# LYRA Web

LYRA Web is a React 18 + Vite 8 + TypeScript SPA. The Worker serves it as static assets with an
SPA fallback, so it shares an origin with `/api/v1` and auth is a first-party cookie.

## Structure
```
web/
├── index.html, vite.config.ts (alias @lyra/api-types → ../shared/api-types/src, @ → src,
│                               dev proxy /api → 127.0.0.1:8787, vitest config)
├── public/favicon.svg
└── src/
    ├── main.tsx, App.tsx       routes (pages are lazy-loaded except Login and Dashboard)
    ├── api/
    │   ├── client.ts           fetch wrapper: credentials same-origin, X-Lyra-Client: web on non-GET,
    │   │                       error JSON → ApiError{status,code,message,retryAfter}, 401 → handler
    │   ├── endpoints.ts        typed functions for every user endpoint in docs/API.md
    │   ├── query.ts            small SWR cache: useQuery (interval refetch only while visible),
    │   │                       useMutation, invalidate(prefix), setQueryData
    │   └── hooks.ts            query keys and hooks (useDevices, usePlaylists, useTrack, …)
    ├── auth/AuthContext.tsx    session bootstrap (/auth/me), login/signup/logout, RequireAuth, safe ?next=
    ├── components/
    │   ├── ui/                 design system (see docs/DESIGN_SYSTEM.md)
    │   ├── layout/             AppShell (sidebar, tab bar, offline banner, ⌘K), Dock, SearchPalette,
    │   │                       PreviewPlayer (in-browser <audio> preview via /tracks/:id/stream)
    │   ├── music.tsx           FormatBadge, PreviewButton, DeviceNowPlaying, DeviceTitle…
    │   ├── TrackTable.tsx      track rows (select, preview, actions menu)
    │   ├── TrackDialogs.tsx    metadata and artwork editor, add-to-playlist
    │   ├── PlaylistDialogs.tsx create/edit (incl. smart rules), import
    │   └── SmartRuleEditor.tsx
    ├── lib/                    pure logic: claimCode, reorder, smartRules, format, live (position), misc
    ├── upload/                 framework-free upload engine (see below)
    ├── pages/                  Auth, Dashboard, Library, Duplicates, Upload, Playlists, PlaylistDetail,
    │                           Devices, ClaimDevice, DeviceDetail, Settings, NotFound
    ├── styles/                 tokens.css, global.css, components.css, layout.css, pages.css
    └── test/                   setup.ts, utils.tsx (fetch route mock, fixtures, renderApp)
```

## Routes
`/login`, `/signup`, `/` (dashboard), `/library` (`?view=tracks|albums|artists&q=&artist=&album=&format=&sort=&order=`),
`/library/duplicates`, `/upload`, `/playlists`, `/playlists/:id`, `/devices`,
`/devices/claim?code=XXXX-XXXX` (the Pi's QR code deep link), `/devices/:id`, `/settings`.

## Upload engine (`src/upload/`)
`UploadEngine` gets its dependencies injected: `api`, `transport` (XHR, which reports upload
progress), `store` (IndexedDB), `hasher` (hash-wasm streaming SHA-256 in 4 MiB chunks) and
`extractMetadata` (music-metadata `parseBlob` + `selectCover`). Flow per file:
validate → hash and read tags in parallel → `POST /uploads`. A duplicate stops here as "Already
in library". Otherwise the engine merges the server's `uploaded_parts` with the parts recorded in
IndexedDB for the same upload id (re-recording those) and then uploads the remaining 8 MiB parts
with 3 concurrent PUTs. URLs are requested in shared batches of up to 100. Each part is recorded
with `POST /uploads/:id/parts/:n` and persisted. Then `complete`, then
`PUT /tracks/:id/artwork` with the embedded cover (non-fatal).
- **ETag:** presigned mode reads the `ETag` header. Binding mode reads `{etag}` JSON. Either mode
  falls back to the other source. Quotes and the `W/` prefix are stripped.
- **Retry:** network errors, 403 (expired URL; a fresh URL is fetched), 408, 429 and 5xx are
  retried with exponential backoff and jitter, 4 retries by default. Other 4xx errors fail the file.
- **Pause** aborts in-flight XHRs. **Resume** re-runs the file without re-hashing and the server
  returns the pending upload. **Cancel** sends `DELETE /uploads/:id` and clears the IndexedDB
  record. **Resume after reload:** re-add the same file. The sha256 key finds the pending upload
  and the engine skips the parts that are already done.
- `src/upload/singleton.ts` holds one engine per tab, so uploads keep running while you navigate.
  A `beforeunload` prompt appears while uploads are active.

## Develop
```bash
# terminal 1 — API (see cloud/worker): wrangler dev on http://127.0.0.1:8787
npm --prefix cloud/worker run dev
# terminal 2 — web, http://localhost:5173 (proxies /api → 8787)
cd web && npm run dev
```
The dev proxy keeps everything on one origin, so the `lyra_session` cookie works. In local dev
the Worker runs in **binding mode**: part URLs point back to `/api/v1/uploads/:id/parts/:n/data`,
which goes through the proxy too. Note: the cookie has the `Secure` flag. Chromium and Firefox accept it on
`http://localhost` (Safari may not), so open `localhost`, not `127.0.0.1`.

## Test and build
```bash
cd web
npm test            # vitest + jsdom + Testing Library (src/**/*.test.ts[x])
npm run typecheck   # tsc --noEmit
npm run build       # tsc --noEmit && vite build → web/dist (served by the Worker)
```
Test suites:
- `api/client.test.ts`: CSRF header, credentials, error mapping, Retry-After, network errors, 401 handler.
- `upload/engine.test.ts`: 8 MiB part splitting, 3× concurrency, duplicate short-circuit,
  resume from server parts and from IndexedDB, retry/backoff, non-retryable errors, pause/resume,
  cancel, validation, artwork, progress aggregation, presigned and binding ETag, SHA-256.
- `lib/lib.test.ts`: claim-code formatting, playlist reorder and optimistic rollback, smart rule
  serialization, playback extrapolation, safe redirects.
- `pages/pages.test.tsx`: login/next redirect, signup_disabled, dashboard, library pagination,
  search and bulk delete, playlist detail (dnd handles, optimistic PUT, rollback, smart),
  device detail (offline-disabled controls, commands), claim deep link.

Bundle: route-level code splitting. music-metadata and hash-wasm load only on `/upload`, and
dnd-kit only on playlist detail. The initial JS is about 76 KB gzipped (see the build output).

## Notes
- The theme is dark-only (`color-scheme: dark`).
- Remote control is disabled when the device is offline (`status` comes from the server: last
  heartbeat < 45 s). The mini player extrapolates the position from `last_seen_at`.
- The dashboard, device list and mini player refresh every 10 s, and device detail and command
  history every 5 s, but only while the tab is visible.
- Settings → Storage shows bytes per format from `/library/stats.format_bytes` (falls back to
  track-count shares on an older API). Device list and detail show a "Running hot" badge at
  `cpu_temp_c ≥ 75` and "Throttled" when the device reports `system.throttled: true`
  (`src/lib/misc.ts systemWarnings`).

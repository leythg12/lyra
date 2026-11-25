# Deploying LYRA Cloud to Cloudflare (music.leyth.dev)

One Worker (`lyra`) serves the LYRA Web SPA via Workers Static Assets and the `/api/v1` API.
Data lives in D1 (`lyra-db`) and R2 (`lyra-music`). Design notes: [`docs/CLOUD.md`](../../docs/CLOUD.md).

All commands are run from `cloud/worker` unless stated otherwise (Windows PowerShell or bash).

## 0. Prerequisites
- A Cloudflare account. The zone `leyth.dev` must be active on the same account, because the
  custom domain needs it.
- R2 enabled on the account: Dashboard → R2 → "Purchase R2". The free tier needs a payment method.
- Node.js ≥ 20.
- Dependencies installed:
  ```sh
  cd cloud/worker && npm ci
  ```
- Recommended: the Workers Paid plan ($5/month). See "CPU" in docs/CLOUD.md. PBKDF2 with
  100 000 iterations on login and signup can exceed the free plan's 10 ms CPU budget.

## 1. Log in
```sh
npx wrangler login
npx wrangler whoami        # note the Account ID
```

## 2. Create the D1 database and put its id into wrangler.toml
`cloud/worker/wrangler.toml` holds your account's values and is **git-ignored**; the committed
template is `wrangler.example.toml` (`npm run dev` / `npm run deploy` copy it once if
`wrangler.toml` is missing, and never overwrite it). Keep `r2-cors.json` and screenshots of
credentials out of git too (both are in `.gitignore`).
```sh
cd cloud/worker
cp -n wrangler.example.toml wrangler.toml
npx wrangler d1 create lyra-db
```
Copy the printed `database_id` into `cloud/worker/wrangler.toml`. It replaces the placeholder
`00000000-0000-0000-0000-000000000000` under `[[d1_databases]]`.

## 3. Apply the migrations
```sh
npx wrangler d1 migrations apply lyra-db --remote
```
This applies `cloud/migrations/0001_init.sql` and `0002_worker_support.sql`, and records them in
`d1_migrations`. Re-running only applies new files. For local dev, use `--local`.

## 4. Create the R2 bucket
```sh
npx wrangler r2 bucket create lyra-music
```

## 5. Presigned upload mode (recommended for production)
Without S3 credentials, the Worker runs in **binding mode**: each 8 MiB part is streamed through
the Worker, which costs Worker requests and bandwidth. With credentials, browsers PUT parts
directly to R2.

### 5a. CORS on the bucket
Save this as `r2-cors.json`:
```json
{
  "rules": [
    {
      "allowed": {
        "origins": ["https://music.leyth.dev"],
        "methods": ["PUT", "GET", "HEAD"],
        "headers": ["content-type", "content-length"]
      },
      "exposeHeaders": ["ETag"],
      "maxAgeSeconds": 3600
    }
  ]
}
```
Apply and check it:
```sh
npx wrangler r2 bucket cors set lyra-music --file r2-cors.json
npx wrangler r2 bucket cors list lyra-music
```
`ETag` **must** be exposed, because the browser reads it from each part response. If you prefer
the dashboard: R2 → lyra-music → Settings → CORS Policy, and paste the equivalent S3-style JSON:
`[{"AllowedOrigins":["https://music.leyth.dev"],"AllowedMethods":["PUT","GET","HEAD"],"AllowedHeaders":["content-type","content-length"],"ExposeHeaders":["ETag"],"MaxAgeSeconds":3600}]`.

### 5b. R2 API token scoped to the bucket
1. In the Dashboard, open R2 → **Manage R2 API Tokens** → **Create API token**.
2. Permissions: **Object Read & Write**.
3. Specify bucket: **Apply to specific buckets only** → `lyra-music`.
4. TTL: as you prefer. Rotate the token if it ever leaks.
5. Copy the **Access Key ID** and **Secret Access Key**. They are shown only once.

### 5c. Secrets
```sh
npx wrangler secret put R2_ACCOUNT_ID          # your Cloudflare Account ID (step 1)
npx wrangler secret put R2_ACCESS_KEY_ID
npx wrangler secret put R2_SECRET_ACCESS_KEY
# optional: fixed HMAC key for binding-mode part URLs (otherwise generated once and kept in D1)
npx wrangler secret put UPLOAD_TOKEN_SECRET
```
Presigned mode turns on only when all three `R2_*` secrets are set. An upload keeps the mode it
was created with. Check `R2_BUCKET_NAME` in `[vars]`: it must equal the bucket name.

## 6. Configure vars (wrangler.toml `[vars]`)
| Var | Default | Notes |
|---|---|---|
| `ALLOW_SIGNUP` | `"false"` | The first account can always be created and becomes owner. Set `"true"` temporarily to invite others. |
| `MAX_UPLOAD_BYTES` | `"1073741824"` | 1 GiB |
| `PUBLIC_URL` | `"https://music.leyth.dev"` | Used for `claim_url` (QR codes on the Pi). |
| `R2_BUCKET_NAME` | `"lyra-music"` | Used for presigned URLs. |

## 7. Build the web app
From the repository root:
```sh
npm --prefix web ci
npm --prefix web run build      # produces web/dist (served by the Worker)
```

## 8. Custom domain
In `cloud/worker/wrangler.toml`, uncomment:
```toml
routes = [
  { pattern = "music.leyth.dev", custom_domain = true }
]
```
Wrangler creates the DNS record and certificate on deploy. No DNS record for `music` may exist
beforehand; delete a conflicting one first. Alternatively, use Dashboard → Workers & Pages →
lyra → Settings → Domains & Routes → Add → Custom domain.

## 9. Deploy
```sh
cd cloud/worker
npx wrangler deploy --dry-run --outdir dist   # optional: check the bundle (~190 KiB, ~48 KiB gzip)
npx wrangler deploy
```
or from the root: `npm run deploy` (builds web, then deploys the Worker).
The cron trigger `*/15 * * * *` is registered automatically.

## 10. Verify
```sh
curl -i https://music.leyth.dev/api/v1/auth/me        # 401 JSON with security headers
npx wrangler tail                                     # live logs
```
Then:
1. Open https://music.leyth.dev and create the first (owner) account.
2. Upload a file. In presigned mode, the part PUTs go to `*.r2.cloudflarestorage.com`.
3. Claim a Pi with the code shown on `http://lyra.local`.

## Local development
```sh
cd cloud/worker
cp .dev.vars.example .dev.vars           # ALLOW_SIGNUP=true, binding mode
npx wrangler d1 migrations apply lyra-db --local
npm --prefix ../../web run build         # or run the Vite dev server with a proxy to :8787
npx wrangler dev                         # http://127.0.0.1:8787
npm test                                 # vitest + Workers runtime (local D1/R2)
npm run typecheck
```

## Updating
- Schema change: add `cloud/migrations/000N_*.sql`. Never edit applied files. Then run
  `npx wrangler d1 migrations apply lyra-db --remote` **before** `wrangler deploy`.
- Rollback the code: `npx wrangler rollback`. D1 has Time Travel:
  `npx wrangler d1 time-travel restore lyra-db --timestamp=<ISO>`.

## Troubleshooting
| Symptom | Cause / fix |
|---|---|
| Upload fails in the browser with a CORS error on `r2.cloudflarestorage.com` | Bucket CORS is missing, or the origin does not match (step 5a). |
| `complete` returns 409 "Storage rejected the multipart upload" | ETag was not exposed (empty etags), or a part was re-uploaded after its etag was recorded. Restart the upload. |
| Every request returns 1102 / "Worker exceeded CPU" on login | You are on the free plan with PBKDF2 at 100k iterations. Use Workers Paid. |
| Pi stays "unclaimed" | The code expired (30 min) or was mistyped. The Pi renews it on its next heartbeat, so check the screen again. |
| `assets.directory does not exist` on deploy | Build the web app first (step 7). |

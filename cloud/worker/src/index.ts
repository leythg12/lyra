import { Hono } from "hono";
import { runCleanup } from "./cron";
import type { AppEnv, Env } from "./env";
import { requireCsrfHeader, requireUser } from "./lib/auth";
import { ApiError, errorResponse, SECURITY_HEADERS } from "./lib/http";
import { admin } from "./routes/admin";
import { auth } from "./routes/auth";
import { device } from "./routes/device";
import { devices } from "./routes/devices";
import { library } from "./routes/library";
import { playlists } from "./routes/playlists";
import { tracks } from "./routes/tracks";
import { uploadData, uploads } from "./routes/uploads";
import { videos } from "./routes/videos";

// NOTE: the entry module must only export handlers: workerd treats every named export as an
// entrypoint and refuses to start ("Incorrect type for map entry") on plain values.
const API_PREFIX = "/api/v1";
const PART_DATA_RE = /^\/api\/v1\/uploads\/[^/]+\/parts\/\d+\/data$/;

const app = new Hono<AppEnv>();

// Security headers on every API response (JSON responses also get Cache-Control: no-store).
app.use("/api/*", async (c, next) => {
  await next();
  try {
    for (const [k, v] of Object.entries(SECURITY_HEADERS)) if (!c.res.headers.has(k)) c.res.headers.set(k, v);
    if (!c.res.headers.has("Cache-Control")) c.res.headers.set("Cache-Control", "no-store");
  } catch {
    // immutable headers (should not happen for API responses) — leave as is
  }
});

// Authentication policy per route family.
app.use(`${API_PREFIX}/*`, async (c, next) => {
  const path = c.req.path;
  if (path.startsWith(`${API_PREFIX}/device/`)) return next(); // bearer auth inside the device router
  if (path.startsWith(`${API_PREFIX}/admin/`)) return next(); // release admin token inside the admin router
  if (c.req.method === "PUT" && PART_DATA_RE.test(path)) return next(); // HMAC token in URL
  return requireCsrfHeader(c, async () => {
    if (path.startsWith(`${API_PREFIX}/auth/`)) await next(); // public endpoints + per-route requireUser
    else await requireUser(c, next);
  });
});

const api = new Hono<AppEnv>();
api.route("/auth", auth);
api.route("/library", library);
api.route("/tracks", tracks);
api.route("/uploads", uploadData);
api.route("/uploads", uploads);
api.route("/playlists", playlists);
api.route("/devices", devices);
api.route("/device", device);
api.route("/videos", videos);
api.route("/admin", admin);
app.route(API_PREFIX, api);

app.all("/api/*", () => {
  throw new ApiError("not_found", "No such API endpoint");
});

// Non-API paths normally never reach the Worker (assets.run_worker_first = ["/api/*"]); fall back anyway.
app.all("*", async (c) => {
  if (c.env.ASSETS) return c.env.ASSETS.fetch(c.req.raw);
  return new Response("Not found", { status: 404 });
});

app.onError((err) => {
  if (err instanceof ApiError) return errorResponse(err);
  console.error("unhandled error", err);
  return errorResponse(new ApiError("internal", "Internal server error"));
});



export default {
  fetch: app.fetch,
  async scheduled(_controller: ScheduledController, env: Env, ctx: ExecutionContext): Promise<void> {
    ctx.waitUntil(
      runCleanup(env).then(
        (s) => console.log("cleanup", JSON.stringify(s)),
        (e) => console.error("cleanup failed", e),
      ),
    );
  },
} satisfies ExportedHandler<Env>;

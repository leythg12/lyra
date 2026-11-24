import { Hono } from "hono";
import type { AppEnv } from "../env";
import { authRateLimit, clearSessionCookie, createSession, readCookie, requireUser, SESSION_COOKIE } from "../lib/auth";
import { DUMMY_PASSWORD_HASH, hashPassword, newId, sha256Hex, verifyPassword } from "../lib/crypto";
import { ApiError, json, noContent, readJson } from "../lib/http";
import { LIMITS, rateLimit } from "../lib/ratelimit";
import type { UserRow } from "../lib/rows";
import { userOut } from "../lib/serialize";
import { nowIso } from "../lib/time";
import { EMAIL_RE, fail, optString, reqString } from "../lib/validate";

export const auth = new Hono<AppEnv>();

function validEmail(v: unknown): string {
  const email = reqString(v, "email", { min: 3, max: 254 }).toLowerCase();
  if (!EMAIL_RE.test(email)) fail("email is invalid");
  return email;
}

function validPassword(v: unknown, name: string): string {
  const p = reqString(v, name, { min: 10, max: 1024, trim: false });
  return p;
}

auth.post("/signup", async (c) => {
  await authRateLimit(c, "auth");
  const body = await readJson(c);
  const email = validEmail(body.email);
  const password = validPassword(body.password, "password");
  const name = reqString(body.name, "name", { min: 1, max: 80 });
  const allow = c.env.ALLOW_SIGNUP === "true" ? 1 : 0;

  const existing = await c.env.DB.prepare("SELECT id FROM users WHERE email = ?1").bind(email).first();
  if (existing) {
    // Policy first: do not reveal registered emails when signup is closed.
    if (!allow) throw new ApiError("signup_disabled", "Sign-up is disabled on this LYRA instance");
    throw new ApiError("conflict", "An account with this email already exists");
  }
  const hash = await hashPassword(password);
  const id = newId("usr");
  const now = nowIso();
  // Single conditional INSERT: the first user is always allowed and becomes owner; later users only
  // when ALLOW_SIGNUP=true. Race-safe because the condition is evaluated inside the statement.
  let res: D1Result;
  try {
    res = await c.env.DB
      .prepare(
        `INSERT INTO users (id, email, name, password_hash, is_owner, created_at, updated_at)
         SELECT ?1, ?2, ?3, ?4, CASE WHEN EXISTS (SELECT 1 FROM users) THEN 0 ELSE 1 END, ?5, ?5
         WHERE ?6 = 1 OR NOT EXISTS (SELECT 1 FROM users)`,
      )
      .bind(id, email, name, hash, now, allow)
      .run();
  } catch (e) {
    if (String(e).includes("UNIQUE")) throw new ApiError("conflict", "An account with this email already exists");
    throw e;
  }
  if (!res.meta.changes) throw new ApiError("signup_disabled", "Sign-up is disabled on this LYRA instance");
  const user = await c.env.DB.prepare("SELECT * FROM users WHERE id = ?1").bind(id).first<UserRow>();
  const cookie = await createSession(c.env.DB, id, c.req.header("user-agent") ?? null);
  return json({ user: userOut(user!) }, 201, { "Set-Cookie": cookie });
});

auth.post("/login", async (c) => {
  await authRateLimit(c, "auth");
  const body = await readJson(c);
  const email = typeof body.email === "string" ? body.email.trim().toLowerCase() : "";
  const password = typeof body.password === "string" ? body.password : "";
  if (!email || !password || password.length > 1024) throw new ApiError("unauthorized", "Invalid email or password");
  // Per-account limit on top of the per-IP one: a distributed (many-IP) guessing attack against a
  // single account is capped too. Keyed by a hash so raw emails are not stored in rate_limits.
  if (email.length <= 254) await rateLimit(c.env.DB, `login:${(await sha256Hex(email)).slice(0, 32)}`, LIMITS.login);
  const user = await c.env.DB.prepare("SELECT * FROM users WHERE email = ?1").bind(email).first<UserRow>();
  // Always run PBKDF2 so unknown emails take the same time as wrong passwords.
  const ok = await verifyPassword(password, user?.password_hash ?? DUMMY_PASSWORD_HASH);
  if (!user || !ok) throw new ApiError("unauthorized", "Invalid email or password");
  const cookie = await createSession(c.env.DB, user.id, c.req.header("user-agent") ?? null);
  return json({ user: userOut(user) }, 200, { "Set-Cookie": cookie });
});

auth.post("/logout", async (c) => {
  const token = readCookie(c.req.header("cookie"), SESSION_COOKIE);
  if (token && token.length <= 200) {
    await c.env.DB.prepare("DELETE FROM sessions WHERE token_hash = ?1").bind(await sha256Hex(token)).run();
  }
  return noContent({ "Set-Cookie": clearSessionCookie() });
});

auth.get("/me", requireUser, (c) => json({ user: userOut(c.get("user")) }));

auth.patch("/me", requireUser, async (c) => {
  const body = await readJson(c);
  const user = c.get("user");
  const name = optString(body.name, "name", { min: 1, max: 80 });
  if (name !== undefined && name !== user.name) {
    const now = nowIso();
    await c.env.DB.prepare("UPDATE users SET name = ?2, updated_at = ?3 WHERE id = ?1").bind(user.id, name, now).run();
    user.name = name;
    user.updated_at = now;
  }
  return json({ user: userOut(user) });
});

auth.post("/password", requireUser, async (c) => {
  const body = await readJson(c);
  const user = c.get("user");
  const current = typeof body.current_password === "string" ? body.current_password : "";
  const next = validPassword(body.new_password, "new_password");
  if (!(await verifyPassword(current, user.password_hash))) throw new ApiError("unauthorized", "Current password is incorrect");
  const hash = await hashPassword(next);
  const now = nowIso();
  await c.env.DB.batch([
    c.env.DB.prepare("UPDATE users SET password_hash = ?2, updated_at = ?3 WHERE id = ?1").bind(user.id, hash, now),
    c.env.DB.prepare("DELETE FROM sessions WHERE user_id = ?1 AND id != ?2").bind(user.id, c.get("session").id),
  ]);
  return noContent();
});

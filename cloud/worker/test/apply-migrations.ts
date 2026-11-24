import { applyD1Migrations } from "cloudflare:test";
import { env } from "cloudflare:workers";

// Applies cloud/migrations/*.sql to the test D1 database (idempotent: tracked in d1_migrations).
await applyD1Migrations(env.DB, env.TEST_MIGRATIONS);

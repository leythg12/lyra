// Create cloud/worker/wrangler.toml from wrangler.example.toml if it does not exist yet.
// wrangler.toml holds account-specific values (D1 database_id, routes) and is git-ignored;
// it is never overwritten here.
import { copyFileSync, existsSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const dir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const target = path.join(dir, "wrangler.toml");
if (!existsSync(target)) {
  copyFileSync(path.join(dir, "wrangler.example.toml"), target);
  console.log("created cloud/worker/wrangler.toml from wrangler.example.toml - put your D1 database_id in it");
}

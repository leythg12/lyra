import { existsSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { cloudflareTest, readD1Migrations } from "@cloudflare/vitest-plugin";
import { defineConfig } from "vitest/config";

const here = path.dirname(fileURLToPath(import.meta.url));

export default defineConfig(async () => {
  const migrations = await readD1Migrations(path.join(here, "../migrations"));
  return {
    resolve: {
      alias: { "@lyra/api-types": path.join(here, "../../shared/api-types/src/index.ts") },
    },
    plugins: [
      cloudflareTest({
        // wrangler.toml is git-ignored (account values); tests run from the committed example.
        wrangler: { configPath: existsSync(path.join(here, "wrangler.toml")) ? "./wrangler.toml" : "./wrangler.example.toml" },
        miniflare: {
          bindings: { TEST_MIGRATIONS: migrations },
        },
      }),
    ],
    test: {
      setupFiles: ["./test/apply-migrations.ts"],
      testTimeout: 60_000,
      hookTimeout: 60_000,
    },
  };
});

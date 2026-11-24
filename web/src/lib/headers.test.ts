import { describe, expect, it } from "vitest";
import text from "../../public/_headers?raw";

// SEC-06: the SPA is served by Workers Static Assets with security headers from public/_headers.
describe("static asset security headers", () => {
  const csp = /Content-Security-Policy:\s*(.+)/.exec(text)?.[1] ?? "";

  it("applies to every path", () => {
    expect(text).toMatch(/^\/\*$/m);
  });

  it("has a CSP without unsafe script sources", () => {
    expect(csp).toContain("default-src 'self'");
    expect(csp).toContain("frame-ancestors 'none'");
    expect(csp).toContain("object-src 'none'");
    expect(csp).toContain("base-uri 'none'");
    const script = /script-src ([^;]+)/.exec(csp)?.[1] ?? "";
    expect(script).not.toContain("'unsafe-inline'");
    expect(script).not.toMatch(/'unsafe-eval'/);
  });

  it("sets HSTS, nosniff, referrer policy", () => {
    expect(text).toContain("Strict-Transport-Security: max-age=");
    expect(text).toContain("X-Content-Type-Options: nosniff");
    expect(text).toContain("Referrer-Policy: no-referrer");
  });
});

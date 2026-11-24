import { describe, expect, it } from "vitest";
import * as entry from "../src/index";

// workerd treats every named export of the entry module as an entrypoint; a plain value
// (e.g. a string constant) makes `wrangler dev` / deploy fail with
// "Incorrect type for map entry '<name>'". Found by the e2e run (tests/e2e/run_e2e.py).
describe("worker entry module", () => {
  it("exports only the default handler", () => {
    expect(Object.keys(entry)).toEqual(["default"]);
    expect(typeof entry.default.fetch).toBe("function");
    expect(typeof entry.default.scheduled).toBe("function");
  });
});

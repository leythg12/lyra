import { describe, expect, it, vi } from "vitest";
import { formatClaimCode, isCompleteClaimCode, normalizeClaimCode } from "./claimCode";
import { arrayMove, entryIds, insertTracks, moveEntry, optimisticReorder, removeEntries, toEntries } from "./reorder";
import { changeField, draftFromRules, emptyDraft, newRule, serializeDraft, validateDraft, describeRules } from "./smartRules";
import { formatBytes, formatDuration } from "./format";
import { livePosition } from "./live";
import { safeNext } from "@/auth/AuthContext";

describe("claim code formatting", () => {
  it("auto-formats as XXXX-XXXX", () => {
    expect(formatClaimCode("abcd")).toBe("ABCD");
    expect(formatClaimCode("abcde")).toBe("ABCD-E");
    expect(formatClaimCode("abcd1234")).toBe("ABCD-1234");
    expect(formatClaimCode("ABCD-1234-EXTRA")).toBe("ABCD-1234");
  });
  it("is forgiving with Crockford look-alikes and separators", () => {
    expect(normalizeClaimCode("ab cd-o1il")).toBe("ABCD0111");
    expect(normalizeClaimCode("uuu#$%ab")).toBe("AB"); // U and symbols are ignored
    expect(formatClaimCode("ABCD-")).toBe("ABCD");
  });
  it("detects complete codes", () => {
    expect(isCompleteClaimCode("ABCD-123")).toBe(false);
    expect(isCompleteClaimCode("abcd-1234")).toBe(true);
  });
});

describe("playlist reorder logic", () => {
  it("arrayMove moves items and ignores invalid indices", () => {
    expect(arrayMove([1, 2, 3, 4], 0, 2)).toEqual([2, 3, 1, 4]);
    expect(arrayMove([1, 2, 3, 4], 3, 0)).toEqual([4, 1, 2, 3]);
    expect(arrayMove([1, 2], 5, 0)).toEqual([1, 2]);
  });
  it("handles repeated tracks via unique entry keys", () => {
    const e = toEntries(["a", "b", "a", "c"]);
    expect(new Set(e.map((x) => x.key)).size).toBe(4);
    const moved = moveEntry(e, e[2].key, e[0].key); // second "a" to the top
    expect(entryIds(moved)).toEqual(["a", "a", "b", "c"]);
    expect(moved[0].key).toBe(e[2].key);
    expect(entryIds(removeEntries(e, [e[0].key]))).toEqual(["b", "a", "c"]);
    expect(entryIds(insertTracks(e, ["z"], 1))).toEqual(["a", "z", "b", "a", "c"]);
    expect(moveEntry(e, "nope", e[0].key)).toBe(e);
  });
  it("optimistic update rolls back on error", async () => {
    const set = vi.fn();
    const onError = vi.fn();
    const ok = await optimisticReorder([1, 2], [2, 1], set, async () => { throw new Error("boom"); }, onError);
    expect(ok).toBe(false);
    expect(set.mock.calls).toEqual([[[2, 1]], [[1, 2]]]);
    expect(onError).toHaveBeenCalled();
    const set2 = vi.fn();
    expect(await optimisticReorder([1], [1, 2], set2, async () => {})).toBe(true);
    expect(set2).toHaveBeenCalledTimes(1);
  });
});

describe("smart rule editor serialization", () => {
  it("serializes drafts: years become numbers, values trimmed, empty limit → null", () => {
    const d = emptyDraft();
    d.match = "any";
    d.rules = [{ ...newRule("artist"), value: "  Daft Punk " }, { ...newRule("year"), op: "gte", value: "1997" }, newRule("format")];
    d.sort = "random";
    expect(serializeDraft(d)).toEqual({
      match: "any",
      rules: [{ field: "artist", op: "contains", value: "Daft Punk" }, { field: "year", op: "gte", value: 1997 }, { field: "format", op: "eq", value: "flac" }],
      sort: "random",
      limit: null,
    });
    d.limit = "50";
    expect(serializeDraft(d).limit).toBe(50);
  });
  it("validates values and limit", () => {
    const d = emptyDraft();
    expect(validateDraft(d).ok).toBe(false); // empty value
    d.rules[0].value = "x";
    expect(validateDraft(d).ok).toBe(true);
    d.rules.push({ ...newRule("year"), value: "199x" });
    expect(Object.values(validateDraft(d).errors)).toContain("Year must be a number");
    d.rules.pop();
    d.limit = "0";
    expect(validateDraft(d).limitError).toBeTruthy();
    expect(() => serializeDraft(d)).toThrow();
  });
  it("round-trips API rules through the draft", () => {
    const rules = { match: "all" as const, rules: [{ field: "genre" as const, op: "eq" as const, value: "Jazz" }, { field: "year" as const, op: "lte" as const, value: 1970 }], sort: "album" as const, limit: 25 };
    expect(serializeDraft(draftFromRules(rules))).toEqual(rules);
    expect(describeRules(rules)).toBe("Genre is “Jazz” and Year is at most “1970”");
  });
  it("changing field coerces the operator and value", () => {
    const r = { ...newRule("artist"), value: "abc" };
    expect(changeField(r, "year").op).toBe("eq");
    expect(changeField(r, "format")).toMatchObject({ op: "eq", value: "flac" });
    expect(changeField(changeField(r, "format"), "title").value).toBe("");
  });
});

describe("misc helpers", () => {
  it("formats", () => {
    expect(formatBytes(1536)).toBe("1.5 KB");
    expect(formatBytes(8 * 1024 * 1024)).toBe("8.0 MB");
    expect(formatDuration(185000)).toBe("3:05");
    expect(formatDuration(3725000)).toBe("1:02:05");
  });
  it("extrapolates playback position from the heartbeat", () => {
    const pb = { state: "playing" as const, track_id: "t", position_ms: 10_000, duration_ms: 20_000, volume: 1, shuffle: false, repeat: "off" as const, context: null };
    const seen = "2026-11-24T10:00:00.000Z";
    expect(livePosition(pb, seen, Date.parse(seen) + 5000)).toBe(15_000);
    expect(livePosition(pb, seen, Date.parse(seen) + 50_000)).toBe(20_000);
    expect(livePosition({ ...pb, state: "paused" }, seen, Date.parse(seen) + 5000)).toBe(10_000);
  });
  it("only allows relative ?next redirects", () => {
    expect(safeNext("/library?q=a")).toBe("/library?q=a");
    expect(safeNext("//evil.com")).toBe("/");
    expect(safeNext("https://evil.com")).toBe("/");
    expect(safeNext(null)).toBe("/");
  });
  it("SEC-10: rejects ?next values browsers would normalize off-site", () => {
    expect(safeNext("/\t/evil.com")).toBe("/");
    expect(safeNext("/\n/evil.com")).toBe("/");
    expect(safeNext("/x\\..\\\\evil.com")).toBe("/");
    expect(safeNext("javascript:alert(1)")).toBe("/");
    expect(safeNext("/devices/claim?code=ABCD-1234")).toBe("/devices/claim?code=ABCD-1234");
  });
});

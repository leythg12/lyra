// Minimal SemVer 2.0 parsing/comparison (no deps). Release versions are strict MAJOR.MINOR.PATCH;
// a device's `current` may carry a pre-release/build suffix (e.g. a dev build "0.4.0-dev+abc").

export interface SemVer { major: number; minor: number; patch: number; pre: string[] }

const STRICT_RE = /^(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})$/;
const LOOSE_RE = /^v?(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})(?:-([0-9A-Za-z.-]{1,64}))?(?:\+[0-9A-Za-z.-]{1,64})?$/;

/** Strict MAJOR.MINOR.PATCH (what release.sh publishes). */
export function parseStrict(v: string): SemVer | null {
  const m = STRICT_RE.exec(v);
  return m ? { major: +m[1], minor: +m[2], patch: +m[3], pre: [] } : null;
}

/** MAJOR.MINOR.PATCH with optional leading "v", pre-release and build metadata. */
export function parseLoose(v: string): SemVer | null {
  const m = LOOSE_RE.exec(v.trim());
  if (!m) return null;
  return { major: +m[1], minor: +m[2], patch: +m[3], pre: m[4] ? m[4].split(".") : [] };
}

function cmpIdent(a: string, b: string): number {
  const na = /^\d+$/.test(a), nb = /^\d+$/.test(b);
  if (na && nb) return Math.sign(Number(a) - Number(b));
  if (na) return -1; // numeric identifiers sort before alphanumeric ones
  if (nb) return 1;
  return a < b ? -1 : a > b ? 1 : 0;
}

/** -1 / 0 / 1 per SemVer 2.0 precedence (build metadata ignored). */
export function compare(a: SemVer, b: SemVer): number {
  for (const k of ["major", "minor", "patch"] as const) if (a[k] !== b[k]) return a[k] < b[k] ? -1 : 1;
  if (!a.pre.length || !b.pre.length) return a.pre.length === b.pre.length ? 0 : a.pre.length ? -1 : 1;
  for (let i = 0; i < Math.max(a.pre.length, b.pre.length); i++) {
    if (a.pre[i] === undefined) return -1;
    if (b.pre[i] === undefined) return 1;
    const c = cmpIdent(a.pre[i], b.pre[i]);
    if (c) return c;
  }
  return 0;
}

export function compareStrings(a: string, b: string): number {
  const pa = parseLoose(a), pb = parseLoose(b);
  if (!pa || !pb) throw new Error(`invalid version: ${!pa ? a : b}`);
  return compare(pa, pb);
}

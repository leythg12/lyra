/**
 * Claim codes are 8 Crockford base32 characters, displayed as XXXX-XXXX.
 * Crockford alphabet: 0-9 A-Z without I, L, O, U. When typing we are forgiving:
 * lower case is upper-cased, O → 0, I/L → 1, separators/spaces are dropped, and
 * anything outside the alphabet (incl. U) is ignored.
 */
export const CLAIM_CODE_LENGTH = 8;
const ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";

/** Normalise any user input to the bare code (no dash), max 8 chars. */
export function normalizeClaimCode(input: string): string {
  let out = "";
  for (const raw of input.toUpperCase()) {
    let c = raw;
    if (c === "O") c = "0";
    else if (c === "I" || c === "L") c = "1";
    if (ALPHABET.includes(c)) out += c;
    if (out.length === CLAIM_CODE_LENGTH) break;
  }
  return out;
}

/** Display form, used as the controlled input value: "ABCD-EF12" (dash appears after 4 chars). */
export function formatClaimCode(input: string): string {
  const n = normalizeClaimCode(input);
  return n.length > 4 ? `${n.slice(0, 4)}-${n.slice(4)}` : n;
}

export function isCompleteClaimCode(input: string): boolean {
  return normalizeClaimCode(input).length === CLAIM_CODE_LENGTH;
}

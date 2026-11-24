/** Deterministic string hash (FNV-1a 32-bit). */
export function hashString(s: string): number {
  let h = 0x811c9dc5;
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 0x01000193);
  }
  return h >>> 0;
}

/** Two-tone gradient derived from a seed — used as artwork placeholder. */
export function gradientFor(seed: string): string {
  const h = hashString(seed || "lyra");
  const hue1 = h % 360;
  const hue2 = (hue1 + 40 + ((h >> 9) % 80)) % 360;
  const angle = (h >> 3) % 360;
  return `linear-gradient(${angle}deg, hsl(${hue1} 55% 32%), hsl(${hue2} 60% 18%))`;
}

export function initials(s: string): string {
  const words = s.trim().split(/\s+/).filter(Boolean);
  if (words.length === 0) return "♪";
  return (words[0][0] + (words[1]?.[0] ?? "")).toUpperCase();
}

/** Trigger a browser download of a same-origin URL (export endpoints set Content-Disposition). */
export function downloadUrl(url: string, filename?: string) {
  const a = document.createElement("a");
  a.href = url;
  if (filename) a.download = filename;
  a.rel = "noopener";
  document.body.appendChild(a);
  a.click();
  a.remove();
}

export function cx(...parts: (string | false | null | undefined)[]): string {
  return parts.filter(Boolean).join(" ");
}

export const IMAGE_MIMES = ["image/jpeg", "image/png", "image/webp"] as const;
export type ImageMime = (typeof IMAGE_MIMES)[number];
export const MAX_ARTWORK_BYTES = 5 * 1024 * 1024;

export function asImageMime(type: string): ImageMime | null {
  const t = type.toLowerCase() === "image/jpg" ? "image/jpeg" : type.toLowerCase();
  return (IMAGE_MIMES as readonly string[]).includes(t) ? (t as ImageMime) : null;
}

export function isMac(): boolean {
  return typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
}

/** SoC temperature (°C) at which device views show a "running hot" warning (Pi 4 soft-throttles at 80 °C). */
export const HOT_TEMP_C = 75;

/** Health warnings derived from a device's reported `system` block (temperature, firmware throttling). */
export function systemWarnings(system: { cpu_temp_c: number | null; throttled?: boolean | null } | null | undefined): ("hot" | "throttled")[] {
  if (!system) return [];
  const out: ("hot" | "throttled")[] = [];
  if (system.cpu_temp_c != null && system.cpu_temp_c >= HOT_TEMP_C) out.push("hot");
  if (system.throttled === true) out.push("throttled");
  return out;
}

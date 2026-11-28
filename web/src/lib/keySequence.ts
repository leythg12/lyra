import { useEffect, useRef } from "react";

/** True when the key event belongs to a text field (Backspace must keep its normal meaning there). */
export function isEditableTarget(t: EventTarget | null): boolean {
  const el = t as HTMLElement | null;
  if (!el || typeof el.tagName !== "string") return false;
  if (el.isContentEditable) return true;
  return ["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName);
}

export interface RepeatKeyOptions {
  key?: string;
  count?: number;
  windowMs?: number;
  now?: () => number;
}

/**
 * Detects `count` presses of `key` within `windowMs` while no text field is focused.
 * Only those presses are `preventDefault`ed (so Backspace can never trigger browser "back");
 * inside inputs, textareas, selects and contenteditable the key behaves normally and is ignored.
 * Any other key, auto-repeat, or a modifier resets the sequence.
 */
export function createRepeatKeyDetector(onTrigger: () => void, o: RepeatKeyOptions = {}) {
  const key = o.key ?? "Backspace";
  const count = o.count ?? 5;
  const windowMs = o.windowMs ?? 3000;
  const now = o.now ?? (() => Date.now());
  let presses: number[] = [];
  return (e: KeyboardEvent) => {
    if (e.key !== key) { if (!["Shift", "Control", "Alt", "Meta"].includes(e.key)) presses = []; return; }
    if (e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) { presses = []; return; }
    const target = (e.target as Node | null) ?? null;
    const active = typeof document !== "undefined" ? document.activeElement : null;
    if (isEditableTarget(target) || isEditableTarget(active)) { presses = []; return; }
    e.preventDefault();
    if (e.repeat) return; // holding the key does not count
    const t = now();
    presses = presses.filter((p) => t - p <= windowMs);
    presses.push(t);
    if (presses.length >= count) {
      presses = [];
      onTrigger();
    }
  };
}

/** Global (window) listener for the repeat-key gesture. */
export function useRepeatKey(onTrigger: () => void, o: RepeatKeyOptions = {}): void {
  const cb = useRef(onTrigger);
  cb.current = onTrigger;
  const { key, count, windowMs, now } = o;
  useEffect(() => {
    const handler = createRepeatKeyDetector(() => cb.current(), { key, count, windowMs, now });
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [key, count, windowMs, now]);
}

/**
 * Playlist ordering helpers. A playlist's `track_ids` may contain the same track more than once,
 * so drag-and-drop needs stable, unique keys per *entry*, not per track.
 */
export interface PlaylistEntry {
  key: string;
  trackId: string;
}

let seq = 0;
export function toEntries(trackIds: string[]): PlaylistEntry[] {
  return trackIds.map((trackId) => ({ key: `e${++seq}`, trackId }));
}

export function entryIds(entries: PlaylistEntry[]): string[] {
  return entries.map((e) => e.trackId);
}

export function arrayMove<T>(arr: readonly T[], from: number, to: number): T[] {
  const out = arr.slice();
  if (from < 0 || from >= out.length || to < 0 || to >= out.length || from === to) return out;
  const [item] = out.splice(from, 1);
  out.splice(to, 0, item);
  return out;
}

/** Move the entry with key `activeKey` to the position of `overKey` (dnd-kit semantics). */
export function moveEntry(entries: PlaylistEntry[], activeKey: string, overKey: string): PlaylistEntry[] {
  const from = entries.findIndex((e) => e.key === activeKey);
  const to = entries.findIndex((e) => e.key === overKey);
  if (from === -1 || to === -1) return entries;
  return arrayMove(entries, from, to);
}

export function removeEntries(entries: PlaylistEntry[], keys: Iterable<string>): PlaylistEntry[] {
  const set = new Set(keys);
  return entries.filter((e) => !set.has(e.key));
}

export function insertTracks(entries: PlaylistEntry[], trackIds: string[], position = entries.length): PlaylistEntry[] {
  const out = entries.slice();
  out.splice(Math.max(0, Math.min(position, out.length)), 0, ...toEntries(trackIds));
  return out;
}

/**
 * Optimistic update with rollback: applies `next` immediately via `set`, persists with `save`,
 * and restores `prev` if saving fails. Resolves to true on success.
 */
export async function optimisticReorder<T>(
  prev: T,
  next: T,
  set: (v: T) => void,
  save: (v: T) => Promise<unknown>,
  onError?: (e: unknown) => void,
): Promise<boolean> {
  set(next);
  try {
    await save(next);
    return true;
  } catch (e) {
    set(prev);
    onError?.(e);
    return false;
  }
}

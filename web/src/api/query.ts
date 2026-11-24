import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";

/**
 * A deliberately tiny query cache (stale-while-revalidate) — enough for LYRA's needs without
 * pulling react-query. Keys are strings; `invalidate(prefix)` refetches every active query whose
 * key starts with the prefix.
 */
interface Entry<T = unknown> {
  data: T | undefined;
  error: unknown;
  status: "idle" | "loading" | "success" | "error";
  fetching: boolean;
  updatedAt: number;
  promise: Promise<T> | null;
  fetcher: (() => Promise<T>) | null;
  listeners: Set<() => void>;
}

const cache = new Map<string, Entry>();

function getEntry<T>(key: string): Entry<T> {
  let e = cache.get(key) as Entry<T> | undefined;
  if (!e) {
    e = { data: undefined, error: null, status: "idle", fetching: false, updatedAt: 0, promise: null, fetcher: null, listeners: new Set() };
    cache.set(key, e as Entry);
  }
  return e;
}

function notify(e: Entry) {
  e.listeners.forEach((l) => l());
}

const snapshots = new WeakMap<Entry, { v: number; snap: QuerySnapshot<unknown> }>();
let version = 0;
const versions = new WeakMap<Entry, number>();

function bump(e: Entry) {
  versions.set(e, ++version);
  notify(e);
}

export interface QuerySnapshot<T> {
  data: T | undefined;
  error: unknown;
  status: Entry["status"];
  fetching: boolean;
  updatedAt: number;
}

function snapshot<T>(e: Entry<T>): QuerySnapshot<T> {
  const v = versions.get(e as Entry) ?? 0;
  const cached = snapshots.get(e as Entry);
  if (cached && cached.v === v) return cached.snap as QuerySnapshot<T>;
  const snap: QuerySnapshot<T> = { data: e.data, error: e.error, status: e.status, fetching: e.fetching, updatedAt: e.updatedAt };
  snapshots.set(e as Entry, { v, snap: snap as QuerySnapshot<unknown> });
  return snap;
}

export function fetchQuery<T>(key: string, fetcher: () => Promise<T>): Promise<T> {
  const e = getEntry<T>(key);
  e.fetcher = fetcher;
  if (e.promise) return e.promise;
  e.fetching = true;
  if (e.data === undefined) e.status = "loading";
  bump(e as Entry);
  const p = fetcher().then(
    (data) => {
      if (e.promise !== p) return data;
      e.data = data; e.error = null; e.status = "success"; e.updatedAt = Date.now();
      e.fetching = false; e.promise = null; bump(e as Entry);
      return data;
    },
    (err) => {
      if (e.promise !== p) throw err;
      e.error = err; e.status = e.data === undefined ? "error" : "success"; e.fetching = false; e.promise = null;
      bump(e as Entry);
      throw err;
    },
  );
  e.promise = p;
  return p;
}

export function getQueryData<T>(key: string): T | undefined {
  return cache.get(key)?.data as T | undefined;
}

export function setQueryData<T>(key: string, updater: T | ((prev: T | undefined) => T | undefined)) {
  const e = getEntry<T>(key);
  const next = typeof updater === "function" ? (updater as (p: T | undefined) => T | undefined)(e.data) : updater;
  e.data = next;
  if (next !== undefined) { e.status = "success"; e.error = null; e.updatedAt = Date.now(); }
  bump(e as Entry);
}

/** Refetch all queries whose key starts with any of the prefixes (only ones that have a fetcher). */
export function invalidate(...prefixes: string[]) {
  for (const [key, e] of cache) {
    if (!prefixes.some((p) => key === p || key.startsWith(p))) continue;
    e.updatedAt = 0;
    if (e.fetcher && e.listeners.size > 0) {
      e.promise = null;
      fetchQuery(key, e.fetcher).catch(() => {});
    }
  }
}

export function clearQueryCache() {
  cache.clear();
}

export interface UseQueryOptions {
  enabled?: boolean;
  /** Refetch interval in ms, only while the document is visible. */
  refetchInterval?: number;
  /** Data younger than this is not refetched on mount (ms). Default 5 s. */
  staleTime?: number;
}

export interface UseQueryResult<T> extends QuerySnapshot<T> {
  isLoading: boolean;
  refetch: () => Promise<T | undefined>;
}

const noopSubscribe = () => () => {};
const idleSnap: QuerySnapshot<never> = { data: undefined, error: null, status: "idle", fetching: false, updatedAt: 0 };

export function useQuery<T>(key: string | null, fetcher: () => Promise<T>, opts: UseQueryOptions = {}): UseQueryResult<T> {
  const { enabled = true, refetchInterval, staleTime = 5000 } = opts;
  const active = enabled && key !== null;
  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;

  const subscribe = useCallback(
    (cb: () => void) => {
      if (!active || key === null) return noopSubscribe();
      const e = getEntry<T>(key);
      e.listeners.add(cb);
      return () => { e.listeners.delete(cb); };
    },
    [key, active],
  );
  const snap = useSyncExternalStore(subscribe, () => (active && key !== null ? snapshot(getEntry<T>(key)) : (idleSnap as QuerySnapshot<T>)));

  const run = useCallback(() => {
    if (!active || key === null) return Promise.resolve(undefined);
    const e = getEntry<T>(key);
    e.promise = null;
    return fetchQuery(key, () => fetcherRef.current()).catch(() => undefined);
  }, [key, active]);

  useEffect(() => {
    if (!active || key === null) return;
    const e = getEntry<T>(key);
    e.fetcher = () => fetcherRef.current();
    if (e.status === "idle" || e.status === "error" || Date.now() - e.updatedAt > staleTime) {
      fetchQuery(key, () => fetcherRef.current()).catch(() => {});
    }
  }, [key, active, staleTime]);

  useEffect(() => {
    if (!active || !refetchInterval || key === null) return;
    const tick = () => {
      if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
      fetchQuery(key, () => fetcherRef.current()).catch(() => {});
    };
    const id = setInterval(tick, refetchInterval);
    const onVis = () => { if (document.visibilityState === "visible") tick(); };
    document.addEventListener("visibilitychange", onVis);
    return () => { clearInterval(id); document.removeEventListener("visibilitychange", onVis); };
  }, [key, active, refetchInterval]);

  return {
    ...snap,
    isLoading: active && snap.data === undefined && (snap.status === "loading" || snap.status === "idle"),
    refetch: run,
  };
}

export interface UseMutationResult<A extends unknown[], R> {
  mutate: (...args: A) => Promise<R>;
  pending: boolean;
  error: unknown;
  reset: () => void;
}

export function useMutation<A extends unknown[], R>(fn: (...args: A) => Promise<R>): UseMutationResult<A, R> {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const fnRef = useRef(fn);
  fnRef.current = fn;
  const mounted = useRef(true);
  useEffect(() => () => { mounted.current = false; }, []);
  const mutate = useCallback(async (...args: A) => {
    setPending(true); setError(null);
    try {
      return await fnRef.current(...args);
    } catch (e) {
      if (mounted.current) setError(e);
      throw e;
    } finally {
      if (mounted.current) setPending(false);
    }
  }, []);
  return { mutate, pending, error, reset: () => setError(null) };
}

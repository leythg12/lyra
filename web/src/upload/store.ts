import type { PersistedUpload, UploadStore } from "./types";

const DB_NAME = "lyra-uploads";
const STORE = "uploads";

export function createMemoryStore(initial: PersistedUpload[] = []): UploadStore & { data: Map<string, PersistedUpload> } {
  const data = new Map(initial.map((r) => [r.sha256, r]));
  return {
    data,
    async get(sha) { const r = data.get(sha); return r ? structuredCloneSafe(r) : undefined; },
    async put(rec) { data.set(rec.sha256, structuredCloneSafe(rec)); },
    async delete(sha) { data.delete(sha); },
    async list() { return [...data.values()].map(structuredCloneSafe); },
  };
}

function structuredCloneSafe<T>(v: T): T {
  return JSON.parse(JSON.stringify(v)) as T;
}

function req<T>(r: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    r.onsuccess = () => resolve(r.result);
    r.onerror = () => reject(r.error);
  });
}

/** IndexedDB-backed resume store (keyPath = sha256). Falls back to memory if IDB is unavailable. Other media use their own `dbName`. */
export function createIdbStore(dbName = DB_NAME): UploadStore {
  if (typeof indexedDB === "undefined") return createMemoryStore();
  let dbp: Promise<IDBDatabase> | null = null;
  const open = () => {
    dbp ??= new Promise<IDBDatabase>((resolve, reject) => {
      const r = indexedDB.open(dbName, 1);
      r.onupgradeneeded = () => {
        if (!r.result.objectStoreNames.contains(STORE)) r.result.createObjectStore(STORE, { keyPath: "sha256" });
      };
      r.onsuccess = () => resolve(r.result);
      r.onerror = () => reject(r.error);
    }).catch((e) => { dbp = null; throw e; });
    return dbp;
  };
  const tx = async (mode: IDBTransactionMode) => (await open()).transaction(STORE, mode).objectStore(STORE);
  const fallback = createMemoryStore();
  return {
    async get(sha) {
      try { return (await req((await tx("readonly")).get(sha))) as PersistedUpload | undefined; }
      catch { return fallback.get(sha); }
    },
    async put(rec) {
      try { await req((await tx("readwrite")).put(rec)); } catch { await fallback.put(rec); }
    },
    async delete(sha) {
      try { await req((await tx("readwrite")).delete(sha)); } catch { await fallback.delete(sha); }
    },
    async list() {
      try { return (await req((await tx("readonly")).getAll())) as PersistedUpload[]; }
      catch { return fallback.list(); }
    },
  };
}

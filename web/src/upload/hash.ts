import { createSHA256 } from "hash-wasm";
import type { Hasher } from "./types";

export const HASH_CHUNK_BYTES = 4 * 1024 * 1024;

export function readBlob(blob: Blob): Promise<ArrayBuffer> {
  if (typeof blob.arrayBuffer === "function") return blob.arrayBuffer();
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(r.result as ArrayBuffer);
    r.onerror = () => reject(r.error ?? new Error("Failed to read file"));
    r.readAsArrayBuffer(blob);
  });
}

/** Streaming SHA-256: reads the file in 4 MiB chunks so memory stays flat for 1 GiB files. */
export const sha256File: Hasher = async (file, onProgress, signal) => {
  const hasher = await createSHA256();
  hasher.init();
  let offset = 0;
  while (offset < file.size) {
    if (signal.aborted) throw Object.assign(new Error("aborted"), { name: "AbortError" });
    const end = Math.min(file.size, offset + HASH_CHUNK_BYTES);
    const buf = await readBlob(file.slice(offset, end));
    hasher.update(new Uint8Array(buf));
    offset = end;
    onProgress(offset);
  }
  return hasher.digest("hex");
};

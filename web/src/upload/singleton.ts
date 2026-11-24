import { tracksApi, uploadsApi } from "@/api/endpoints";
import { invalidate } from "@/api/query";
import { UploadEngine } from "./engine";
import { sha256File } from "./hash";
import { extractMetadata } from "./metadata";
import { createIdbStore } from "./store";
import { createXhrTransport } from "./transport";

let engine: UploadEngine | null = null;

/** One engine per tab: uploads keep running while the user navigates elsewhere in the SPA. */
export function getUploadEngine(): UploadEngine {
  if (engine) return engine;
  engine = new UploadEngine({
    api: {
      create: uploadsApi.create,
      parts: uploadsApi.parts,
      recordPart: uploadsApi.recordPart,
      complete: uploadsApi.complete,
      abort: uploadsApi.abort,
      putArtwork: tracksApi.putArtwork,
    },
    transport: createXhrTransport(),
    store: createIdbStore(),
    hasher: sha256File,
    extractMetadata,
    createObjectURL: (b) => (typeof URL.createObjectURL === "function" ? URL.createObjectURL(b) : null),
  });
  let doneCount = 0;
  engine.subscribe(() => {
    const n = engine!.getSnapshot().filter((i) => i.status === "done").length;
    if (n !== doneCount) { doneCount = n; invalidate("library:", "tracks:", "playlist"); }
  });
  if (typeof window !== "undefined") {
    window.addEventListener("beforeunload", (e) => {
      if (engine!.getSnapshot().some((i) => ["hashing", "preparing", "uploading", "completing"].includes(i.status))) {
        e.preventDefault();
        e.returnValue = "";
      }
    });
  }
  return engine;
}

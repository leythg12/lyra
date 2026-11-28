import type { Video } from "@lyra/api-types";
import { UploadEngine } from "@/upload/engine";
import { sha256File } from "@/upload/hash";
import { createIdbStore } from "@/upload/store";
import { createXhrTransport } from "@/upload/transport";
import { DEFAULT_VIDEO_MAX_BYTES, validateVideoFile, videoMime, videoUploadApi } from "./api";

let engine: UploadEngine<Video> | null = null;

/**
 * Same resumable multipart engine as music uploads, configured for videos: own resume store (so
 * the music Upload page never lists video files), no metadata/artwork extraction, video checks.
 */
export function getVideoUploadEngine(): UploadEngine<Video> {
  if (engine) return engine;
  engine = new UploadEngine<Video>({
    api: videoUploadApi,
    transport: createXhrTransport(),
    store: createIdbStore("lyra-uploads-v"),
    hasher: sha256File,
    maxFileBytes: DEFAULT_VIDEO_MAX_BYTES,
    validate: validateVideoFile,
    mime: videoMime,
  });
  return engine;
}

/** Test hook. */
export function resetVideoUploadEngine(): void {
  engine = null;
}

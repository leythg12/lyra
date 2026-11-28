import type {
  CreateUploadRequest, PartUrl, Track, TrackMetadata, Upload, UploadPartRecord,
} from "@lyra/api-types";

/** Create/resume answer; `track` is the already-stored item (a Track for music, a Video for videos). */
export type CreateResult<R> = { duplicate: true; track: R } | { duplicate: false; upload: Upload };

/**
 * The subset of the cloud API the engine needs (injected so the engine is unit-testable).
 * Generic over the stored item `R`: music uploads produce a Track, video uploads a Video.
 */
export interface UploadApi<R = Track> {
  create(req: CreateUploadRequest): Promise<CreateResult<R>>;
  parts(uploadId: string, partNumbers: number[]): Promise<PartUrl[]>;
  recordPart(uploadId: string, partNumber: number, etag: string, sizeBytes: number): Promise<void>;
  complete(uploadId: string): Promise<R>;
  abort(uploadId: string): Promise<void>;
  /** Music only (embedded cover art); omit for other media. */
  putArtwork?(trackId: string, blob: Blob, mime: "image/jpeg" | "image/png" | "image/webp"): Promise<unknown>;
}

export interface PartPutRequest {
  url: string;
  method: "PUT";
  headers: Record<string, string>;
  body: Blob;
  mode: Upload["mode"];
  signal: AbortSignal;
  onProgress: (loadedBytes: number) => void;
}

/** Sends one part's bytes; resolves with the (unquoted) ETag. */
export interface PartTransport {
  put(req: PartPutRequest): Promise<string>;
}

export interface PersistedUpload {
  sha256: string;
  uploadId: string;
  filename: string;
  size: number;
  partSize: number;
  parts: UploadPartRecord[];
  updatedAt: number;
}

/** Resume state, keyed by sha256 (IndexedDB in the browser, memory in tests). */
export interface UploadStore {
  get(sha256: string): Promise<PersistedUpload | undefined>;
  put(rec: PersistedUpload): Promise<void>;
  delete(sha256: string): Promise<void>;
  list(): Promise<PersistedUpload[]>;
}

export type Hasher = (file: Blob, onProgress: (hashedBytes: number) => void, signal: AbortSignal) => Promise<string>;

export interface ExtractedMetadata {
  metadata: TrackMetadata;
  cover: { data: Blob; mime: string } | null;
}
export type MetadataExtractor = (file: File) => Promise<ExtractedMetadata>;

export type ItemStatus =
  | "invalid" | "queued" | "hashing" | "preparing" | "uploading" | "completing" | "artwork"
  | "paused" | "done" | "duplicate" | "error" | "canceled";

export const ACTIVE_STATUSES: ItemStatus[] = ["hashing", "preparing", "uploading", "completing", "artwork"];
export const TERMINAL_STATUSES: ItemStatus[] = ["invalid", "done", "duplicate", "canceled"];

export interface UploadItem<R = Track> {
  id: string;
  file: File;
  name: string;
  size: number;
  status: ItemStatus;
  error: string | null;
  warning: string | null;
  sha256: string | null;
  hashedBytes: number;
  uploadedBytes: number;
  partCount: number;
  partsDone: number;
  /** bytes/second over a sliding window */
  speed: number;
  /** seconds remaining, null when unknown */
  eta: number | null;
  metadata: TrackMetadata | null;
  coverUrl: string | null;
  uploadId: string | null;
  resumed: boolean;
  track: R | null;
  attempts: number;
}

export class TransportError extends Error {
  readonly status: number;
  constructor(status: number, message: string) {
    super(message);
    this.name = "TransportError";
    this.status = status;
  }
}

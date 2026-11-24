import type {
  AlbumSummary, ArtistSummary, ClaimDeviceRequest, Command, CommandPayloads, CommandType,
  CreatePlaylistRequest, CreateUploadRequest, CreateUploadResponse, Device, DeviceDetailResponse,
  DuplicateGroup, ImportPlaylistRequest, LibraryStats, LoginRequest, Paginated, PartUrl, Playlist,
  PlaylistFromRequest, PlaylistSummary, RecentActivity, SignupRequest, SmartRules, Track,
  TrackListQuery, TrackUpdate, Upload, User, DeletionPolicy,
} from "@lyra/api-types";
import { API_BASE, http } from "./client";

type ImageMime = "image/jpeg" | "image/png" | "image/webp";

export const authApi = {
  me: () => http.get<{ user: User }>("/auth/me", { skipAuthRedirect: true }).then((r) => r.user),
  login: (body: LoginRequest) => http.post<{ user: User }>("/auth/login", body, { skipAuthRedirect: true }).then((r) => r.user),
  signup: (body: SignupRequest) => http.post<{ user: User }>("/auth/signup", body, { skipAuthRedirect: true }).then((r) => r.user),
  logout: () => http.post<void>("/auth/logout", undefined, { skipAuthRedirect: true }),
  updateMe: (body: { name?: string }) => http.patch<{ user: User }>("/auth/me", body).then((r) => r.user),
  changePassword: (current_password: string, new_password: string) =>
    http.post<void>("/auth/password", { current_password, new_password }),
};

export const libraryApi = {
  stats: () => http.get<LibraryStats>("/library/stats"),
  artists: () => http.get<{ items: ArtistSummary[] }>("/library/artists").then((r) => r.items),
  albums: (artist?: string) => http.get<{ items: AlbumSummary[] }>("/library/albums", { query: { artist } }).then((r) => r.items),
  duplicates: () => http.get<{ groups: DuplicateGroup[] }>("/library/duplicates").then((r) => r.groups),
  recent: () => http.get<RecentActivity>("/library/recent"),
};

export const tracksApi = {
  list: (q: TrackListQuery) => http.get<Paginated<Track>>("/tracks", { query: { ...q } }),
  get: (id: string) => http.get<{ track: Track }>(`/tracks/${enc(id)}`).then((r) => r.track),
  update: (id: string, body: TrackUpdate) => http.patch<{ track: Track }>(`/tracks/${enc(id)}`, body).then((r) => r.track),
  remove: (id: string) => http.del(`/tracks/${enc(id)}`),
  streamUrl: (id: string) => `${API_BASE}/tracks/${enc(id)}/stream`,
  putArtwork: (id: string, blob: Blob, mime: ImageMime) =>
    http.put<{ track: Track }>(`/tracks/${enc(id)}/artwork`, undefined, { rawBody: blob, headers: { "Content-Type": mime } }).then((r) => r.track),
  deleteArtwork: (id: string) => http.del<{ track: Track }>(`/tracks/${enc(id)}/artwork`).then((r) => r?.track),
};

export const uploadsApi = {
  create: (body: CreateUploadRequest) => http.post<CreateUploadResponse>("/uploads", body),
  get: (id: string) => http.get<{ upload: Upload }>(`/uploads/${enc(id)}`).then((r) => r.upload),
  parts: (id: string, part_numbers: number[]) =>
    http.post<{ parts: PartUrl[] }>(`/uploads/${enc(id)}/parts`, { part_numbers }).then((r) => r.parts),
  recordPart: (id: string, n: number, etag: string, size_bytes: number) =>
    http.post<void>(`/uploads/${enc(id)}/parts/${n}`, { etag, size_bytes }),
  complete: (id: string) => http.post<{ track: Track }>(`/uploads/${enc(id)}/complete`).then((r) => r.track),
  abort: (id: string) => http.del(`/uploads/${enc(id)}`),
};

export const playlistsApi = {
  list: () => http.get<{ items: PlaylistSummary[] }>("/playlists").then((r) => r.items),
  get: (id: string) => http.get<{ playlist: Playlist }>(`/playlists/${enc(id)}`).then((r) => r.playlist),
  create: (body: CreatePlaylistRequest) => http.post<{ playlist: Playlist }>("/playlists", body).then((r) => r.playlist),
  update: (id: string, body: { name?: string; description?: string; smart_rules?: SmartRules | null }) =>
    http.patch<{ playlist: Playlist }>(`/playlists/${enc(id)}`, body).then((r) => r.playlist),
  setTracks: (id: string, track_ids: string[]) =>
    http.put<{ playlist: Playlist }>(`/playlists/${enc(id)}/tracks`, { track_ids }).then((r) => r.playlist),
  addTracks: (id: string, track_ids: string[], position?: number) =>
    http.post<{ playlist: Playlist }>(`/playlists/${enc(id)}/tracks`, { track_ids, position }).then((r) => r.playlist),
  remove: (id: string) => http.del(`/playlists/${enc(id)}`),
  duplicate: (id: string, name?: string) =>
    http.post<{ playlist: Playlist }>(`/playlists/${enc(id)}/duplicate`, name ? { name } : {}).then((r) => r.playlist),
  putArtwork: (id: string, blob: Blob, mime: ImageMime) =>
    http.put<unknown>(`/playlists/${enc(id)}/artwork`, undefined, { rawBody: blob, headers: { "Content-Type": mime } }),
  deleteArtwork: (id: string) => http.del<unknown>(`/playlists/${enc(id)}/artwork`),
  from: (body: PlaylistFromRequest) => http.post<{ playlist: Playlist }>("/playlists/from", body).then((r) => r.playlist),
  refresh: (id: string) => http.post<{ playlist: Playlist }>(`/playlists/${enc(id)}/refresh`).then((r) => r.playlist),
  exportUrl: (id: string, format: "m3u8" | "json") => `${API_BASE}/playlists/${enc(id)}/export?format=${format}`,
  import: (body: ImportPlaylistRequest) =>
    http.post<{ playlist: Playlist; unmatched: string[] }>("/playlists/import", body),
};

export const devicesApi = {
  list: () => http.get<{ items: Device[] }>("/devices").then((r) => r.items),
  get: (id: string) => http.get<DeviceDetailResponse>(`/devices/${enc(id)}`),
  claim: (body: ClaimDeviceRequest) => http.post<{ device: Device }>("/devices/claim", body).then((r) => r.device),
  update: (id: string, body: { name?: string; deletion_policy?: DeletionPolicy }) =>
    http.patch<{ device: Device }>(`/devices/${enc(id)}`, body).then((r) => r.device),
  remove: (id: string) => http.del(`/devices/${enc(id)}`),
  command: <T extends CommandType>(id: string, type: T, payload: CommandPayloads[T]) =>
    http.post<{ command: Command }>(`/devices/${enc(id)}/commands`, { type, payload }).then((r) => r.command),
  commands: (id: string) => http.get<{ items: Command[] }>(`/devices/${enc(id)}/commands`).then((r) => r.items),
};

function enc(s: string) {
  return encodeURIComponent(s);
}

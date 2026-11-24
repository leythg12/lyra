import type { Device, PlaylistSummary, Track } from "@lyra/api-types";
import { devicesApi, libraryApi, playlistsApi, tracksApi } from "./endpoints";
import { getQueryData, setQueryData, useQuery, type UseQueryOptions } from "./query";

/** Query keys — prefixes are used for invalidation. */
export const keys = {
  stats: "library:stats",
  recent: "library:recent",
  artists: "library:artists",
  albums: (artist?: string) => `library:albums:${artist ?? ""}`,
  duplicates: "library:duplicates",
  tracks: (q: string) => `tracks:list:${q}`,
  track: (id: string) => `track:${id}`,
  playlists: "playlists:list",
  playlist: (id: string) => `playlist:${id}`,
  devices: "devices:list",
  device: (id: string) => `device:${id}`,
  commands: (id: string) => `device-commands:${id}`,
};

export const useStats = (o?: UseQueryOptions) => useQuery(keys.stats, libraryApi.stats, o);
export const useRecent = (o?: UseQueryOptions) => useQuery(keys.recent, libraryApi.recent, o);
export const useArtists = () => useQuery(keys.artists, libraryApi.artists, { staleTime: 30000 });
export const useAlbums = (artist?: string) => useQuery(keys.albums(artist), () => libraryApi.albums(artist), { staleTime: 30000 });
export const usePlaylists = () => useQuery<PlaylistSummary[]>(keys.playlists, playlistsApi.list, { staleTime: 15000 });
export const usePlaylist = (id: string) => useQuery(keys.playlist(id), () => playlistsApi.get(id));
export const useDevices = (o?: UseQueryOptions) => useQuery<Device[]>(keys.devices, devicesApi.list, { refetchInterval: 10000, ...o });
export const useDevice = (id: string) => useQuery(keys.device(id), () => devicesApi.get(id), { refetchInterval: 5000, staleTime: 2000 });
export const useCommands = (id: string, enabled = true) =>
  useQuery(keys.commands(id), () => devicesApi.commands(id), { refetchInterval: 5000, staleTime: 2000, enabled });

/** Single track, seeded from any list that already contains it. */
export function useTrack(id: string | null | undefined) {
  return useQuery<Track>(id ? keys.track(id) : null, () => tracksApi.get(id!), { staleTime: 60000 });
}

export function primeTracks(tracks: Track[]) {
  for (const t of tracks) if (!getQueryData(keys.track(t.id))) setQueryData(keys.track(t.id), t);
}

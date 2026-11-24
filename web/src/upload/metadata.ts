import { parseBlob, selectCover } from "music-metadata";
import type { ExtractedMetadata, MetadataExtractor } from "./types";
import { fallbackMetadata } from "./validate";

/** Reads tags + embedded cover in the browser (music-metadata only reads the parts it needs). */
export const extractMetadata: MetadataExtractor = async (file: File): Promise<ExtractedMetadata> => {
  const fb = fallbackMetadata(file.name);
  const mm = await parseBlob(file, { duration: true, skipCovers: false });
  const c = mm.common;
  const pic = selectCover(c.picture);
  const cover = pic ? { data: new Blob([pic.data as BlobPart], { type: pic.format }), mime: pic.format } : null;
  const year = c.year ?? (c.date ? Number(c.date.slice(0, 4)) || null : null);
  return {
    metadata: {
      title: c.title?.trim() || fb.title,
      artist: c.artist?.trim() || c.albumartist?.trim() || fb.artist,
      album: c.album?.trim() || fb.album,
      album_artist: c.albumartist?.trim() || null,
      track_number: c.track?.no ?? fb.track_number,
      disc_number: c.disk?.no ?? null,
      year: year && year > 0 ? year : null,
      genre: c.genre?.[0]?.trim() || null,
      duration_ms: mm.format.duration ? Math.round(mm.format.duration * 1000) : null,
    },
    cover,
  };
};

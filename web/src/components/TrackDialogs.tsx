import { useEffect, useRef, useState, type FormEvent } from "react";
import type { Track, TrackUpdate } from "@lyra/api-types";
import { playlistsApi, tracksApi } from "@/api/endpoints";
import { invalidate, setQueryData } from "@/api/query";
import { keys, usePlaylists } from "@/api/hooks";
import { errorMessage } from "@/api/client";
import { Artwork, Button, Field, Icon, Input, Modal, Spinner, useToast } from "@/components/ui";
import { MAX_ARTWORK_BYTES, asImageMime } from "@/lib/misc";
import { formatBytes, plural } from "@/lib/format";

const numOrNull = (s: string) => (s.trim() === "" ? null : Number.isFinite(Number(s)) ? Math.trunc(Number(s)) : NaN);

/** Edit metadata + artwork (upload/replace/remove) of one track. */
export function TrackEditDialog({ track, open, onClose, onSaved }: { track: Track | null; open: boolean; onClose: () => void; onSaved?: (t: Track) => void }) {
  const toast = useToast();
  const [f, setF] = useState({ title: "", artist: "", album: "", album_artist: "", track_number: "", disc_number: "", year: "", genre: "" });
  const [current, setCurrent] = useState<Track | null>(track);
  const [busy, setBusy] = useState(false);
  const [artBusy, setArtBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!track) return;
    setCurrent(track);
    setErr(null);
    setF({
      title: track.title, artist: track.artist, album: track.album, album_artist: track.album_artist ?? "",
      track_number: track.track_number?.toString() ?? "", disc_number: track.disc_number?.toString() ?? "",
      year: track.year?.toString() ?? "", genre: track.genre ?? "",
    });
  }, [track]);

  if (!track || !current) return null;
  const set = (k: keyof typeof f) => (e: React.ChangeEvent<HTMLInputElement>) => setF((p) => ({ ...p, [k]: e.target.value }));

  const applied = (t: Track) => {
    setCurrent(t);
    setQueryData(keys.track(t.id), t);
    invalidate("tracks:", "library:", "playlist");
    onSaved?.(t);
  };

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setErr(null);
    if (!f.title.trim()) { setErr("Title is required."); return; }
    const body: TrackUpdate = {
      title: f.title.trim(), artist: f.artist.trim(), album: f.album.trim(), album_artist: f.album_artist.trim() || null,
      track_number: numOrNull(f.track_number), disc_number: numOrNull(f.disc_number), year: numOrNull(f.year), genre: f.genre.trim() || null,
    };
    if ([body.track_number, body.disc_number, body.year].some((n) => Number.isNaN(n))) { setErr("Track, disc and year must be numbers."); return; }
    setBusy(true);
    try {
      applied(await tracksApi.update(track.id, body));
      toast.success("Track updated");
      onClose();
    } catch (e2) {
      setErr(errorMessage(e2));
    } finally {
      setBusy(false);
    }
  };

  const uploadArt = async (file: File) => {
    const mime = asImageMime(file.type);
    if (!mime) { toast.error("Unsupported image", "Use JPEG, PNG or WebP."); return; }
    if (file.size > MAX_ARTWORK_BYTES) { toast.error("Image too large", `Maximum is ${formatBytes(MAX_ARTWORK_BYTES)}.`); return; }
    setArtBusy(true);
    try { applied(await tracksApi.putArtwork(track.id, file, mime)); toast.success("Artwork updated"); }
    catch (e2) { toast.error("Artwork upload failed", errorMessage(e2)); }
    finally { setArtBusy(false); }
  };
  const removeArt = async () => {
    setArtBusy(true);
    try {
      const t = await tracksApi.deleteArtwork(track.id);
      applied(t ?? { ...current, has_artwork: false, artwork_url: null });
      toast.success("Artwork removed");
    } catch (e2) { toast.error("Couldn't remove artwork", errorMessage(e2)); }
    finally { setArtBusy(false); }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="Edit track"
      description={`${current.format.toUpperCase()} · ${formatBytes(current.size_bytes)}`}
      size="lg"
      dismissible={!busy}
      footer={<>
        <Button variant="ghost" onClick={onClose} disabled={busy}>Cancel</Button>
        <Button variant="primary" type="submit" form="track-edit" loading={busy}>Save</Button>
      </>}
    >
      <div className="edit-layout">
        <div className="stack gap-3 edit-layout__art">
          <div className="art-edit">
            <Artwork src={current.artwork_url} seed={`${current.album}${current.artist}`} rounded="lg" />
            {artBusy && <div className="art-edit__busy"><Spinner /></div>}
          </div>
          <input ref={fileRef} type="file" accept="image/jpeg,image/png,image/webp" hidden onChange={(e) => { const fl = e.target.files?.[0]; if (fl) void uploadArt(fl); e.target.value = ""; }} />
          <Button size="sm" icon="image" onClick={() => fileRef.current?.click()} disabled={artBusy}>{current.has_artwork ? "Replace artwork" : "Add artwork"}</Button>
          {current.has_artwork && <Button size="sm" variant="ghost" icon="trash" onClick={removeArt} disabled={artBusy}>Remove artwork</Button>}
        </div>
        <form id="track-edit" className="form-grid" onSubmit={submit} noValidate>
          {err && <div className="form-error span-2" role="alert"><Icon name="alert" size={16} /><span>{err}</span></div>}
          <Field label="Title" className="span-2"><Input value={f.title} onChange={set("title")} data-autofocus /></Field>
          <Field label="Artist"><Input value={f.artist} onChange={set("artist")} /></Field>
          <Field label="Album artist"><Input value={f.album_artist} onChange={set("album_artist")} placeholder="Same as artist" /></Field>
          <Field label="Album" className="span-2"><Input value={f.album} onChange={set("album")} /></Field>
          <Field label="Track #"><Input inputMode="numeric" value={f.track_number} onChange={set("track_number")} /></Field>
          <Field label="Disc #"><Input inputMode="numeric" value={f.disc_number} onChange={set("disc_number")} /></Field>
          <Field label="Year"><Input inputMode="numeric" value={f.year} onChange={set("year")} /></Field>
          <Field label="Genre"><Input value={f.genre} onChange={set("genre")} /></Field>
        </form>
      </div>
    </Modal>
  );
}

/** Pick an existing playlist (or create one) and append the tracks. */
export function AddToPlaylistDialog({ trackIds, open, onClose, onDone }: { trackIds: string[]; open: boolean; onClose: () => void; onDone?: () => void }) {
  const toast = useToast();
  const { data: playlists, isLoading } = usePlaylists();
  const [filter, setFilter] = useState("");
  const [newName, setNewName] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  useEffect(() => { if (open) { setFilter(""); setNewName(""); } }, [open]);

  const add = async (id: string, name: string) => {
    setBusy(id);
    try {
      await playlistsApi.addTracks(id, trackIds);
      invalidate(keys.playlists, keys.playlist(id), keys.stats);
      toast.success(`Added ${plural(trackIds.length, "track")} to “${name}”`);
      onDone?.(); onClose();
    } catch (e) { toast.error("Couldn't add to playlist", errorMessage(e)); }
    finally { setBusy(null); }
  };
  const create = async (e: FormEvent) => {
    e.preventDefault();
    if (!newName.trim()) return;
    setBusy("new");
    try {
      const p = await playlistsApi.create({ name: newName.trim(), track_ids: trackIds });
      invalidate(keys.playlists, keys.stats);
      toast.success(`Created “${p.name}”`);
      onDone?.(); onClose();
    } catch (e2) { toast.error("Couldn't create playlist", errorMessage(e2)); }
    finally { setBusy(null); }
  };
  const list = (playlists ?? []).filter((p) => !p.smart_rules && p.name.toLowerCase().includes(filter.toLowerCase()));

  return (
    <Modal open={open} onClose={onClose} title="Add to playlist" description={plural(trackIds.length, "track") + " selected"} size="sm">
      <div className="stack gap-3">
        <form className="row gap-2" onSubmit={create}>
          <Input placeholder="New playlist name" aria-label="New playlist name" value={newName} onChange={(e) => setNewName(e.target.value)} maxLength={120} />
          <Button type="submit" variant="primary" icon="plus" loading={busy === "new"} disabled={!newName.trim()}>Create</Button>
        </form>
        {(playlists?.length ?? 0) > 6 && <Input icon="search" placeholder="Filter playlists" aria-label="Filter playlists" value={filter} onChange={(e) => setFilter(e.target.value)} />}
        <div className="pick-list" role="list">
          {isLoading && <Spinner label="Loading playlists" />}
          {!isLoading && list.length === 0 && <p className="t-small t-faint">No playlists yet{playlists?.some((p) => p.smart_rules) ? " (smart playlists are filled by their rules)" : ""}.</p>}
          {list.map((p) => (
            <button key={p.id} role="listitem" className="pick-item" onClick={() => add(p.id, p.name)} disabled={!!busy}>
              <Artwork src={p.artwork_url} seed={p.name} size={36} icon="playlist" />
              <span className="stack grow" style={{ gap: 0, minWidth: 0, textAlign: "left" }}>
                <span className="truncate">{p.name}</span>
                <span className="t-xs t-faint">{plural(p.track_count, "track")}</span>
              </span>
              {busy === p.id ? <Spinner size={16} /> : <Icon name="plus" size={18} />}
            </button>
          ))}
        </div>
      </div>
    </Modal>
  );
}

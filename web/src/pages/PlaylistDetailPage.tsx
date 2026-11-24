import { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import {
  DndContext, KeyboardSensor, PointerSensor, TouchSensor, closestCenter, useSensor, useSensors, type DragEndEvent,
} from "@dnd-kit/core";
import { SortableContext, sortableKeyboardCoordinates, useSortable, verticalListSortingStrategy } from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import type { Playlist, Track } from "@lyra/api-types";
import { devicesApi, playlistsApi, tracksApi } from "@/api/endpoints";
import { keys, primeTracks, useDevices, usePlaylist } from "@/api/hooks";
import { invalidate, setQueryData } from "@/api/query";
import { errorMessage, isApiError } from "@/api/client";
import { PageHeader } from "@/components/layout/AppShell";
import {
  Artwork, Badge, Button, ConfirmDialog, EmptyState, ErrorState, Icon, IconButton, Input, Menu, Modal, SkeletonRows, Spinner, useToast,
  type MenuItem,
} from "@/components/ui";
import { TrackRow } from "@/components/TrackTable";
import { PlaylistFormDialog } from "@/components/PlaylistDialogs";
import { usePreview } from "@/components/layout/PreviewPlayer";
import { entryIds, moveEntry, optimisticReorder, removeEntries, toEntries, type PlaylistEntry } from "@/lib/reorder";
import { describeRules } from "@/lib/smartRules";
import { formatLongDuration, plural } from "@/lib/format";
import { MAX_ARTWORK_BYTES, asImageMime, cx, downloadUrl } from "@/lib/misc";

export default function PlaylistDetailPage() {
  const { id = "" } = useParams();
  const { data: playlist, isLoading, error, refetch } = usePlaylist(id);
  if (isLoading) return <div className="page-enter"><SkeletonRows rows={8} /></div>;
  if (error && !playlist) {
    if (isApiError(error) && error.status === 404) return <EmptyState icon="playlist" title="Playlist not found">It may have been deleted.</EmptyState>;
    return <ErrorState error={error} onRetry={refetch} />;
  }
  if (!playlist) return null;
  return <PlaylistDetail playlist={playlist} />;
}

function PlaylistDetail({ playlist }: { playlist: Playlist }) {
  const toast = useToast();
  const navigate = useNavigate();
  const preview = usePreview();
  const { data: devices } = useDevices();
  const smart = !!playlist.smart_rules;
  const [entries, setEntries] = useState<PlaylistEntry[]>(() => toEntries(playlist.track_ids));
  const confirmed = useRef<PlaylistEntry[]>(entries);
  const [saving, setSaving] = useState(false);
  const [editing, setEditing] = useState(false);
  const [picking, setPicking] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [artBusy, setArtBusy] = useState(false);
  const artInput = useRef<HTMLInputElement>(null);
  const saveChain = useRef<Promise<unknown>>(Promise.resolve());

  const trackMap = useMemo(() => {
    const m = new Map<string, Track>();
    playlist.tracks.forEach((t) => m.set(t.id, t));
    return m;
  }, [playlist.tracks]);
  const [extraTracks, setExtraTracks] = useState<Map<string, Track>>(new Map());

  // Server data changed (refetch/refresh) and nothing is pending → adopt it.
  useEffect(() => {
    if (saving) return;
    if (entryIds(confirmed.current).join() !== playlist.track_ids.join()) {
      const e = toEntries(playlist.track_ids);
      confirmed.current = e;
      setEntries(e);
    }
  }, [playlist.track_ids]); // eslint-disable-line react-hooks/exhaustive-deps

  const adopt = (p: Playlist) => {
    setQueryData(keys.playlist(p.id), p);
    primeTracks(p.tracks);
    invalidate(keys.playlists);
  };

  /** Optimistically apply a new order and PUT it; roll back to the last confirmed order on error. */
  const commit = (next: PlaylistEntry[]) => {
    const prev = entries;
    setSaving(true);
    const run = () => optimisticReorder(prev, next, setEntries, async (v) => {
      const p = await playlistsApi.setTracks(playlist.id, entryIds(v));
      confirmed.current = v;
      adopt(p);
    }, (e) => {
      setEntries(confirmed.current);
      toast.error("Couldn't save the new order", errorMessage(e));
    });
    saveChain.current = saveChain.current.then(run).finally(() => setSaving(false));
  };

  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 6 } }),
    useSensor(TouchSensor, { activationConstraint: { delay: 180, tolerance: 6 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  );
  const onDragEnd = (e: DragEndEvent) => {
    if (!e.over || e.active.id === e.over.id) return;
    commit(moveEntry(entries, String(e.active.id), String(e.over.id)));
  };

  const trackFor = (tid: string) => trackMap.get(tid) ?? extraTracks.get(tid);
  const totalMs = entries.reduce((s, e) => s + (trackFor(e.trackId)?.duration_ms ?? 0), 0);

  const uploadArt = async (f: File) => {
    const mime = asImageMime(f.type);
    if (!mime) return toast.error("Unsupported image", "Use JPEG, PNG or WebP.");
    if (f.size > MAX_ARTWORK_BYTES) return toast.error("Image too large", "Maximum is 5 MB.");
    setArtBusy(true);
    try { await playlistsApi.putArtwork(playlist.id, f, mime); invalidate(keys.playlist(playlist.id), keys.playlists); toast.success("Artwork updated"); }
    catch (e) { toast.error("Artwork upload failed", errorMessage(e)); }
    finally { setArtBusy(false); }
  };
  const removeArt = async () => {
    setArtBusy(true);
    try { await playlistsApi.deleteArtwork(playlist.id); invalidate(keys.playlist(playlist.id), keys.playlists); toast.success("Artwork removed"); }
    catch (e) { toast.error("Couldn't remove artwork", errorMessage(e)); }
    finally { setArtBusy(false); }
  };
  const refresh = async () => {
    setRefreshing(true);
    try { adopt(await playlistsApi.refresh(playlist.id)); toast.success("Smart playlist refreshed"); }
    catch (e) { toast.error("Refresh failed", errorMessage(e)); }
    finally { setRefreshing(false); }
  };
  const duplicate = async () => {
    try { const c = await playlistsApi.duplicate(playlist.id); invalidate(keys.playlists, keys.stats); toast.success(`Duplicated as “${c.name}”`); navigate(`/playlists/${encodeURIComponent(c.id)}`); }
    catch (e) { toast.error("Couldn't duplicate", errorMessage(e)); }
  };
  const remove = async () => {
    try { await playlistsApi.remove(playlist.id); invalidate(keys.playlists, keys.stats); toast.success("Playlist deleted"); navigate("/playlists", { replace: true }); }
    catch (e) { toast.error("Couldn't delete", errorMessage(e)); setDeleting(false); }
  };
  const playOn = async (deviceId: string, name: string, shuffle = false) => {
    try { await devicesApi.command(deviceId, "play_playlist", { playlist_id: playlist.id, shuffle }); toast.success(`Sent to ${name}`, "Playback starts within a few seconds."); invalidate(keys.devices); }
    catch (e) { toast.error(`Couldn't play on ${name}`, errorMessage(e)); }
  };

  const online = (devices ?? []).filter((d) => d.status === "online");
  const menu: MenuItem[] = [
    { label: "Edit details…", icon: "edit", onSelect: () => setEditing(true) },
    { label: "Duplicate", icon: "copy", onSelect: () => void duplicate() },
    { label: playlist.artwork_url ? "Replace artwork" : "Add artwork", icon: "image", onSelect: () => artInput.current?.click() },
    ...(playlist.artwork_url ? [{ label: "Remove artwork", icon: "image" as const, onSelect: () => void removeArt() }] : []),
    { label: "Export .m3u8", icon: "download", separatorBefore: true, onSelect: () => downloadUrl(playlistsApi.exportUrl(playlist.id, "m3u8")) },
    { label: "Export .json", icon: "download", onSelect: () => downloadUrl(playlistsApi.exportUrl(playlist.id, "json")) },
    { label: "Delete playlist", icon: "trash", danger: true, separatorBefore: true, onSelect: () => setDeleting(true) },
  ];

  const first = trackFor(entries[0]?.trackId ?? "");

  return (
    <div className="page-enter">
      <PageHeader back={{ to: "/playlists", label: "Playlists" }} />
      <div className="hero">
        <div className="hero__art">
          <Artwork src={playlist.artwork_url} seed={playlist.name + playlist.id} icon={smart ? "sparkles" : "playlist"} rounded="lg" />
          {artBusy && <div className="art-edit__busy"><Spinner /></div>}
        </div>
        <input ref={artInput} type="file" hidden accept="image/jpeg,image/png,image/webp" onChange={(e) => { const f = e.target.files?.[0]; if (f) void uploadArt(f); e.target.value = ""; }} />
        <div className="hero__meta">
          <span className="eyebrow">{smart ? "Smart playlist" : "Playlist"}</span>
          <h1 className="t-display hero__title">{playlist.name}</h1>
          {playlist.description && <p className="t-muted">{playlist.description}</p>}
          {playlist.smart_rules && <p className="t-small t-faint"><Icon name="sparkles" size={12} style={{ display: "inline", verticalAlign: -1 }} /> {describeRules(playlist.smart_rules)}</p>}
          <p className="t-small t-muted">{plural(entries.length, "track")}{totalMs ? ` · ${formatLongDuration(totalMs)}` : ""}{saving && <span className="t-faint"> · Saving…</span>}</p>
          <div className="row gap-2 row--wrap hero__actions">
            {first && <Button variant="primary" icon="play" onClick={() => preview.play(first)}>Preview</Button>}
            {online.length > 0 && entries.length > 0 && (
              <Menu label="Play on device" align="start" items={online.flatMap((d) => [
                { label: `Play on ${d.name}`, icon: "speaker" as const, onSelect: () => void playOn(d.id, d.name) },
                { label: `Shuffle on ${d.name}`, icon: "shuffle" as const, onSelect: () => void playOn(d.id, d.name, true) },
              ])} trigger={(tp) => <Button {...tp} icon="speaker" iconRight="chevronDown">Play on device</Button>} />
            )}
            {!smart && <Button icon="plus" onClick={() => setPicking(true)}>Add tracks</Button>}
            {smart && <Button icon="refresh" loading={refreshing} onClick={refresh}>Refresh</Button>}
            {smart && <Button icon="edit" variant="ghost" onClick={() => setEditing(true)}>Edit rules</Button>}
            <Menu label="Playlist actions" items={menu} trigger={(tp) => <IconButton {...tp} icon="more" label="More playlist actions" variant="filled" />} />
          </div>
        </div>
      </div>

      {entries.length === 0 ? (
        <EmptyState icon="music" title={smart ? "No tracks match these rules" : "This playlist is empty"}
          action={smart ? <Button onClick={() => setEditing(true)}>Edit rules</Button> : <Button variant="primary" icon="plus" onClick={() => setPicking(true)}>Add tracks</Button>}>
          {smart ? "Adjust the rules or upload more music." : "Search your library and add some songs."}
        </EmptyState>
      ) : (
        <>
          {!smart && <p className="t-xs t-faint list-count">Drag <Icon name="grip" size={12} style={{ display: "inline", verticalAlign: -2 }} /> to reorder — or focus the handle and use Space + arrow keys.</p>}
          <DndContext sensors={sensors} collisionDetection={closestCenter} onDragEnd={onDragEnd}
            accessibility={{ screenReaderInstructions: { draggable: "To reorder, press Space, use the arrow keys to move, Space to drop, Escape to cancel." } }}>
            <SortableContext items={entries.map((e) => e.key)} strategy={verticalListSortingStrategy}>
              <div className="list" role="table" aria-label="Playlist tracks">
                {entries.map((e, i) => {
                  const t = trackFor(e.trackId);
                  return (
                    <SortableEntry key={e.key} id={e.key} disabled={smart}>
                      {(handle) => t ? (
                        <TrackRow track={t} index={i} leading={handle} actions={smart ? undefined : {
                          extraItems: () => [{ label: "Remove from playlist", icon: "minus", onSelect: () => commit(removeEntries(entries, [e.key])) }],
                        }} />
                      ) : (
                        <div className="list-row track-grid"><div className="row gap-3">{handle}<span className="t-faint">Unavailable track</span></div><span /><span /><span />
                          {!smart && <IconButton icon="minus" label="Remove unavailable track" size="sm" onClick={() => commit(removeEntries(entries, [e.key]))} />}</div>
                      )}
                    </SortableEntry>
                  );
                })}
              </div>
            </SortableContext>
          </DndContext>
        </>
      )}

      <PlaylistFormDialog open={editing} playlist={playlist} onClose={() => setEditing(false)} onSaved={adopt} />
      <TrackPicker open={picking} onClose={() => setPicking(false)} existing={new Set(entries.map((e) => e.trackId))}
        onAdd={async (tracks) => {
          try {
            const p = await playlistsApi.addTracks(playlist.id, tracks.map((t) => t.id));
            setExtraTracks((m) => { const n = new Map(m); tracks.forEach((t) => n.set(t.id, t)); return n; });
            adopt(p);
            toast.success(`Added ${plural(tracks.length, "track")}`);
            return true;
          } catch (e) { toast.error("Couldn't add tracks", errorMessage(e)); return false; }
        }} />
      <ConfirmDialog open={deleting} onClose={() => setDeleting(false)} onConfirm={remove} danger confirmLabel="Delete playlist" title={`Delete “${playlist.name}”?`}>
        The tracks stay in your library. Devices remove this playlist on their next sync.
      </ConfirmDialog>
    </div>
  );
}

function SortableEntry({ id, disabled, children }: { id: string; disabled?: boolean; children: (handle: React.ReactNode) => React.ReactNode }) {
  const { attributes, listeners, setNodeRef, setActivatorNodeRef, transform, transition, isDragging } = useSortable({ id, disabled });
  const handle = disabled ? null : (
    <button ref={setActivatorNodeRef} className="drag-handle" aria-label="Drag to reorder" {...attributes} {...listeners}>
      <Icon name="grip" size={16} />
    </button>
  );
  return (
    <div ref={setNodeRef} className={cx("sortable", isDragging && "is-dragging")} style={{ transform: CSS.Transform.toString(transform), transition }}>
      {children(handle)}
    </div>
  );
}

/** Search the library and pick tracks to add. */
function TrackPicker({ open, onClose, onAdd, existing }: { open: boolean; onClose: () => void; onAdd: (t: Track[]) => Promise<boolean>; existing: Set<string> }) {
  const [q, setQ] = useState("");
  const [results, setResults] = useState<Track[]>([]);
  const [loading, setLoading] = useState(false);
  const [picked, setPicked] = useState<Map<string, Track>>(new Map());
  const [busy, setBusy] = useState(false);
  useEffect(() => { if (open) { setQ(""); setPicked(new Map()); } }, [open]);
  useEffect(() => {
    if (!open) return;
    let alive = true;
    setLoading(true);
    const t = setTimeout(() => {
      tracksApi.list({ q: q.trim() || undefined, limit: 50, sort: q.trim() ? "title" : "created_at", order: q.trim() ? "asc" : "desc" })
        .then((r) => { if (alive) setResults(r.items); }).catch(() => { if (alive) setResults([]); })
        .finally(() => { if (alive) setLoading(false); });
    }, 200);
    return () => { alive = false; clearTimeout(t); };
  }, [q, open]);
  const toggle = (t: Track) => setPicked((m) => { const n = new Map(m); if (n.has(t.id)) n.delete(t.id); else n.set(t.id, t); return n; });
  return (
    <Modal open={open} onClose={onClose} title="Add tracks" size="md" dismissible={!busy}
      footer={<><Button variant="ghost" onClick={onClose}>Cancel</Button>
        <Button variant="primary" disabled={!picked.size} loading={busy} onClick={async () => { setBusy(true); const ok = await onAdd([...picked.values()]); setBusy(false); if (ok) onClose(); }}>
          {picked.size ? `Add ${plural(picked.size, "track")}` : "Add"}
        </Button></>}>
      <div className="stack gap-3">
        <Input icon="search" placeholder="Search your library" aria-label="Search tracks to add" value={q} onChange={(e) => setQ(e.target.value)} data-autofocus type="search" />
        <div className="pick-list" role="listbox" aria-multiselectable="true" aria-label="Tracks">
          {loading && results.length === 0 && <Spinner label="Searching" />}
          {!loading && results.length === 0 && <p className="t-small t-faint">No tracks found.</p>}
          {results.map((t) => {
            const on = picked.has(t.id);
            return (
              <button key={t.id} role="option" aria-selected={on} className={cx("pick-item", on && "is-selected")} onClick={() => toggle(t)}>
                <Artwork src={t.artwork_url} seed={`${t.album}${t.artist}`} size={36} />
                <span className="stack grow" style={{ gap: 0, minWidth: 0, textAlign: "left" }}>
                  <span className="truncate">{t.title}</span>
                  <span className="t-xs t-faint truncate">{t.artist} — {t.album}</span>
                </span>
                {existing.has(t.id) && <Badge>In playlist</Badge>}
                <Icon name={on ? "check" : "plus"} size={18} />
              </button>
            );
          })}
        </div>
      </div>
    </Modal>
  );
}

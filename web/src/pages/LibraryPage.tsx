import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import type { AlbumSummary, AudioFormat, Track, TrackListQuery } from "@lyra/api-types";
import { playlistsApi, tracksApi } from "@/api/endpoints";
import { useAlbums, useArtists, keys, primeTracks } from "@/api/hooks";
import { invalidate } from "@/api/query";
import { errorMessage } from "@/api/client";
import { PageHeader } from "@/components/layout/AppShell";
import {
  Artwork, Button, ButtonLink, ConfirmDialog, EmptyState, ErrorState, IconButton, Input, Menu, Select, SkeletonCards,
  SkeletonRows, Spinner, Tabs, useToast,
} from "@/components/ui";
import { TrackRow, TrackTableHead, type SortKey } from "@/components/TrackTable";
import { AddToPlaylistDialog, TrackEditDialog } from "@/components/TrackDialogs";
import { formatLongDuration, plural } from "@/lib/format";

type View = "tracks" | "albums" | "artists";
const PAGE = 100;

export interface TrackPages {
  items: Track[];
  total: number | null;
  loading: boolean;
  error: unknown;
  hasMore: boolean;
  loadMore: () => void;
  reload: () => void;
  removeLocal: (ids: string[]) => void;
  replaceLocal: (t: Track) => void;
}

/** Cursor-paginated track list (infinite scroll). Resets whenever the query changes. */
export function useTrackPages(query: TrackListQuery): TrackPages {
  const qkey = JSON.stringify(query);
  const [state, setState] = useState<{ items: Track[]; cursor: string | null; total: number | null; loading: boolean; error: unknown; done: boolean }>(
    { items: [], cursor: null, total: null, loading: true, error: null, done: false },
  );
  const gen = useRef(0);
  const loadingRef = useRef(false);

  const fetchPage = useCallback((cursor: string | null, reset: boolean) => {
    const g = reset ? ++gen.current : gen.current;
    loadingRef.current = true;
    setState((s) => ({ ...s, loading: true, error: null, ...(reset ? { items: [], cursor: null, done: false } : {}) }));
    tracksApi.list({ ...(JSON.parse(qkey) as TrackListQuery), limit: PAGE, cursor: cursor ?? undefined }).then(
      (r) => {
        if (g !== gen.current) return;
        primeTracks(r.items);
        loadingRef.current = false;
        setState((s) => ({
          items: reset ? r.items : [...s.items, ...r.items.filter((t) => !s.items.some((x) => x.id === t.id))],
          cursor: r.next_cursor, total: r.total ?? null, loading: false, error: null, done: !r.next_cursor,
        }));
      },
      (e) => { if (g !== gen.current) return; loadingRef.current = false; setState((s) => ({ ...s, loading: false, error: e })); },
    );
  }, [qkey]);

  useEffect(() => { fetchPage(null, true); }, [fetchPage]);

  return {
    items: state.items, total: state.total, loading: state.loading, error: state.error, hasMore: !state.done,
    loadMore: () => { if (!loadingRef.current && !state.done && state.cursor) fetchPage(state.cursor, false); },
    reload: () => fetchPage(null, true),
    removeLocal: (ids) => setState((s) => ({ ...s, items: s.items.filter((t) => !ids.includes(t.id)), total: s.total === null ? null : s.total - ids.length })),
    replaceLocal: (t) => setState((s) => ({ ...s, items: s.items.map((x) => (x.id === t.id ? t : x)) })),
  };
}

function useDebounced<T>(v: T, ms = 250): T {
  const [d, setD] = useState(v);
  useEffect(() => { const t = setTimeout(() => setD(v), ms); return () => clearTimeout(t); }, [v, ms]);
  return d;
}

export default function LibraryPage() {
  const [params, setParams] = useSearchParams();
  const view = (params.get("view") as View) || "tracks";
  const artist = params.get("artist") || undefined;
  const album = params.get("album") || undefined;
  const format = (params.get("format") as AudioFormat) || undefined;
  const sort = (params.get("sort") as SortKey) || "title";
  const order = (params.get("order") as "asc" | "desc") || "asc";
  const [q, setQ] = useState(params.get("q") ?? "");
  const dq = useDebounced(q);

  const update = (patch: Record<string, string | undefined>) => {
    const next = new URLSearchParams(params);
    for (const [k, v] of Object.entries(patch)) { if (v) next.set(k, v); else next.delete(k); }
    setParams(next, { replace: true });
  };
  // URL <-> input sync. Only adopt URL changes we didn't push ourselves (e.g. from global search),
  // otherwise a debounced push could overwrite characters typed in the meantime.
  const pushed = useRef(params.get("q") ?? "");
  useEffect(() => {
    if ((params.get("q") ?? "") !== dq) { pushed.current = dq; update({ q: dq || undefined }); }
  }, [dq]); // eslint-disable-line react-hooks/exhaustive-deps
  const urlQ = params.get("q") ?? "";
  useEffect(() => { if (urlQ !== pushed.current) { pushed.current = urlQ; setQ(urlQ); } }, [urlQ]);

  return (
    <div className="page-enter">
      <PageHeader
        title="Library"
        actions={<>
          <ButtonLink to="/library/duplicates" variant="ghost" icon="copy">Duplicates</ButtonLink>
          <ButtonLink to="/upload" variant="primary" icon="upload">Upload</ButtonLink>
        </>}
      />
      <Tabs<View>
        label="Library view"
        idBase="lib"
        value={view}
        onChange={(v) => update({ view: v === "tracks" ? undefined : v })}
        tabs={[{ value: "tracks", label: "Songs", icon: "music" }, { value: "albums", label: "Albums", icon: "disc" }, { value: "artists", label: "Artists", icon: "user" }]}
      />
      <div className="toolbar" style={{ marginTop: "var(--sp-4)" }}>
        <Input icon="search" placeholder="Search title, artist, album" aria-label="Search library" value={q} onChange={(e) => setQ(e.target.value)} type="search" />
        {artist && <span className="chip">Artist: <span className="truncate">{artist}</span><button aria-label="Clear artist filter" onClick={() => update({ artist: undefined })}>×</button></span>}
        {album && <span className="chip">Album: <span className="truncate">{album}</span><button aria-label="Clear album filter" onClick={() => update({ album: undefined })}>×</button></span>}
        <span className="toolbar__spacer" />
        {view === "tracks" && (
          <>
            <Select selectSize="sm" aria-label="Format filter" value={format ?? ""} onChange={(e) => update({ format: e.target.value || undefined })}
              options={[{ value: "", label: "All formats" }, ...["flac", "mp3", "aac", "ogg", "wav"].map((f) => ({ value: f, label: f.toUpperCase() }))]} />
            <Select selectSize="sm" aria-label="Sort by" value={`${sort}:${order}`} onChange={(e) => { const [s, o] = e.target.value.split(":"); update({ sort: s === "title" ? undefined : s, order: o === "asc" ? undefined : o }); }}
              options={[
                { value: "title:asc", label: "Title A–Z" }, { value: "title:desc", label: "Title Z–A" },
                { value: "artist:asc", label: "Artist" }, { value: "album:asc", label: "Album" },
                { value: "created_at:desc", label: "Recently added" }, { value: "duration:desc", label: "Longest" },
                { value: "size:desc", label: "Largest files" },
              ]} />
          </>
        )}
      </div>
      <div role="tabpanel" id={`lib-panel-${view}`} aria-labelledby={`lib-tab-${view}`}>
        {view === "tracks" && <TracksView query={{ q: dq || undefined, artist, album, format, sort, order }} onSort={(k) => update({ sort: k === "title" ? undefined : k, order: sort === k && order === "asc" ? "desc" : undefined })} />}
        {view === "albums" && <AlbumsView artist={artist} q={dq} />}
        {view === "artists" && <ArtistsView q={dq} />}
      </div>
    </div>
  );
}

function TracksView({ query, onSort }: { query: TrackListQuery; onSort: (k: SortKey) => void }) {
  const toast = useToast();
  const pages = useTrackPages(query);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const lastClicked = useRef<string | null>(null);
  const [editing, setEditing] = useState<Track | null>(null);
  const [adding, setAdding] = useState<string[] | null>(null);
  const [deleting, setDeleting] = useState<Track[] | null>(null);
  const sentinel = useRef<HTMLDivElement>(null);

  useEffect(() => { setSelected(new Set()); }, [JSON.stringify(query)]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    const el = sentinel.current;
    if (!el || typeof IntersectionObserver === "undefined") return;
    const io = new IntersectionObserver((es) => { if (es.some((e) => e.isIntersecting)) pages.loadMore(); }, { rootMargin: "600px" });
    io.observe(el);
    return () => io.disconnect();
  });

  const onSelect = useCallback((id: string, v: boolean, shift: boolean) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (shift && lastClicked.current) {
        const ids = pages.items.map((t) => t.id);
        const a = ids.indexOf(lastClicked.current), b = ids.indexOf(id);
        if (a >= 0 && b >= 0) for (const x of ids.slice(Math.min(a, b), Math.max(a, b) + 1)) { if (v) next.add(x); else next.delete(x); }
      } else if (v) next.add(id); else next.delete(id);
      lastClicked.current = id;
      return next;
    });
  }, [pages.items]);

  const actions = useMemo(() => ({
    onEdit: (t: Track) => setEditing(t),
    onAddToPlaylist: (t: Track) => setAdding([t.id]),
    onDelete: (t: Track) => setDeleting([t]),
  }), []);

  const doDelete = async () => {
    const list = deleting ?? [];
    const failed: string[] = [];
    for (const t of list) {
      try { await tracksApi.remove(t.id); } catch (e) { failed.push(`${t.title}: ${errorMessage(e)}`); }
    }
    const ok = list.filter((t) => !failed.some((f) => f.startsWith(`${t.title}:`))).map((t) => t.id);
    pages.removeLocal(ok);
    setSelected((s) => { const n = new Set(s); ok.forEach((id) => n.delete(id)); return n; });
    invalidate("library:", "playlist");
    if (ok.length) toast.success(ok.length === 1 ? "Track deleted" : `${ok.length} tracks deleted`, "Devices remove them on their next sync (per deletion policy).");
    if (failed.length) toast.error(`${failed.length} couldn't be deleted`, failed[0]);
    setDeleting(null);
  };

  const sel = [...selected];
  const all = pages.items.length > 0 && pages.items.every((t) => selected.has(t.id));

  if (pages.error && pages.items.length === 0) return <ErrorState error={pages.error} onRetry={pages.reload} />;
  const filtered = !!(query.q || query.artist || query.album || query.format);

  return (
    <>
      {sel.length > 0 && (
        <div className="bulkbar" role="region" aria-label="Selection actions">
          <span className="t-small"><strong>{sel.length}</strong> selected</span>
          <span className="toolbar__spacer" />
          <Button size="sm" icon="playlist" onClick={() => setAdding(sel)}>Add to playlist</Button>
          <Button size="sm" variant="danger" icon="trash" onClick={() => setDeleting(pages.items.filter((t) => selected.has(t.id)))}>Delete</Button>
          <IconButton icon="close" label="Clear selection" size="sm" onClick={() => setSelected(new Set())} />
        </div>
      )}
      {pages.total !== null && <p className="t-xs t-faint list-count">{plural(pages.total, "track")}</p>}
      <div className="list" role="table" aria-label="Tracks" aria-rowcount={pages.total ?? undefined}>
        <TrackTableHead sort={query.sort} order={query.order} onSort={onSort} selectable allSelected={all} someSelected={sel.length > 0}
          onSelectAll={(v) => setSelected(v ? new Set(pages.items.map((t) => t.id)) : new Set())} />
        {pages.items.map((t) => (
          <TrackRow key={t.id} track={t} selectable selected={selected.has(t.id)} onSelect={onSelect} actions={actions} />
        ))}
      </div>
      {pages.loading && (pages.items.length === 0 ? <SkeletonRows rows={8} /> : <div className="row" style={{ justifyContent: "center", padding: 16 }}><Spinner label="Loading more" /></div>)}
      {!pages.loading && pages.items.length === 0 && (
        filtered
          ? <EmptyState icon="search" title="No matching tracks">Try a different search or clear the filters.</EmptyState>
          : <EmptyState icon="music" title="Your library is empty" action={<ButtonLink to="/upload" variant="primary" icon="upload">Upload music</ButtonLink>}>Upload MP3, FLAC, WAV, AAC/M4A or OGG/Opus files and they'll sync to your LYRA devices.</EmptyState>
      )}
      <div ref={sentinel} aria-hidden="true" />
      {!pages.loading && pages.hasMore && pages.items.length > 0 && (
        <div className="row" style={{ justifyContent: "center", padding: 16 }}><Button onClick={pages.loadMore}>Load more</Button></div>
      )}
      {pages.error && pages.items.length > 0 ? <p className="t-small t-danger" role="alert">{errorMessage(pages.error)} <button className="link" onClick={pages.loadMore}>Retry</button></p> : null}

      <TrackEditDialog track={editing} open={!!editing} onClose={() => setEditing(null)} onSaved={pages.replaceLocal} />
      <AddToPlaylistDialog trackIds={adding ?? []} open={!!adding} onClose={() => setAdding(null)} onDone={() => setSelected(new Set())} />
      <ConfirmDialog
        open={!!deleting}
        onClose={() => setDeleting(null)}
        onConfirm={doDelete}
        danger
        title={deleting?.length === 1 ? `Delete “${deleting[0].title}”?` : `Delete ${deleting?.length ?? 0} tracks?`}
        confirmLabel="Delete"
      >
        The audio file{deleting && deleting.length > 1 ? "s are" : " is"} permanently removed from LYRA Cloud and from all playlists. Devices with the <strong>keep</strong> policy keep their local copy; <strong>mirror</strong> devices delete it.
      </ConfirmDialog>
    </>
  );
}

function AlbumsView({ artist, q }: { artist?: string; q: string }) {
  const { data, isLoading, error, refetch } = useAlbums(artist);
  const toast = useToast();
  const navigate = useNavigate();
  const list = (data ?? []).filter((a) => !q || `${a.album} ${a.artist}`.toLowerCase().includes(q.toLowerCase()));
  const makePlaylist = async (a: AlbumSummary) => {
    try {
      const p = await playlistsApi.from({ source: "album", album: a.album, artist: a.artist });
      invalidate(keys.playlists, keys.stats);
      toast.success(`Created playlist “${p.name}”`);
      navigate(`/playlists/${encodeURIComponent(p.id)}`);
    } catch (e) { toast.error("Couldn't create playlist", errorMessage(e)); }
  };
  if (isLoading) return <SkeletonCards />;
  if (error && !data) return <ErrorState error={error} onRetry={refetch} />;
  if (!list.length) return <EmptyState icon="disc" title={q || artist ? "No matching albums" : "No albums yet"} />;
  return (
    <div className="grid-cards">
      {list.map((a) => (
        <div className="tile" key={`${a.artist}\u0000${a.album}`}>
          <div className="tile__art"><Artwork src={a.artwork_url} seed={`${a.album}${a.artist}`} icon="disc" rounded="md" /></div>
          <div className="tile__menu">
            <Menu label={`Actions for ${a.album}`} items={[
              { label: "Show tracks", icon: "list", onSelect: () => navigate(`/library?album=${encodeURIComponent(a.album)}&artist=${encodeURIComponent(a.artist)}`) },
              { label: "Create playlist from album", icon: "playlist", onSelect: () => void makePlaylist(a) },
            ]} trigger={(tp) => <IconButton {...tp} icon="more" label={`More actions for ${a.album}`} size="sm" />} />
          </div>
          <Link className="tile__link stack" style={{ gap: 0, minWidth: 0 }} to={`/library?album=${encodeURIComponent(a.album)}&artist=${encodeURIComponent(a.artist)}`}>
            <span className="tile__title truncate">{a.album}</span>
          </Link>
          <span className="tile__sub truncate">{a.artist}{a.year ? ` · ${a.year}` : ""} · {plural(a.track_count, "track")} · {formatLongDuration(a.duration_ms)}</span>
        </div>
      ))}
    </div>
  );
}

function ArtistsView({ q }: { q: string }) {
  const { data, isLoading, error, refetch } = useArtists();
  const toast = useToast();
  const navigate = useNavigate();
  const list = (data ?? []).filter((a) => !q || a.artist.toLowerCase().includes(q.toLowerCase()));
  const makePlaylist = async (artist: string) => {
    try {
      const p = await playlistsApi.from({ source: "artist", artist });
      invalidate(keys.playlists, keys.stats);
      toast.success(`Created playlist “${p.name}”`);
      navigate(`/playlists/${encodeURIComponent(p.id)}`);
    } catch (e) { toast.error("Couldn't create playlist", errorMessage(e)); }
  };
  if (isLoading) return <SkeletonCards />;
  if (error && !data) return <ErrorState error={error} onRetry={refetch} />;
  if (!list.length) return <EmptyState icon="user" title={q ? "No matching artists" : "No artists yet"} />;
  return (
    <div className="grid-cards" style={{ ["--card-min" as string]: "150px" }}>
      {list.map((a) => (
        <div className="tile tile--artist" key={a.artist}>
          <div className="tile__art tile__art--round"><Artwork seed={a.artist} rounded="full" showInitials /></div>
          <div className="tile__menu">
            <Menu label={`Actions for ${a.artist}`} items={[
              { label: "Show albums", icon: "disc", onSelect: () => navigate(`/library?view=albums&artist=${encodeURIComponent(a.artist)}`) },
              { label: "Show all songs", icon: "music", onSelect: () => navigate(`/library?artist=${encodeURIComponent(a.artist)}`) },
              { label: "Create playlist from artist", icon: "playlist", onSelect: () => void makePlaylist(a.artist) },
            ]} trigger={(tp) => <IconButton {...tp} icon="more" label={`More actions for ${a.artist}`} size="sm" />} />
          </div>
          <Link className="tile__link tile__title truncate" to={`/library?view=albums&artist=${encodeURIComponent(a.artist)}`}>{a.artist}</Link>
          <span className="tile__sub">{plural(a.album_count, "album")} · {plural(a.track_count, "track")}</span>
        </div>
      ))}
    </div>
  );
}


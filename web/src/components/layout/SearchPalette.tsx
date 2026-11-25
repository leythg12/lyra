import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { useNavigate } from "react-router-dom";
import type { Track } from "@lyra/api-types";
import { tracksApi } from "@/api/endpoints";
import { useAlbums, useArtists, usePlaylists, primeTracks } from "@/api/hooks";
import { Artwork, Icon, Modal, Spinner, type IconName } from "@/components/ui";
import { cx } from "@/lib/misc";
import { formatDuration } from "@/lib/format";
import { usePreview } from "./PreviewPlayer";

interface Result { id: string; kind: "track" | "album" | "artist" | "playlist"; title: string; sub: string; art?: string | null; seed: string; go: () => void; icon: IconName }

const MAX = 5;

/** Global ⌘K / Ctrl+K search across tracks, albums, artists and playlists (combobox pattern). */
export function SearchPalette({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [q, setQ] = useState("");
  const [tracks, setTracks] = useState<Track[]>([]);
  const [loading, setLoading] = useState(false);
  const [active, setActive] = useState(0);
  const navigate = useNavigate();
  const preview = usePreview();
  const inputRef = useRef<HTMLInputElement>(null);
  const { data: artists } = useArtists();
  const { data: albums } = useAlbums();
  const { data: playlists } = usePlaylists();

  useEffect(() => { if (open) { setQ(""); setTracks([]); setActive(0); } }, [open]);

  useEffect(() => {
    const term = q.trim();
    if (!open || term.length < 1) { setTracks([]); return; }
    let alive = true;
    setLoading(true);
    const t = setTimeout(() => {
      tracksApi.list({ q: term, limit: MAX, sort: "title" })
        .then((r) => { if (alive) { setTracks(r.items); primeTracks(r.items); } })
        .catch(() => { if (alive) setTracks([]); })
        .finally(() => { if (alive) setLoading(false); });
    }, 160);
    return () => { alive = false; clearTimeout(t); };
  }, [q, open]);

  const go = (path: string) => { onClose(); navigate(path); };

  const groups = useMemo(() => {
    const term = q.trim().toLowerCase();
    if (!term) return [];
    const m = (s: string | null | undefined) => !!s && s.toLowerCase().includes(term);
    const out: { label: string; items: Result[] }[] = [];
    if (tracks.length) out.push({
      label: "Tracks",
      items: tracks.map((t) => ({
        id: `t-${t.id}`, kind: "track", title: t.title, sub: `${t.artist} · ${formatDuration(t.duration_ms)}`, art: t.artwork_url,
        seed: `${t.album}${t.artist}`, icon: "music",
        go: () => { preview.play(t); go(`/library?q=${encodeURIComponent(t.title)}`); },
      })),
    });
    const al = (albums ?? []).filter((a) => m(a.album) || m(a.artist)).slice(0, MAX);
    if (al.length) out.push({
      label: "Albums",
      items: al.map((a) => ({
        id: `al-${a.artist}-${a.album}`, kind: "album", title: a.album, sub: a.artist, art: a.artwork_url, seed: `${a.album}${a.artist}`, icon: "disc",
        go: () => go(`/library?view=tracks&album=${encodeURIComponent(a.album)}&artist=${encodeURIComponent(a.artist)}`),
      })),
    });
    const ar = (artists ?? []).filter((a) => m(a.artist)).slice(0, MAX);
    if (ar.length) out.push({
      label: "Artists",
      items: ar.map((a) => ({
        id: `ar-${a.artist}`, kind: "artist", title: a.artist, sub: `${a.album_count} albums · ${a.track_count} tracks`, seed: a.artist, icon: "user",
        go: () => go(`/library?view=albums&artist=${encodeURIComponent(a.artist)}`),
      })),
    });
    const pl = (playlists ?? []).filter((p) => m(p.name) || m(p.description)).slice(0, MAX);
    if (pl.length) out.push({
      label: "Playlists",
      items: pl.map((p) => ({
        id: `pl-${p.id}`, kind: "playlist", title: p.name, sub: `${p.track_count} tracks`, art: p.artwork_url, seed: p.name, icon: "playlist",
        go: () => go(`/playlists/${encodeURIComponent(p.id)}`),
      })),
    });
    return out;
  }, [q, tracks, albums, artists, playlists]); // eslint-disable-line react-hooks/exhaustive-deps

  const flat = groups.flatMap((g) => g.items);
  useEffect(() => { setActive(0); }, [q]);

  const onKey = (e: KeyboardEvent) => {
    if (e.key === "ArrowDown") { e.preventDefault(); setActive((a) => Math.min(flat.length - 1, a + 1)); }
    else if (e.key === "ArrowUp") { e.preventDefault(); setActive((a) => Math.max(0, a - 1)); }
    else if (e.key === "Enter") {
      e.preventDefault();
      if (flat[active]) flat[active].go();
      else if (q.trim()) go(`/library?q=${encodeURIComponent(q.trim())}`);
    }
  };

  useEffect(() => {
    document.getElementById(`sp-${active}`)?.scrollIntoView({ block: "nearest" });
  }, [active]);

  let idx = -1;
  return (
    <Modal open={open} onClose={onClose} title={<span className="sr-only">Search LYRA</span>} size="md" initialFocus={inputRef} className="palette">
      <div className="palette__input">
        <Icon name="search" size={20} />
        <input
          ref={inputRef}
          value={q}
          onChange={(e) => setQ(e.target.value)}
          onKeyDown={onKey}
          placeholder="Search tracks, albums, artists, playlists"
          aria-label="Search"
          role="combobox"
          aria-expanded={flat.length > 0}
          aria-controls="sp-list"
          aria-activedescendant={flat[active] ? `sp-${active}` : undefined}
          autoComplete="off"
          spellCheck={false}
        />
        {loading && <Spinner size={16} />}
      </div>
      <div id="sp-list" role="listbox" aria-label="Search results" className="palette__results">
        {q.trim() && !loading && flat.length === 0 && <p className="palette__empty">No results for “{q.trim()}”. Press Enter to search the library.</p>}
        {!q.trim() && <p className="palette__empty">Type to search. Use <kbd><Icon name="arrowUp" size={12} title="Up" /></kbd> <kbd><Icon name="arrowDown" size={12} title="Down" /></kbd> to move, <kbd>Enter</kbd> to open.</p>}
        {groups.map((g) => (
          <div key={g.label} role="group" aria-label={g.label}>
            <div className="palette__group">{g.label}</div>
            {g.items.map((r) => {
              idx++;
              const i = idx;
              return (
                <div
                  key={r.id}
                  id={`sp-${i}`}
                  role="option"
                  aria-selected={i === active}
                  className={cx("palette__item", i === active && "is-active")}
                  onMouseEnter={() => setActive(i)}
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => r.go()}
                >
                  <Artwork src={r.art} seed={r.seed} size={36} rounded={r.kind === "artist" ? "full" : "sm"} icon={r.icon} showInitials={r.kind === "artist"} />
                  <div className="stack gap-1 grow" style={{ minWidth: 0, gap: 0 }}>
                    <span className="truncate">{r.title}</span>
                    <span className="t-xs t-muted truncate">{r.sub}</span>
                  </div>
                  <span className="t-xs t-faint">{r.kind === "track" ? "Play preview" : r.kind}</span>
                </div>
              );
            })}
          </div>
        ))}
      </div>
    </Modal>
  );
}

import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import type { PlaylistSummary } from "@lyra/api-types";
import { playlistsApi } from "@/api/endpoints";
import { keys, usePlaylists } from "@/api/hooks";
import { invalidate } from "@/api/query";
import { errorMessage } from "@/api/client";
import { PageHeader } from "@/components/layout/AppShell";
import { Artwork, Badge, Button, ConfirmDialog, EmptyState, ErrorState, Icon, IconButton, Menu, SkeletonCards, useToast } from "@/components/ui";
import { ImportPlaylistDialog, PlaylistFormDialog } from "@/components/PlaylistDialogs";
import { formatLongDuration, plural } from "@/lib/format";
import { downloadUrl } from "@/lib/misc";

export default function PlaylistsPage() {
  const { data, isLoading, error, refetch } = usePlaylists();
  const toast = useToast();
  const navigate = useNavigate();
  const [creating, setCreating] = useState(false);
  const [importing, setImporting] = useState(false);
  const [editing, setEditing] = useState<PlaylistSummary | null>(null);
  const [deleting, setDeleting] = useState<PlaylistSummary | null>(null);

  const duplicate = async (p: PlaylistSummary) => {
    try {
      const c = await playlistsApi.duplicate(p.id);
      invalidate(keys.playlists, keys.stats);
      toast.success(`Duplicated as “${c.name}”`);
    } catch (e) { toast.error("Couldn't duplicate", errorMessage(e)); }
  };
  const remove = async () => {
    if (!deleting) return;
    try {
      await playlistsApi.remove(deleting.id);
      invalidate(keys.playlists, keys.stats);
      toast.success("Playlist deleted");
    } catch (e) { toast.error("Couldn't delete", errorMessage(e)); }
    setDeleting(null);
  };

  return (
    <div className="page-enter">
      <PageHeader title="Playlists" actions={<>
        <Button icon="import" variant="ghost" onClick={() => setImporting(true)}>Import</Button>
        <Button icon="plus" variant="primary" onClick={() => setCreating(true)}>New playlist</Button>
      </>} />
      {isLoading ? <SkeletonCards /> : error && !data ? <ErrorState error={error} onRetry={refetch} /> : !data?.length ? (
        <EmptyState icon="playlist" title="No playlists yet" action={<>
          <Button variant="primary" icon="plus" onClick={() => setCreating(true)}>New playlist</Button>
          <Button icon="import" onClick={() => setImporting(true)}>Import .m3u8</Button>
        </>}>Create a playlist, build one from an album or artist in your library, or let a smart playlist fill itself.</EmptyState>
      ) : (
        <div className="grid-cards">
          {data.map((p) => (
            <div className="tile" key={p.id}>
              <div className="tile__art">
                <Artwork src={p.artwork_url} seed={p.name + p.id} icon={p.smart_rules ? "sparkles" : "playlist"} rounded="md" />
              </div>
              <div className="tile__menu">
                <Menu label={`Actions for ${p.name}`} items={[
                  { label: "Open", icon: "list", onSelect: () => navigate(`/playlists/${encodeURIComponent(p.id)}`) },
                  { label: "Edit details…", icon: "edit", onSelect: () => setEditing(p) },
                  { label: "Duplicate", icon: "copy", onSelect: () => void duplicate(p) },
                  { label: "Export .m3u8", icon: "download", onSelect: () => downloadUrl(playlistsApi.exportUrl(p.id, "m3u8")) },
                  { label: "Export .json", icon: "download", onSelect: () => downloadUrl(playlistsApi.exportUrl(p.id, "json")) },
                  { label: "Delete", icon: "trash", danger: true, separatorBefore: true, onSelect: () => setDeleting(p) },
                ]} trigger={(tp) => <IconButton {...tp} icon="more" label={`More actions for ${p.name}`} size="sm" />} />
              </div>
              <Link to={`/playlists/${encodeURIComponent(p.id)}`} className="tile__link tile__title truncate">{p.name}</Link>
              <span className="tile__sub row gap-2">
                {p.smart_rules && <Badge tone="accent"><Icon name="sparkles" size={10} />Smart</Badge>}
                <span className="truncate">{plural(p.track_count, "track")}{p.duration_ms ? ` · ${formatLongDuration(p.duration_ms)}` : ""}</span>
              </span>
            </div>
          ))}
        </div>
      )}
      <PlaylistFormDialog open={creating} onClose={() => setCreating(false)} onSaved={(p) => navigate(`/playlists/${encodeURIComponent(p.id)}`)} />
      <PlaylistFormDialog open={!!editing} playlist={editing} onClose={() => setEditing(null)} />
      <ImportPlaylistDialog open={importing} onClose={() => setImporting(false)} />
      <ConfirmDialog open={!!deleting} onClose={() => setDeleting(null)} onConfirm={remove} danger confirmLabel="Delete playlist"
        title={`Delete “${deleting?.name ?? ""}”?`}>
        The tracks stay in your library. Devices remove this playlist on their next sync.
      </ConfirmDialog>
    </div>
  );
}

import { useState } from "react";
import type { Track } from "@lyra/api-types";
import { libraryApi, tracksApi } from "@/api/endpoints";
import { keys } from "@/api/hooks";
import { invalidate, useQuery } from "@/api/query";
import { errorMessage } from "@/api/client";
import { PageHeader } from "@/components/layout/AppShell";
import { Badge, Card, ConfirmDialog, EmptyState, ErrorState, SkeletonRows, useToast } from "@/components/ui";
import { TrackRow } from "@/components/TrackTable";
import { formatDateTime, plural } from "@/lib/format";

export default function DuplicatesPage() {
  const toast = useToast();
  const { data: groups, isLoading, error, refetch } = useQuery(keys.duplicates, libraryApi.duplicates);
  const [deleting, setDeleting] = useState<Track | null>(null);

  const remove = async () => {
    if (!deleting) return;
    try {
      await tracksApi.remove(deleting.id);
      toast.success("Track deleted");
      invalidate("library:", "tracks:", "playlist");
    } catch (e) {
      toast.error("Couldn't delete", errorMessage(e));
    }
    setDeleting(null);
  };

  return (
    <div className="page-enter">
      <PageHeader title="Duplicates" back={{ to: "/library", label: "Library" }}
        subtitle="Identical files (same SHA-256) or the same song uploaded twice (same title + artist, length within 2 s)." />
      {isLoading ? <Card><SkeletonRows rows={6} /></Card> : error && !groups ? <ErrorState error={error} onRetry={refetch} /> : !groups?.length ? (
        <Card><EmptyState icon="check" title="No duplicates found">Your library is tidy.</EmptyState></Card>
      ) : (
        <div className="stack gap-4">
          <p className="t-small t-muted">{plural(groups.length, "group")} found. Keep the best copy and delete the rest.</p>
          {groups.map((g, i) => (
            <Card key={i} aria-label={`Duplicate group ${i + 1}`}>
              <div className="row gap-2" style={{ marginBottom: 8 }}>
                <Badge tone={g.reason === "same_hash" ? "danger" : "warning"}>{g.reason === "same_hash" ? "Identical file" : "Same song"}</Badge>
                <span className="t-small t-muted truncate">{g.tracks[0]?.artist} — {g.tracks[0]?.title}</span>
              </div>
              <div className="list" role="table" aria-label="Duplicate tracks">
                {g.tracks.map((t) => (
                  <TrackRow key={t.id} track={t} actions={{
                    onDelete: (x) => setDeleting(x),
                    extraItems: (x) => [{ label: `Added ${formatDateTime(x.created_at)}`, icon: "clock", disabled: true, onSelect: () => {} }],
                  }} />
                ))}
              </div>
            </Card>
          ))}
        </div>
      )}
      <ConfirmDialog open={!!deleting} onClose={() => setDeleting(null)} onConfirm={remove} danger confirmLabel="Delete"
        title={`Delete this copy of “${deleting?.title ?? ""}”?`}>
        This copy ({deleting?.format.toUpperCase()}) is removed from LYRA Cloud and from any playlists that use it.
      </ConfirmDialog>
    </div>
  );
}

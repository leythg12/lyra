import { memo } from "react";
import type { Track } from "@lyra/api-types";
import { Artwork, Checkbox, Icon, IconButton, Menu, type MenuItem } from "@/components/ui";
import { FormatBadge, PreviewButton } from "@/components/music";
import { usePreview } from "@/components/layout/PreviewPlayer";
import { formatBytes, formatDuration } from "@/lib/format";
import { cx } from "@/lib/misc";

export type SortKey = "title" | "artist" | "album" | "created_at" | "duration" | "size";

export interface TrackActions {
  onEdit?: (t: Track) => void;
  onAddToPlaylist?: (t: Track) => void;
  onDelete?: (t: Track) => void;
  extraItems?: (t: Track) => MenuItem[];
}

export function TrackTableHead({ sort, order, onSort, selectable, allSelected, someSelected, onSelectAll }: {
  sort?: SortKey; order?: "asc" | "desc"; onSort?: (k: SortKey) => void;
  selectable?: boolean; allSelected?: boolean; someSelected?: boolean; onSelectAll?: (v: boolean) => void;
}) {
  const H = ({ k, children, className }: { k: SortKey; children: React.ReactNode; className?: string }) =>
    onSort ? (
      <button className={className} onClick={() => onSort(k)} aria-label={`Sort by ${String(children)}`} aria-pressed={sort === k}>
        {children}{sort === k && <Icon name={order === "desc" ? "chevronDown" : "chevronUp"} size={12} />}
      </button>
    ) : <span className={className}>{children}</span>;
  return (
    <div className={cx("list-head track-grid", selectable && "track-grid--select")} role="row">
      {selectable && <Checkbox label="Select all" checked={!!allSelected} indeterminate={!allSelected && someSelected} onChange={(v) => onSelectAll?.(v)} />}
      <H k="title">Title</H>
      <H k="album" className="hide-mobile">Album</H>
      <H k="size" className="hide-mobile">Format</H>
      <H k="duration" className="t-right">Time</H>
      <span />
    </div>
  );
}

export const TrackRow = memo(function TrackRow({ track, selectable, selected, onSelect, actions, index, leading }: {
  track: Track; selectable?: boolean; selected?: boolean; onSelect?: (id: string, v: boolean, shift: boolean) => void;
  actions?: TrackActions; index?: number; leading?: React.ReactNode;
}) {
  const p = usePreview();
  const items: MenuItem[] = [
    { label: p.isCurrent(track.id) && p.playing ? "Pause preview" : "Preview in browser", icon: "play", onSelect: () => (p.isCurrent(track.id) ? p.toggle() : p.play(track)) },
    ...(actions?.onAddToPlaylist ? [{ label: "Add to playlist…", icon: "playlist" as const, onSelect: () => actions.onAddToPlaylist!(track) }] : []),
    ...(actions?.onEdit ? [{ label: "Edit details…", icon: "edit" as const, onSelect: () => actions.onEdit!(track) }] : []),
    ...(actions?.extraItems?.(track) ?? []),
    ...(actions?.onDelete ? [{ label: "Delete from library", icon: "trash" as const, danger: true, separatorBefore: true, onSelect: () => actions.onDelete!(track) }] : []),
  ];
  return (
    <div
      className={cx("list-row track-grid", selectable && "track-grid--select", selected && "is-selected", p.isCurrent(track.id) && "is-current")}
      role="row"
      aria-selected={selectable ? selected : undefined}
      onDoubleClick={() => p.play(track)}
    >
      {selectable && <Checkbox label={`Select ${track.title}`} checked={!!selected} onChange={(v, shift) => onSelect?.(track.id, v, shift)} />}
      <div className="row gap-3" style={{ minWidth: 0 }}>
        {leading}
        <div className="track-art">
          <Artwork src={track.artwork_url} seed={`${track.album}${track.artist}`} size={40} />
          <PreviewButton track={track} className="track-art__play" />
        </div>
        <div className="stack" style={{ gap: 0, minWidth: 0 }}>
          <span className="list-row__title truncate">
            {index !== undefined && <span className="t-faint t-tabular track-index">{index + 1}</span>}
            {track.title}
          </span>
          <span className="list-row__sub truncate">{track.artist}{track.status === "corrupt" && <span className="t-danger"> · corrupt</span>}</span>
        </div>
      </div>
      <span className="list-row__sub truncate hide-mobile">{track.album}</span>
      <span className="row gap-2 hide-mobile"><FormatBadge format={track.format} /><span className="t-xs t-faint t-tabular">{formatBytes(track.size_bytes)}</span></span>
      <span className="t-small t-muted t-tabular t-right">{formatDuration(track.duration_ms)}</span>
      <div className="list-row__actions">
        <Menu
          label={`Actions for ${track.title}`}
          items={items}
          trigger={(tp) => <IconButton {...tp} icon="more" label={`More actions for ${track.title}`} size="sm" />}
        />
      </div>
    </div>
  );
});

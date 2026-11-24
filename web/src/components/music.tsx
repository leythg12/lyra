import { Link } from "react-router-dom";
import type { AudioFormat, Device, Track } from "@lyra/api-types";
import { useTrack } from "@/api/hooks";
import { formatDuration, formatRelative } from "@/lib/format";
import { livePosition, useNow } from "@/lib/live";
import { Artwork, Badge, EqBars, Icon, IconButton, ProgressBar, StatusDot } from "@/components/ui";
import { usePreview } from "@/components/layout/PreviewPlayer";
import { cx } from "@/lib/misc";

const LOSSLESS: AudioFormat[] = ["flac", "wav"];

export function FormatBadge({ format }: { format: AudioFormat }) {
  return <Badge tone={LOSSLESS.includes(format) ? "accent" : "neutral"} title={LOSSLESS.includes(format) ? "Lossless" : undefined}>{format}</Badge>;
}

export function PreviewButton({ track, size = "sm", className }: { track: Track; size?: "sm" | "md"; className?: string }) {
  const p = usePreview();
  const current = p.isCurrent(track.id);
  const playing = current && p.playing;
  return (
    <IconButton
      icon={playing ? "pause" : "play"}
      label={playing ? `Pause preview of ${track.title}` : `Preview ${track.title} in browser`}
      size={size}
      className={className}
      active={current}
      onClick={(e) => { e.stopPropagation(); if (current) p.toggle(); else p.play(track); }}
    />
  );
}

/** Compact row for dashboard lists. */
export function MiniTrackRow({ track, meta }: { track: Track; meta?: React.ReactNode }) {
  const p = usePreview();
  return (
    <div className={cx("mini-row", p.isCurrent(track.id) && "is-current")}>
      <Artwork src={track.artwork_url} seed={`${track.album}${track.artist}`} size={40} />
      <div className="stack grow" style={{ gap: 0, minWidth: 0 }}>
        <span className="truncate mini-row__title">{track.title}</span>
        <span className="truncate t-xs t-muted">{track.artist} — {track.album}</span>
      </div>
      {meta && <span className="t-xs t-faint shrink-0">{meta}</span>}
      <PreviewButton track={track} className="row-hover" />
    </div>
  );
}

export function deviceStatus(d: Device): { status: "online" | "offline" | "warning"; label: string } {
  if (d.status === "offline") return { status: "offline", label: d.last_seen_at ? `Offline · seen ${formatRelative(d.last_seen_at)}` : "Offline · never seen" };
  if (d.state?.errors?.length || d.state?.sync.last_result === "failed") return { status: "warning", label: "Online · needs attention" };
  return { status: "online", label: "Online" };
}

export function contextLabel(ctx: string | null): string | null {
  if (!ctx) return null;
  if (ctx === "library") return "Library";
  const [kind, ...rest] = ctx.split(":");
  const v = rest.join(":");
  if (kind === "album") return `Album · ${v}`;
  if (kind === "artist") return `Artist · ${v}`;
  if (kind === "playlist") return "Playlist";
  return null;
}

/** Now-playing summary for one device (dashboard + device detail). */
export function DeviceNowPlaying({ device, large }: { device: Device; large?: boolean }) {
  const pb = device.state?.playback;
  const { data: track, isLoading } = useTrack(pb?.track_id ?? null);
  const now = useNow(1000, pb?.state === "playing" && device.status === "online");
  if (!pb || !pb.track_id) {
    return (
      <div className="np np--idle">
        <Artwork seed={device.id} size={large ? 96 : 56} icon="speaker" />
        <div className="stack gap-1">
          <span className="t-muted">{device.status === "online" ? "Nothing playing" : "Device offline"}</span>
          {device.state && <span className="t-xs t-faint">Output: {device.state.audio.output === "bluetooth" ? device.state.audio.bluetooth?.name ?? "Bluetooth" : "Analog (3.5 mm)"}</span>}
        </div>
      </div>
    );
  }
  const pos = livePosition(pb, device.last_seen_at, now);
  const dur = pb.duration_ms ?? track?.duration_ms ?? 0;
  const ctx = contextLabel(pb.context);
  return (
    <div className={cx("np", large && "np--large")}>
      <Artwork src={track?.artwork_url} seed={`${track?.album ?? ""}${track?.artist ?? ""}`} size={large ? 160 : 56} rounded={large ? "lg" : "md"} />
      <div className="stack gap-2 grow" style={{ minWidth: 0 }}>
        <div className="row gap-2">
          {pb.state === "playing" ? <EqBars /> : <Icon name="pause" size={12} />}
          <span className="eyebrow">{pb.state === "playing" ? "Now playing" : pb.state === "paused" ? "Paused" : "Stopped"}{ctx ? ` · ${ctx}` : ""}</span>
        </div>
        <div className="stack" style={{ gap: 2, minWidth: 0 }}>
          <span className={cx("np__title truncate", large && "t-heading")}>{isLoading ? "Loading…" : track?.title ?? "Unknown track"}</span>
          <span className="t-small t-muted truncate">{track ? `${track.artist} — ${track.album}` : " "}</span>
        </div>
        <div className="np__progress">
          <ProgressBar value={pos} max={dur || 1} size="sm" tone="neutral" label="Playback progress" />
          <div className="row row--between t-xs t-faint t-tabular"><span>{formatDuration(pos)}</span><span>{formatDuration(dur)}</span></div>
        </div>
      </div>
    </div>
  );
}

export function DeviceTitle({ device, link = true }: { device: Device; link?: boolean }) {
  const st = deviceStatus(device);
  const name = <span className="device-title__name truncate">{device.name}</span>;
  return (
    <div className="device-title">
      <span className="device-title__icon"><Icon name="speaker" size={20} /></span>
      <div className="stack" style={{ gap: 2, minWidth: 0 }}>
        {link ? <Link to={`/devices/${encodeURIComponent(device.id)}`} className="device-title__link">{name}</Link> : name}
        <StatusDot status={st.status} label={st.label} pulse />
      </div>
    </div>
  );
}

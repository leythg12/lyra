import { Link } from "react-router-dom";
import { useDevices, useTrack, keys } from "@/api/hooks";
import { devicesApi } from "@/api/endpoints";
import { invalidate } from "@/api/query";
import { errorMessage } from "@/api/client";
import { featuredDevice, livePosition, useNow } from "@/lib/live";
import { formatDuration } from "@/lib/format";
import { Artwork, IconButton, ProgressBar, Slider, EqBars, useToast } from "@/components/ui";
import { usePreview } from "./PreviewPlayer";

/** Persistent bottom dock: browser preview player, or "Now playing on <device>". */
export function Dock() {
  const preview = usePreview();
  const { data: devices } = useDevices();
  const device = featuredDevice(devices);
  if (preview.track) return <PreviewDock />;
  if (device) return <DeviceDock deviceId={device.id} />;
  return null;
}

function PreviewDock() {
  const p = usePreview();
  const t = p.track!;
  return (
    <div className="dock" role="region" aria-label="Preview player">
      <div className="dock__inner">
        <div className="dock__track">
          <Artwork src={t.artwork_url} seed={`${t.album}${t.artist}`} size={44} />
          <div className="stack gap-1 grow" style={{ minWidth: 0 }}>
            <span className="dock__title truncate">{t.title}</span>
            <span className="dock__sub truncate">
              {p.error ? <span className="t-danger">{p.error}</span> : <>{t.artist} · <span className="t-accent">Preview in browser</span></>}
            </span>
          </div>
        </div>
        <div className="dock__center">
          <IconButton icon={p.playing ? "pause" : "play"} label={p.playing ? "Pause preview" : "Play preview"} variant="accent" onClick={p.toggle} loading={p.loading && !p.playing} />
          <div className="dock__seek hide-mobile">
            <span className="t-xs t-faint t-tabular">{formatDuration(p.position * 1000)}</span>
            <Slider label="Seek" value={p.position} max={p.duration || 1} step={0.5} onChange={p.seek} />
            <span className="t-xs t-faint t-tabular">{formatDuration(p.duration * 1000)}</span>
          </div>
        </div>
        <div className="dock__right">
          <IconButton icon="close" label="Close preview" onClick={p.stop} />
        </div>
      </div>
      <div className="dock__mobile-progress show-mobile"><ProgressBar value={p.position} max={p.duration || 1} size="sm" tone="neutral" label="Preview progress" /></div>
    </div>
  );
}

function DeviceDock({ deviceId }: { deviceId: string }) {
  const { data: devices } = useDevices();
  const toast = useToast();
  const device = devices?.find((d) => d.id === deviceId);
  const pb = device?.state?.playback;
  const { data: track } = useTrack(pb?.track_id ?? null);
  const now = useNow(1000, pb?.state === "playing");
  if (!device || !pb) return null;
  const pos = livePosition(pb, device.last_seen_at, now);
  const dur = pb.duration_ms ?? track?.duration_ms ?? 0;
  const send = async (type: "toggle" | "next" | "previous") => {
    try {
      await devicesApi.command(device.id, type, {});
      invalidate(keys.devices, keys.commands(device.id));
    } catch (e) {
      toast.error("Command failed", errorMessage(e));
    }
  };
  return (
    <div className="dock dock--device" role="region" aria-label={`Now playing on ${device.name}`}>
      <div className="dock__inner">
        <Link to={`/devices/${encodeURIComponent(device.id)}`} className="dock__track">
          <Artwork src={track?.artwork_url} seed={`${track?.album ?? ""}${track?.artist ?? ""}`} size={44} />
          <div className="stack gap-1 grow" style={{ minWidth: 0 }}>
            <span className="dock__title truncate">{track?.title ?? "Loading…"}</span>
            <span className="dock__sub truncate">
              <EqBars playing={pb.state === "playing"} /> Playing on <strong>{device.name}</strong>
            </span>
          </div>
        </Link>
        <div className="dock__center">
          <IconButton icon="previous" label="Previous" className="hide-mobile" onClick={() => send("previous")} />
          <IconButton icon={pb.state === "playing" ? "pause" : "play"} label={pb.state === "playing" ? "Pause" : "Play"} variant="accent" onClick={() => send("toggle")} />
          <IconButton icon="next" label="Next" onClick={() => send("next")} />
          <div className="dock__seek hide-mobile">
            <span className="t-xs t-faint t-tabular">{formatDuration(pos)}</span>
            <ProgressBar value={pos} max={dur || 1} size="sm" tone="neutral" label="Playback progress" />
            <span className="t-xs t-faint t-tabular">{formatDuration(dur)}</span>
          </div>
        </div>
        <div className="dock__right hide-mobile">
          <span className="t-xs t-faint">Vol {pb.volume}</span>
        </div>
      </div>
      <div className="dock__mobile-progress show-mobile"><ProgressBar value={pos} max={dur || 1} size="sm" tone="neutral" label="Playback progress" /></div>
    </div>
  );
}

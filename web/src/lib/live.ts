import { useEffect, useState } from "react";
import type { Device, DeviceState } from "@lyra/api-types";

/** Re-render every `ms` while `active`. */
export function useNow(ms = 1000, active = true): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    const id = setInterval(() => setNow(Date.now()), ms);
    return () => clearInterval(id);
  }, [ms, active]);
  return now;
}

/**
 * Playback position extrapolated from the last heartbeat. The device reports `position_ms` at
 * `last_seen_at`; while playing we add elapsed wall time (capped, clamped to the duration).
 */
export function livePosition(playback: DeviceState["playback"], lastSeenAt: string | null, now = Date.now()): number {
  let pos = playback.position_ms;
  if (playback.state === "playing" && lastSeenAt) {
    const delta = now - Date.parse(lastSeenAt);
    if (Number.isFinite(delta) && delta > 0) pos += Math.min(delta, 60_000);
  }
  if (playback.duration_ms) pos = Math.min(pos, playback.duration_ms);
  return Math.max(0, pos);
}

/** The device to feature in the mini player: playing first, then paused with a track. */
export function featuredDevice(devices: Device[] | undefined): Device | null {
  if (!devices) return null;
  const online = devices.filter((d) => d.status === "online" && d.state?.playback.track_id);
  return online.find((d) => d.state!.playback.state === "playing") ?? null;
}

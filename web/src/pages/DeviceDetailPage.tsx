import { useEffect, useState, type FormEvent } from "react";
import { useNavigate, useParams } from "react-router-dom";
import type { Command, CommandPayloads, CommandType, DeletionPolicy, Device, RepeatMode, SyncReport } from "@lyra/api-types";
import { devicesApi } from "@/api/endpoints";
import { keys, useCommands, useDevice, usePlaylists } from "@/api/hooks";
import { invalidate } from "@/api/query";
import { errorMessage, isApiError } from "@/api/client";
import { PageHeader } from "@/components/layout/AppShell";
import {
  Badge, Button, Card, CardHeader, ConfirmDialog, EmptyState, ErrorState, Icon, IconButton, Input, ProgressBar, Segmented, Select,
  SkeletonRows, Slider, StatusDot, useToast, type Tone,
} from "@/components/ui";
import { DeviceNowPlaying, deviceStatus } from "@/components/music";
import { formatBytes, formatDateTime, formatRelative, formatUptime, plural } from "@/lib/format";
import { HOT_TEMP_C, systemWarnings } from "@/lib/misc";

const CMD_LABEL: Record<CommandType, string> = {
  play: "Play", pause: "Pause", toggle: "Play/Pause", stop: "Stop", next: "Next", previous: "Previous", set_volume: "Volume",
  seek: "Seek", play_playlist: "Play playlist", set_shuffle: "Shuffle", set_repeat: "Repeat", set_output: "Output", sync_now: "Sync now",
};
const CMD_TONE: Record<Command["status"], Tone> = { pending: "neutral", delivered: "accent", done: "success", failed: "danger", expired: "warning" };

export default function DeviceDetailPage() {
  const { id = "" } = useParams();
  const { data, isLoading, error, refetch } = useDevice(id);
  if (isLoading) return <div className="page-enter"><SkeletonRows rows={6} /></div>;
  if (error && !data) {
    if (isApiError(error) && error.status === 404) return <EmptyState icon="speaker" title="Device not found">It may have been removed from your account.</EmptyState>;
    return <ErrorState error={error} onRetry={refetch} />;
  }
  if (!data) return null;
  return <DeviceDetail device={data.device} syncs={data.recent_syncs} />;
}

function DeviceDetail({ device, syncs }: { device: Device; syncs: SyncReport[] }) {
  const st = deviceStatus(device);
  const online = device.status === "online";
  return (
    <div className="page-enter">
      <PageHeader back={{ to: "/devices", label: "Devices" }} title={device.name}
        subtitle={<span className="row gap-3 row--wrap"><StatusDot status={st.status} label={st.label} pulse /><span className="t-mono t-xs t-faint">{device.short_id}</span>{device.version && <span className="t-xs t-faint">v{device.version}</span>}</span>} />
      {!online && (
        <div className="form-warning" role="status" style={{ marginBottom: 20 }}>
          <Icon name="wifiOff" size={16} />
          <span><strong>{device.name} is offline</strong>{device.last_seen_at ? ` (last seen ${formatRelative(device.last_seen_at)})` : ""}. Remote control is unavailable until it reconnects — playback on the device itself is not affected.</span>
        </div>
      )}
      <div className="device-layout">
        <div className="stack gap-6">
          <Card aria-label="Now playing"><DeviceNowPlaying device={device} large /><RemoteControl device={device} /></Card>
          <CommandHistory device={device} />
          <SyncHistory device={device} syncs={syncs} />
        </div>
        <div className="stack gap-6">
          <SystemCard device={device} />
          <DeviceSettings device={device} />
        </div>
      </div>
    </div>
  );
}

function RemoteControl({ device }: { device: Device }) {
  const toast = useToast();
  const online = device.status === "online";
  const pb = device.state?.playback;
  const audio = device.state?.audio;
  const { data: playlists } = usePlaylists();
  const [volume, setVolume] = useState(pb?.volume ?? 50);
  const [dragging, setDragging] = useState(false);
  const [pending, setPending] = useState<CommandType | null>(null);
  const [playlistId, setPlaylistId] = useState("");
  useEffect(() => { if (!dragging && pb) setVolume(pb.volume); }, [pb?.volume]); // eslint-disable-line react-hooks/exhaustive-deps

  const send = async <T extends CommandType>(type: T, payload: CommandPayloads[T]) => {
    setPending(type);
    try {
      await devicesApi.command(device.id, type, payload);
      invalidate(keys.commands(device.id), keys.device(device.id), keys.devices);
    } catch (e) {
      if (isApiError(e) && e.code === "device_offline") toast.error(`${device.name} went offline`, "The command wasn't sent.");
      else toast.error("Command failed", errorMessage(e));
    } finally { setPending(null); }
  };
  const disabled = !online;
  const repeatNext: Record<RepeatMode, RepeatMode> = { off: "all", all: "one", one: "off" };
  const repeat = pb?.repeat ?? "off";
  const playing = pb?.state === "playing";

  return (
    <fieldset className="remote" disabled={disabled} aria-describedby={disabled ? "remote-offline" : undefined}>
      <legend className="sr-only">Remote control</legend>
      {disabled && <p id="remote-offline" className="t-xs t-faint remote__offline"><Icon name="wifiOff" size={12} style={{ display: "inline", verticalAlign: -1 }} /> Controls are disabled while the device is offline.</p>}
      <div className="remote__transport">
        <IconButton icon="shuffle" label={pb?.shuffle ? "Shuffle on" : "Shuffle off"} active={pb?.shuffle} aria-pressed={!!pb?.shuffle} disabled={disabled} loading={pending === "set_shuffle"} onClick={() => send("set_shuffle", { shuffle: !pb?.shuffle })} />
        <IconButton icon="previous" label="Previous" size="lg" disabled={disabled} onClick={() => send("previous", {})} />
        <IconButton icon={playing ? "pause" : "play"} label={playing ? "Pause" : "Play"} size="lg" variant="accent" disabled={disabled} loading={pending === "toggle"} onClick={() => send("toggle", {})} />
        <IconButton icon="next" label="Next" size="lg" disabled={disabled} onClick={() => send("next", {})} />
        <IconButton icon={repeat === "one" ? "repeatOne" : "repeat"} label={`Repeat: ${repeat}`} active={repeat !== "off"} disabled={disabled} loading={pending === "set_repeat"} onClick={() => send("set_repeat", { repeat: repeatNext[repeat] })} />
      </div>
      <div className="remote__volume">
        <Icon name={volume === 0 ? "volumeMute" : "volume"} size={18} />
        <Slider label="Volume" value={volume} disabled={disabled}
          onChange={(v) => { setDragging(true); setVolume(v); }}
          onCommit={(v) => { setDragging(false); void send("set_volume", { volume: Math.round(v) }); }} />
        <span className="t-xs t-muted t-tabular remote__vol">{volume}</span>
      </div>
      <div className="remote__row">
        <span className="field__label">Output</span>
        <Segmented<"analog" | "bluetooth"> label="Audio output" disabled={disabled} value={audio?.output ?? "analog"}
          onChange={(o) => void send("set_output", o === "bluetooth" && audio?.bluetooth?.address ? { output: o, address: audio.bluetooth.address } : { output: o })}
          options={[{ value: "analog", label: "Analog", icon: "headphones" }, { value: "bluetooth", label: audio?.bluetooth?.name ?? "Bluetooth", icon: "bluetooth" }]} />
        {audio?.output === "bluetooth" && audio.bluetooth && <span className="t-xs t-faint">{audio.bluetooth.connected ? "Connected" : "Not connected"}</span>}
      </div>
      <div className="remote__row">
        <span className="field__label">Playlist</span>
        <div className="row gap-2 grow" style={{ minWidth: 0 }}>
          <Select selectSize="sm" aria-label="Playlist to play" className="grow" value={playlistId} disabled={disabled} onChange={(e) => setPlaylistId(e.target.value)}
            options={[{ value: "", label: playlists?.length ? "Choose a playlist…" : "No playlists" }, ...(playlists ?? []).map((p) => ({ value: p.id, label: `${p.name} (${p.track_count})` }))]} />
          <Button size="sm" icon="play" disabled={disabled || !playlistId} loading={pending === "play_playlist"} onClick={() => send("play_playlist", { playlist_id: playlistId })}>Play</Button>
        </div>
      </div>
      <div className="remote__row">
        <span className="field__label">Library</span>
        <Button size="sm" icon="sync" disabled={disabled} loading={pending === "sync_now"} onClick={() => send("sync_now", {})}>Sync now</Button>
      </div>
    </fieldset>
  );
}

function describeCmd(c: Command): string {
  const p = c.payload as Record<string, unknown>;
  if (c.type === "set_volume") return `Volume ${p.volume}`;
  if (c.type === "set_shuffle") return `Shuffle ${p.shuffle ? "on" : "off"}`;
  if (c.type === "set_repeat") return `Repeat ${p.repeat}`;
  if (c.type === "set_output") return `Output → ${p.output}`;
  return CMD_LABEL[c.type] ?? c.type;
}

function CommandHistory({ device }: { device: Device }) {
  const { data, isLoading } = useCommands(device.id);
  return (
    <Card aria-labelledby="cmd-h">
      <CardHeader id="cmd-h" title="Command history" subtitle="Commands are delivered on the next heartbeat (≤ 15 s) and expire after 60 s." />
      {isLoading ? <SkeletonRows rows={3} artwork={false} /> : !data?.length ? <EmptyState compact icon="history" title="No commands yet" /> : (
        <ul className="history">
          {data.slice(0, 15).map((c) => (
            <li key={c.id} className="history__row">
              <span className="truncate">{describeCmd(c)}</span>
              <Badge tone={CMD_TONE[c.status]}>{c.status}</Badge>
              <span className="t-xs t-faint t-right">{formatRelative(c.created_at)}</span>
              {c.error && <span className="t-xs t-danger history__err">{c.error}</span>}
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}

function SyncHistory({ device, syncs }: { device: Device; syncs: SyncReport[] }) {
  const s = device.state?.sync;
  const tone: Record<string, Tone> = { ok: "success", partial: "warning", failed: "danger", never: "neutral" };
  return (
    <Card aria-labelledby="sync-h">
      <CardHeader id="sync-h" title="Sync" subtitle={s ? <>Last sync {formatRelative(s.last_sync_at)} · <Badge tone={tone[s.last_result]}>{s.last_result}</Badge>{s.pending_downloads > 0 && <> · {plural(s.pending_downloads, "download")} pending</>}</> : "No sync status reported yet."} />
      {s && s.errors.length > 0 && <div className="form-warning" style={{ marginBottom: 12 }}><Icon name="alert" size={16} /><ul className="plain">{s.errors.map((e, i) => <li key={i}>{e}</li>)}</ul></div>}
      {!syncs.length ? <EmptyState compact icon="sync" title="No sync reports yet" /> : (
        <div className="table-wrap">
          <table className="table">
            <thead><tr><th>Finished</th><th>Result</th><th className="t-right">Downloaded</th><th className="t-right">Deleted</th><th className="t-right">Data</th></tr></thead>
            <tbody>
              {syncs.map((r) => (
                <tr key={r.id}>
                  <td title={formatDateTime(r.finished_at)}>{formatRelative(r.finished_at)}</td>
                  <td><Badge tone={tone[r.result]}>{r.result}</Badge>{r.errors.length > 0 && <span className="t-xs t-danger" title={r.errors.join("\n")}> {plural(r.errors.length, "error")}</span>}</td>
                  <td className="t-right t-tabular">{r.downloaded}</td>
                  <td className="t-right t-tabular">{r.deleted}</td>
                  <td className="t-right t-tabular">{formatBytes(r.bytes)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}

function SystemCard({ device }: { device: Device }) {
  const s = device.state;
  if (!s) return <Card><CardHeader title="System" /><p className="t-small t-faint">No data yet — the device reports its state with every heartbeat.</p></Card>;
  const used = s.storage.total_bytes - s.storage.free_bytes;
  const temp = s.system.cpu_temp_c;
  const warnings = systemWarnings(s.system);
  return (
    <Card aria-labelledby="sys-h">
      <CardHeader id="sys-h" title="System" subtitle={`Reported ${formatRelative(device.last_seen_at)}`} />
      <div className="stack gap-4">
        {warnings.length > 0 && (
          <div className="row gap-2 row--wrap" role="status">
            {warnings.includes("hot") && <Badge tone="warning" title={`SoC temperature is at or above ${HOT_TEMP_C} °C. Improve airflow or add a heatsink; the Pi slows down at 80 °C.`}>Running hot</Badge>}
            {warnings.includes("throttled") && <Badge tone="danger" title="The Pi firmware reports under-voltage or CPU throttling right now. Check the power supply (5 V / 3 A).">Throttled</Badge>}
          </div>
        )}
        <div className="stack gap-2">
          <div className="row row--between t-small"><span className="row gap-2"><Icon name="storage" size={16} />Storage</span><span className="t-muted t-tabular">{formatBytes(used)} / {formatBytes(s.storage.total_bytes)}</span></div>
          <ProgressBar value={used} max={s.storage.total_bytes || 1} tone={s.storage.free_bytes / (s.storage.total_bytes || 1) < 0.1 ? "danger" : "accent"} label="Storage used" />
          <span className="t-xs t-faint">Music uses {formatBytes(s.storage.music_bytes)} · {formatBytes(s.storage.free_bytes)} free</span>
        </div>
        <div className="stack gap-2">
          <div className="row row--between t-small"><span className="row gap-2"><Icon name="memory" size={16} />Memory</span><span className="t-muted t-tabular">{formatBytes(s.system.mem_used_bytes)} / {formatBytes(s.system.mem_total_bytes)}</span></div>
          <ProgressBar value={s.system.mem_used_bytes} max={s.system.mem_total_bytes || 1} tone="neutral" label="Memory used" />
        </div>
        <dl className="kv">
          <dt>Temperature</dt><dd className={temp != null && temp >= HOT_TEMP_C ? "t-warning" : undefined}>{temp != null ? `${temp.toFixed(1)} °C` : "—"}</dd>
          <dt>Load (1 min)</dt><dd className="t-tabular">{s.system.load_1m.toFixed(2)}</dd>
          <dt>Uptime</dt><dd>{formatUptime(s.system.uptime_s)}</dd>
          <dt>Output</dt><dd>{s.audio.output === "bluetooth" ? `Bluetooth${s.audio.bluetooth ? ` · ${s.audio.bluetooth.name}` : ""}` : "Analog (3.5 mm)"}</dd>
          <dt>Library cursor</dt><dd className="t-mono">{s.sync.cursor}</dd>
          <dt>Device ID</dt><dd className="t-mono t-xs">{device.id}</dd>
          <dt>Linked</dt><dd>{formatDateTime(device.claimed_at)}</dd>
        </dl>
        {s.errors.length > 0 && (
          <div className="stack gap-1"><span className="field__label">Recent device errors</span>
            <ul className="plain t-xs t-muted">{s.errors.map((e, i) => <li key={i}>{e}</li>)}</ul></div>
        )}
      </div>
    </Card>
  );
}

function DeviceSettings({ device }: { device: Device }) {
  const toast = useToast();
  const navigate = useNavigate();
  const [name, setName] = useState(device.name);
  const [savingName, setSavingName] = useState(false);
  const [policy, setPolicy] = useState<DeletionPolicy>(device.deletion_policy);
  const [removing, setRemoving] = useState(false);
  useEffect(() => { setName(device.name); }, [device.name]);
  useEffect(() => { setPolicy(device.deletion_policy); }, [device.deletion_policy]);

  const rename = async (e: FormEvent) => {
    e.preventDefault();
    if (!name.trim() || name.trim() === device.name) return;
    setSavingName(true);
    try { await devicesApi.update(device.id, { name: name.trim() }); invalidate(keys.device(device.id), keys.devices); toast.success("Device renamed"); }
    catch (e2) { toast.error("Couldn't rename", errorMessage(e2)); }
    finally { setSavingName(false); }
  };
  const changePolicy = async (p: DeletionPolicy) => {
    const prev = policy;
    setPolicy(p);
    try { await devicesApi.update(device.id, { deletion_policy: p }); invalidate(keys.device(device.id), keys.devices); toast.success(p === "mirror" ? "Device will mirror deletions" : "Device will keep deleted tracks"); }
    catch (e) { setPolicy(prev); toast.error("Couldn't change policy", errorMessage(e)); }
  };
  const remove = async () => {
    try { await devicesApi.remove(device.id); invalidate(keys.devices, keys.stats); toast.success(`${device.name} removed`); navigate("/devices", { replace: true }); }
    catch (e) { toast.error("Couldn't remove device", errorMessage(e)); setRemoving(false); }
  };

  return (
    <Card aria-labelledby="set-h">
      <CardHeader id="set-h" title="Settings" />
      <div className="stack gap-5">
        <form className="stack gap-2" onSubmit={rename}>
          <label className="field__label" htmlFor="dev-name">Name</label>
          <div className="row gap-2">
            <Input id="dev-name" value={name} onChange={(e) => setName(e.target.value)} maxLength={60} />
            <Button type="submit" loading={savingName} disabled={!name.trim() || name.trim() === device.name}>Save</Button>
          </div>
        </form>
        <div className="stack gap-2">
          <span className="field__label" id="policy-l">When a track is deleted in the cloud</span>
          <Segmented<DeletionPolicy> label="Deletion policy" value={policy} onChange={changePolicy}
            options={[{ value: "keep", label: "Keep on device" }, { value: "mirror", label: "Mirror deletion" }]} />
          <p className="t-xs t-faint">
            {policy === "keep"
              ? "Keep (recommended): the file stays on the device and remains playable, marked as deleted in the cloud. Nothing is ever lost offline."
              : "Mirror: the device deletes its local file too, keeping it an exact copy of your cloud library and freeing space."}
          </p>
        </div>
        <div className="divider" />
        <div className="stack gap-2">
          <span className="field__label">Remove device</span>
          <p className="t-xs t-faint">Unlinks it from your account. The device keeps its local music and shows a new claim code.</p>
          <div><Button variant="danger" icon="trash" onClick={() => setRemoving(true)}>Remove device</Button></div>
        </div>
      </div>
      <ConfirmDialog open={removing} onClose={() => setRemoving(false)} onConfirm={remove} danger confirmLabel="Remove" title={`Remove ${device.name}?`}>
        The device will no longer sync or accept remote commands from this account. You can link it again with a new claim code.
      </ConfirmDialog>
    </Card>
  );
}

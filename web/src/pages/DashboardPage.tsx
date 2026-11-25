import { Link } from "react-router-dom";
import type { Device } from "@lyra/api-types";
import { useDevices, useRecent, useStats } from "@/api/hooks";
import { PageHeader } from "@/components/layout/AppShell";
import { Badge, ButtonLink, Card, CardHeader, EmptyState, ErrorState, Icon, Skeleton, SkeletonRows, StatusDot, type IconName } from "@/components/ui";
import { DeviceNowPlaying, DeviceTitle, MiniTrackRow } from "@/components/music";
import { useAuth } from "@/auth/AuthContext";
import { formatBytes, formatRelative, plural } from "@/lib/format";

const REFRESH = 10_000;

function greeting() {
  const h = new Date().getHours();
  return h < 5 ? "Good night" : h < 12 ? "Good morning" : h < 18 ? "Good afternoon" : "Good evening";
}

function Stat({ icon, label, value, meta, to }: { icon: IconName; label: string; value: React.ReactNode; meta?: React.ReactNode; to?: string }) {
  const body = (
    <div className="stat">
      <span className="stat__label"><Icon name={icon} size={14} />{label}</span>
      <span className="stat__value">{value}</span>
      {meta && <span className="stat__meta">{meta}</span>}
    </div>
  );
  return (
    <Card className={to ? "card--interactive stat-card" : "stat-card"} as="div">
      {to ? <Link to={to} className="stat-card__link">{body}</Link> : body}
    </Card>
  );
}

export function DashboardPage() {
  const { user } = useAuth();
  const stats = useStats({ refetchInterval: REFRESH });
  const recent = useRecent({ refetchInterval: REFRESH });
  const devices = useDevices({ refetchInterval: REFRESH });
  const s = stats.data;
  const offline = s ? s.device_count - s.online_device_count : 0;

  return (
    <div className="page-enter">
      <PageHeader
        eyebrow={greeting()}
        title={user?.name ? `Welcome back, ${user.name.split(" ")[0]}` : "Dashboard"}
        actions={<ButtonLink to="/upload" variant="primary" icon="upload">Upload music</ButtonLink>}
      />

      <section aria-label="Library statistics" className="grid-stats">
        {stats.isLoading ? Array.from({ length: 5 }, (_, i) => (
          <Card key={i} as="div"><div className="stack gap-2"><Skeleton width={80} height={12} /><Skeleton width={90} height={28} /></div></Card>
        )) : stats.error && !s ? (
          <Card as="div" className="grid-span-all"><ErrorState error={stats.error} onRetry={stats.refetch} title="Couldn't load statistics" /></Card>
        ) : s ? (
          <>
            <Stat icon="music" label="Tracks" value={s.track_count.toLocaleString()} to="/library" meta={Object.entries(s.formats).filter(([, n]) => n).map(([f, n]) => `${n} ${f}`).join(" · ") || "No tracks yet"} />
            <Stat icon="storage" label="Storage" value={formatBytes(s.total_bytes)} meta="in LYRA Cloud" />
            <Stat icon="playlist" label="Playlists" value={s.playlist_count.toLocaleString()} to="/playlists" />
            <Stat icon="speaker" label="Devices" value={s.device_count} to="/devices" meta={
              <span className="row gap-2"><StatusDot status="online" label={`${s.online_device_count} online`} />{offline > 0 && <StatusDot status="offline" label={`${offline} offline`} />}</span>
            } />
          </>
        ) : null}
      </section>

      <div className="section">
        <div className="section__head"><h2 className="section__title">Your devices</h2>{devices.data && devices.data.length > 0 && <Link className="link t-small" to="/devices">Manage</Link>}</div>
        {devices.isLoading ? <Card><SkeletonRows rows={2} /></Card> : devices.error && !devices.data ? (
          <Card><ErrorState error={devices.error} onRetry={devices.refetch} /></Card>
        ) : !devices.data?.length ? (
          <Card>
            <EmptyState icon="speaker" title="No LYRA device yet" action={<ButtonLink to="/devices/claim" variant="primary" icon="plus">Add a device</ButtonLink>}>
              Power on your LYRA player, open <span className="t-mono">http://lyra.local</span> and scan the QR code — or enter the claim code here.
            </EmptyState>
          </Card>
        ) : (
          <div className="device-grid">
            {devices.data.map((d) => <DeviceCard key={d.id} device={d} />)}
          </div>
        )}
      </div>

      <div className="section">
        <div className="grid-2">
          <Card aria-labelledby="recent-up">
            <CardHeader id="recent-up" title="Recently uploaded" action={<Link className="link t-small" to="/library?sort=created_at&order=desc">See all</Link>} />
            {recent.isLoading ? <SkeletonRows rows={5} /> : recent.error && !recent.data ? <ErrorState error={recent.error} onRetry={recent.refetch} /> :
              recent.data?.uploaded.length ? (
                <div className="stack gap-1">{recent.data.uploaded.map((t) => <MiniTrackRow key={t.id} track={t} meta={formatRelative(t.created_at)} />)}</div>
              ) : <EmptyState compact icon="upload" title="Nothing uploaded yet" action={<ButtonLink to="/upload" size="sm" variant="secondary">Upload music</ButtonLink>} />}
          </Card>
          <Card aria-labelledby="recent-pl">
            <CardHeader id="recent-pl" title="Recently played" subtitle="Reported by your devices" />
            {recent.isLoading ? <SkeletonRows rows={5} /> : recent.data?.played.length ? (
              <div className="stack gap-1">
                {recent.data.played.map((p, i) => (
                  <MiniTrackRow key={`${p.track.id}-${p.played_at}-${i}`} track={p.track} meta={
                    <>{formatRelative(p.played_at)}{p.device_id && devices.data ? ` · ${devices.data.find((d) => d.id === p.device_id)?.name ?? ""}` : ""}</>
                  } />
                ))}
              </div>
            ) : !recent.error ? <EmptyState compact icon="history" title="No plays yet">Plays appear here after your devices sync.</EmptyState> : null}
          </Card>
        </div>
      </div>
    </div>
  );
}

function DeviceCard({ device }: { device: Device }) {
  const sync = device.state?.sync;
  const syncTone = !sync ? "neutral" : sync.last_result === "ok" ? "success" : sync.last_result === "partial" ? "warning" : sync.last_result === "failed" ? "danger" : "neutral";
  const errors = [...(sync?.errors ?? []), ...(device.state?.errors ?? [])];
  return (
    <Card className="device-card">
      <div className="row row--between row--top gap-3">
        <DeviceTitle device={device} />
        <ButtonLink to={`/devices/${encodeURIComponent(device.id)}`} size="sm" variant="ghost" aria-label={`Open ${device.name}`}>Open</ButtonLink>
      </div>
      <DeviceNowPlaying device={device} />
      <div className="device-card__sync">
        <div className="row gap-2 row--wrap">
          <Icon name="sync" size={14} />
          <span className="t-xs t-muted">Last sync {formatRelative(sync?.last_sync_at ?? null)}</span>
          <Badge tone={syncTone}>{sync?.last_result ?? "unknown"}</Badge>
          {sync && sync.pending_downloads > 0 && <Badge tone="accent">{plural(sync.pending_downloads, "download")} pending</Badge>}
        </div>
        {errors.length > 0 && (
          <details className="device-card__errors">
            <summary className="t-xs t-warning">{plural(errors.length, "error")}</summary>
            <ul>{errors.slice(0, 5).map((e, i) => <li key={i} className="t-xs t-muted">{e}</li>)}</ul>
          </details>
        )}
      </div>
    </Card>
  );
}

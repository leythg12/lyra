import { Link } from "react-router-dom";
import { useDevices } from "@/api/hooks";
import { PageHeader } from "@/components/layout/AppShell";
import { Badge, ButtonLink, Card, EmptyState, ErrorState, Icon, SkeletonRows } from "@/components/ui";
import { DeviceNowPlaying, DeviceTitle } from "@/components/music";
import { formatBytes } from "@/lib/format";
import { systemWarnings } from "@/lib/misc";

export default function DevicesPage() {
  const { data, isLoading, error, refetch } = useDevices();
  return (
    <div className="page-enter">
      <PageHeader title="Devices" subtitle="LYRA players linked to your account."
        actions={<ButtonLink to="/devices/claim" variant="primary" icon="plus">Add device</ButtonLink>} />
      {isLoading ? <Card><SkeletonRows rows={3} /></Card> : error && !data ? <ErrorState error={error} onRetry={refetch} /> : !data?.length ? (
        <Card>
          <EmptyState icon="speaker" title="Link your first LYRA player" action={<ButtonLink to="/devices/claim" variant="primary" icon="plus">Enter claim code</ButtonLink>}>
            Connect the Pi to your network and open <span className="t-mono">http://lyra.local</span>. It shows a QR code and an 8-character claim code.
          </EmptyState>
        </Card>
      ) : (
        <div className="device-grid">
          {data.map((d) => {
            const st = d.state?.storage;
            return (
              <Card key={d.id} className="device-card card--interactive">
                <DeviceTitle device={d} />
                <DeviceNowPlaying device={d} />
                <div className="row gap-4 row--wrap t-xs t-muted">
                  {st && <span className="row gap-1"><Icon name="storage" size={14} />{formatBytes(st.free_bytes)} free</span>}
                  {d.state?.system.cpu_temp_c != null && <span className="row gap-1"><Icon name="thermometer" size={14} />{Math.round(d.state.system.cpu_temp_c)} °C</span>}
                  {systemWarnings(d.state?.system).includes("hot") && <Badge tone="warning">Running hot</Badge>}
                  {systemWarnings(d.state?.system).includes("throttled") && <Badge tone="danger">Throttled</Badge>}
                  {d.state?.update?.available && (
                    <Badge tone="accent" title={`Installed ${d.state.update.current}`}><Icon name="update" size={12} /> Update {d.state.update.available}</Badge>
                  )}
                  {d.state?.update && !d.state.update.available && <span className="row gap-1" title="Software version"><Icon name="check" size={14} />v{d.state.update.current}</span>}
                  <span className="row gap-1 t-mono">{d.short_id}</span>
                </div>
                <Link to={`/devices/${encodeURIComponent(d.id)}`} className="stretched-link" aria-label={`Open ${d.name}`} />
              </Card>
            );
          })}
        </div>
      )}
    </div>
  );
}

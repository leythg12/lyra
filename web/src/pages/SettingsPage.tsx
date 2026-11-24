import { useState, type FormEvent } from "react";
import type { AudioFormat } from "@lyra/api-types";
import { authApi } from "@/api/endpoints";
import { useStats } from "@/api/hooks";
import { errorMessage, isApiError } from "@/api/client";
import { useAuth } from "@/auth/AuthContext";
import { PageHeader } from "@/components/layout/AppShell";
import { Button, Card, CardHeader, Field, Icon, Input, Logo, ProgressBar, Skeleton, useToast } from "@/components/ui";
import { formatBytes, formatDateTime, plural } from "@/lib/format";

const FORMAT_LABEL: Record<AudioFormat, string> = { flac: "FLAC", mp3: "MP3", aac: "AAC / M4A", ogg: "OGG / Opus", wav: "WAV" };

export default function SettingsPage() {
  const { user, setUser, logout } = useAuth();
  const toast = useToast();
  const stats = useStats();
  const [name, setName] = useState(user?.name ?? "");
  const [savingName, setSavingName] = useState(false);
  const [pw, setPw] = useState({ current: "", next: "", confirm: "" });
  const [pwErr, setPwErr] = useState<Record<string, string>>({});
  const [savingPw, setSavingPw] = useState(false);

  const saveName = async (e: FormEvent) => {
    e.preventDefault();
    if (!name.trim()) return;
    setSavingName(true);
    try { setUser(await authApi.updateMe({ name: name.trim() })); toast.success("Profile updated"); }
    catch (e2) { toast.error("Couldn't save", errorMessage(e2)); }
    finally { setSavingName(false); }
  };
  const savePw = async (e: FormEvent) => {
    e.preventDefault();
    const errs: Record<string, string> = {};
    if (!pw.current) errs.current = "Enter your current password.";
    if (pw.next.length < 10) errs.next = "Use at least 10 characters.";
    if (pw.next !== pw.confirm) errs.confirm = "Passwords don't match.";
    setPwErr(errs);
    if (Object.keys(errs).length) return;
    setSavingPw(true);
    try {
      await authApi.changePassword(pw.current, pw.next);
      setPw({ current: "", next: "", confirm: "" });
      toast.success("Password changed", "You've been signed out on all other browsers.");
    } catch (e2) {
      if (isApiError(e2) && (e2.status === 401 || e2.status === 403 || e2.code === "validation_failed")) setPwErr({ current: e2.message || "Current password is incorrect." });
      else toast.error("Couldn't change password", errorMessage(e2));
    } finally { setSavingPw(false); }
  };

  const s = stats.data;
  // CR-WEB-1: real bytes per format when the API reports them; older APIs only give track counts.
  const byBytes = !!s?.format_bytes && Object.keys(s.format_bytes).length > 0;
  const formats = s ? (Object.entries(s.formats) as [AudioFormat, number][]).filter(([, n]) => n > 0)
    .map(([f, n]) => ({ f, n, bytes: s.format_bytes?.[f] ?? 0 }))
    .sort((a, b) => (byBytes ? b.bytes - a.bytes : b.n - a.n)) : [];

  return (
    <div className="page-enter">
      <PageHeader title="Settings" />
      <div className="grid-2">
        <div className="stack gap-6">
          <Card aria-labelledby="prof-h">
            <CardHeader id="prof-h" title="Profile" />
            <div className="row gap-4" style={{ marginBottom: 20 }}>
              <span className="avatar avatar--lg" aria-hidden="true">{(user?.name || user?.email || "?").slice(0, 1).toUpperCase()}</span>
              <div className="stack" style={{ gap: 2, minWidth: 0 }}>
                <span className="t-sub truncate">{user?.name}</span>
                <span className="t-small t-muted truncate">{user?.email}</span>
                <span className="t-xs t-faint">{user?.is_owner ? "Owner · " : ""}Member since {formatDateTime(user?.created_at)}</span>
              </div>
            </div>
            <form className="row gap-2 row--top" onSubmit={saveName}>
              <Field label="Display name" className="grow"><Input value={name} onChange={(e) => setName(e.target.value)} maxLength={80} /></Field>
              <Button type="submit" loading={savingName} disabled={!name.trim() || name.trim() === user?.name} style={{ marginTop: 26 }}>Save</Button>
            </form>
          </Card>
          <Card aria-labelledby="pw-h">
            <CardHeader id="pw-h" title="Change password" subtitle="Other sessions are signed out after a change." />
            <form className="stack gap-4" onSubmit={savePw} noValidate>
              <Field label="Current password" error={pwErr.current}><Input type="password" autoComplete="current-password" value={pw.current} onChange={(e) => setPw({ ...pw, current: e.target.value })} /></Field>
              <Field label="New password" hint="At least 10 characters." error={pwErr.next}><Input type="password" autoComplete="new-password" value={pw.next} onChange={(e) => setPw({ ...pw, next: e.target.value })} /></Field>
              <Field label="Confirm new password" error={pwErr.confirm}><Input type="password" autoComplete="new-password" value={pw.confirm} onChange={(e) => setPw({ ...pw, confirm: e.target.value })} /></Field>
              <div><Button type="submit" variant="primary" loading={savingPw}>Change password</Button></div>
            </form>
          </Card>
          <Card>
            <div className="row row--between gap-3 row--wrap">
              <div className="stack gap-1"><span className="t-sub">Sign out</span><span className="t-small t-muted">Sign out of LYRA on this browser.</span></div>
              <Button variant="danger" icon="logout" onClick={() => void logout()}>Sign out</Button>
            </div>
          </Card>
        </div>
        <div className="stack gap-6">
          <Card aria-labelledby="st-h">
            <CardHeader id="st-h" title="Storage" subtitle={s ? `${formatBytes(s.total_bytes)} · ${plural(s.track_count, "track")}` : undefined} />
            {stats.isLoading ? <div className="stack gap-3"><Skeleton height={10} /><Skeleton height={10} /><Skeleton height={10} /></div> : !formats.length ? (
              <p className="t-small t-faint">No music uploaded yet.</p>
            ) : (
              <ul className="format-usage">
                {formats.map(({ f, n, bytes }) => {
                  const value = byBytes ? bytes : n;
                  const max = (byBytes ? s!.total_bytes : s!.track_count) || 1;
                  return (
                    <li key={f}>
                      <div className="row row--between t-small"><span>{FORMAT_LABEL[f] ?? f}</span><span className="t-muted t-tabular">{byBytes ? `${formatBytes(bytes)} · ` : ""}{plural(n, "track")} · {Math.round((value / max) * 100)}%</span></div>
                      <ProgressBar value={value} max={max} size="sm" tone={f === "flac" || f === "wav" ? "accent" : "neutral"} label={`${FORMAT_LABEL[f]} share`} />
                    </li>
                  );
                })}
              </ul>
            )}
          </Card>
          <Card aria-labelledby="ab-h">
            <CardHeader id="ab-h" title="About" />
            <div className="stack gap-3">
              <Logo size={32} />
              <dl className="kv">
                <dt>Web app</dt><dd className="t-mono">v{__LYRA_VERSION__}</dd>
                <dt>API</dt><dd className="t-mono">/api/v1</dd>
                <dt>Cloud</dt><dd className="t-mono">{typeof window !== "undefined" ? window.location.host : ""}</dd>
              </dl>
              <p className="t-xs t-faint"><Icon name="info" size={12} style={{ display: "inline", verticalAlign: -1 }} /> LYRA is offline-first: your Raspberry Pi players keep their own library and play without the cloud. The cloud manages and syncs.</p>
            </div>
          </Card>
        </div>
      </div>
    </div>
  );
}

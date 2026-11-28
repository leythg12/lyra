import { useCallback, useEffect, useRef, useState, useSyncExternalStore, type DragEvent, type FormEvent } from "react";
import { VIDEO_EXTENSIONS, type Video, type VideoListItem, type VideoListResponse } from "@lyra/api-types";
import { errorMessage, isApiError } from "@/api/client";
import { Badge, Button, ConfirmDialog, EmptyState, Field, Icon, IconButton, Input, Modal, ProgressBar, Spinner, type Tone } from "@/components/ui";
import { formatBytes, formatDateTime, formatEta, formatSpeed, plural } from "@/lib/format";
import { cx } from "@/lib/misc";
import type { UploadItem } from "@/upload/types";
import { videoPin, videosApi } from "./api";
import { getVideoUploadEngine } from "./engine";

// Hidden videos section of LYRA Web. Opened only by the 5x Backspace gesture (AppShell); there is
// deliberately no route, nav item or search entry for it.

const ACCEPT = Object.keys(VIDEO_EXTENSIONS).map((e) => `.${e}`).join(",");

const STATUS: Record<UploadItem["status"], { label: string; tone: Tone }> = {
  invalid: { label: "Not supported", tone: "danger" },
  queued: { label: "Waiting", tone: "neutral" },
  hashing: { label: "Reading", tone: "neutral" },
  preparing: { label: "Preparing", tone: "neutral" },
  uploading: { label: "Uploading", tone: "accent" },
  completing: { label: "Finishing", tone: "accent" },
  artwork: { label: "Finishing", tone: "accent" },
  paused: { label: "Paused", tone: "warning" },
  done: { label: "Uploaded", tone: "success" },
  duplicate: { label: "Already uploaded", tone: "neutral" },
  error: { label: "Failed", tone: "danger" },
  canceled: { label: "Canceled", tone: "neutral" },
};

type Phase = "loading" | "locked" | "ready" | "error";

function isPinError(e: unknown) {
  return isApiError(e) && e.status === 403;
}

export default function VideosPage({ onClose }: { onClose: () => void }) {
  const [phase, setPhase] = useState<Phase>("loading");
  const [pinEnabled, setPinEnabled] = useState(false);
  const [data, setData] = useState<VideoListResponse | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [pinDialog, setPinDialog] = useState(false);

  const load = useCallback(async () => {
    try {
      setData(await videosApi.list());
      setPhase("ready");
    } catch (e) {
      if (isPinError(e)) { videoPin.set(null); setPhase("locked"); return; }
      setError(e);
      setPhase("error");
    }
  }, []);

  const start = useCallback(async () => {
    setPhase("loading");
    try {
      const lock = await videosApi.lock();
      setPinEnabled(lock.pin_enabled);
      if (lock.pin_enabled && !videoPin.get()) { setPhase("locked"); return; }
      await load();
    } catch (e) {
      setError(e);
      setPhase("error");
    }
  }, [load]);

  useEffect(() => { void start(); }, [start]);

  // Refresh the list whenever an upload finishes.
  const engine = getVideoUploadEngine();
  const items = useSyncExternalStore(engine.subscribe, engine.getSnapshot, engine.getSnapshot);
  const doneCount = items.filter((i) => i.status === "done").length;
  useEffect(() => { if (doneCount && phase === "ready") void load(); }, [doneCount]); // eslint-disable-line react-hooks/exhaustive-deps

  return (
    <Modal open onClose={onClose} title="Videos" size="lg" className="videos-modal"
      description={phase === "ready" && data ? `${plural(data.count, "video")} · ${formatBytes(data.total_bytes)} stored · synced to your LYRA players` : undefined}>
      {phase === "loading" && <div className="row" style={{ justifyContent: "center", padding: 24 }}><Spinner size={22} label="Loading videos" /></div>}
      {phase === "error" && (
        <div className="stack gap-3">
          <p className="t-danger" role="alert">{errorMessage(error)}</p>
          <div><Button icon="refresh" onClick={() => void start()}>Try again</Button></div>
        </div>
      )}
      {phase === "locked" && <Unlock onUnlocked={() => void load()} />}
      {phase === "ready" && data && (
        <div className="stack gap-4">
          <UploadArea maxBytes={data.max_bytes} />
          <VideoList items={data.items} onChanged={() => void load()} onLocked={() => { videoPin.set(null); setPhase("locked"); }} />
          <div className="row row--between row--wrap gap-2">
            <span className="t-xs t-muted">{pinEnabled ? "Protected by a PIN." : "No PIN set."}</span>
            <Button size="sm" variant="ghost" icon={pinEnabled ? "lock" : "unlock"} onClick={() => setPinDialog(true)}>
              {pinEnabled ? "Change PIN" : "Set PIN"}
            </Button>
          </div>
        </div>
      )}
      {pinDialog && (
        <PinDialog enabled={pinEnabled} onClose={() => setPinDialog(false)}
          onDone={(enabled, pin) => { setPinEnabled(enabled); videoPin.set(pin); setPinDialog(false); void load(); }} />
      )}
    </Modal>
  );
}

function Unlock({ onUnlocked }: { onUnlocked: () => void }) {
  const [pin, setPin] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setErr(null);
    videoPin.set(pin);
    try {
      await videosApi.list();
      onUnlocked();
    } catch (x) {
      videoPin.set(null);
      setErr(isPinError(x) ? "Wrong PIN." : errorMessage(x));
      setPin("");
    } finally {
      setBusy(false);
    }
  };
  return (
    <form className="stack gap-3" onSubmit={submit} style={{ maxWidth: 320 }}>
      <p className="row gap-2 t-muted"><Icon name="lock" size={16} /> Enter the PIN to continue.</p>
      <Field label="PIN" error={err ?? undefined}>
        <Input type="password" inputMode="numeric" autoComplete="off" pattern="\d{4,8}" maxLength={8} value={pin}
          onChange={(e) => setPin(e.target.value.replace(/\D/g, ""))} data-autofocus />
      </Field>
      <div><Button type="submit" variant="primary" icon="unlock" loading={busy} disabled={pin.length < 4}>Unlock</Button></div>
    </form>
  );
}

function PinDialog({ enabled, onClose, onDone }: { enabled: boolean; onClose: () => void; onDone: (enabled: boolean, pin: string | null) => void }) {
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const save = async (pin: string | null) => {
    setBusy(true);
    setErr(null);
    try {
      const r = await videosApi.setPin(pin, enabled ? current : undefined);
      onDone(r.pin_enabled, pin);
    } catch (x) {
      setErr(isPinError(x) ? "The current PIN is wrong." : errorMessage(x));
    } finally {
      setBusy(false);
    }
  };
  const digits = (v: string) => v.replace(/\D/g, "").slice(0, 8);
  return (
    <Modal open onClose={onClose} title={enabled ? "Change PIN" : "Set a PIN"} size="sm" dismissible={!busy}
      description="4 to 8 digits. The PIN is asked every time this section is opened in a new tab."
      footer={
        <>
          {enabled && <Button variant="danger" onClick={() => void save(null)} disabled={busy || current.length < 4}>Remove PIN</Button>}
          <Button variant="primary" loading={busy} disabled={next.length < 4 || (enabled && current.length < 4)} onClick={() => void save(next)}>Save</Button>
        </>
      }>
      <div className="stack gap-3">
        {enabled && (
          <Field label="Current PIN">
            <Input type="password" inputMode="numeric" autoComplete="off" value={current} onChange={(e) => setCurrent(digits(e.target.value))} data-autofocus />
          </Field>
        )}
        <Field label="New PIN" error={err ?? undefined}>
          <Input type="password" inputMode="numeric" autoComplete="off" value={next} onChange={(e) => setNext(digits(e.target.value))} />
        </Field>
      </div>
    </Modal>
  );
}

function UploadArea({ maxBytes }: { maxBytes: number }) {
  const engine = getVideoUploadEngine();
  const items = useSyncExternalStore(engine.subscribe, engine.getSnapshot, engine.getSnapshot);
  const [over, setOver] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);
  const depth = useRef(0);
  const add = (files: File[]) => { if (files.length) engine.add(files); };
  const onDrop = (e: DragEvent) => {
    e.preventDefault();
    depth.current = 0;
    setOver(false);
    add(Array.from(e.dataTransfer.files ?? []));
  };
  return (
    <div className="stack gap-3">
      <div
        className={cx("dropzone", over && "is-over")}
        style={{ padding: 20 }}
        onDragEnter={(e) => { e.preventDefault(); depth.current++; setOver(true); }}
        onDragOver={(e) => { e.preventDefault(); e.dataTransfer.dropEffect = "copy"; }}
        onDragLeave={() => { depth.current = Math.max(0, depth.current - 1); if (!depth.current) setOver(false); }}
        onDrop={onDrop}
        data-testid="video-dropzone"
      >
        <div className="dropzone__icon"><Icon name="upload" size={24} /></div>
        <p className="t-small t-muted">Drop videos here · MP4, MOV, MKV, WebM · up to {formatBytes(maxBytes, 0)} each</p>
        <Button variant="primary" icon="film" onClick={() => fileRef.current?.click()}>Choose videos</Button>
        <input ref={fileRef} type="file" multiple accept={ACCEPT} hidden aria-label="Choose video files"
          onChange={(e) => { add(Array.from(e.target.files ?? [])); e.target.value = ""; }} />
        <p className="t-xs t-faint">Interrupted? Add the same file again to resume.</p>
      </div>
      {items.length > 0 && (
        <ul className="upload-list" aria-label="Video uploads">
          {items.map((it) => <UploadRow key={it.id} item={it} />)}
        </ul>
      )}
    </div>
  );
}

function UploadRow({ item }: { item: UploadItem<Video> }) {
  const engine = getVideoUploadEngine();
  const st = STATUS[item.status];
  const active = ["hashing", "preparing", "uploading", "completing", "artwork"].includes(item.status);
  const fraction = item.status === "hashing" ? item.hashedBytes / (item.size || 1) : item.status === "done" ? 1 : item.uploadedBytes / (item.size || 1);
  return (
    <li className={cx("upload-row", `upload-row--${item.status}`)}>
      <span className="dropzone__icon" style={{ width: 40, height: 40 }}><Icon name="film" size={18} /></span>
      <div className="stack gap-1 grow" style={{ minWidth: 0 }}>
        <div className="row gap-2" style={{ minWidth: 0 }}>
          <span className="truncate upload-row__title">{item.name}</span>
          <Badge tone={st.tone}>{st.label}</Badge>
          {item.resumed && item.status !== "done" && <Badge tone="accent">Resumed</Badge>}
        </div>
        <span className="t-xs t-muted">{formatBytes(item.size)}</span>
        {(active || item.status === "paused" || item.status === "error") && (
          <ProgressBar value={fraction} size="sm" label={`${item.name} progress`}
            tone={item.status === "error" ? "danger" : item.status === "paused" ? "warning" : item.status === "hashing" ? "neutral" : "accent"}
            indeterminate={item.status === "preparing" || item.status === "completing"} />
        )}
        <span className="t-xs t-faint t-tabular" aria-live="off">
          {item.status === "hashing" && `Computing checksum ${Math.round(fraction * 100)}%`}
          {item.status === "uploading" && <>{Math.round(fraction * 100)}% · part {item.partsDone}/{item.partCount}{item.speed > 0 && <> · {formatSpeed(item.speed)} · {formatEta(item.eta)}</>}</>}
          {item.status === "paused" && `Paused at ${Math.round(fraction * 100)}%`}
          {item.status === "duplicate" && item.track && `Already uploaded as "${item.track.title}".`}
        </span>
        {item.error && <span className="t-xs t-danger" role="alert">{item.error}</span>}
      </div>
      <div className="row gap-1 shrink-0">
        {(item.status === "uploading" || item.status === "hashing" || item.status === "queued" || item.status === "preparing") &&
          <IconButton icon="pause" label={`Pause ${item.name}`} size="sm" onClick={() => engine.pause(item.id)} />}
        {item.status === "paused" && <IconButton icon="play" label={`Resume ${item.name}`} size="sm" onClick={() => engine.resume(item.id)} />}
        {item.status === "error" && <IconButton icon="refresh" label={`Retry ${item.name}`} size="sm" onClick={() => engine.retry(item.id)} />}
        {(active || item.status === "queued" || item.status === "paused" || item.status === "error") &&
          <IconButton icon="close" label={`Cancel ${item.name}`} size="sm" variant="danger" onClick={() => void engine.cancel(item.id)} />}
        {["done", "duplicate", "invalid", "canceled"].includes(item.status) &&
          <IconButton icon="close" label={`Remove ${item.name} from list`} size="sm" onClick={() => engine.remove(item.id)} />}
      </div>
    </li>
  );
}

function syncBadge(v: VideoListItem): { label: string; tone: Tone } {
  const { devices, synced } = v.sync;
  if (devices === 0) return { label: "In cloud", tone: "neutral" };
  if (synced >= devices) return { label: devices === 1 ? "On device" : `On ${devices} devices`, tone: "success" };
  return { label: synced ? `Syncing ${synced}/${devices}` : "Waiting for sync", tone: "warning" };
}

function VideoList({ items, onChanged, onLocked }: { items: VideoListItem[]; onChanged: () => void; onLocked: () => void }) {
  const [editing, setEditing] = useState<string | null>(null);
  const [title, setTitle] = useState("");
  const [deleting, setDeleting] = useState<VideoListItem | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const handle = (e: unknown) => { if (isPinError(e)) onLocked(); else setErr(errorMessage(e)); };
  const rename = async (e: FormEvent, id: string) => {
    e.preventDefault();
    try {
      await videosApi.rename(id, title.trim());
      setEditing(null);
      onChanged();
    } catch (x) { handle(x); }
  };
  if (!items.length) {
    return <EmptyState icon="film" title="No videos yet" compact>Uploaded videos are copied to your LYRA players on their next sync.</EmptyState>;
  }
  return (
    <div className="stack gap-2">
      {err && <p className="t-small t-danger" role="alert">{err}</p>}
      <ul className="upload-list" aria-label="Videos">
        {items.map((v) => {
          const sb = syncBadge(v);
          return (
            <li key={v.id} className="upload-row">
              <span className="dropzone__icon" style={{ width: 40, height: 40 }}><Icon name="film" size={18} /></span>
              <div className="stack gap-1 grow" style={{ minWidth: 0 }}>
                {editing === v.id ? (
                  <form className="row gap-2" onSubmit={(e) => void rename(e, v.id)}>
                    <Input aria-label="Video title" value={title} maxLength={300} onChange={(e) => setTitle(e.target.value)} inputSize="sm" autoFocus />
                    <IconButton type="submit" icon="check" label="Save title" size="sm" disabled={!title.trim()} />
                    <IconButton type="button" icon="close" label="Cancel rename" size="sm" onClick={() => setEditing(null)} />
                  </form>
                ) : (
                  <div className="row gap-2" style={{ minWidth: 0 }}>
                    <span className="truncate upload-row__title">{v.title}</span>
                    <Badge tone={sb.tone}>{sb.label}</Badge>
                  </div>
                )}
                <span className="t-xs t-muted truncate">{v.format.toUpperCase()} · {formatBytes(v.size_bytes)} · added {formatDateTime(v.created_at)}</span>
              </div>
              {editing !== v.id && (
                <div className="row gap-1 shrink-0">
                  <IconButton icon="edit" label={`Rename ${v.title}`} size="sm" onClick={() => { setEditing(v.id); setTitle(v.title); }} />
                  <IconButton icon="trash" label={`Delete ${v.title}`} size="sm" variant="danger" onClick={() => setDeleting(v)} />
                </div>
              )}
            </li>
          );
        })}
      </ul>
      <ConfirmDialog open={!!deleting} onClose={() => setDeleting(null)} danger confirmLabel="Delete" title="Delete video?"
        onConfirm={async () => {
          const v = deleting!;
          try { await videosApi.remove(v.id); onChanged(); } catch (x) { handle(x); }
          setDeleting(null);
        }}>
        "{deleting?.title}" is removed from LYRA Cloud and from your players on their next sync.
      </ConfirmDialog>
    </div>
  );
}

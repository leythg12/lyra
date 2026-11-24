import { useEffect, useRef, useState, useSyncExternalStore, type DragEvent } from "react";
import { Link } from "react-router-dom";
import { ALLOWED_EXTENSIONS } from "@lyra/api-types";
import { PageHeader } from "@/components/layout/AppShell";
import { Artwork, Badge, Button, Card, Icon, IconButton, ProgressBar, type Tone } from "@/components/ui";
import { formatBytes, formatEta, formatSpeed, plural } from "@/lib/format";
import { cx } from "@/lib/misc";
import { aggregateProgress } from "@/upload/engine";
import { getUploadEngine } from "@/upload/singleton";
import { createIdbStore } from "@/upload/store";
import { isAllowedFile } from "@/upload/validate";
import type { PersistedUpload, UploadItem } from "@/upload/types";

const ACCEPT = Object.keys(ALLOWED_EXTENSIONS).map((e) => `.${e}`).join(",");

const STATUS: Record<UploadItem["status"], { label: string; tone: Tone }> = {
  invalid: { label: "Not supported", tone: "danger" },
  queued: { label: "Waiting", tone: "neutral" },
  hashing: { label: "Reading", tone: "neutral" },
  preparing: { label: "Preparing", tone: "neutral" },
  uploading: { label: "Uploading", tone: "accent" },
  completing: { label: "Finishing", tone: "accent" },
  artwork: { label: "Artwork", tone: "accent" },
  paused: { label: "Paused", tone: "warning" },
  done: { label: "Uploaded", tone: "success" },
  duplicate: { label: "Already in library", tone: "neutral" },
  error: { label: "Failed", tone: "danger" },
  canceled: { label: "Canceled", tone: "neutral" },
};

/** Recursively read files from dropped folders (webkitGetAsEntry). */
async function filesFromDrop(dt: DataTransfer): Promise<File[]> {
  const items = Array.from(dt.items ?? []);
  const entries = items.map((i) => (typeof i.webkitGetAsEntry === "function" ? i.webkitGetAsEntry() : null));
  if (!entries.some((e) => e?.isDirectory)) return Array.from(dt.files);
  const out: File[] = [];
  const walk = async (entry: FileSystemEntry): Promise<void> => {
    if (entry.isFile) {
      out.push(await new Promise<File>((res, rej) => (entry as FileSystemFileEntry).file(res, rej)));
    } else if (entry.isDirectory) {
      const reader = (entry as FileSystemDirectoryEntry).createReader();
      for (;;) {
        const batch = await new Promise<FileSystemEntry[]>((res, rej) => reader.readEntries(res, rej));
        if (!batch.length) break;
        for (const e of batch) await walk(e);
      }
    }
  };
  for (const e of entries) if (e) await walk(e);
  return out;
}

export default function UploadPage() {
  const engine = getUploadEngine();
  const items = useSyncExternalStore(engine.subscribe, engine.getSnapshot);
  const summary = aggregateProgress(items);
  const [over, setOver] = useState(false);
  const [pending, setPending] = useState<PersistedUpload[]>([]);
  const [skipped, setSkipped] = useState(0);
  const fileRef = useRef<HTMLInputElement>(null);
  const dirRef = useRef<HTMLInputElement>(null);
  const depth = useRef(0);

  useEffect(() => { void createIdbStore().list().then(setPending).catch(() => {}); }, [items.length]);

  const add = (files: File[]) => {
    // Inside folders, silently skip non-audio files (cover.jpg, .cue …) instead of flagging them.
    const audio = files.filter((f) => isAllowedFile(f.name) || files.length === 1);
    setSkipped(files.length - audio.length);
    if (audio.length) engine.add(audio);
  };

  const onDrop = async (e: DragEvent) => {
    e.preventDefault();
    depth.current = 0;
    setOver(false);
    add(await filesFromDrop(e.dataTransfer));
  };

  const activeOrQueued = items.some((i) => ["queued", "hashing", "preparing", "uploading", "completing", "artwork"].includes(i.status));
  const countable = items.filter((i) => !["duplicate", "invalid", "canceled"].includes(i.status)).length;
  const resumable = pending.filter((p) => !items.some((i) => i.sha256 === p.sha256));

  return (
    <div className="page-enter">
      <PageHeader title="Upload" subtitle="Add music to LYRA Cloud. Files sync to your devices automatically." />

      <div
        className={cx("dropzone", over && "is-over")}
        onDragEnter={(e) => { e.preventDefault(); depth.current++; setOver(true); }}
        onDragOver={(e) => { e.preventDefault(); e.dataTransfer.dropEffect = "copy"; }}
        onDragLeave={() => { depth.current = Math.max(0, depth.current - 1); if (!depth.current) setOver(false); }}
        onDrop={onDrop}
      >
        <div className="dropzone__icon"><Icon name="upload" size={28} /></div>
        <div className="stack gap-1">
          <h2 className="t-sub">Drop audio files or folders here</h2>
          <p className="t-small t-muted">MP3, FLAC, WAV, AAC/M4A, OGG/Opus · up to 1 GB per file</p>
        </div>
        <div className="row gap-2 row--wrap" style={{ justifyContent: "center" }}>
          <Button variant="primary" icon="file" onClick={() => fileRef.current?.click()}>Choose files</Button>
          <Button icon="folder" onClick={() => dirRef.current?.click()}>Choose folder</Button>
        </div>
        <input ref={fileRef} type="file" multiple accept={ACCEPT} hidden aria-label="Choose audio files"
          onChange={(e) => { add(Array.from(e.target.files ?? [])); e.target.value = ""; }} />
        <input ref={dirRef} type="file" multiple hidden aria-label="Choose a folder"
          {...({ webkitdirectory: "", directory: "" } as Record<string, string>)}
          onChange={(e) => { add(Array.from(e.target.files ?? [])); e.target.value = ""; }} />
        <p className="t-xs t-faint">Interrupted? Add the same files again — LYRA resumes where it stopped, even after a reload.</p>
      </div>

      {skipped > 0 && <p className="t-small t-muted" style={{ marginTop: 12 }} role="status">Skipped {plural(skipped, "non-audio file")}.</p>}

      {resumable.length > 0 && (
        <div className="form-info" style={{ marginTop: 16 }}>
          <Icon name="info" size={16} />
          <span>
            <strong>{plural(resumable.length, "interrupted upload")}</strong> can be resumed: {resumable.slice(0, 3).map((p) => p.filename).join(", ")}{resumable.length > 3 ? "…" : ""}.
            {" "}Add the same file{resumable.length > 1 ? "s" : ""} again to continue.
          </span>
        </div>
      )}

      {items.length > 0 && (
        <Card className="upload-summary" aria-label="Upload progress">
          <div className="row row--between row--wrap gap-3">
            <div className="stack gap-1">
              <span className="t-sub">{activeOrQueued ? "Uploading" : "Uploads"} · {summary.done}/{countable} done</span>
              <span className="t-xs t-muted t-tabular">
                {formatBytes(summary.uploadedBytes)} of {formatBytes(summary.totalBytes)}
                {summary.speed > 0 && <> · {formatSpeed(summary.speed)} · {formatEta(summary.eta)}</>}
                {summary.duplicates > 0 && <> · {plural(summary.duplicates, "duplicate")} skipped</>}
                {summary.failed > 0 && <span className="t-danger"> · {summary.failed} failed</span>}
              </span>
            </div>
            <div className="row gap-2">
              {activeOrQueued && <Button size="sm" icon="pause" onClick={() => engine.pauseAll()}>Pause all</Button>}
              {items.some((i) => i.status === "paused" || i.status === "error") && <Button size="sm" icon="play" onClick={() => engine.resumeAll()}>Resume all</Button>}
              {items.some((i) => ["done", "duplicate", "invalid", "canceled"].includes(i.status)) && <Button size="sm" variant="ghost" onClick={() => engine.clearFinished()}>Clear finished</Button>}
            </div>
          </div>
          <ProgressBar value={summary.fraction} label="Overall upload progress" tone={summary.failed && !activeOrQueued ? "warning" : "accent"} />
          <ul className="upload-list">
            {items.map((it) => <UploadRow key={it.id} item={it} />)}
          </ul>
        </Card>
      )}
    </div>
  );
}

function UploadRow({ item }: { item: UploadItem }) {
  const engine = getUploadEngine();
  const st = STATUS[item.status];
  const title = item.metadata?.title ?? item.name;
  const sub = item.metadata ? `${item.metadata.artist} — ${item.metadata.album}` : item.name;
  const active = ["hashing", "preparing", "uploading", "completing", "artwork"].includes(item.status);
  const fraction = item.status === "hashing" ? item.hashedBytes / (item.size || 1) : item.status === "done" ? 1 : item.uploadedBytes / (item.size || 1);
  return (
    <li className={cx("upload-row", `upload-row--${item.status}`)}>
      <Artwork src={item.coverUrl} seed={sub} size={44} />
      <div className="stack gap-1 grow" style={{ minWidth: 0 }}>
        <div className="row gap-2" style={{ minWidth: 0 }}>
          <span className="truncate upload-row__title">{title}</span>
          <Badge tone={st.tone}>{st.label}</Badge>
          {item.resumed && item.status !== "done" && <Badge tone="accent">Resumed</Badge>}
        </div>
        <span className="t-xs t-muted truncate">{sub} · {formatBytes(item.size)}</span>
        {(active || item.status === "paused" || item.status === "error") && (
          <ProgressBar value={fraction} size="sm" tone={item.status === "error" ? "danger" : item.status === "paused" ? "warning" : item.status === "hashing" ? "neutral" : "accent"}
            label={`${title} progress`} indeterminate={item.status === "preparing" || item.status === "completing"} />
        )}
        <span className="t-xs t-faint t-tabular" aria-live="off">
          {item.status === "hashing" && `Computing checksum… ${Math.round(fraction * 100)}%`}
          {item.status === "uploading" && <>{Math.round(fraction * 100)}% · part {item.partsDone}/{item.partCount}{item.speed > 0 && <> · {formatSpeed(item.speed)} · {formatEta(item.eta)}</>}</>}
          {item.status === "paused" && `Paused at ${Math.round(fraction * 100)}%`}
          {item.status === "duplicate" && item.track && <>Already in your library as “{item.track.title}”. <Link className="link" to={`/library?q=${encodeURIComponent(item.track.title)}`}>Show</Link></>}
          {item.status === "done" && item.track && <>Added to library{item.warning ? ` · ${item.warning}` : ""}</>}
        </span>
        {item.error && <span className="t-xs t-danger" role="alert">{item.error}</span>}
        {item.warning && item.status === "uploading" && <span className="t-xs t-warning">{item.warning}</span>}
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

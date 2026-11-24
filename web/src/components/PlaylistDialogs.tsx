import { useEffect, useState, type FormEvent } from "react";
import type { Playlist, PlaylistSummary } from "@lyra/api-types";
import { playlistsApi } from "@/api/endpoints";
import { errorMessage } from "@/api/client";
import { invalidate } from "@/api/query";
import { keys } from "@/api/hooks";
import { Button, Field, Icon, Input, Modal, Segmented, Textarea, useToast } from "@/components/ui";
import { SmartRuleEditor } from "./SmartRuleEditor";
import { draftFromRules, emptyDraft, serializeDraft, validateDraft, type RulesDraft } from "@/lib/smartRules";

/** Create or edit a playlist (name, description, optional smart rules). */
export function PlaylistFormDialog({ open, onClose, playlist, onSaved }: {
  open: boolean; onClose: () => void; playlist?: PlaylistSummary | null; onSaved?: (p: Playlist) => void;
}) {
  const toast = useToast();
  const editing = !!playlist;
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [kind, setKind] = useState<"regular" | "smart">("regular");
  const [rules, setRules] = useState<RulesDraft>(emptyDraft());
  const [showErrors, setShowErrors] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!open) return;
    setName(playlist?.name ?? "");
    setDescription(playlist?.description ?? "");
    setKind(playlist?.smart_rules ? "smart" : "regular");
    setRules(draftFromRules(playlist?.smart_rules));
    setShowErrors(false); setError(null);
  }, [open, playlist]);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    if (!name.trim()) { setError("Give your playlist a name."); return; }
    if (kind === "smart" && !validateDraft(rules).ok) { setShowErrors(true); return; }
    const smart_rules = kind === "smart" ? serializeDraft(rules) : null;
    setBusy(true);
    try {
      const p = editing
        ? await playlistsApi.update(playlist!.id, { name: name.trim(), description: description.trim(), smart_rules })
        : await playlistsApi.create({ name: name.trim(), description: description.trim() || undefined, smart_rules: smart_rules ?? undefined });
      invalidate(keys.playlists, keys.playlist(p.id), keys.stats);
      toast.success(editing ? "Playlist saved" : `Created “${p.name}”`);
      onSaved?.(p);
      onClose();
    } catch (e2) {
      setError(errorMessage(e2));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal open={open} onClose={onClose} title={editing ? "Edit playlist" : "New playlist"} size={kind === "smart" ? "lg" : "md"} dismissible={!busy}
      footer={<><Button variant="ghost" onClick={onClose} disabled={busy}>Cancel</Button><Button variant="primary" type="submit" form="pl-form" loading={busy}>{editing ? "Save" : "Create"}</Button></>}>
      <form id="pl-form" className="stack gap-4" onSubmit={submit} noValidate>
        {error && <div className="form-error" role="alert"><Icon name="alert" size={16} /><span>{error}</span></div>}
        <Field label="Name"><Input value={name} onChange={(e) => setName(e.target.value)} maxLength={120} data-autofocus /></Field>
        <Field label="Description" hint="Optional"><Textarea value={description} onChange={(e) => setDescription(e.target.value)} maxLength={1000} rows={2} /></Field>
        <div className="stack gap-2">
          <span className="field__label">Type</span>
          <Segmented<"regular" | "smart"> label="Playlist type" value={kind} onChange={setKind}
            options={[{ value: "regular", label: "Regular", icon: "list" }, { value: "smart", label: "Smart", icon: "sparkles" }]} />
          {kind === "smart" && <p className="t-xs t-faint">Smart playlists fill themselves from rules and update when your library changes. Their order is set by the sort option.</p>}
        </div>
        {kind === "smart" && <SmartRuleEditor value={rules} onChange={setRules} showErrors={showErrors} />}
      </form>
    </Modal>
  );
}

/** Import an .m3u8/.m3u or LYRA .json playlist file. */
export function ImportPlaylistDialog({ open, onClose, onImported }: { open: boolean; onClose: () => void; onImported?: (p: Playlist) => void }) {
  const toast = useToast();
  const [file, setFile] = useState<File | null>(null);
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ playlist: Playlist; unmatched: string[] } | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => { if (open) { setFile(null); setName(""); setResult(null); setError(null); } }, [open]);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (!file) { setError("Choose a playlist file."); return; }
    const lower = file.name.toLowerCase();
    const format = lower.endsWith(".json") ? "json" : lower.endsWith(".m3u8") || lower.endsWith(".m3u") ? "m3u8" : null;
    if (!format) { setError("Supported files: .m3u8, .m3u or .json"); return; }
    if (file.size > 5 * 1024 * 1024) { setError("Playlist file is too large."); return; }
    setBusy(true); setError(null);
    try {
      const content = await file.text();
      const r = await playlistsApi.import({ format, content, name: name.trim() || undefined });
      invalidate(keys.playlists, keys.stats);
      setResult(r);
      toast.success(`Imported “${r.playlist.name}”`, `${r.playlist.track_count} tracks matched`);
      onImported?.(r.playlist);
      if (!r.unmatched.length) onClose();
    } catch (e2) {
      setError(errorMessage(e2));
    } finally { setBusy(false); }
  };

  return (
    <Modal open={open} onClose={onClose} title="Import playlist" description="Tracks are matched against your library by artist and title or filename." size="md"
      footer={result ? <Button variant="primary" onClick={onClose}>Done</Button> : <><Button variant="ghost" onClick={onClose}>Cancel</Button><Button variant="primary" type="submit" form="pl-import" loading={busy}>Import</Button></>}>
      {result ? (
        <div className="stack gap-3">
          <div className="form-warning"><Icon name="alert" size={16} /><span>{result.unmatched.length} entries couldn't be matched to tracks in your library.</span></div>
          <ul className="unmatched">{result.unmatched.slice(0, 100).map((u, i) => <li key={i} className="t-xs t-muted t-mono">{u}</li>)}</ul>
        </div>
      ) : (
        <form id="pl-import" className="stack gap-4" onSubmit={submit} noValidate>
          {error && <div className="form-error" role="alert"><Icon name="alert" size={16} /><span>{error}</span></div>}
          <Field label="Playlist file" hint=".m3u8, .m3u or LYRA .json export">
            <input type="file" className="input file-input" accept=".m3u8,.m3u,.json,audio/x-mpegurl,application/json" onChange={(e) => setFile(e.target.files?.[0] ?? null)} />
          </Field>
          <Field label="Name" hint="Optional — defaults to the name in the file"><Input value={name} onChange={(e) => setName(e.target.value)} maxLength={120} /></Field>
        </form>
      )}
    </Modal>
  );
}

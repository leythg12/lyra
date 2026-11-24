import type { SmartRules } from "@lyra/api-types";
import { Button, IconButton, Input, Select, Segmented } from "@/components/ui";
import {
  FORMATS, OP_LABELS, RULE_FIELDS, changeField, newRule, opsForField, validateDraft, type RuleField, type RuleOp, type RulesDraft,
} from "@/lib/smartRules";

/** Controlled editor for smart playlist rules. Serialize with `serializeDraft`. */
export function SmartRuleEditor({ value, onChange, showErrors }: { value: RulesDraft; onChange: (d: RulesDraft) => void; showErrors?: boolean }) {
  const v = validateDraft(value);
  const setRule = (id: string, patch: (r: RulesDraft["rules"][number]) => RulesDraft["rules"][number]) =>
    onChange({ ...value, rules: value.rules.map((r) => (r.id === id ? patch(r) : r)) });

  return (
    <fieldset className="rules">
      <legend className="field__label">Rules</legend>
      <div className="row gap-2 row--wrap">
        <span className="t-small t-muted">Include tracks matching</span>
        <Segmented<SmartRules["match"]> label="Match" size="sm" value={value.match} onChange={(m) => onChange({ ...value, match: m })}
          options={[{ value: "all", label: "all" }, { value: "any", label: "any" }]} />
        <span className="t-small t-muted">of these rules:</span>
      </div>
      <ol className="rules__list">
        {value.rules.map((r, i) => (
          <li key={r.id} className="rules__row">
            <Select selectSize="sm" aria-label={`Rule ${i + 1} field`} value={r.field}
              onChange={(e) => setRule(r.id, (x) => changeField(x, e.target.value as RuleField))}
              options={RULE_FIELDS.map((f) => ({ value: f.value, label: f.label }))} />
            <Select selectSize="sm" aria-label={`Rule ${i + 1} condition`} value={r.op}
              onChange={(e) => setRule(r.id, (x) => ({ ...x, op: e.target.value as RuleOp }))}
              options={opsForField(r.field).map((o) => ({ value: o, label: OP_LABELS[o] }))} />
            {r.field === "format" ? (
              <Select selectSize="sm" aria-label={`Rule ${i + 1} value`} value={r.value} onChange={(e) => setRule(r.id, (x) => ({ ...x, value: e.target.value }))}
                options={FORMATS.map((f) => ({ value: f, label: f.toUpperCase() }))} />
            ) : (
              <Input inputSize="sm" aria-label={`Rule ${i + 1} value`} value={r.value} inputMode={r.field === "year" ? "numeric" : undefined}
                placeholder={r.field === "year" ? "e.g. 1999" : "Value"} onChange={(e) => setRule(r.id, (x) => ({ ...x, value: e.target.value }))}
                aria-invalid={showErrors && v.errors[r.id] ? true : undefined} />
            )}
            <IconButton icon="trash" label={`Remove rule ${i + 1}`} size="sm" disabled={value.rules.length <= 1}
              onClick={() => onChange({ ...value, rules: value.rules.filter((x) => x.id !== r.id) })} />
            {showErrors && v.errors[r.id] && <span className="t-xs t-danger rules__err" role="alert">{v.errors[r.id]}</span>}
          </li>
        ))}
      </ol>
      <Button size="sm" variant="ghost" icon="plus" onClick={() => onChange({ ...value, rules: [...value.rules, newRule()] })}>Add rule</Button>
      <div className="row gap-3 row--wrap">
        <label className="row gap-2 t-small t-muted">Sort by
          <Select selectSize="sm" aria-label="Sort by" value={value.sort} onChange={(e) => onChange({ ...value, sort: e.target.value as SmartRules["sort"] })}
            options={[{ value: "artist", label: "Artist" }, { value: "album", label: "Album" }, { value: "title", label: "Title" }, { value: "created_at", label: "Recently added" }, { value: "random", label: "Random" }]} />
        </label>
        <label className="row gap-2 t-small t-muted">Limit
          <Input inputSize="sm" aria-label="Limit" style={{ width: 90 }} inputMode="numeric" placeholder="None" value={value.limit} onChange={(e) => onChange({ ...value, limit: e.target.value })} />
        </label>
      </div>
      {showErrors && v.limitError && <span className="t-xs t-danger" role="alert">{v.limitError}</span>}
    </fieldset>
  );
}

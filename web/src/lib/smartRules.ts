import type { AudioFormat, SmartRule, SmartRules } from "@lyra/api-types";

export type RuleField = SmartRule["field"];
export type RuleOp = SmartRule["op"];

export const RULE_FIELDS: { value: RuleField; label: string }[] = [
  { value: "artist", label: "Artist" },
  { value: "album", label: "Album" },
  { value: "title", label: "Title" },
  { value: "genre", label: "Genre" },
  { value: "year", label: "Year" },
  { value: "format", label: "Format" },
];

export const OP_LABELS: Record<RuleOp, string> = {
  eq: "is",
  contains: "contains",
  gte: "is at least",
  lte: "is at most",
};

export const FORMATS: AudioFormat[] = ["mp3", "flac", "wav", "aac", "ogg"];

export function opsForField(field: RuleField): RuleOp[] {
  if (field === "year") return ["eq", "gte", "lte"];
  if (field === "format") return ["eq"];
  return ["contains", "eq"];
}

/** Editor state: values are always strings (bound to inputs). */
export interface RuleDraft { id: string; field: RuleField; op: RuleOp; value: string }
export interface RulesDraft {
  match: SmartRules["match"];
  rules: RuleDraft[];
  sort: SmartRules["sort"];
  limit: string;
}

let n = 0;
const rid = () => `r${++n}`;

export function newRule(field: RuleField = "artist"): RuleDraft {
  return { id: rid(), field, op: opsForField(field)[0], value: field === "format" ? "flac" : "" };
}

export function emptyDraft(): RulesDraft {
  return { match: "all", rules: [newRule()], sort: "artist", limit: "" };
}

/** Change a rule's field, coercing op/value so the rule stays valid. */
export function changeField(rule: RuleDraft, field: RuleField): RuleDraft {
  const ops = opsForField(field);
  return {
    ...rule,
    field,
    op: ops.includes(rule.op) ? rule.op : ops[0],
    value: field === "format" ? (FORMATS.includes(rule.value as AudioFormat) ? rule.value : "flac") : rule.field === "format" ? "" : rule.value,
  };
}

export function draftFromRules(rules: SmartRules | null | undefined): RulesDraft {
  if (!rules) return emptyDraft();
  return {
    match: rules.match,
    rules: rules.rules.map((r) => ({ id: rid(), field: r.field, op: r.op, value: String(r.value) })),
    sort: rules.sort,
    limit: rules.limit === null || rules.limit === undefined ? "" : String(rules.limit),
  };
}

export interface RulesValidation { ok: boolean; errors: Record<string, string>; limitError?: string }

export function validateDraft(d: RulesDraft): RulesValidation {
  const errors: Record<string, string> = {};
  for (const r of d.rules) {
    const v = r.value.trim();
    if (!opsForField(r.field).includes(r.op)) errors[r.id] = "Unsupported condition";
    else if (!v) errors[r.id] = "Enter a value";
    else if (r.field === "year" && !/^\d{1,4}$/.test(v)) errors[r.id] = "Year must be a number";
    else if (r.field === "format" && !FORMATS.includes(v as AudioFormat)) errors[r.id] = "Unknown format";
  }
  let limitError: string | undefined;
  if (d.limit.trim() && !/^\d+$/.test(d.limit.trim())) limitError = "Limit must be a whole number";
  else if (d.limit.trim() && (Number(d.limit) < 1 || Number(d.limit) > 5000)) limitError = "Limit must be 1–5000";
  if (d.rules.length === 0) errors._ = "Add at least one rule";
  return { ok: Object.keys(errors).length === 0 && !limitError, errors, limitError };
}

/** Serialize editor state to the API shape. Throws if invalid. */
export function serializeDraft(d: RulesDraft): SmartRules {
  const v = validateDraft(d);
  if (!v.ok) throw new Error(Object.values(v.errors)[0] ?? v.limitError ?? "Invalid rules");
  return {
    match: d.match,
    rules: d.rules.map((r): SmartRule => ({
      field: r.field,
      op: r.op,
      value: r.field === "year" ? Number(r.value.trim()) : r.field === "format" ? r.value.trim().toLowerCase() : r.value.trim(),
    })),
    sort: d.sort,
    limit: d.limit.trim() ? Number(d.limit.trim()) : null,
  };
}

export function describeRules(rules: SmartRules): string {
  const parts = rules.rules.map((r) => `${RULE_FIELDS.find((f) => f.value === r.field)?.label ?? r.field} ${OP_LABELS[r.op]} “${r.value}”`);
  return parts.join(rules.match === "all" ? " and " : " or ");
}

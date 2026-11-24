import {
  cloneElement, forwardRef, isValidElement, useId, type InputHTMLAttributes, type ReactElement, type ReactNode,
  type SelectHTMLAttributes, type TextareaHTMLAttributes,
} from "react";
import { cx } from "@/lib/misc";
import { Icon, type IconName } from "./Icon";

/** Label + control + hint/error, wiring ids and aria-describedby automatically. */
export function Field({ label, hint, error, children, className, hideLabel }: {
  label: string; hint?: ReactNode; error?: string | null; children: ReactElement<Record<string, any>>; className?: string; hideLabel?: boolean;
}) {
  const id = useId();
  const hintId = hint ? `${id}-hint` : undefined;
  const errId = error ? `${id}-err` : undefined;
  const describedBy = [hintId, errId].filter(Boolean).join(" ") || undefined;
  const control = isValidElement(children)
    ? cloneElement(children as ReactElement<Record<string, unknown>>, { id, "aria-describedby": describedBy, "aria-invalid": error ? true : undefined })
    : children;
  return (
    <div className={cx("field", error && "field--error", className)}>
      <label htmlFor={id} className={cx("field__label", hideLabel && "sr-only")}>{label}</label>
      {control}
      {hint && !error && <p id={hintId} className="field__hint">{hint}</p>}
      {error && <p id={errId} className="field__error" role="alert">{error}</p>}
    </div>
  );
}

export interface InputProps extends InputHTMLAttributes<HTMLInputElement> {
  icon?: IconName;
  trailing?: ReactNode;
  inputSize?: "sm" | "md" | "lg";
}

export const Input = forwardRef<HTMLInputElement, InputProps>(function Input({ icon, trailing, className, inputSize = "md", ...rest }, ref) {
  if (!icon && !trailing) return <input ref={ref} className={cx("input", `input--${inputSize}`, className)} {...rest} />;
  return (
    <div className={cx("input-wrap", `input--${inputSize}`, className)}>
      {icon && <span className="input-wrap__icon"><Icon name={icon} size={18} /></span>}
      <input ref={ref} className={cx("input", `input--${inputSize}`, icon && "input--with-icon", trailing ? "input--with-trailing" : undefined)} {...rest} />
      {trailing && <span className="input-wrap__trailing">{trailing}</span>}
    </div>
  );
});

export const Textarea = forwardRef<HTMLTextAreaElement, TextareaHTMLAttributes<HTMLTextAreaElement>>(function Textarea({ className, ...rest }, ref) {
  return <textarea ref={ref} className={cx("input", "textarea", className)} {...rest} />;
});

export interface SelectProps extends SelectHTMLAttributes<HTMLSelectElement> {
  options: { value: string; label: string; disabled?: boolean }[];
  selectSize?: "sm" | "md";
}

export const Select = forwardRef<HTMLSelectElement, SelectProps>(function Select({ options, className, selectSize = "md", ...rest }, ref) {
  return (
    <div className={cx("select", `select--${selectSize}`, className)}>
      <select ref={ref} {...rest}>
        {options.map((o) => <option key={o.value} value={o.value} disabled={o.disabled}>{o.label}</option>)}
      </select>
      <Icon name="chevronDown" size={16} />
    </div>
  );
});

export function Checkbox({ checked, onChange, label, indeterminate, className, disabled }: {
  checked: boolean; onChange: (checked: boolean, shiftKey: boolean) => void; label: string; indeterminate?: boolean; className?: string; disabled?: boolean;
}) {
  return (
    <label className={cx("checkbox", className)} onClick={(e) => e.stopPropagation()}>
      <input
        type="checkbox"
        checked={checked}
        disabled={disabled}
        ref={(el) => { if (el) el.indeterminate = !!indeterminate; }}
        onChange={(e) => onChange(e.target.checked, (e.nativeEvent as MouseEvent).shiftKey ?? false)}
        aria-label={label}
      />
      <span className="checkbox__box" aria-hidden="true">
        {indeterminate ? <Icon name="minus" size={14} strokeWidth={2.5} /> : <Icon name="check" size={14} strokeWidth={2.5} />}
      </span>
    </label>
  );
}

/** Radio-group styled as a segmented control. */
export function Segmented<T extends string>({ value, onChange, options, label, disabled, size = "md" }: {
  value: T; onChange: (v: T) => void; options: { value: T; label: string; icon?: IconName }[]; label: string; disabled?: boolean; size?: "sm" | "md";
}) {
  const name = useId();
  return (
    <div className={cx("segmented", `segmented--${size}`, disabled && "is-disabled")} role="radiogroup" aria-label={label}>
      {options.map((o) => (
        <label key={o.value} className={cx("segmented__opt", value === o.value && "is-selected")}>
          <input type="radio" name={name} value={o.value} checked={value === o.value} disabled={disabled} onChange={() => onChange(o.value)} />
          {o.icon && <Icon name={o.icon} size={16} />}
          <span>{o.label}</span>
        </label>
      ))}
    </div>
  );
}

/** Range slider with filled track; commits on release via onCommit. */
export function Slider({ value, onChange, onCommit, min = 0, max = 100, step = 1, label, disabled, className }: {
  value: number; onChange: (v: number) => void; onCommit?: (v: number) => void; min?: number; max?: number; step?: number;
  label: string; disabled?: boolean; className?: string;
}) {
  const pct = ((value - min) / (max - min || 1)) * 100;
  const commit = (v: number) => onCommit?.(v);
  return (
    <input
      type="range"
      className={cx("slider", className)}
      min={min}
      max={max}
      step={step}
      value={value}
      disabled={disabled}
      aria-label={label}
      aria-valuetext={`${Math.round(value)}`}
      style={{ ["--fill" as string]: `${pct}%` }}
      onChange={(e) => onChange(Number(e.target.value))}
      onPointerUp={(e) => commit(Number((e.target as HTMLInputElement).value))}
      onKeyUp={(e) => { if (["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End", "PageUp", "PageDown"].includes(e.key)) commit(Number((e.target as HTMLInputElement).value)); }}
    />
  );
}

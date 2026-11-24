import { useRef, type KeyboardEvent } from "react";
import { cx } from "@/lib/misc";
import { Icon, type IconName } from "./Icon";

export interface TabDef<T extends string> { value: T; label: string; icon?: IconName; count?: number }

/** ARIA tabs (automatic activation). Panels should use id `${idBase}-panel-${value}`. */
export function Tabs<T extends string>({ tabs, value, onChange, label, idBase = "tabs", className }: {
  tabs: TabDef<T>[]; value: T; onChange: (v: T) => void; label: string; idBase?: string; className?: string;
}) {
  const refs = useRef<(HTMLButtonElement | null)[]>([]);
  const onKey = (e: KeyboardEvent, i: number) => {
    let n = -1;
    if (e.key === "ArrowRight") n = (i + 1) % tabs.length;
    else if (e.key === "ArrowLeft") n = (i - 1 + tabs.length) % tabs.length;
    else if (e.key === "Home") n = 0;
    else if (e.key === "End") n = tabs.length - 1;
    if (n >= 0) { e.preventDefault(); refs.current[n]?.focus(); onChange(tabs[n].value); }
  };
  return (
    <div className={cx("tabs", className)} role="tablist" aria-label={label}>
      {tabs.map((t, i) => {
        const selected = t.value === value;
        return (
          <button
            key={t.value}
            ref={(el) => { refs.current[i] = el; }}
            role="tab"
            type="button"
            id={`${idBase}-tab-${t.value}`}
            aria-selected={selected}
            aria-controls={`${idBase}-panel-${t.value}`}
            tabIndex={selected ? 0 : -1}
            className={cx("tab", selected && "is-selected")}
            onClick={() => onChange(t.value)}
            onKeyDown={(e) => onKey(e, i)}
          >
            {t.icon && <Icon name={t.icon} size={16} />}
            <span>{t.label}</span>
            {t.count !== undefined && <span className="tab__count">{t.count}</span>}
          </button>
        );
      })}
    </div>
  );
}

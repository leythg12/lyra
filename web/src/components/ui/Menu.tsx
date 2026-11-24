import { useEffect, useId, useLayoutEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { cx } from "@/lib/misc";
import { Icon, type IconName } from "./Icon";

export interface MenuItem {
  label: string;
  icon?: IconName;
  onSelect: () => void;
  danger?: boolean;
  disabled?: boolean;
  separatorBefore?: boolean;
}

/**
 * Accessible dropdown menu (menu button pattern): ↑/↓/Home/End move, Enter/Space select, Esc closes
 * and returns focus to the trigger. Rendered in a portal and positioned with fixed coordinates.
 */
export function Menu({ trigger, items, align = "end", label }: {
  trigger: (props: { ref: React.Ref<HTMLButtonElement>; onClick: () => void; "aria-haspopup": "menu"; "aria-expanded": boolean; "aria-controls": string; onKeyDown: (e: KeyboardEvent) => void }) => ReactNode;
  items: MenuItem[];
  align?: "start" | "end";
  label?: string;
}) {
  const [open, setOpen] = useState(false);
  const [pos, setPos] = useState<{ top: number; left?: number; right?: number; maxH: number } | null>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const id = useId();
  const enabled = items.map((it, i) => (it.disabled ? -1 : i)).filter((i) => i >= 0);

  const place = () => {
    const r = triggerRef.current?.getBoundingClientRect();
    if (!r) return;
    const below = window.innerHeight - r.bottom;
    const top = below > 220 || below > r.top ? r.bottom + 6 : Math.max(8, r.top - 6 - Math.min(320, items.length * 40 + 16));
    const maxH = below > 220 || below > r.top ? below - 16 : r.top - 16;
    setPos(align === "end" ? { top, right: Math.max(8, window.innerWidth - r.right), maxH } : { top, left: Math.max(8, r.left), maxH });
  };

  useLayoutEffect(() => { if (open) place(); }, [open]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (menuRef.current?.contains(e.target as Node) || triggerRef.current?.contains(e.target as Node)) return;
      setOpen(false);
    };
    const onScroll = () => setOpen(false);
    document.addEventListener("mousedown", onDown);
    window.addEventListener("resize", onScroll);
    window.addEventListener("scroll", onScroll, true);
    const t = setTimeout(() => {
      const first = menuRef.current?.querySelector<HTMLElement>('[role="menuitem"]:not([aria-disabled="true"])');
      first?.focus();
    }, 0);
    return () => {
      clearTimeout(t);
      document.removeEventListener("mousedown", onDown);
      window.removeEventListener("resize", onScroll);
      window.removeEventListener("scroll", onScroll, true);
    };
  }, [open]);

  const close = (focusTrigger = true) => { setOpen(false); if (focusTrigger) triggerRef.current?.focus(); };

  const onMenuKey = (e: KeyboardEvent) => {
    const els = Array.from(menuRef.current?.querySelectorAll<HTMLElement>('[role="menuitem"]') ?? []);
    const cur = els.indexOf(document.activeElement as HTMLElement);
    const focusIdx = (i: number) => els[i]?.focus();
    const enabledEls = enabled.map((i) => i);
    const pos = enabledEls.indexOf(cur);
    if (e.key === "ArrowDown") { e.preventDefault(); focusIdx(enabledEls[(pos + 1) % enabledEls.length]); }
    else if (e.key === "ArrowUp") { e.preventDefault(); focusIdx(enabledEls[(pos - 1 + enabledEls.length) % enabledEls.length]); }
    else if (e.key === "Home") { e.preventDefault(); focusIdx(enabledEls[0]); }
    else if (e.key === "End") { e.preventDefault(); focusIdx(enabledEls[enabledEls.length - 1]); }
    else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(); }
    else if (e.key === "Tab") { close(false); }
  };

  return (
    <>
      {trigger({
        ref: triggerRef,
        onClick: () => setOpen((o) => !o),
        "aria-haspopup": "menu",
        "aria-expanded": open,
        "aria-controls": id,
        onKeyDown: (e) => { if (e.key === "ArrowDown" && !open) { e.preventDefault(); setOpen(true); } },
      })}
      {open && createPortal(
        <div
          ref={menuRef}
          id={id}
          role="menu"
          aria-label={label}
          className="menu"
          style={{ top: pos?.top ?? -9999, left: pos?.left, right: pos?.right, maxHeight: pos?.maxH }}
          onKeyDown={onMenuKey}
        >
          {items.map((it, i) => (
            <div key={i}>
              {it.separatorBefore && <div className="menu__sep" role="separator" />}
              <button
                type="button"
                role="menuitem"
                tabIndex={-1}
                aria-disabled={it.disabled || undefined}
                className={cx("menu__item", it.danger && "menu__item--danger")}
                onClick={() => { if (it.disabled) return; close(); it.onSelect(); }}
              >
                {it.icon && <Icon name={it.icon} size={18} />}
                <span>{it.label}</span>
              </button>
            </div>
          ))}
        </div>,
        document.body,
      )}
    </>
  );
}

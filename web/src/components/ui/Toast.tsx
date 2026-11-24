import { createContext, useCallback, useContext, useMemo, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { cx } from "@/lib/misc";
import { Icon, type IconName } from "./Icon";

export type ToastKind = "success" | "error" | "info" | "warning";
interface ToastItem { id: number; kind: ToastKind; title: string; description?: string; action?: { label: string; onClick: () => void } }

interface ToastApi {
  show: (t: Omit<ToastItem, "id">, ms?: number) => void;
  success: (title: string, description?: string) => void;
  error: (title: string, description?: string) => void;
  info: (title: string, description?: string) => void;
  warning: (title: string, description?: string) => void;
}

const Ctx = createContext<ToastApi | null>(null);
const ICONS: Record<ToastKind, IconName> = { success: "check", error: "alert", info: "info", warning: "alert" };

export function ToastProvider({ children }: { children: ReactNode }) {
  const [items, setItems] = useState<ToastItem[]>([]);
  const next = useRef(1);
  const dismiss = useCallback((id: number) => setItems((xs) => xs.filter((x) => x.id !== id)), []);
  const show = useCallback((t: Omit<ToastItem, "id">, ms = t.kind === "error" ? 6000 : 3500) => {
    const id = next.current++;
    setItems((xs) => [...xs.slice(-3), { ...t, id }]);
    setTimeout(() => dismiss(id), ms);
  }, [dismiss]);
  const api = useMemo<ToastApi>(() => ({
    show,
    success: (title, description) => show({ kind: "success", title, description }),
    error: (title, description) => show({ kind: "error", title, description }),
    info: (title, description) => show({ kind: "info", title, description }),
    warning: (title, description) => show({ kind: "warning", title, description }),
  }), [show]);

  return (
    <Ctx.Provider value={api}>
      {children}
      {createPortal(
        <div className="toast-region" role="region" aria-label="Notifications">
          <div aria-live="polite" aria-atomic="false" className="toast-stack">
            {items.map((t) => (
              <div key={t.id} className={cx("toast", `toast--${t.kind}`)} role={t.kind === "error" ? "alert" : "status"}>
                <span className="toast__icon"><Icon name={ICONS[t.kind]} size={18} /></span>
                <div className="toast__body">
                  <p className="toast__title">{t.title}</p>
                  {t.description && <p className="toast__desc">{t.description}</p>}
                </div>
                {t.action && <button className="toast__action" onClick={() => { t.action!.onClick(); dismiss(t.id); }}>{t.action.label}</button>}
                <button className="toast__close" aria-label="Dismiss notification" onClick={() => dismiss(t.id)}><Icon name="close" size={14} /></button>
              </div>
            ))}
          </div>
        </div>,
        document.body,
      )}
    </Ctx.Provider>
  );
}

export function useToast(): ToastApi {
  const ctx = useContext(Ctx);
  if (!ctx) throw new Error("useToast must be used inside <ToastProvider>");
  return ctx;
}

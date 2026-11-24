import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { cx } from "@/lib/misc";
import { Button, IconButton } from "./Button";

const FOCUSABLE = 'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';

let openCount = 0;

export interface ModalProps {
  open: boolean;
  onClose: () => void;
  title: ReactNode;
  description?: ReactNode;
  children?: ReactNode;
  footer?: ReactNode;
  size?: "sm" | "md" | "lg";
  /** "dialog" = centered; "sheet" = bottom sheet on mobile, side panel on desktop. */
  variant?: "dialog" | "sheet";
  /** Prevent closing via Esc/backdrop (e.g. while saving). */
  dismissible?: boolean;
  initialFocus?: React.RefObject<HTMLElement | null>;
  role?: "dialog" | "alertdialog";
  className?: string;
}

export function Modal({
  open, onClose, title, description, children, footer, size = "md", variant = "dialog", dismissible = true,
  initialFocus, role = "dialog", className,
}: ModalProps) {
  const panelRef = useRef<HTMLDivElement>(null);
  const titleId = useId();
  const descId = useId();
  const closeRef = useRef(onClose);
  closeRef.current = onClose;
  const dismissRef = useRef(dismissible);
  dismissRef.current = dismissible;

  useEffect(() => {
    if (!open) return;
    const prevFocus = document.activeElement as HTMLElement | null;
    openCount++;
    document.body.style.overflow = "hidden";
    const t = setTimeout(() => {
      const panel = panelRef.current;
      if (!panel) return;
      const target = initialFocus?.current ?? panel.querySelector<HTMLElement>("[data-autofocus]") ?? panel.querySelector<HTMLElement>(FOCUSABLE);
      (target ?? panel).focus();
    }, 0);
    const onKey = (e: KeyboardEvent) => {
      const panel = panelRef.current;
      if (!panel) return;
      // only the top-most modal reacts
      const all = document.querySelectorAll(".modal");
      if (all[all.length - 1] !== panel) return;
      if (e.key === "Escape" && dismissRef.current) { e.stopPropagation(); closeRef.current(); }
      if (e.key === "Tab") {
        const f = Array.from(panel.querySelectorAll<HTMLElement>(FOCUSABLE)).filter((el) => el.offsetParent !== null || el === document.activeElement);
        if (f.length === 0) { e.preventDefault(); return; }
        const first = f[0], last = f[f.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
      }
    };
    document.addEventListener("keydown", onKey, true);
    return () => {
      clearTimeout(t);
      document.removeEventListener("keydown", onKey, true);
      openCount--;
      if (openCount <= 0) { openCount = 0; document.body.style.overflow = ""; }
      prevFocus?.focus?.();
    };
  }, [open, initialFocus]);

  if (!open) return null;
  return createPortal(
    <div
      className={cx("modal-backdrop", variant === "sheet" && "modal-backdrop--sheet")}
      onMouseDown={(e) => { if (e.target === e.currentTarget && dismissible) onClose(); }}
    >
      <div
        ref={panelRef}
        className={cx("modal", `modal--${size}`, variant === "sheet" && "modal--sheet", className)}
        role={role}
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={description ? descId : undefined}
        tabIndex={-1}
      >
        <header className="modal__header">
          <div className="stack gap-1 grow">
            <h2 id={titleId} className="modal__title">{title}</h2>
            {description && <p id={descId} className="modal__desc">{description}</p>}
          </div>
          {dismissible && <IconButton icon="close" label="Close" size="sm" onClick={onClose} />}
        </header>
        {children && <div className="modal__body">{children}</div>}
        {footer && <footer className="modal__footer">{footer}</footer>}
      </div>
    </div>,
    document.body,
  );
}

export function Sheet(props: Omit<ModalProps, "variant">) {
  return <Modal {...props} variant="sheet" />;
}

export function ConfirmDialog({
  open, onClose, onConfirm, title, children, confirmLabel = "Confirm", cancelLabel = "Cancel", danger, busy,
}: {
  open: boolean; onClose: () => void; onConfirm: () => void | Promise<unknown>; title: string; children?: ReactNode;
  confirmLabel?: string; cancelLabel?: string; danger?: boolean; busy?: boolean;
}) {
  const [running, setRunning] = useState(false);
  const loading = busy || running;
  const cancelRef = useRef<HTMLButtonElement>(null);
  return (
    <Modal
      open={open}
      onClose={() => { if (!loading) onClose(); }}
      title={title}
      size="sm"
      role="alertdialog"
      dismissible={!loading}
      initialFocus={danger ? cancelRef : undefined}
      footer={
        <>
          <Button ref={cancelRef} variant="ghost" onClick={onClose} disabled={loading}>{cancelLabel}</Button>
          <Button
            variant={danger ? "danger" : "primary"}
            loading={loading}
            onClick={async () => {
              setRunning(true);
              try { await onConfirm(); } finally { setRunning(false); }
            }}
          >
            {confirmLabel}
          </Button>
        </>
      }
    >
      {children && <div className="t-muted">{children}</div>}
    </Modal>
  );
}

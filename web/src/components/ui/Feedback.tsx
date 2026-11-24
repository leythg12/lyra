import type { CSSProperties, ReactNode } from "react";
import { cx } from "@/lib/misc";
import { Icon, type IconName } from "./Icon";

export function Spinner({ size = 18, label }: { size?: number; label?: string }) {
  return (
    <span className="spinner" style={{ width: size, height: size }} role={label ? "status" : undefined} aria-label={label}>
      <svg viewBox="0 0 24 24" width={size} height={size} aria-hidden="true">
        <circle cx="12" cy="12" r="9" fill="none" stroke="currentColor" strokeOpacity=".2" strokeWidth="2.5" />
        <path d="M21 12a9 9 0 0 0-9-9" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" />
      </svg>
    </span>
  );
}

export function Skeleton({ width, height = 14, radius, className, style }: {
  width?: number | string; height?: number | string; radius?: number | string; className?: string; style?: CSSProperties;
}) {
  return <span className={cx("skeleton", className)} aria-hidden="true" style={{ width, height, borderRadius: radius, ...style }} />;
}

export function SkeletonRows({ rows = 6, artwork = true }: { rows?: number; artwork?: boolean }) {
  return (
    <div className="stack gap-2" aria-busy="true" aria-label="Loading">
      {Array.from({ length: rows }, (_, i) => (
        <div key={i} className="row gap-3 skeleton-row">
          {artwork && <Skeleton width={40} height={40} radius={6} />}
          <div className="stack gap-2 grow">
            <Skeleton width={`${40 + ((i * 17) % 35)}%`} />
            <Skeleton width={`${20 + ((i * 11) % 20)}%`} height={12} />
          </div>
        </div>
      ))}
    </div>
  );
}

export function SkeletonCards({ count = 8 }: { count?: number }) {
  return (
    <div className="grid-cards" aria-busy="true" aria-label="Loading">
      {Array.from({ length: count }, (_, i) => (
        <div key={i} className="stack gap-2">
          <Skeleton width="100%" height="auto" style={{ aspectRatio: "1" }} radius={10} />
          <Skeleton width="70%" />
          <Skeleton width="45%" height={12} />
        </div>
      ))}
    </div>
  );
}

export function EmptyState({ icon = "music", title, children, action, compact }: {
  icon?: IconName; title: string; children?: ReactNode; action?: ReactNode; compact?: boolean;
}) {
  return (
    <div className={cx("empty", compact && "empty--compact")}>
      <div className="empty__icon"><Icon name={icon} size={compact ? 22 : 28} /></div>
      <h3 className="empty__title">{title}</h3>
      {children && <p className="empty__text">{children}</p>}
      {action && <div className="empty__action">{action}</div>}
    </div>
  );
}

export function ErrorState({ error, onRetry, title = "Couldn't load this" }: { error: unknown; onRetry?: () => void; title?: string }) {
  const msg = (error as { message?: string })?.message ?? "Something went wrong";
  return (
    <div className="empty empty--error" role="alert">
      <div className="empty__icon"><Icon name="alert" size={26} /></div>
      <h3 className="empty__title">{title}</h3>
      <p className="empty__text">{msg}</p>
      {onRetry && <div className="empty__action"><button className="btn btn--secondary btn--md" onClick={onRetry}><span>Try again</span></button></div>}
    </div>
  );
}

export function ProgressBar({ value, max = 1, label, tone = "accent", size = "md", indeterminate, className }: {
  value: number; max?: number; label?: string; tone?: "accent" | "success" | "danger" | "neutral" | "warning";
  size?: "sm" | "md"; indeterminate?: boolean; className?: string;
}) {
  const pct = max > 0 ? Math.max(0, Math.min(100, (value / max) * 100)) : 0;
  return (
    <div
      className={cx("progress", `progress--${tone}`, `progress--${size}`, indeterminate && "progress--indeterminate", className)}
      role="progressbar"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={indeterminate ? undefined : Math.round(pct)}
    >
      <div className="progress__bar" style={indeterminate ? undefined : { width: `${pct}%` }} />
    </div>
  );
}

export type Tone = "neutral" | "accent" | "success" | "warning" | "danger";

export function Badge({ tone = "neutral", children, className, title }: { tone?: Tone; children: ReactNode; className?: string; title?: string }) {
  return <span className={cx("badge", `badge--${tone}`, className)} title={title}>{children}</span>;
}

export function StatusDot({ status, label, pulse }: { status: "online" | "offline" | "warning" | "error" | "idle"; label?: string; pulse?: boolean }) {
  return (
    <span className="status">
      <span className={cx("status-dot", `status-dot--${status}`, pulse && status === "online" && "status-dot--pulse")} aria-hidden="true" />
      {label && <span className="status__label">{label}</span>}
    </span>
  );
}

/** Animated "now playing" equaliser bars. */
export function EqBars({ playing = true }: { playing?: boolean }) {
  return (
    <span className={cx("eq", !playing && "eq--paused")} aria-hidden="true">
      <span /><span /><span />
    </span>
  );
}

export function Card({ children, className, padded = true, as: Tag = "section", ...rest }: {
  children: ReactNode; className?: string; padded?: boolean; as?: "section" | "div" | "article"; "aria-label"?: string; "aria-labelledby"?: string;
}) {
  return <Tag className={cx("card", padded && "card--padded", className)} {...rest}>{children}</Tag>;
}

export function CardHeader({ title, action, subtitle, id }: { title: ReactNode; action?: ReactNode; subtitle?: ReactNode; id?: string }) {
  return (
    <div className="card__header">
      <div className="stack gap-1 grow">
        <h2 className="card__title" id={id}>{title}</h2>
        {subtitle && <p className="t-small t-muted">{subtitle}</p>}
      </div>
      {action}
    </div>
  );
}

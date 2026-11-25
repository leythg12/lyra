import { useEffect, useState } from "react";
import { cx, gradientFor, initials } from "@/lib/misc";
import { Icon, type IconName } from "./Icon";

/**
 * Square artwork with a deterministic gradient placeholder (seeded by e.g. album + artist),
 * used when there is no image or it fails to load.
 */
export function Artwork({ src, seed, alt = "", size, rounded = "md", icon = "music", showInitials, className, children }: {
  src?: string | null; seed: string; alt?: string; size?: number; rounded?: "sm" | "md" | "lg" | "full";
  icon?: IconName; showInitials?: boolean; className?: string; children?: React.ReactNode;
}) {
  const [failed, setFailed] = useState(false);
  useEffect(() => setFailed(false), [src]);
  const show = src && !failed;
  return (
    <div
      className={cx("artwork", `artwork--${rounded}`, className)}
      style={{ width: size, height: size, background: show ? undefined : gradientFor(seed) }}
    >
      {show ? (
        <img src={src} alt={alt} loading="lazy" decoding="async" onError={() => setFailed(true)} draggable={false} />
      ) : showInitials && initials(seed) ? (
        <span className="artwork__initials" aria-hidden="true">{initials(seed)}</span>
      ) : (
        <span className="artwork__icon" aria-hidden="true"><Icon name={icon} size={size ? Math.max(14, Math.round(size * 0.36)) : 32} /></span>
      )}
      {children}
    </div>
  );
}

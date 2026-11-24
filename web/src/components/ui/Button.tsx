import { forwardRef, type ButtonHTMLAttributes, type ReactNode } from "react";
import { Link, type LinkProps } from "react-router-dom";
import { cx } from "@/lib/misc";
import { Icon, type IconName } from "./Icon";
import { Spinner } from "./Feedback";

export type ButtonVariant = "primary" | "secondary" | "ghost" | "danger";
export type ButtonSize = "sm" | "md" | "lg";

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
  size?: ButtonSize;
  icon?: IconName;
  iconRight?: IconName;
  loading?: boolean;
  block?: boolean;
}

export function buttonClass(variant: ButtonVariant = "secondary", size: ButtonSize = "md", block = false, extra?: string) {
  return cx("btn", `btn--${variant}`, `btn--${size}`, block && "btn--block", extra);
}

export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button(
  { variant = "secondary", size = "md", icon, iconRight, loading, block, className, children, disabled, type = "button", ...rest },
  ref,
) {
  const iconSize = size === "sm" ? 16 : 18;
  return (
    <button
      ref={ref}
      type={type}
      className={buttonClass(variant, size, block, className)}
      disabled={disabled || loading}
      aria-busy={loading || undefined}
      {...rest}
    >
      {loading ? <Spinner size={iconSize} /> : icon ? <Icon name={icon} size={iconSize} /> : null}
      {children && <span>{children}</span>}
      {iconRight && !loading && <Icon name={iconRight} size={iconSize} />}
    </button>
  );
});

export function ButtonLink({ variant = "secondary", size = "md", icon, block, className, children, ...rest }: LinkProps & {
  variant?: ButtonVariant; size?: ButtonSize; icon?: IconName; block?: boolean; children?: ReactNode;
}) {
  return (
    <Link className={buttonClass(variant, size, block, className)} {...rest}>
      {icon && <Icon name={icon} size={size === "sm" ? 16 : 18} />}
      {children && <span>{children}</span>}
    </Link>
  );
}

export interface IconButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  icon: IconName;
  /** Accessible name (also shown as tooltip). */
  label: string;
  size?: ButtonSize;
  variant?: "ghost" | "filled" | "accent" | "danger";
  active?: boolean;
  loading?: boolean;
}

export const IconButton = forwardRef<HTMLButtonElement, IconButtonProps>(function IconButton(
  { icon, label, size = "md", variant = "ghost", active, loading, className, type = "button", disabled, ...rest },
  ref,
) {
  const s = size === "sm" ? 16 : size === "lg" ? 24 : 20;
  return (
    <button
      ref={ref}
      type={type}
      aria-label={label}
      title={label}
      className={cx("icon-btn", `icon-btn--${size}`, `icon-btn--${variant}`, active && "is-active", className)}
      disabled={disabled || loading}
      {...rest}
    >
      {loading ? <Spinner size={s} /> : <Icon name={icon} size={s} />}
    </button>
  );
});

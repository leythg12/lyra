import { lazy, Suspense, useEffect, useState } from "react";
import { NavLink, Outlet, useLocation } from "react-router-dom";
import { useAuth } from "@/auth/AuthContext";
import { useDevices } from "@/api/hooks";
import { Icon, IconButton, Logo, Spinner, type IconName } from "@/components/ui";
import { cx, isMac } from "@/lib/misc";
import { useRepeatKey } from "@/lib/keySequence";
import { usePreview } from "./PreviewPlayer";
import { featuredDevice } from "@/lib/live";
import { Dock } from "./Dock";
import { SearchPalette } from "./SearchPalette";

// Hidden section (no route, no nav, no search entry): opened only by 5x Backspace within 3 s
// with no text field focused. Separate lazy chunk.
const HiddenSection = lazy(() => import("@/videos/VideosPage"));

const NAV: { to: string; label: string; icon: IconName; end?: boolean }[] = [
  { to: "/", label: "Dashboard", icon: "home", end: true },
  { to: "/library", label: "Library", icon: "library" },
  { to: "/playlists", label: "Playlists", icon: "playlist" },
  { to: "/devices", label: "Devices", icon: "speaker" },
  { to: "/upload", label: "Upload", icon: "upload" },
  { to: "/settings", label: "Settings", icon: "settings" },
];
// Mobile tab bar: Settings lives in the top bar to keep 5 tabs.
const TABS = NAV.filter((n) => n.to !== "/settings");

export function useOnline(): boolean {
  const [online, setOnline] = useState(() => (typeof navigator === "undefined" ? true : navigator.onLine));
  useEffect(() => {
    const on = () => setOnline(true);
    const off = () => setOnline(false);
    window.addEventListener("online", on);
    window.addEventListener("offline", off);
    return () => { window.removeEventListener("online", on); window.removeEventListener("offline", off); };
  }, []);
  return online;
}

export function OfflineBanner() {
  const online = useOnline();
  if (online) return null;
  return (
    <div className="offline-banner" role="status">
      <Icon name="wifiOff" size={16} />
      <span>You're offline. LYRA Cloud is unreachable — your devices keep playing from their local library.</span>
    </div>
  );
}

export function AppShell() {
  const { user } = useAuth();
  const [searchOpen, setSearchOpen] = useState(false);
  const loc = useLocation();
  const preview = usePreview();
  const { data: devices } = useDevices();
  const hasDock = !!preview.track || !!featuredDevice(devices);
  const [hiddenOpen, setHiddenOpen] = useState(false);
  useRepeatKey(() => setHiddenOpen(true));

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); setSearchOpen((o) => !o); }
      else if (e.key === "/" && !isTyping(e.target)) { e.preventDefault(); setSearchOpen(true); }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  useEffect(() => { document.getElementById("main")?.focus({ preventScroll: true }); window.scrollTo(0, 0); }, [loc.pathname]);

  return (
    <div className={cx("shell", hasDock && "shell--dock")}>
      <a href="#main" className="skip-link">Skip to content</a>
      <aside className="sidebar" aria-label="Primary">
        <div className="sidebar__brand"><Logo size={30} /></div>
        <button className="sidebar__search" onClick={() => setSearchOpen(true)}>
          <Icon name="search" size={16} />
          <span>Search</span>
          <kbd>{isMac() ? <Icon name="command" size={12} title="Command" /> : "Ctrl"} K</kbd>
        </button>
        <nav className="sidebar__nav">
          {NAV.map((n) => (
            <NavLink key={n.to} to={n.to} end={n.end} className={({ isActive }) => cx("nav-item", isActive && "is-active")}>
              <Icon name={n.icon} size={20} />
              <span>{n.label}</span>
            </NavLink>
          ))}
        </nav>
        <div className="sidebar__footer">
          <NavLink to="/settings" className="sidebar__user">
            <span className="avatar" aria-hidden="true">{(user?.name || user?.email || "?").slice(0, 1).toUpperCase()}</span>
            <span className="stack" style={{ gap: 0, minWidth: 0 }}>
              <span className="truncate t-small">{user?.name || "Account"}</span>
              <span className="truncate t-xs t-faint">{user?.email}</span>
            </span>
          </NavLink>
        </div>
      </aside>

      <header className="topbar">
        <Logo size={26} />
        <div className="row gap-1">
          <IconButton icon="search" label="Search" onClick={() => setSearchOpen(true)} />
          <NavLink to="/settings" className="icon-btn icon-btn--md" aria-label="Settings" title="Settings"><Icon name="settings" size={20} /></NavLink>
        </div>
      </header>

      <main id="main" className="main" tabIndex={-1}>
        <OfflineBanner />
        <Suspense fallback={<div className="page-loading"><Spinner size={22} label="Loading page" /></div>}>
          <Outlet />
        </Suspense>
      </main>

      <Dock />

      <nav className="tabbar" aria-label="Primary">
        {TABS.map((n) => (
          <NavLink key={n.to} to={n.to} end={n.end} className={({ isActive }) => cx("tabbar__item", isActive && "is-active")}>
            <Icon name={n.icon} size={22} />
            <span>{n.label}</span>
          </NavLink>
        ))}
      </nav>

      {searchOpen && <SearchPalette open={searchOpen} onClose={() => setSearchOpen(false)} />}
      {hiddenOpen && <Suspense fallback={null}><HiddenSection onClose={() => setHiddenOpen(false)} /></Suspense>}
    </div>
  );
}

function isTyping(t: EventTarget | null) {
  const el = t as HTMLElement | null;
  if (!el) return false;
  return el.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName);
}

/** Standard page header. */
export function PageHeader({ title, subtitle, actions, eyebrow, back }: {
  title?: React.ReactNode; subtitle?: React.ReactNode; actions?: React.ReactNode; eyebrow?: string; back?: { to: string; label: string };
}) {
  return (
    <div className="page-header">
      {back && (
        <NavLink to={back.to} className="page-header__back"><Icon name="chevronLeft" size={16} /> {back.label}</NavLink>
      )}
      {(title || actions) && <div className="page-header__row">
        <div className="stack gap-1 grow">
          {eyebrow && <span className="eyebrow">{eyebrow}</span>}
          <h1 className="t-title">{title}</h1>
          {subtitle && <p className="t-muted">{subtitle}</p>}
        </div>
        {actions && <div className="page-header__actions">{actions}</div>}
      </div>}
    </div>
  );
}

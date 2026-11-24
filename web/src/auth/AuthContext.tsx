import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { Navigate, useLocation, useNavigate } from "react-router-dom";
import type { User } from "@lyra/api-types";
import { authApi } from "@/api/endpoints";
import { isApiError, setUnauthorizedHandler } from "@/api/client";
import { clearQueryCache } from "@/api/query";
import { Logo, Spinner, Button } from "@/components/ui";

type Status = "loading" | "authenticated" | "anonymous" | "error";

interface AuthValue {
  user: User | null;
  status: Status;
  login: (email: string, password: string) => Promise<User>;
  signup: (name: string, email: string, password: string) => Promise<User>;
  logout: () => Promise<void>;
  setUser: (u: User) => void;
  retry: () => void;
}

const Ctx = createContext<AuthValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUserState] = useState<User | null>(null);
  const [status, setStatus] = useState<Status>("loading");
  const [attempt, setAttempt] = useState(0);
  const navigate = useNavigate();

  useEffect(() => {
    let alive = true;
    authApi.me().then(
      (u) => { if (alive) { setUserState(u); setStatus("authenticated"); } },
      (e) => {
        if (!alive) return;
        if (isApiError(e) && (e.status === 401 || e.status === 403)) { setUserState(null); setStatus("anonymous"); }
        else setStatus("error");
      },
    );
    return () => { alive = false; };
  }, [attempt]);

  // Any 401 from the API (expired session) → back to login, keeping the current location.
  useEffect(() => setUnauthorizedHandler(() => {
    setUserState(null);
    setStatus("anonymous");
    clearQueryCache();
    const { pathname, search } = window.location;
    if (!pathname.startsWith("/login") && !pathname.startsWith("/signup")) {
      navigate(`/login?next=${encodeURIComponent(pathname + search)}`, { replace: true });
    }
  }), [navigate]);

  const login = useCallback(async (email: string, password: string) => {
    const u = await authApi.login({ email, password });
    clearQueryCache();
    setUserState(u); setStatus("authenticated");
    return u;
  }, []);
  const signup = useCallback(async (name: string, email: string, password: string) => {
    const u = await authApi.signup({ name, email, password });
    clearQueryCache();
    setUserState(u); setStatus("authenticated");
    return u;
  }, []);
  const logout = useCallback(async () => {
    try { await authApi.logout(); } catch { /* session may already be gone */ }
    clearQueryCache();
    setUserState(null); setStatus("anonymous");
    navigate("/login", { replace: true });
  }, [navigate]);

  const value = useMemo<AuthValue>(() => ({
    user, status, login, signup, logout,
    setUser: (u) => setUserState(u),
    retry: () => { setStatus("loading"); setAttempt((a) => a + 1); },
  }), [user, status, login, signup, logout]);

  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

export function useAuth(): AuthValue {
  const v = useContext(Ctx);
  if (!v) throw new Error("useAuth must be used within <AuthProvider>");
  return v;
}

export function useUser(): User {
  const { user } = useAuth();
  if (!user) throw new Error("useUser used outside a protected route");
  return user;
}

export function Splash({ error, onRetry }: { error?: boolean; onRetry?: () => void }) {
  return (
    <div className="splash" role={error ? "alert" : "status"} aria-live="polite">
      <Logo size={44} />
      {error ? (
        <>
          <p className="t-muted">Can't reach LYRA Cloud right now.</p>
          <Button variant="secondary" onClick={onRetry} icon="refresh">Try again</Button>
        </>
      ) : (
        <Spinner size={22} label="Loading LYRA" />
      )}
    </div>
  );
}

export function RequireAuth({ children }: { children: ReactNode }) {
  const { status, retry } = useAuth();
  const loc = useLocation();
  if (status === "loading") return <Splash />;
  if (status === "error") return <Splash error onRetry={retry} />;
  if (status === "anonymous") return <Navigate to={`/login?next=${encodeURIComponent(loc.pathname + loc.search)}`} replace />;
  return <>{children}</>;
}

/** Login/signup pages: if already signed in, go to `next`. */
export function RedirectIfAuthed({ children }: { children: ReactNode }) {
  const { status } = useAuth();
  const loc = useLocation();
  if (status === "loading") return <Splash />;
  if (status === "authenticated") {
    const next = new URLSearchParams(loc.search).get("next");
    return <Navigate to={safeNext(next)} replace />;
  }
  return <>{children}</>;
}

/** Only allow same-site relative redirects (no open redirect via ?next=//evil). */
export function safeNext(next: string | null): string {
  if (!next || !next.startsWith("/") || next.startsWith("//") || next.startsWith("/\\")) return "/";
  // Browsers strip tab/CR/LF from URLs ("/\t/evil" -> "//evil") and treat "\" like "/":
  // reject control characters and backslashes anywhere, and verify the result stays same-origin.
  if (/[\u0000-\u001f\u007f\\]/.test(next)) return "/";
  try {
    const base = "https://lyra.invalid";
    if (new URL(next, base).origin !== base) return "/";
  } catch {
    return "/";
  }
  return next;
}

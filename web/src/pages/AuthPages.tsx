import { useState, type FormEvent } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { useAuth, safeNext } from "@/auth/AuthContext";
import { errorMessage, isApiError } from "@/api/client";
import { Button, Field, Icon, Input, Logo } from "@/components/ui";

function AuthLayout({ title, subtitle, children, alt }: { title: string; subtitle: string; children: React.ReactNode; alt: React.ReactNode }) {
  return (
    <main className="auth">
      <div className="auth__card page-enter">
        <div className="auth__brand">
          <Logo size={48} wordmark={false} />
          <div className="stack gap-1">
            <h1 className="t-title">{title}</h1>
            <p className="t-muted">{subtitle}</p>
          </div>
        </div>
        <div className="auth__panel">{children}</div>
        <p className="auth__alt">{alt}</p>
      </div>
    </main>
  );
}

export function LoginPage() {
  const { login } = useAuth();
  const navigate = useNavigate();
  const loc = useLocation();
  const next = safeNext(new URLSearchParams(loc.search).get("next"));
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    if (!email.trim() || !password) { setError("Enter your email and password."); return; }
    setBusy(true);
    try {
      await login(email.trim(), password);
      navigate(next, { replace: true });
    } catch (err) {
      setError(isApiError(err) && err.status === 401 ? "Incorrect email or password." : errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <AuthLayout
      title="Sign in to LYRA"
      subtitle="Your music, everywhere you are."
      alt={<>New here? <Link className="link" to={`/signup${loc.search}`}>Create an account</Link></>}
    >
      <form className="stack gap-4" onSubmit={submit} noValidate>
        {error && <div className="form-error" role="alert"><Icon name="alert" size={16} /><span>{error}</span></div>}
        <Field label="Email">
          <Input type="email" autoComplete="email" value={email} onChange={(e) => setEmail(e.target.value)} required autoFocus />
        </Field>
        <Field label="Password">
          <Input type="password" autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} required />
        </Field>
        <Button type="submit" variant="primary" size="lg" block loading={busy}>Sign in</Button>
      </form>
    </AuthLayout>
  );
}

export function SignupPage() {
  const { signup } = useAuth();
  const navigate = useNavigate();
  const loc = useLocation();
  const next = safeNext(new URLSearchParams(loc.search).get("next"));
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [error, setError] = useState<string | null>(null);
  const [disabled, setDisabled] = useState(false);
  const [busy, setBusy] = useState(false);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    const errs: Record<string, string> = {};
    if (!name.trim()) errs.name = "Enter your name.";
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email.trim())) errs.email = "Enter a valid email address.";
    if (password.length < 10) errs.password = "Use at least 10 characters.";
    setErrors(errs);
    if (Object.keys(errs).length) return;
    setBusy(true);
    try {
      await signup(name.trim(), email.trim(), password);
      navigate(next, { replace: true });
    } catch (err) {
      if (isApiError(err) && err.code === "signup_disabled") setDisabled(true);
      else if (isApiError(err) && err.code === "conflict") setErrors({ email: "An account with this email already exists." });
      else setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <AuthLayout
      title="Create your account"
      subtitle="The first account becomes the owner of this LYRA Cloud."
      alt={<>Already have an account? <Link className="link" to={`/login${loc.search}`}>Sign in</Link></>}
    >
      {disabled ? (
        <div className="stack gap-4" role="alert">
          <div className="form-info"><Icon name="info" size={16} /><span><strong>Sign-up is closed.</strong> This LYRA Cloud already has an owner and isn't accepting new accounts. Ask the owner to enable sign-ups (<span className="t-mono">ALLOW_SIGNUP=true</span>).</span></div>
          <Link to="/login" className="btn btn--primary btn--lg btn--block"><span>Go to sign in</span></Link>
        </div>
      ) : (
        <form className="stack gap-4" onSubmit={submit} noValidate>
          {error && <div className="form-error" role="alert"><Icon name="alert" size={16} /><span>{error}</span></div>}
          <Field label="Name" error={errors.name}>
            <Input autoComplete="name" value={name} onChange={(e) => setName(e.target.value)} autoFocus />
          </Field>
          <Field label="Email" error={errors.email}>
            <Input type="email" autoComplete="email" value={email} onChange={(e) => setEmail(e.target.value)} />
          </Field>
          <Field label="Password" hint="At least 10 characters." error={errors.password}>
            <Input type="password" autoComplete="new-password" value={password} onChange={(e) => setPassword(e.target.value)} />
          </Field>
          <Button type="submit" variant="primary" size="lg" block loading={busy}>Create account</Button>
        </form>
      )}
    </AuthLayout>
  );
}

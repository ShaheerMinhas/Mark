import { useEffect, useState } from "react";
import {
  ADMIN_AUTH_EXPIRED_EVENT,
  adminApi,
  clearAdminSession,
  getAdminToken,
  setAdminToken,
} from "../api/client.js";
import AdminConsole from "./AdminConsole.jsx";
import AuthChrome, { PasswordField, AuthField, useAuthFeedback } from "./AuthChrome.jsx";

export default function AdminApp() {
  const [operator, setOperator] = useState(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    if (!getAdminToken()) {
      setLoading(false);
      return;
    }
    adminApi("/api/auth/admin/me")
      .then(setOperator)
      .catch(() => setOperator(null))
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    function onExpired() {
      setOperator(null);
    }
    window.addEventListener(ADMIN_AUTH_EXPIRED_EVENT, onExpired);
    return () => window.removeEventListener(ADMIN_AUTH_EXPIRED_EVENT, onExpired);
  }, []);

  function signOut() {
    const token = getAdminToken();
    clearAdminSession();
    setOperator(null);
    if (token) {
      fetch("/api/auth/admin/logout", {
        method: "POST",
        headers: { Authorization: `Bearer ${token}` },
      }).catch(() => {});
    }
  }

  if (loading) {
    return (
      <div className="screen">
        <div className="empty" style={{ margin: "4rem auto", maxWidth: 320 }}>Loading…</div>
      </div>
    );
  }

  if (!operator) return <AdminLogin onSuccess={setOperator} />;

  return (
    <div className="app-shell screen">
      <aside className="app-side">
        <div className="app-brand">
          <span className="app-brand-mark">M</span>
          <span>
            Mark
            <small>Operator</small>
          </span>
        </div>
        <div className="app-user">
          <strong title={operator.full_name}>{operator.full_name}</strong>
          <span>{operator.email}</span>
          <button type="button" className="app-signout" onClick={signOut}>Sign out</button>
        </div>
      </aside>
      <main className="content">
        <AdminConsole />
      </main>
    </div>
  );
}

function AdminLogin({ onSuccess }) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const { error, errorNonce, pending, setPending, fail, clearError } = useAuthFeedback();

  async function submit(event) {
    event.preventDefault();
    clearError();
    setPending(true);
    try {
      const data = await adminApi("/api/auth/admin/login", {
        method: "POST",
        body: { email, password, next: "/admin" },
      });
      setAdminToken(data.access_token);
      onSuccess(data.operator);
    } catch (err) {
      fail(err.message);
    } finally {
      setPending(false);
    }
  }

  return (
    <AuthChrome
      kicker="Operator"
      headline="The console behind Mark."
      lede="Customer passwords do not open this door. Use the operator account that was granted separately."
      points={[]}
      backLabel="Customer site"
      backHref="/"
      errorNonce={errorNonce}
      invalid={Boolean(error)}
    >
      <form
        className="auth-form"
        aria-busy={pending}
        aria-describedby={error ? "auth-error" : undefined}
        onSubmit={submit}
      >
        <h1 className="auth-panel-title">Operator sign-in</h1>
        <p className="auth-panel-sub">Platform operators only.</p>
        <AuthField
          id="admin-email"
          label="Email"
          type="email"
          name="email"
          autoComplete="username"
          inputMode="email"
          spellCheck={false}
          required
          disabled={pending}
          value={email}
          onChange={(event) => setEmail(event.target.value)}
        />
        <PasswordField
          id="admin-password"
          label="Password"
          name="password"
          autoComplete="current-password"
          required
          disabled={pending}
          shown={showPassword}
          onToggle={() => setShowPassword((value) => !value)}
          value={password}
          onChange={(event) => setPassword(event.target.value)}
        />
        <button className="auth-submit" type="submit" disabled={pending}>
          {pending ? <span className="auth-spinner" aria-hidden="true" /> : null}
          {pending ? "Signing in…" : "Sign in"}
        </button>
        {error ? (
          <p className="auth-error" id="auth-error" role="alert">
            {error}
          </p>
        ) : null}
      </form>
    </AuthChrome>
  );
}

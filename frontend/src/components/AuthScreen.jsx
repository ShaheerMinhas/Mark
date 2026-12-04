import { useEffect, useState } from "react";
import { useAuth } from "../context/AuthContext.jsx";
import AuthChrome, { AuthField, PasswordField, useAuthFeedback } from "./AuthChrome.jsx";

export default function AuthScreen({ initialTab = "login", onBack }) {
  const { login, register } = useAuth();
  const [tab, setTab] = useState(initialTab);
  const [accountType, setAccountType] = useState("individual");
  const [showPassword, setShowPassword] = useState(false);
  const { error, errorNonce, pending, setPending, fail, clearError } = useAuthFeedback();

  const [loginForm, setLoginForm] = useState({ email: "", password: "" });
  const [regForm, setRegForm] = useState({
    full_name: "",
    email: "",
    password: "",
    organization_name: "",
  });

  useEffect(() => {
    if (tab !== "register" || accountType !== "organization") return;
    const field = document.getElementById("reg-org");
    if (!field) return;
    const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    field.scrollIntoView({ block: "nearest", behavior: reduce ? "auto" : "smooth" });
  }, [tab, accountType]);

  function selectTab(next) {
    setTab(next);
    clearError();
    setShowPassword(false);
    const hash = next === "register" ? "#register" : "#login";
    if (window.location.hash !== hash) window.history.replaceState(null, "", hash);
  }

  function onTabKeyDown(event) {
    if (event.key !== "ArrowRight" && event.key !== "ArrowLeft") return;
    event.preventDefault();
    const next = tab === "login" ? "register" : "login";
    selectTab(next);
    const id = next === "login" ? "auth-tab-login" : "auth-tab-register";
    document.getElementById(id)?.focus();
  }

  async function handleLogin(event) {
    event.preventDefault();
    clearError();
    setPending(true);
    try {
      await login(loginForm.email, loginForm.password);
    } catch (err) {
      fail(err.message);
    } finally {
      setPending(false);
    }
  }

  async function handleRegister(event) {
    event.preventDefault();
    clearError();
    setPending(true);
    try {
      await register({
        email: regForm.email,
        password: regForm.password,
        full_name: regForm.full_name,
        account_type: accountType,
        organization_name: accountType === "organization" ? regForm.organization_name : null,
      });
    } catch (err) {
      fail(err.message);
    } finally {
      setPending(false);
    }
  }

  return (
    <AuthChrome onBack={onBack} errorNonce={errorNonce} invalid={Boolean(error)}>
      <div className="auth-tabs" role="tablist" aria-label="Account" data-tab={tab} onKeyDown={onTabKeyDown}>
        <span className="auth-tabs-indicator" aria-hidden="true" />
        <button
          type="button"
          className="auth-tab"
          id="auth-tab-login"
          role="tab"
          aria-selected={tab === "login"}
          aria-controls="auth-panel-login"
          tabIndex={tab === "login" ? 0 : -1}
          onClick={() => selectTab("login")}
        >
          Sign in
        </button>
        <button
          type="button"
          className="auth-tab"
          id="auth-tab-register"
          role="tab"
          aria-selected={tab === "register"}
          aria-controls="auth-panel-register"
          tabIndex={tab === "register" ? 0 : -1}
          onClick={() => selectTab("register")}
        >
          Register
        </button>
      </div>

      {tab === "login" ? (
        <form
          className="auth-form"
          id="auth-panel-login"
          role="tabpanel"
          aria-labelledby="auth-tab-login"
          aria-busy={pending}
          aria-describedby={error ? "auth-error" : undefined}
          onSubmit={handleLogin}
        >
          <h1 className="auth-panel-title">Welcome back</h1>
          <p className="auth-panel-sub">Use the email on your Mark account.</p>
          <AuthField
            id="login-email"
            label="Email"
            type="email"
            name="email"
            autoComplete="username"
            inputMode="email"
            spellCheck={false}
            required
            disabled={pending}
            value={loginForm.email}
            onChange={(event) => setLoginForm({ ...loginForm, email: event.target.value })}
          />
          <PasswordField
            id="login-password"
            label="Password"
            name="password"
            autoComplete="current-password"
            required
            disabled={pending}
            shown={showPassword}
            onToggle={() => setShowPassword((value) => !value)}
            value={loginForm.password}
            onChange={(event) => setLoginForm({ ...loginForm, password: event.target.value })}
          />
          <button className="auth-submit" type="submit" disabled={pending}>
            {pending ? <span className="auth-spinner" aria-hidden="true" /> : null}
            {pending ? "Signing in…" : "Sign in"}
          </button>
          {error ? (
            <p className="auth-error" id="auth-error" role="alert">
              {error}
            </p>
          ) : (
            <p className="auth-note">No LinkedIn login. Mark searches the public web.</p>
          )}
        </form>
      ) : (
        <form
          className="auth-form"
          id="auth-panel-register"
          role="tabpanel"
          aria-labelledby="auth-tab-register"
          aria-busy={pending}
          aria-describedby={error ? "auth-error" : undefined}
          onSubmit={handleRegister}
        >
          <h1 className="auth-panel-title">Create your account</h1>
          <p className="auth-panel-sub">For yourself, or for an organization you manage.</p>
          <AuthField
            id="reg-name"
            label="Full name"
            type="text"
            name="name"
            autoComplete="name"
            required
            disabled={pending}
            value={regForm.full_name}
            onChange={(event) => setRegForm({ ...regForm, full_name: event.target.value })}
          />
          <AuthField
            id="reg-email"
            label="Email"
            type="email"
            name="email"
            autoComplete="email"
            inputMode="email"
            spellCheck={false}
            required
            disabled={pending}
            value={regForm.email}
            onChange={(event) => setRegForm({ ...regForm, email: event.target.value })}
          />
          <PasswordField
            id="reg-password"
            label="Password"
            name="password"
            autoComplete="new-password"
            minLength={8}
            required
            hint="At least 8 characters."
            disabled={pending}
            shown={showPassword}
            onToggle={() => setShowPassword((value) => !value)}
            value={regForm.password}
            onChange={(event) => setRegForm({ ...regForm, password: event.target.value })}
          />
          <fieldset className="auth-choice" disabled={pending}>
            <legend>Account type</legend>
            <div className="auth-choice-options">
              <label>
                <input
                  type="radio"
                  name="acct"
                  value="individual"
                  checked={accountType === "individual"}
                  onChange={() => setAccountType("individual")}
                />
                Individual
              </label>
              <label>
                <input
                  type="radio"
                  name="acct"
                  value="organization"
                  checked={accountType === "organization"}
                  onChange={() => setAccountType("organization")}
                />
                Organization
              </label>
            </div>
          </fieldset>
          {accountType === "organization" && (
            <AuthField
              id="reg-org"
              label="Organization name"
              type="text"
              name="organization"
              autoComplete="organization"
              required
              disabled={pending}
              value={regForm.organization_name}
              onChange={(event) => setRegForm({ ...regForm, organization_name: event.target.value })}
            />
          )}
          <button className="auth-submit" type="submit" disabled={pending}>
            {pending ? <span className="auth-spinner" aria-hidden="true" /> : null}
            {pending ? "Creating account…" : "Create account"}
          </button>
          {error ? (
            <p className="auth-error" id="auth-error" role="alert">
              {error}
            </p>
          ) : null}
        </form>
      )}
    </AuthChrome>
  );
}

import { useEffect, useState } from "react";
import "../styles/auth.css";

const DEFAULT_POINTS = [
  "Describe a prospect in plain language",
  "Review role, company, and contact signals",
  "Keep the work for yourself or your team",
];

export function useAuthFeedback() {
  const [error, setError] = useState("");
  const [errorNonce, setErrorNonce] = useState(0);
  const [pending, setPending] = useState(false);

  function fail(message) {
    setError(message || "Something went wrong. Try again.");
    setErrorNonce((n) => n + 1);
  }

  function clearError() {
    setError("");
  }

  return { error, errorNonce, pending, setPending, fail, clearError };
}

export function AuthField({ id, label, hint, trailing, describedBy, ...props }) {
  const hintId = hint ? `${id}-hint` : undefined;
  const described = [hintId, describedBy].filter(Boolean).join(" ") || undefined;

  return (
    <div className="auth-field">
      <label htmlFor={id}>{label}</label>
      <div className="auth-control">
        <input id={id} aria-describedby={described} {...props} />
        {trailing}
      </div>
      {hint ? (
        <p className="auth-hint" id={hintId}>
          {hint}
        </p>
      ) : null}
    </div>
  );
}

export function PasswordField({ id, label, shown, onToggle, disabled, hint, ...props }) {
  return (
    <AuthField
      id={id}
      label={label}
      hint={hint}
      type={shown ? "text" : "password"}
      disabled={disabled}
      trailing={
        <button
          type="button"
          className="auth-reveal"
          aria-pressed={shown}
          aria-label={shown ? "Hide password" : "Show password"}
          disabled={disabled}
          onClick={onToggle}
        >
          {shown ? "Hide" : "Show"}
        </button>
      }
      {...props}
    />
  );
}

export default function AuthChrome({
  kicker = "Lead discovery",
  headline = "Find the right people.",
  lede = "Search the public web, review enriched profiles, and pick up where you left off.",
  points = DEFAULT_POINTS,
  backLabel = "Back to home",
  onBack,
  backHref,
  errorNonce = 0,
  invalid = false,
  children,
}) {
  const [shaking, setShaking] = useState(false);

  useEffect(() => {
    const meta = document.querySelector('meta[name="theme-color"]');
    const previous = meta?.getAttribute("content");
    if (meta) meta.setAttribute("content", "#07110e");
    return () => {
      if (meta && previous) meta.setAttribute("content", previous);
    };
  }, []);

  useEffect(() => {
    if (!errorNonce) return undefined;
    setShaking(true);
    const id = window.setTimeout(() => setShaking(false), 700);
    return () => window.clearTimeout(id);
  }, [errorNonce]);

  const back = onBack ? (
    <button type="button" className="auth-back" onClick={onBack}>
      ← {backLabel}
    </button>
  ) : backHref ? (
    <a className="auth-back" href={backHref}>
      ← {backLabel}
    </a>
  ) : null;

  return (
    <div className="auth-stage">
      <div className="auth-ambient" aria-hidden="true">
        <div className="auth-wash" />
        <div className="auth-orb auth-orb-a" />
        <div className="auth-orb auth-orb-b" />
        <div className="auth-orb auth-orb-c" />
        <div className="auth-grid" />
        <div className="auth-sheen" />
        <div className="auth-vignette" />
      </div>

      <div className="auth-layout">
        <section className="auth-story">
          {back}
          <div className="auth-brand-row">
            <span className="auth-mark" aria-hidden="true">
              <svg viewBox="0 0 32 32" width="28" height="28">
                <rect x="1.2" y="1.2" width="29.6" height="29.6" rx="9" fill="none" stroke="currentColor" strokeWidth="1.4" />
                <circle cx="23" cy="9.5" r="2.1" fill="#e85d04" />
                <path
                  d="M8 22.5V11.2l4.3 6.6L16.6 11.2v11.3"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="1.6"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
              </svg>
            </span>
            <p className="auth-wordmark">Mark</p>
          </div>
          <p className="auth-kicker">{kicker}</p>
          <p className="auth-headline">{headline}</p>
          <p className="auth-lede">{lede}</p>
          {points?.length ? (
            <ul className="auth-points">
              {points.map((point) => (
                <li key={point}>{point}</li>
              ))}
            </ul>
          ) : null}
        </section>

        <div className={`auth-panel${invalid ? " is-invalid" : ""}`}>
          <div className={`auth-panel-body${shaking ? " is-shaking" : ""}`}>{children}</div>
        </div>
      </div>
    </div>
  );
}

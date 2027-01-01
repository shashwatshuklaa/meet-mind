import { useState, type FormEvent } from "react";
import { Feather, Loader2, RefreshCw } from "lucide-react";

import { ApiError, loginAccount, registerAccount, type SystemHealthResult } from "../lib/api";
import type { AuthSession } from "../types/domain";
import { StatusPill } from "./StatusPill";

type AuthMode = "login" | "register";

interface AuthViewProps {
  health: SystemHealthResult | null;
  healthLoading: boolean;
  onRefreshHealth: () => void;
  onAuthenticated: (session: AuthSession) => void;
}

export function AuthView({
  health,
  healthLoading,
  onRefreshHealth,
  onAuthenticated,
}: AuthViewProps) {
  const [mode, setMode] = useState<AuthMode>("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [workspaceName, setWorkspaceName] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError(null);
    setSubmitting(true);
    try {
      const session =
        mode === "login"
          ? await loginAccount({ email, password })
          : await registerAccount({
              email,
              password,
              display_name: displayName,
              workspace_name: workspaceName.trim() || undefined,
            });
      onAuthenticated(session);
    } catch (err) {
      setError(
        err instanceof ApiError ? err.message : "Unable to reach the MeetMind server right now.",
      );
    } finally {
      setSubmitting(false);
    }
  }

  const apiTone = healthLoading ? "loading" : health?.apiReachable ? "ok" : "error";
  const apiLabel = healthLoading
    ? "Checking"
    : health?.apiReachable
      ? `Online (${health.environment ?? "local"})`
      : "Unreachable";

  const dbTone = healthLoading
    ? "loading"
    : health?.database === "ok"
      ? "ok"
      : health?.database === "unavailable"
        ? "warn"
        : "error";
  const dbLabel = healthLoading
    ? "Checking"
    : health?.database === "ok"
      ? "Connected"
      : health?.database === "unavailable"
        ? "Unavailable"
        : "Unknown";

  return (
    <div className="auth-shell">
      <header className="app-header">
        <div className="app-header__inner">
          <div className="brand">
            <span className="brand__mark" aria-hidden="true">
              <Feather size={16} strokeWidth={1.75} />
            </span>
            <span className="brand__name">MeetMind</span>
          </div>
          <span className="milestone-tag">Phase 1 · Local Workspace</span>
        </div>
      </header>

      <main className="auth-main">
        <article className="editorial-sheet auth-card">
          <div className="auth-intro">
            <p className="editorial-eyebrow">Local-First Meeting Intelligence</p>
            <h1 className="editorial-hero__title">Quiet clarity for every conversation.</h1>
            <p className="editorial-hero__lead">
              Sign in to manage workspaces, capture recordings, and prepare conversations for
              private local review.
            </p>
          </div>

          <div className="auth-tabs" role="tablist" aria-label="Account access">
            <button
              type="button"
              role="tab"
              aria-selected={mode === "login"}
              className={`auth-tab ${mode === "login" ? "auth-tab--active" : ""}`}
              onClick={() => {
                setMode("login");
                setError(null);
              }}
            >
              Sign in
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={mode === "register"}
              className={`auth-tab ${mode === "register" ? "auth-tab--active" : ""}`}
              onClick={() => {
                setMode("register");
                setError(null);
              }}
            >
              Create account
            </button>
          </div>

          <form className="editorial-form" onSubmit={handleSubmit} noValidate>
            {mode === "register" && (
              <>
                <div className="field">
                  <label htmlFor="auth-display-name">Full name</label>
                  <input
                    id="auth-display-name"
                    type="text"
                    required
                    autoComplete="name"
                    placeholder="Maya Lin"
                    value={displayName}
                    onChange={(e) => setDisplayName(e.target.value)}
                  />
                </div>
                <div className="field">
                  <label htmlFor="auth-workspace">Workspace name (optional)</label>
                  <input
                    id="auth-workspace"
                    type="text"
                    placeholder="Product Research"
                    value={workspaceName}
                    onChange={(e) => setWorkspaceName(e.target.value)}
                  />
                </div>
              </>
            )}

            <div className="field">
              <label htmlFor="auth-email">Email address</label>
              <input
                id="auth-email"
                type="email"
                required
                autoComplete="email"
                placeholder="you@example.com"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
              />
            </div>

            <div className="field">
              <label htmlFor="auth-password">Password</label>
              <input
                id="auth-password"
                type="password"
                required
                minLength={mode === "register" ? 10 : 1}
                autoComplete={mode === "login" ? "current-password" : "new-password"}
                placeholder={mode === "register" ? "At least 10 characters" : "Enter password"}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
            </div>

            {error && (
              <p className="form-error" role="alert">
                {error}
              </p>
            )}

            <button type="submit" className="btn btn--primary" disabled={submitting}>
              {submitting && <Loader2 size={15} className="spin" aria-hidden="true" />}
              {mode === "login" ? "Sign in to MeetMind" : "Create local account"}
            </button>
          </form>

          <div className="auth-status-strip" aria-label="System readiness">
            <div className="auth-status-strip__items">
              <span className="auth-status-label">API</span>
              <StatusPill tone={apiTone} label={apiLabel} />
              <span className="auth-status-label">DB</span>
              <StatusPill tone={dbTone} label={dbLabel} />
            </div>
            <button
              type="button"
              className="btn btn--ghost btn--sm"
              onClick={onRefreshHealth}
              disabled={healthLoading}
            >
              <RefreshCw size={13} aria-hidden="true" />
              Refresh
            </button>
          </div>
        </article>
      </main>
    </div>
  );
}

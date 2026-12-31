import { useCallback, useEffect, useState } from "react";
import {
  AlertCircle,
  CheckCircle2,
  Cpu,
  Database,
  Feather,
  Loader2,
  RefreshCw,
  ShieldCheck,
} from "lucide-react";

import { fetchSystemHealth, type SystemHealthResult } from "./lib/api";
import "./App.css";

type CheckState = "loading" | "complete";

interface StatusPillProps {
  tone: "ok" | "warn" | "error" | "loading";
  label: string;
}

function StatusPill({ tone, label }: StatusPillProps) {
  return (
    <span className={`status-pill status-pill--${tone}`}>
      {tone === "loading" && <Loader2 size={13} className="spin" aria-hidden="true" />}
      {tone === "ok" && <CheckCircle2 size={13} aria-hidden="true" />}
      {(tone === "warn" || tone === "error") && <AlertCircle size={13} aria-hidden="true" />}
      {label}
    </span>
  );
}

export function App() {
  const [checkState, setCheckState] = useState<CheckState>("loading");
  const [health, setHealth] = useState<SystemHealthResult | null>(null);

  const runHealthCheck = useCallback(async (signal?: AbortSignal) => {
    setCheckState("loading");
    const result = await fetchSystemHealth(signal);
    if (!signal?.aborted) {
      setHealth(result);
      setCheckState("complete");
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void runHealthCheck(controller.signal);
    return () => controller.abort();
  }, [runHealthCheck]);

  const isLoading = checkState === "loading";

  const apiTone = isLoading ? "loading" : health?.apiReachable ? "ok" : "error";
  const apiLabel = isLoading
    ? "Checking"
    : health?.apiReachable
      ? `Online (${health.environment ?? "unknown"})`
      : "Unreachable";

  const dbTone = isLoading
    ? "loading"
    : health?.database === "ok"
      ? "ok"
      : health?.database === "unavailable"
        ? "warn"
        : "error";
  const dbLabel = isLoading
    ? "Checking"
    : health?.database === "ok"
      ? "Connected"
      : health?.database === "unavailable"
        ? "Unavailable"
        : "Unknown";

  const vectorTone = isLoading
    ? "loading"
    : health?.pgvectorEnabled
      ? "ok"
      : health?.database === "ok"
        ? "warn"
        : "error";
  const vectorLabel = isLoading
    ? "Checking"
    : health?.pgvectorEnabled
      ? "Enabled"
      : health?.database === "ok"
        ? "Not migrated"
        : "Pending";

  return (
    <div className="app-shell">
      <header className="app-header">
        <div className="app-header__inner">
          <div className="brand">
            <span className="brand__mark" aria-hidden="true">
              <Feather size={16} strokeWidth={1.75} />
            </span>
            <span className="brand__name">MeetMind</span>
          </div>
          <span className="milestone-tag">Foundation · v0.1.0</span>
        </div>
      </header>

      <main className="workspace">
        <article className="editorial-sheet">
          <section className="editorial-hero" aria-labelledby="hero-heading">
            <p className="editorial-eyebrow">Local-First Meeting Intelligence</p>
            <h1 id="hero-heading" className="editorial-hero__title">
              Quiet clarity for every conversation.
            </h1>
            <p className="editorial-hero__lead">
              The engineering foundation is now active. MeetMind pairs a modular FastAPI
              backend, PostgreSQL with pgvector, and an editorial React workspace designed
              for CPU-only local inference.
            </p>
          </section>

          <section className="status-panel" aria-labelledby="status-heading">
            <div className="status-panel__header">
              <h2 id="status-heading" className="status-panel__title">
                System Readiness
              </h2>
              <button
                type="button"
                className="refresh-button"
                onClick={() => void runHealthCheck()}
                disabled={isLoading}
              >
                <RefreshCw size={14} aria-hidden="true" />
                Refresh status
              </button>
            </div>

            <ul className="status-list">
              <li className="status-row">
                <span className="status-row__label">Backend API</span>
                <StatusPill tone={apiTone} label={apiLabel} />
              </li>
              <li className="status-row">
                <span className="status-row__label">PostgreSQL Database</span>
                <StatusPill tone={dbTone} label={dbLabel} />
              </li>
              <li className="status-row">
                <span className="status-row__label">pgvector Extension</span>
                <StatusPill tone={vectorTone} label={vectorLabel} />
              </li>
            </ul>
          </section>

          <section className="principles" aria-label="Architecture principles">
            <div className="principle">
              <Cpu size={18} strokeWidth={1.6} className="principle__icon" aria-hidden="true" />
              <h3 className="principle__title">CPU-First Discipline</h3>
              <p className="principle__copy">
                Engineered for 8 GB RAM systems with conservative database memory tuning
                and serialized local AI workflows in upcoming milestones.
              </p>
            </div>
            <div className="principle">
              <Database
                size={18}
                strokeWidth={1.6}
                className="principle__icon"
                aria-hidden="true"
              />
              <h3 className="principle__title">Unified Storage</h3>
              <p className="principle__copy">
                PostgreSQL and pgvector will store relational records, full-text indexes,
                and semantic embeddings without extra database services.
              </p>
            </div>
            <div className="principle">
              <ShieldCheck
                size={18}
                strokeWidth={1.6}
                className="principle__icon"
                aria-hidden="true"
              />
              <h3 className="principle__title">Private by Default</h3>
              <p className="principle__copy">
                Services bind to localhost with explicit CORS rules, typed environment
                settings, and zero external paid infrastructure.
              </p>
            </div>
          </section>
        </article>
      </main>

      <footer className="app-footer">
        <span>MeetMind · Milestone 0A Foundation</span>
        <span>Editorial Design System Active</span>
      </footer>
    </div>
  );
}

export default App;

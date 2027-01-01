import { AlertCircle, CheckCircle2, Clock, Loader2 } from "lucide-react";

export type PillTone = "ok" | "warn" | "error" | "loading" | "neutral";

interface StatusPillProps {
  tone: PillTone;
  label: string;
}

export function StatusPill({ tone, label }: StatusPillProps) {
  return (
    <span className={`status-pill status-pill--${tone}`}>
      {tone === "loading" && <Loader2 size={12} className="spin" aria-hidden="true" />}
      {tone === "ok" && <CheckCircle2 size={12} aria-hidden="true" />}
      {tone === "neutral" && <Clock size={12} aria-hidden="true" />}
      {(tone === "warn" || tone === "error") && <AlertCircle size={12} aria-hidden="true" />}
      {label}
    </span>
  );
}

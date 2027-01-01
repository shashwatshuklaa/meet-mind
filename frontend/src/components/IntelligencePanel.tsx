import { useState } from "react";
import {
  Check,
  History,
  Pencil,
  Play,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  Sparkles,
  X,
} from "lucide-react";

import {
  ApiError,
  reviewActionItem,
  reviewDecision,
  reviewSummary,
  triggerExtraction,
  updateActionItem,
  updateDecision,
  updateSummary,
} from "../lib/api";
import type {
  ActionItem,
  Decision,
  EvidenceReference,
  IntelligencePayload,
  ProcessingJob,
  ReviewRecord,
  ReviewStatus,
  VerificationStatus,
} from "../types/domain";
import { StatusPill, type PillTone } from "./StatusPill";

function formatTimestamp(ms: number): string {
  const totalSeconds = Math.max(0, Math.floor(ms / 1000));
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
}

function verificationPill(status: VerificationStatus): { tone: PillTone; label: string } {
  if (status === "verified") return { tone: "ok", label: "Verified evidence" };
  if (status === "rejected") return { tone: "error", label: "Blocked / rejected" };
  return { tone: "warn", label: "Needs review" };
}

function reviewPill(status: ReviewStatus): { tone: PillTone; label: string } {
  if (status === "approved") return { tone: "ok", label: "Human approved" };
  if (status === "rejected") return { tone: "error", label: "Human rejected" };
  return { tone: "neutral", label: "AI draft" };
}

interface IntelligencePanelProps {
  meetingId: string;
  intelligence: IntelligencePayload | null;
  reviewHistory: ReviewRecord[];
  jobs: ProcessingJob[];
  hasTranscript: boolean;
  canEdit: boolean;
  onSeekToMs: (ms: number) => void;
  onRefresh: () => Promise<void>;
}

export function IntelligencePanel({
  meetingId,
  intelligence,
  reviewHistory,
  jobs,
  hasTranscript,
  canEdit,
  onSeekToMs,
  onRefresh,
}: IntelligencePanelProps) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [revealFlaggedSummary, setRevealFlaggedSummary] = useState(false);
  const [showHistory, setShowHistory] = useState(false);

  const [editingSummary, setEditingSummary] = useState(false);
  const [summaryDraft, setSummaryDraft] = useState("");
  const [editingDecisionId, setEditingDecisionId] = useState<string | null>(null);
  const [decisionDraft, setDecisionDraft] = useState("");
  const [editingActionId, setEditingActionId] = useState<string | null>(null);
  const [actionDraft, setActionDraft] = useState("");
  const [actionOwnerDraft, setActionOwnerDraft] = useState("");
  const [actionDeadlineDraft, setActionDeadlineDraft] = useState("");

  const activeExtractJob =
    jobs.find(
      (job) => job.stage === "extract" && ["queued", "leased", "running"].includes(job.status),
    ) ?? null;

  async function handleRunExtraction() {
    setError(null);
    setBusy(true);
    try {
      await triggerExtraction(meetingId);
      await onRefresh();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not queue AI extraction.");
    } finally {
      setBusy(false);
    }
  }

  async function handleReviewAction(
    fn: () => Promise<unknown>,
  ) {
    setError(null);
    try {
      await fn();
      await onRefresh();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Review update failed.");
    }
  }

  function renderEvidenceList(refs: EvidenceReference[]) {
    if (refs.length === 0) {
      return <p className="section-note">No verified transcript turn references.</p>;
    }
    return (
      <ul className="evidence-list">
        {refs.map((ev) => (
          <li key={ev.id} className="evidence-item">
            <button
              type="button"
              className="timestamp-button"
              onClick={() => onSeekToMs(ev.start_ms)}
              aria-label={`Jump to evidence turn ${ev.turn_index} at ${formatTimestamp(ev.start_ms)}`}
            >
              <Play size={10} aria-hidden="true" />
              T{ev.turn_index} · {formatTimestamp(ev.start_ms)}
            </button>
            <span className="evidence-quote">
              {ev.speaker_label_snapshot ? <strong>{ev.speaker_label_snapshot}: </strong> : null}
              &ldquo;{ev.quote_snapshot}&rdquo;
            </span>
          </li>
        ))}
      </ul>
    );
  }

  function renderDecisionCard(decision: Decision) {
    const ver = verificationPill(decision.verification_status);
    const rev = reviewPill(decision.review_status);
    const isEditing = editingDecisionId === decision.id;
    const displayKind =
      decision.review_status === "approved" && decision.kind === "confirmed"
        ? "Approved decision"
        : decision.kind === "proposed"
          ? "Proposed option"
          : "Draft decision";

    return (
      <li
        key={decision.id}
        className={`intel-card ${decision.verification_status === "rejected" ? "intel-card--rejected" : ""}`}
      >
        <div className="intel-card__header">
          <div className="intel-badges">
            <span className="asset-kind-tag asset-kind-tag--flush">{displayKind}</span>
            <StatusPill tone={ver.tone} label={ver.label} />
            <StatusPill tone={rev.tone} label={rev.label} />
            {decision.human_edited && <span className="edited-tag">Edited</span>}
          </div>
          {canEdit && (
            <div className="intel-actions">
              {decision.review_status !== "approved" && decision.verification_status !== "rejected" && (
                <button
                  type="button"
                  className="btn btn--secondary btn--sm"
                  onClick={() =>
                    void handleReviewAction(() =>
                      reviewDecision(meetingId, decision.id, "approve"),
                    )
                  }
                >
                  <Check size={12} aria-hidden="true" />
                  Approve
                </button>
              )}
              {decision.review_status !== "rejected" && (
                <button
                  type="button"
                  className="btn btn--ghost btn--sm btn--danger-text"
                  onClick={() =>
                    void handleReviewAction(() =>
                      reviewDecision(meetingId, decision.id, "reject"),
                    )
                  }
                >
                  <X size={12} aria-hidden="true" />
                  Reject
                </button>
              )}
              {decision.review_status !== "draft" && (
                <button
                  type="button"
                  className="btn btn--ghost btn--sm"
                  onClick={() =>
                    void handleReviewAction(() =>
                      reviewDecision(meetingId, decision.id, "reopen"),
                    )
                  }
                >
                  <RotateCcw size={12} aria-hidden="true" />
                  Reopen
                </button>
              )}
              <button
                type="button"
                className="icon-button"
                aria-label="Edit decision"
                onClick={() => {
                  setEditingDecisionId(decision.id);
                  setDecisionDraft(decision.statement);
                }}
              >
                <Pencil size={13} aria-hidden="true" />
              </button>
            </div>
          )}
        </div>

        {isEditing ? (
          <div className="segment-editor">
            <textarea
              rows={2}
              aria-label="Edit decision text"
              value={decisionDraft}
              onChange={(e) => setDecisionDraft(e.target.value)}
            />
            <div className="form-actions">
              <button
                type="button"
                className="btn btn--primary btn--sm"
                onClick={() => {
                  void handleReviewAction(async () => {
                    await updateDecision(meetingId, decision.id, { statement: decisionDraft });
                    setEditingDecisionId(null);
                  });
                }}
              >
                Save decision
              </button>
              <button
                type="button"
                className="btn btn--secondary btn--sm"
                onClick={() => setEditingDecisionId(null)}
              >
                Cancel
              </button>
            </div>
          </div>
        ) : (
          <p className="intel-card__text">{decision.statement}</p>
        )}

        {decision.verification_reasons.length > 0 && (
          <p className="intel-warning">
            <ShieldAlert size={13} aria-hidden="true" />
            {decision.verification_reasons.join(" ")}
          </p>
        )}

        {renderEvidenceList(decision.evidence_references)}
      </li>
    );
  }

  function renderActionCard(action: ActionItem) {
    const ver = verificationPill(action.verification_status);
    const rev = reviewPill(action.review_status);
    const isEditing = editingActionId === action.id;

    return (
      <li
        key={action.id}
        className={`intel-card ${action.verification_status === "rejected" ? "intel-card--rejected" : ""}`}
      >
        <div className="intel-card__header">
          <div className="intel-badges">
            <span className="asset-kind-tag asset-kind-tag--flush">Non-executable draft</span>
            <StatusPill tone={ver.tone} label={ver.label} />
            <StatusPill tone={rev.tone} label={rev.label} />
            {action.human_edited && <span className="edited-tag">Edited</span>}
          </div>
          {canEdit && (
            <div className="intel-actions">
              {action.review_status !== "approved" && action.verification_status !== "rejected" && (
                <button
                  type="button"
                  className="btn btn--secondary btn--sm"
                  onClick={() =>
                    void handleReviewAction(() =>
                      reviewActionItem(meetingId, action.id, "approve"),
                    )
                  }
                >
                  <Check size={12} aria-hidden="true" />
                  Approve
                </button>
              )}
              {action.review_status !== "rejected" && (
                <button
                  type="button"
                  className="btn btn--ghost btn--sm btn--danger-text"
                  onClick={() =>
                    void handleReviewAction(() =>
                      reviewActionItem(meetingId, action.id, "reject"),
                    )
                  }
                >
                  <X size={12} aria-hidden="true" />
                  Reject
                </button>
              )}
              {action.review_status !== "draft" && (
                <button
                  type="button"
                  className="btn btn--ghost btn--sm"
                  onClick={() =>
                    void handleReviewAction(() =>
                      reviewActionItem(meetingId, action.id, "reopen"),
                    )
                  }
                >
                  <RotateCcw size={12} aria-hidden="true" />
                  Reopen
                </button>
              )}
              <button
                type="button"
                className="icon-button"
                aria-label="Edit action item"
                onClick={() => {
                  setEditingActionId(action.id);
                  setActionDraft(action.task);
                  setActionOwnerDraft(action.owner_raw ?? "");
                  setActionDeadlineDraft(action.deadline_raw ?? "");
                }}
              >
                <Pencil size={13} aria-hidden="true" />
              </button>
            </div>
          )}
        </div>

        {isEditing ? (
          <div className="segment-editor">
            <textarea
              rows={2}
              aria-label="Edit action task"
              value={actionDraft}
              onChange={(e) => setActionDraft(e.target.value)}
            />
            <div className="inline-add-form">
              <input
                type="text"
                placeholder="Owner (blank = unassigned)"
                aria-label="Action owner"
                value={actionOwnerDraft}
                onChange={(e) => setActionOwnerDraft(e.target.value)}
              />
              <input
                type="text"
                placeholder="Deadline (blank = none)"
                aria-label="Action deadline"
                value={actionDeadlineDraft}
                onChange={(e) => setActionDeadlineDraft(e.target.value)}
              />
            </div>
            <div className="form-actions">
              <button
                type="button"
                className="btn btn--primary btn--sm"
                onClick={() => {
                  void handleReviewAction(async () => {
                    const owner = actionOwnerDraft.trim() || null;
                    await updateActionItem(meetingId, action.id, {
                      task: actionDraft,
                      owner_raw: owner,
                      deadline_raw: actionDeadlineDraft.trim() || null,
                      assignment_status: owner ? "assigned" : "unassigned",
                    });
                    setEditingActionId(null);
                  });
                }}
              >
                Save action
              </button>
              <button
                type="button"
                className="btn btn--secondary btn--sm"
                onClick={() => setEditingActionId(null)}
              >
                Cancel
              </button>
            </div>
          </div>
        ) : (
          <>
            <p className="intel-card__text">{action.task}</p>
            <p className="asset-card__meta">
              Owner: <strong>{action.owner_raw ?? "Unassigned"}</strong> · Deadline:{" "}
              <strong>{action.deadline_raw ?? "None specified"}</strong>
            </p>
          </>
        )}

        {action.verification_reasons.length > 0 && (
          <p className="intel-warning">
            <ShieldAlert size={13} aria-hidden="true" />
            {action.verification_reasons.join(" ")}
          </p>
        )}

        {renderEvidenceList(action.evidence_references)}
      </li>
    );
  }

  const summary = intelligence?.summary ?? null;
  const summaryFlagged = summary?.verification_status === "rejected";

  return (
    <section className="detail-section" aria-labelledby="intelligence-heading">
      <div className="section-heading">
        <div>
          <h2 id="intelligence-heading" className="section-title">
            AI Meeting Insights (Draft Review)
          </h2>
          <p className="section-note">
            Generated locally via Ollama <code>qwen2.5:1.5b</code> using two-pass extraction and
            deterministic turn-ID verification. Items require human approval and never execute
            automatically.
          </p>
        </div>
        <div className="job-row__actions">
          <button type="button" className="btn btn--ghost btn--sm" onClick={() => void onRefresh()}>
            <RefreshCw size={13} aria-hidden="true" />
            Refresh
          </button>
          {canEdit && hasTranscript && (
            <button
              type="button"
              className="btn btn--secondary btn--sm"
              disabled={busy || Boolean(activeExtractJob)}
              onClick={() => void handleRunExtraction()}
            >
              <Sparkles size={13} aria-hidden="true" />
              {activeExtractJob
                ? "Extracting..."
                : intelligence
                  ? "Re-run extraction"
                  : "Generate insights"}
            </button>
          )}
        </div>
      </div>

      {activeExtractJob && (
        <div className="status-banner status-banner--warn" role="status">
          <StatusPill tone="warn" label={`extract: ${activeExtractJob.status}`} />
          <span>Extraction job queued/running in the sequential worker. Click Refresh to update.</span>
        </div>
      )}

      {error && (
        <p className="form-error" role="alert">
          {error}
        </p>
      )}

      {!intelligence ? (
        <div className="empty-inline">
          {hasTranscript
            ? "No AI insights generated yet. Click Generate insights and run the local worker."
            : "Transcribe audio before generating AI meeting insights."}
        </div>
      ) : (
        <div className="intel-stack">
          <div className="transcript-meta">
            <span>
              Run #{intelligence.run.run_number} · {intelligence.run.model_name} ·{" "}
              {intelligence.run.status}
              {intelligence.run.latency_ms !== null
                ? ` · ${(intelligence.run.latency_ms / 1000).toFixed(1)}s`
                : ""}
            </span>
            {reviewHistory.length > 0 && (
              <button
                type="button"
                className="btn btn--ghost btn--sm"
                onClick={() => setShowHistory((v) => !v)}
              >
                <History size={13} aria-hidden="true" />
                {showHistory ? "Hide review history" : `Review history (${reviewHistory.length})`}
              </button>
            )}
          </div>

          {summary && (
            <div
              className={`intel-card ${summaryFlagged ? "intel-card--rejected" : ""}`}
            >
              <div className="intel-card__header">
                <div className="intel-badges">
                  <span className="transcript-speaker-label">Meeting Summary</span>
                  <StatusPill
                    tone={verificationPill(summary.verification_status).tone}
                    label={verificationPill(summary.verification_status).label}
                  />
                  <StatusPill
                    tone={reviewPill(summary.review_status).tone}
                    label={reviewPill(summary.review_status).label}
                  />
                  {summary.human_edited && <span className="edited-tag">Edited</span>}
                </div>
                {canEdit && (
                  <div className="intel-actions">
                    {summary.review_status !== "approved" && !summaryFlagged && (
                      <button
                        type="button"
                        className="btn btn--secondary btn--sm"
                        onClick={() =>
                          void handleReviewAction(() =>
                            reviewSummary(meetingId, summary.id, "approve"),
                          )
                        }
                      >
                        <Check size={12} aria-hidden="true" />
                        Approve
                      </button>
                    )}
                    {summary.review_status !== "rejected" && (
                      <button
                        type="button"
                        className="btn btn--ghost btn--sm btn--danger-text"
                        onClick={() =>
                          void handleReviewAction(() =>
                            reviewSummary(meetingId, summary.id, "reject"),
                          )
                        }
                      >
                        <X size={12} aria-hidden="true" />
                        Reject
                      </button>
                    )}
                    <button
                      type="button"
                      className="icon-button"
                      aria-label="Edit summary"
                      onClick={() => {
                        setEditingSummary(true);
                        setSummaryDraft(summary.overview);
                      }}
                    >
                      <Pencil size={13} aria-hidden="true" />
                    </button>
                  </div>
                )}
              </div>

              {summary.verification_reasons.length > 0 && (
                <p className="intel-warning">
                  <ShieldAlert size={13} aria-hidden="true" />
                  {summary.verification_reasons.join(" ")}
                </p>
              )}

              {summaryFlagged && !revealFlaggedSummary ? (
                <div className="redacted-box">
                  <span>
                    Summary text hidden because deterministic security checks flagged it.
                  </span>
                  <button
                    type="button"
                    className="btn btn--secondary btn--sm"
                    onClick={() => setRevealFlaggedSummary(true)}
                  >
                    Show flagged summary
                  </button>
                </div>
              ) : editingSummary ? (
                <div className="segment-editor">
                  <textarea
                    rows={3}
                    aria-label="Edit meeting summary"
                    value={summaryDraft}
                    onChange={(e) => setSummaryDraft(e.target.value)}
                  />
                  <div className="form-actions">
                    <button
                      type="button"
                      className="btn btn--primary btn--sm"
                      onClick={() => {
                        void handleReviewAction(async () => {
                          await updateSummary(meetingId, summary.id, { overview: summaryDraft });
                          setEditingSummary(false);
                        });
                      }}
                    >
                      Save summary
                    </button>
                    <button
                      type="button"
                      className="btn btn--secondary btn--sm"
                      onClick={() => setEditingSummary(false)}
                    >
                      Cancel
                    </button>
                  </div>
                </div>
              ) : (
                <>
                  <p className="intel-card__text">{summary.overview}</p>
                  {summary.discussion_topics.length > 0 && (
                    <div className="intel-sublist">
                      <strong>Topics:</strong> {summary.discussion_topics.join(" · ")}
                    </div>
                  )}
                  {summary.key_outcomes.length > 0 && (
                    <div className="intel-sublist">
                      <strong>Key outcomes:</strong> {summary.key_outcomes.join(" · ")}
                    </div>
                  )}
                  {summary.unresolved_questions.length > 0 && (
                    <div className="intel-sublist">
                      <strong>Open questions:</strong> {summary.unresolved_questions.join(" · ")}
                    </div>
                  )}
                </>
              )}
            </div>
          )}

          <div className="intel-group">
            <h3 className="intel-group__title">
              Decisions &amp; Proposals ({intelligence.decisions.length})
            </h3>
            {intelligence.decisions.length === 0 ? (
              <p className="empty-inline">No decisions extracted in this run.</p>
            ) : (
              <ul className="intel-list">{intelligence.decisions.map(renderDecisionCard)}</ul>
            )}
          </div>

          <div className="intel-group">
            <h3 className="intel-group__title">
              Action Items ({intelligence.action_items.length})
            </h3>
            {intelligence.action_items.length === 0 ? (
              <p className="empty-inline">No action items extracted in this run.</p>
            ) : (
              <ul className="intel-list">{intelligence.action_items.map(renderActionCard)}</ul>
            )}
          </div>

          {(intelligence.preserved_reviewed_decisions.length > 0 ||
            intelligence.preserved_reviewed_actions.length > 0) && (
            <div className="intel-group">
              <h3 className="intel-group__title">Preserved Human Reviews (Earlier Runs)</h3>
              <ul className="intel-list">
                {intelligence.preserved_reviewed_decisions.map(renderDecisionCard)}
                {intelligence.preserved_reviewed_actions.map(renderActionCard)}
              </ul>
            </div>
          )}

          {showHistory && reviewHistory.length > 0 && (
            <div className="intel-group">
              <h3 className="intel-group__title">Review History</h3>
              <ul className="job-list">
                {reviewHistory.map((rec) => (
                  <li key={rec.id} className="job-row">
                    <span className="job-row__stage">{rec.action}</span>
                    <span className="job-row__meta">
                      {rec.summary_id
                        ? "summary"
                        : rec.decision_id
                          ? "decision"
                          : "action_item"}{" "}
                      · {new Date(rec.created_at).toLocaleString()}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}
    </section>
  );
}

import { useState, type FormEvent } from "react";
import { ArrowUpRight, Calendar, Globe, Plus, X } from "lucide-react";

import { ApiError, createMeeting } from "../lib/api";
import type { Meeting, MeetingStatus, Workspace } from "../types/domain";
import { StatusPill, type PillTone } from "./StatusPill";

function statusTone(status: MeetingStatus): PillTone {
  switch (status) {
    case "ready":
      return "ok";
    case "uploaded":
    case "queued":
    case "processing":
      return "warn";
    case "failed":
      return "error";
    default:
      return "neutral";
  }
}

function formatDate(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }
  return date.toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
    year: "numeric",
  });
}

interface MeetingsListViewProps {
  workspace: Workspace;
  meetings: Meeting[];
  loading: boolean;
  onOpenMeeting: (meetingId: string) => void;
  onMeetingCreated: (meeting: Meeting) => void;
}

export function MeetingsListView({
  workspace,
  meetings,
  loading,
  onOpenMeeting,
  onMeetingCreated,
}: MeetingsListViewProps) {
  const canEdit = workspace.role === "owner" || workspace.role === "editor";
  const [composerOpen, setComposerOpen] = useState(false);
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [language, setLanguage] = useState("en");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function handleCreate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!title.trim()) {
      setError("Meeting title is required.");
      return;
    }
    setError(null);
    setSubmitting(true);
    try {
      const created = await createMeeting(workspace.id, {
        title: title.trim(),
        description: description.trim() || undefined,
        language: language.trim() || "en",
      });
      setTitle("");
      setDescription("");
      setComposerOpen(false);
      onMeetingCreated(created);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not create meeting.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <article className="editorial-sheet">
      <header className="sheet-header">
        <div>
          <p className="editorial-eyebrow">
            {workspace.name} · {workspace.role}
          </p>
          <h1 className="sheet-title">Meetings</h1>
        </div>
        {canEdit && (
          <button
            type="button"
            className="btn btn--primary"
            onClick={() => {
              setComposerOpen((open) => !open);
              setError(null);
            }}
          >
            {composerOpen ? <X size={15} aria-hidden="true" /> : <Plus size={15} aria-hidden="true" />}
            {composerOpen ? "Close" : "New meeting"}
          </button>
        )}
      </header>

      {composerOpen && canEdit && (
        <form className="inset-card editorial-form" onSubmit={handleCreate}>
          <h2 className="inset-card__title">Create a meeting record</h2>
          <div className="field-grid">
            <div className="field">
              <label htmlFor="meeting-title">Title</label>
              <input
                id="meeting-title"
                type="text"
                required
                placeholder="Weekly product sync"
                value={title}
                onChange={(e) => setTitle(e.target.value)}
              />
            </div>
            <div className="field field--compact">
              <label htmlFor="meeting-language">Language</label>
              <input
                id="meeting-language"
                type="text"
                maxLength={16}
                value={language}
                onChange={(e) => setLanguage(e.target.value)}
              />
            </div>
          </div>
          <div className="field">
            <label htmlFor="meeting-description">Notes / context (optional)</label>
            <textarea
              id="meeting-description"
              rows={2}
              placeholder="Agenda, goals, or recording context"
              value={description}
              onChange={(e) => setDescription(e.target.value)}
            />
          </div>
          {error && (
            <p className="form-error" role="alert">
              {error}
            </p>
          )}
          <div className="form-actions">
            <button type="submit" className="btn btn--primary" disabled={submitting}>
              {submitting ? "Creating..." : "Create meeting"}
            </button>
            <button
              type="button"
              className="btn btn--secondary"
              onClick={() => setComposerOpen(false)}
            >
              Cancel
            </button>
          </div>
        </form>
      )}

      {loading ? (
        <p className="empty-state">Loading workspace meetings...</p>
      ) : meetings.length === 0 ? (
        <div className="empty-state-box">
          <h2 className="empty-state-box__title">No meetings recorded yet</h2>
          <p className="empty-state-box__copy">
            {canEdit
              ? "Start by creating a meeting entry, adding participants, and uploading an audio recording."
              : "Meetings added by workspace editors will appear here."}
          </p>
        </div>
      ) : (
        <ul className="meeting-ledger" aria-label="Workspace meetings">
          {meetings.map((meeting) => (
            <li key={meeting.id} className="meeting-row">
              <button
                type="button"
                className="meeting-row__button"
                onClick={() => onOpenMeeting(meeting.id)}
              >
                <div className="meeting-row__main">
                  <span className="meeting-row__title">{meeting.title}</span>
                  <div className="meeting-row__meta">
                    <span>
                      <Calendar size={13} aria-hidden="true" />
                      {formatDate(meeting.created_at)}
                    </span>
                    <span>
                      <Globe size={13} aria-hidden="true" />
                      {meeting.language.toUpperCase()}
                    </span>
                  </div>
                </div>
                <div className="meeting-row__right">
                  <StatusPill tone={statusTone(meeting.status)} label={meeting.status} />
                  <ArrowUpRight size={16} className="meeting-row__arrow" aria-hidden="true" />
                </div>
              </button>
            </li>
          ))}
        </ul>
      )}
    </article>
  );
}

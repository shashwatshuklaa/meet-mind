import { useRef, useState, type ChangeEvent, type FormEvent } from "react";
import {
  ArrowLeft,
  FileAudio,
  RotateCcw,
  Trash2,
  Upload,
  UserPlus,
  XCircle,
} from "lucide-react";

import {
  ApiError,
  addParticipant,
  cancelJob,
  deleteAudioAsset,
  deleteMeeting,
  deleteParticipant,
  getAudioStreamUrl,
  retryJob,
  uploadMeetingAudio,
} from "../lib/api";
import type {
  JobStatus,
  MeetingDetail,
  ProcessingJob,
  WorkspaceRole,
} from "../types/domain";
import { StatusPill, type PillTone } from "./StatusPill";

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function jobTone(status: JobStatus): PillTone {
  switch (status) {
    case "completed":
      return "ok";
    case "failed":
      return "error";
    case "queued":
    case "leased":
    case "running":
    case "awaiting_user":
    case "partial_completed":
      return "warn";
    default:
      return "neutral";
  }
}

interface MeetingDetailViewProps {
  meeting: MeetingDetail;
  jobs: ProcessingJob[];
  role: WorkspaceRole;
  onBack: () => void;
  onRefresh: () => Promise<void>;
  onDeleted: () => void;
}

export function MeetingDetailView({
  meeting,
  jobs,
  role,
  onBack,
  onRefresh,
  onDeleted,
}: MeetingDetailViewProps) {
  const canEdit = role === "owner" || role === "editor";
  const isOwner = role === "owner";

  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [uploadSuccess, setUploadSuccess] = useState<string | null>(null);

  const [participantName, setParticipantName] = useState("");
  const [participantRole, setParticipantRole] = useState("");
  const [participantError, setParticipantError] = useState<string | null>(null);

  const [actionError, setActionError] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);

  async function handleFileSelected(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0];
    if (!file) return;
    setUploadError(null);
    setUploadSuccess(null);
    setUploading(true);
    try {
      await uploadMeetingAudio(meeting.id, file);
      setUploadSuccess(`Uploaded "${file.name}" securely and queued normalization job.`);
      await onRefresh();
    } catch (err) {
      setUploadError(err instanceof ApiError ? err.message : "Audio upload failed.");
    } finally {
      setUploading(false);
      if (fileInputRef.current) {
        fileInputRef.current.value = "";
      }
    }
  }

  async function handleAddParticipant(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!participantName.trim()) {
      setParticipantError("Participant name is required.");
      return;
    }
    setParticipantError(null);
    try {
      await addParticipant(meeting.id, {
        display_name: participantName.trim(),
        role_label: participantRole.trim() || undefined,
      });
      setParticipantName("");
      setParticipantRole("");
      await onRefresh();
    } catch (err) {
      setParticipantError(err instanceof ApiError ? err.message : "Could not add participant.");
    }
  }

  async function handleRemoveParticipant(participantId: string) {
    setActionError(null);
    try {
      await deleteParticipant(meeting.id, participantId);
      await onRefresh();
    } catch (err) {
      setActionError(err instanceof ApiError ? err.message : "Could not remove participant.");
    }
  }

  async function handleDeleteAudio(assetId: string) {
    setActionError(null);
    try {
      await deleteAudioAsset(meeting.id, assetId);
      await onRefresh();
    } catch (err) {
      setActionError(err instanceof ApiError ? err.message : "Could not delete audio asset.");
    }
  }

  async function handleDeleteMeeting() {
    setActionError(null);
    try {
      await deleteMeeting(meeting.id);
      onDeleted();
    } catch (err) {
      setActionError(err instanceof ApiError ? err.message : "Could not delete meeting.");
    }
  }

  async function handleJobAction(jobId: string, action: "retry" | "cancel") {
    setActionError(null);
    try {
      if (action === "retry") {
        await retryJob(jobId);
      } else {
        await cancelJob(jobId);
      }
      await onRefresh();
    } catch (err) {
      setActionError(err instanceof ApiError ? err.message : `Could not ${action} job.`);
    }
  }

  return (
    <article className="editorial-sheet">
      <div className="detail-topbar">
        <button type="button" className="btn btn--ghost btn--sm" onClick={onBack}>
          <ArrowLeft size={14} aria-hidden="true" />
          All meetings
        </button>

        {isOwner && !confirmDelete && (
          <button
            type="button"
            className="btn btn--ghost btn--sm btn--danger-text"
            onClick={() => setConfirmDelete(true)}
          >
            <Trash2 size={14} aria-hidden="true" />
            Delete meeting
          </button>
        )}
        {isOwner && confirmDelete && (
          <div className="inline-confirm">
            <span>Delete permanently?</span>
            <button type="button" className="btn btn--danger btn--sm" onClick={handleDeleteMeeting}>
              Confirm
            </button>
            <button
              type="button"
              className="btn btn--secondary btn--sm"
              onClick={() => setConfirmDelete(false)}
            >
              Cancel
            </button>
          </div>
        )}
      </div>

      <header className="sheet-header sheet-header--detail">
        <div>
          <p className="editorial-eyebrow">
            Meeting · {meeting.language.toUpperCase()} · {meeting.status}
          </p>
          <h1 className="sheet-title">{meeting.title}</h1>
          {meeting.description && <p className="sheet-description">{meeting.description}</p>}
        </div>
      </header>

      {actionError && (
        <p className="form-error" role="alert">
          {actionError}
        </p>
      )}

      <section className="detail-section" aria-labelledby="audio-heading">
        <div className="section-heading">
          <h2 id="audio-heading" className="section-title">
            Audio Recordings
          </h2>
          {canEdit && (
            <label className="btn btn--secondary btn--sm file-button">
              <Upload size={14} aria-hidden="true" />
              {uploading ? "Uploading..." : "Upload audio"}
              <input
                ref={fileInputRef}
                type="file"
                accept=".wav,.mp3,.m4a,.ogg,.flac,.webm,audio/*"
                disabled={uploading}
                onChange={handleFileSelected}
                className="sr-only"
              />
            </label>
          )}
        </div>

        <p className="section-note">
          Accepted formats: WAV, MP3, M4A, OGG, FLAC, and WebM. Files are validated by content
          signature, stored outside the web root, and streamed via authenticated byte ranges.
        </p>

        {uploadError && (
          <p className="form-error" role="alert">
            {uploadError}
          </p>
        )}
        {uploadSuccess && (
          <p className="form-success" role="status">
            {uploadSuccess}
          </p>
        )}

        {meeting.audio_assets.length === 0 ? (
          <div className="empty-inline">No audio uploaded for this meeting yet.</div>
        ) : (
          <ul className="asset-list">
            {meeting.audio_assets.map((asset) => (
              <li key={asset.id} className="asset-card">
                <div className="asset-card__header">
                  <div className="asset-card__info">
                    <FileAudio size={16} className="asset-card__icon" aria-hidden="true" />
                    <div>
                      <p className="asset-card__name">{asset.original_filename}</p>
                      <p className="asset-card__meta">
                        {asset.mime_type} · {formatBytes(asset.size_bytes)} · SHA-256{" "}
                        <code>{asset.sha256.slice(0, 12)}</code>
                      </p>
                    </div>
                  </div>
                  {isOwner && (
                    <button
                      type="button"
                      className="icon-button"
                      aria-label={`Delete ${asset.original_filename}`}
                      onClick={() => handleDeleteAudio(asset.id)}
                    >
                      <Trash2 size={15} aria-hidden="true" />
                    </button>
                  )}
                </div>
                <audio
                  controls
                  preload="metadata"
                  crossOrigin="use-credentials"
                  className="audio-player"
                  src={getAudioStreamUrl(meeting.id, asset.id)}
                >
                  Your browser does not support embedded audio playback.
                </audio>
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="detail-section" aria-labelledby="participants-heading">
        <h2 id="participants-heading" className="section-title">
          Participants
        </h2>

        {meeting.participants.length === 0 ? (
          <p className="empty-inline">No participants listed yet.</p>
        ) : (
          <ul className="participant-list">
            {meeting.participants.map((person) => (
              <li key={person.id} className="participant-row">
                <div>
                  <span className="participant-row__name">{person.display_name}</span>
                  {person.role_label && (
                    <span className="participant-row__role">{person.role_label}</span>
                  )}
                </div>
                {canEdit && (
                  <button
                    type="button"
                    className="icon-button"
                    aria-label={`Remove ${person.display_name}`}
                    onClick={() => handleRemoveParticipant(person.id)}
                  >
                    <Trash2 size={14} aria-hidden="true" />
                  </button>
                )}
              </li>
            ))}
          </ul>
        )}

        {canEdit && (
          <form className="inline-add-form" onSubmit={handleAddParticipant}>
            <input
              type="text"
              placeholder="Participant name"
              aria-label="Participant name"
              value={participantName}
              onChange={(e) => setParticipantName(e.target.value)}
            />
            <input
              type="text"
              placeholder="Role (optional)"
              aria-label="Participant role"
              value={participantRole}
              onChange={(e) => setParticipantRole(e.target.value)}
            />
            <button type="submit" className="btn btn--secondary btn--sm">
              <UserPlus size={14} aria-hidden="true" />
              Add
            </button>
          </form>
        )}
        {participantError && (
          <p className="form-error" role="alert">
            {participantError}
          </p>
        )}
      </section>

      <section className="detail-section" aria-labelledby="jobs-heading">
        <h2 id="jobs-heading" className="section-title">
          Processing Queue
        </h2>
        <p className="section-note">
          Phase 1 persists durable PostgreSQL jobs only. FFmpeg normalization, TinyASR
          transcription, and local Qwen extraction workers arrive in subsequent phases.
        </p>

        {jobs.length === 0 ? (
          <p className="empty-inline">No processing jobs queued yet.</p>
        ) : (
          <ul className="job-list">
            {jobs.map((job) => (
              <li key={job.id} className="job-row">
                <div>
                  <span className="job-row__stage">{job.stage}</span>
                  <span className="job-row__meta">
                    Attempt {job.attempt}/{job.max_attempts}
                    {job.error_code ? ` · ${job.error_code}` : ""}
                  </span>
                </div>
                <div className="job-row__actions">
                  <StatusPill tone={jobTone(job.status)} label={job.status} />
                  {canEdit && job.status === "queued" && (
                    <button
                      type="button"
                      className="btn btn--ghost btn--sm"
                      onClick={() => handleJobAction(job.id, "cancel")}
                    >
                      <XCircle size={13} aria-hidden="true" />
                      Cancel
                    </button>
                  )}
                  {canEdit && (job.status === "failed" || job.status === "cancelled") && (
                    <button
                      type="button"
                      className="btn btn--ghost btn--sm"
                      onClick={() => handleJobAction(job.id, "retry")}
                    >
                      <RotateCcw size={13} aria-hidden="true" />
                      Retry
                    </button>
                  )}
                </div>
              </li>
            ))}
          </ul>
        )}
      </section>
    </article>
  );
}

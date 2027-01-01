import { useEffect, useRef, useState, type FormEvent } from "react";
import { AlertTriangle, Check, Pencil, Play, Plus, RefreshCw, Trash2, X } from "lucide-react";

import {
  ApiError,
  assignSegmentSpeaker,
  createSpeaker,
  deleteSpeaker,
  triggerTranscription,
  updateSpeaker,
  updateTranscriptSegment,
} from "../lib/api";
import type { ProcessingJob, Transcript, TranscriptSegment } from "../types/domain";
import { StatusPill } from "./StatusPill";

function formatTimestamp(ms: number): string {
  const totalSeconds = Math.max(0, Math.floor(ms / 1000));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  if (hours > 0) {
    return `${hours}:${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
  }
  return `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
}

interface TranscriptPanelProps {
  meetingId: string;
  transcript: Transcript | null;
  jobs: ProcessingJob[];
  hasAudio: boolean;
  canEdit: boolean;
  currentTimeMs: number;
  highlightSegmentId?: string | null;
  onSeekToMs: (ms: number) => void;
  onRefresh: () => Promise<void>;
}

export function TranscriptPanel({
  meetingId,
  transcript,
  jobs,
  hasAudio,
  canEdit,
  currentTimeMs,
  highlightSegmentId = null,
  onSeekToMs,
  onRefresh,
}: TranscriptPanelProps) {
  const [newSpeakerLabel, setNewSpeakerLabel] = useState("");
  const [renamingSpeakerId, setRenamingSpeakerId] = useState<string | null>(null);
  const [renameDraft, setRenameDraft] = useState("");
  const [editingSegmentId, setEditingSegmentId] = useState<string | null>(null);
  const [segmentDraft, setSegmentDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const rowRefs = useRef<Record<string, HTMLLIElement | null>>({});

  const targetMissing = Boolean(
    highlightSegmentId &&
      transcript &&
      !transcript.segments.some((seg) => seg.id === highlightSegmentId),
  );

  useEffect(() => {
    if (!highlightSegmentId || !transcript) {
      return;
    }
    const targetEl = rowRefs.current[highlightSegmentId];
    if (!targetEl || typeof targetEl.scrollIntoView !== "function") {
      return;
    }
    const reduced =
      typeof window !== "undefined" &&
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    targetEl.scrollIntoView({
      behavior: reduced ? "auto" : "smooth",
      block: "center",
    });
  }, [highlightSegmentId, transcript]);

  const txJobs = jobs.filter((job) => job.stage === "transcribe" || job.stage === "normalize");
  const latestJob = txJobs[0] ?? null;
  const activeJob =
    txJobs.find((job) => ["queued", "leased", "running"].includes(job.status)) ?? null;
  const failedJob =
    !activeJob && latestJob?.status === "failed" ? latestJob : null;

  async function handleRequestTranscribe() {
    setError(null);
    setBusy(true);
    try {
      await triggerTranscription(meetingId);
      await onRefresh();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not queue transcription.");
    } finally {
      setBusy(false);
    }
  }

  async function handleCreateSpeaker(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!newSpeakerLabel.trim()) return;
    setError(null);
    try {
      await createSpeaker(meetingId, { label: newSpeakerLabel.trim() });
      setNewSpeakerLabel("");
      await onRefresh();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not add speaker.");
    }
  }

  async function handleRenameSpeaker(speakerId: string) {
    if (!renameDraft.trim()) return;
    setError(null);
    try {
      await updateSpeaker(meetingId, speakerId, { label: renameDraft.trim() });
      setRenamingSpeakerId(null);
      setRenameDraft("");
      await onRefresh();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not rename speaker.");
    }
  }

  async function handleDeleteSpeaker(speakerId: string) {
    setError(null);
    try {
      await deleteSpeaker(meetingId, speakerId);
      await onRefresh();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not remove speaker.");
    }
  }

  async function handleAssignSpeaker(segment: TranscriptSegment, speakerId: string) {
    setError(null);
    try {
      await assignSegmentSpeaker(meetingId, segment.id, speakerId || null);
      await onRefresh();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not assign speaker.");
    }
  }

  async function handleSaveSegmentText(segmentId: string) {
    if (!segmentDraft.trim()) return;
    setError(null);
    try {
      await updateTranscriptSegment(meetingId, segmentId, segmentDraft.trim());
      setEditingSegmentId(null);
      setSegmentDraft("");
      await onRefresh();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not update transcript text.");
    }
  }

  return (
    <section className="detail-section" aria-labelledby="transcript-heading">
      <div className="section-heading">
        <div>
          <h2 id="transcript-heading" className="section-title">
            Transcript &amp; Speakers
          </h2>
          <p className="section-note">
            Official TinyASR C API v10 runs sequentially in an isolated worker subprocess. Automated
            diarization is deferred — label speakers manually or review stereo L/R assignments.
          </p>
        </div>
        <div className="job-row__actions">
          <button
            type="button"
            className="btn btn--ghost btn--sm"
            onClick={() => void onRefresh()}
          >
            <RefreshCw size={13} aria-hidden="true" />
            Refresh
          </button>
          {canEdit && hasAudio && (
            <button
              type="button"
              className="btn btn--secondary btn--sm"
              disabled={busy || Boolean(activeJob)}
              onClick={() => void handleRequestTranscribe()}
            >
              {activeJob ? "Queued / Processing" : transcript ? "Re-run transcript" : "Transcribe"}
            </button>
          )}
        </div>
      </div>

      {activeJob && (
        <div className="status-banner status-banner--warn" role="status">
          <StatusPill tone="warn" label={`${activeJob.stage}: ${activeJob.status}`} />
          <span>
            Audio job is awaiting or running in the sequential worker. Click Refresh to update.
          </span>
        </div>
      )}

      {failedJob && (
        <div className="status-banner status-banner--error" role="alert">
          <StatusPill tone="error" label={`${failedJob.stage}: failed`} />
          <span>{failedJob.error_detail ?? failedJob.error_code ?? "Processing failed."}</span>
        </div>
      )}

      {error && (
        <p className="form-error" role="alert">
          {error}
        </p>
      )}

      {targetMissing && (
        <div className="status-banner status-banner--warn" role="status">
          <AlertTriangle size={15} aria-hidden="true" />
          <span>
            The linked transcript segment could not be found in the current transcript version.
          </span>
        </div>
      )}

      {!transcript ? (
        <div className="empty-inline">
          {hasAudio
            ? "No transcript available yet. Run the local worker to process queued audio jobs."
            : "Upload an audio recording to begin transcription."}
        </div>
      ) : (
        <>
          <div className="transcript-meta">
            <span>
              Version {transcript.version} · {transcript.language.toUpperCase()} ·{" "}
              {transcript.segments.length} segment{transcript.segments.length === 1 ? "" : "s"}
            </span>
            {transcript.model_version && <code>{transcript.model_version}</code>}
          </div>

          <div className="speaker-bar">
            <div className="speaker-chips">
              {transcript.speakers.length === 0 ? (
                <span className="section-note">No speakers defined yet.</span>
              ) : (
                transcript.speakers.map((speaker) => (
                  <div key={speaker.id} className="speaker-chip">
                    {renamingSpeakerId === speaker.id ? (
                      <>
                        <input
                          type="text"
                          className="speaker-chip__input"
                          aria-label={`Rename ${speaker.label}`}
                          value={renameDraft}
                          onChange={(e) => setRenameDraft(e.target.value)}
                        />
                        <button
                          type="button"
                          className="icon-button"
                          aria-label="Save speaker name"
                          onClick={() => void handleRenameSpeaker(speaker.id)}
                        >
                          <Check size={13} aria-hidden="true" />
                        </button>
                        <button
                          type="button"
                          className="icon-button"
                          aria-label="Cancel rename"
                          onClick={() => setRenamingSpeakerId(null)}
                        >
                          <X size={13} aria-hidden="true" />
                        </button>
                      </>
                    ) : (
                      <>
                        <span>{speaker.label}</span>
                        {canEdit && (
                          <>
                            <button
                              type="button"
                              className="icon-button"
                              aria-label={`Edit speaker ${speaker.label}`}
                              onClick={() => {
                                setRenamingSpeakerId(speaker.id);
                                setRenameDraft(speaker.label);
                              }}
                            >
                              <Pencil size={12} aria-hidden="true" />
                            </button>
                            <button
                              type="button"
                              className="icon-button"
                              aria-label={`Delete speaker ${speaker.label}`}
                              onClick={() => void handleDeleteSpeaker(speaker.id)}
                            >
                              <Trash2 size={12} aria-hidden="true" />
                            </button>
                          </>
                        )}
                      </>
                    )}
                  </div>
                ))
              )}
            </div>

            {canEdit && (
              <form className="inline-add-form" onSubmit={handleCreateSpeaker}>
                <input
                  type="text"
                  placeholder="Add speaker label"
                  aria-label="New speaker label"
                  value={newSpeakerLabel}
                  onChange={(e) => setNewSpeakerLabel(e.target.value)}
                />
                <button type="submit" className="btn btn--secondary btn--sm">
                  <Plus size={13} aria-hidden="true" />
                  Add speaker
                </button>
              </form>
            )}
          </div>

          {transcript.segments.length === 0 ? (
            <p className="empty-inline">Transcription completed with zero detected speech segments.</p>
          ) : (
            <ol className="transcript-list" aria-label="Meeting transcript segments">
              {transcript.segments.map((segment) => {
                const isActive =
                  currentTimeMs >= segment.start_ms && currentTimeMs < segment.end_ms;
                const isSearchTarget = Boolean(
                  highlightSegmentId && segment.id === highlightSegmentId,
                );
                const isEdited = segment.display_text !== segment.raw_text;
                const isEditing = editingSegmentId === segment.id;

                return (
                  <li
                    key={segment.id}
                    ref={(node) => {
                      rowRefs.current[segment.id] = node;
                    }}
                    data-segment-id={segment.id}
                    aria-current={isSearchTarget ? "location" : undefined}
                    className={`transcript-row ${isActive ? "transcript-row--active" : ""} ${
                      isSearchTarget ? "transcript-row--search-target" : ""
                    }`}
                  >
                    <div className="transcript-row__gutter">
                      <button
                        type="button"
                        className="timestamp-button"
                        aria-label={`Jump audio to ${formatTimestamp(segment.start_ms)}`}
                        onClick={() => onSeekToMs(segment.start_ms)}
                      >
                        <Play size={11} aria-hidden="true" />
                        {formatTimestamp(segment.start_ms)}
                      </button>

                      {segment.channel !== null && (
                        <span className="channel-tag">
                          {segment.channel === 0 ? "L" : segment.channel === 1 ? "R" : `CH${segment.channel}`}
                        </span>
                      )}

                      {segment.is_overlap && (
                        <span className="overlap-tag" title="Simultaneous cross-channel speech">
                          Overlap
                        </span>
                      )}
                    </div>

                    <div className="transcript-row__body">
                      <div className="transcript-row__controls">
                        {canEdit ? (
                          <select
                            className="speaker-select"
                            aria-label={`Speaker for segment at ${formatTimestamp(segment.start_ms)}`}
                            value={segment.speaker?.speaker_id ?? ""}
                            onChange={(e) => void handleAssignSpeaker(segment, e.target.value)}
                          >
                            <option value="">Unassigned speaker</option>
                            {transcript.speakers.map((speaker) => (
                              <option key={speaker.id} value={speaker.id}>
                                {speaker.label}
                              </option>
                            ))}
                          </select>
                        ) : (
                          <span className="transcript-speaker-label">
                            {segment.speaker?.label ?? "Unassigned speaker"}
                          </span>
                        )}

                        {isEdited && <span className="edited-tag">Edited</span>}

                        {canEdit && !isEditing && (
                          <button
                            type="button"
                            className="icon-button"
                            aria-label={`Edit text at ${formatTimestamp(segment.start_ms)}`}
                            onClick={() => {
                              setEditingSegmentId(segment.id);
                              setSegmentDraft(segment.display_text);
                            }}
                          >
                            <Pencil size={13} aria-hidden="true" />
                          </button>
                        )}
                      </div>

                      {isEditing ? (
                        <div className="segment-editor">
                          <textarea
                            rows={2}
                            aria-label="Edit transcript segment text"
                            value={segmentDraft}
                            onChange={(e) => setSegmentDraft(e.target.value)}
                          />
                          <div className="form-actions">
                            <button
                              type="button"
                              className="btn btn--primary btn--sm"
                              onClick={() => void handleSaveSegmentText(segment.id)}
                            >
                              Save edit
                            </button>
                            <button
                              type="button"
                              className="btn btn--secondary btn--sm"
                              onClick={() => setEditingSegmentId(null)}
                            >
                              Cancel
                            </button>
                          </div>
                        </div>
                      ) : (
                        <p className="transcript-row__text">{segment.display_text}</p>
                      )}
                    </div>
                  </li>
                );
              })}
            </ol>
          )}
        </>
      )}
    </section>
  );
}

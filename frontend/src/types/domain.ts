export type WorkspaceRole = "owner" | "editor" | "viewer";

export type MeetingStatus =
  | "draft"
  | "uploaded"
  | "queued"
  | "processing"
  | "ready"
  | "failed"
  | "archived";

export type JobStage = "normalize" | "transcribe" | "extract" | "verify" | "embed";

export type JobStatus =
  | "queued"
  | "leased"
  | "running"
  | "awaiting_user"
  | "partial_completed"
  | "completed"
  | "failed"
  | "cancelled";

export interface User {
  id: string;
  email: string;
  display_name: string;
  created_at: string;
}

export interface AuthSession {
  user: User;
  csrf_token: string;
  session_expires_at: string;
}

export interface SessionInfo {
  user: User;
  session_expires_at: string;
  csrf_header_name: string;
}

export interface Workspace {
  id: string;
  name: string;
  slug: string;
  storage_quota_bytes: number;
  role: WorkspaceRole;
  created_at: string;
  updated_at: string;
}

export interface Member {
  workspace_id: string;
  user_id: string;
  email: string;
  display_name: string;
  role: WorkspaceRole;
  created_at: string;
}

export interface Participant {
  id: string;
  meeting_id: string;
  display_name: string;
  email: string | null;
  role_label: string | null;
  created_at: string;
}

export interface AudioAsset {
  id: string;
  meeting_id: string;
  kind: "original" | "normalized_mono" | "normalized_ch0" | "normalized_ch1";
  original_filename: string;
  sha256: string;
  mime_type: string;
  size_bytes: number;
  sample_rate: number | null;
  channels: number | null;
  duration_seconds: number | null;
  source_asset_id?: string | null;
  metadata_json?: Record<string, unknown> | null;
  uploaded_by: string | null;
  created_at: string;
}

export interface WordTimestamp {
  text: string;
  start_ms: number;
  end_ms: number;
  join?: boolean;
}

export interface Speaker {
  id: string;
  meeting_id: string;
  participant_id: string | null;
  label: string;
  color_token: string | null;
  created_at: string;
  updated_at: string;
}

export interface SegmentSpeaker {
  speaker_id: string | null;
  label: string | null;
  color_token: string | null;
  source: "auto_channel" | "manual";
  assigned_by: string | null;
  assigned_at: string;
}

export interface TranscriptSegment {
  id: string;
  transcript_id: string;
  segment_index: number;
  start_ms: number;
  end_ms: number;
  raw_text: string;
  display_text: string;
  channel: number | null;
  is_overlap: boolean;
  words: WordTimestamp[] | null;
  speaker: SegmentSpeaker | null;
  updated_at: string;
}

export interface Transcript {
  id: string;
  meeting_id: string;
  audio_asset_id: string | null;
  version: number;
  source: "tinyasr" | "user_edited";
  language: string;
  model_version: string | null;
  duration_seconds: number | null;
  is_active: boolean;
  metadata_json: Record<string, unknown> | null;
  created_at: string;
  segments: TranscriptSegment[];
  speakers: Speaker[];
  available_versions: number[];
}

export interface Meeting {
  id: string;
  workspace_id: string;
  title: string;
  description: string | null;
  language: string;
  recorded_at: string | null;
  duration_seconds: number | null;
  status: MeetingStatus;
  created_by: string | null;
  created_at: string;
  updated_at: string;
}

export interface MeetingDetail extends Meeting {
  participants: Participant[];
  audio_assets: AudioAsset[];
}

export interface MeetingList {
  items: Meeting[];
  total: number;
  limit: number;
  offset: number;
}

export interface ProcessingJob {
  id: string;
  workspace_id: string;
  meeting_id: string;
  audio_asset_id: string | null;
  stage: JobStage;
  status: JobStatus;
  idempotency_key: string | null;
  attempt: number;
  max_attempts: number;
  available_at: string;
  lease_expires_at: string | null;
  heartbeat_at: string | null;
  cancel_requested_at: string | null;
  started_at: string | null;
  finished_at: string | null;
  error_code: string | null;
  error_detail: string | null;
  created_at: string;
  updated_at: string;
}

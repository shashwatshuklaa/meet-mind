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

export type VerificationStatus = "verified" | "needs_review" | "rejected";
export type ReviewStatus = "draft" | "approved" | "rejected";
export type ReviewAction = "approve" | "reject" | "edit" | "reopen";

export interface EvidenceReference {
  id: string;
  segment_id: string;
  turn_index: number;
  quote_snapshot: string;
  speaker_label_snapshot: string | null;
  start_ms: number;
  end_ms: number;
}

export interface ExtractionRunSummary {
  id: string;
  meeting_id: string;
  transcript_id: string;
  run_number: number;
  status: "running" | "completed" | "partial_completed" | "failed";
  model_name: string;
  prompt_version: string;
  chunk_count: number;
  completed_chunks: number;
  failed_chunks: number;
  transcript_flags: string[];
  latency_ms: number | null;
  peak_rss_mib: number | null;
  error_detail: string | null;
  created_at: string;
  completed_at: string | null;
}

export interface MeetingSummary {
  id: string;
  meeting_id: string;
  extraction_run_id: string;
  overview: string;
  original_overview: string;
  discussion_topics: string[];
  key_takeaways: string[];
  unresolved_questions: string[];
  key_outcomes: string[];
  verification_status: VerificationStatus;
  verification_flags: string[];
  verification_reasons: string[];
  review_status: ReviewStatus;
  human_edited: boolean;
  edited_by: string | null;
  reviewed_by: string | null;
  reviewed_at: string | null;
  updated_at: string;
}

export interface Decision {
  id: string;
  meeting_id: string;
  extraction_run_id: string;
  kind: "confirmed" | "proposed";
  statement: string;
  original_statement: string;
  context: string | null;
  speaker_label: string | null;
  model_confidence: "high" | "medium" | "low";
  verification_status: VerificationStatus;
  verification_flags: string[];
  verification_reasons: string[];
  review_status: ReviewStatus;
  human_edited: boolean;
  edited_by: string | null;
  reviewed_by: string | null;
  reviewed_at: string | null;
  evidence_references: EvidenceReference[];
  updated_at: string;
}

export interface ActionItem {
  id: string;
  meeting_id: string;
  extraction_run_id: string;
  task: string;
  original_task: string;
  owner_raw: string | null;
  owner_participant_id: string | null;
  deadline_raw: string | null;
  assignment_status: "assigned" | "unassigned";
  speaker_label: string | null;
  model_confidence: "high" | "medium" | "low";
  verification_status: VerificationStatus;
  verification_flags: string[];
  verification_reasons: string[];
  review_status: ReviewStatus;
  human_edited: boolean;
  executable: false;
  edited_by: string | null;
  reviewed_by: string | null;
  reviewed_at: string | null;
  evidence_references: EvidenceReference[];
  updated_at: string;
}

export interface ReviewRecord {
  id: string;
  meeting_id: string;
  summary_id: string | null;
  decision_id: string | null;
  action_item_id: string | null;
  action: ReviewAction;
  actor_id: string | null;
  previous_state: Record<string, unknown>;
  new_state: Record<string, unknown>;
  note: string | null;
  created_at: string;
}

export interface IntelligencePayload {
  run: ExtractionRunSummary;
  summary: MeetingSummary | null;
  decisions: Decision[];
  action_items: ActionItem[];
  preserved_reviewed_decisions: Decision[];
  preserved_reviewed_actions: ActionItem[];
  available_runs: ExtractionRunSummary[];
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

// Historical Meeting Search (Phase 3B)
export type SearchMode = "hybrid" | "fts";
export type EffectiveSearchMode = "hybrid" | "fts" | "fts_fallback";
export type MatchType = "hybrid" | "lexical" | "semantic";

export const MAX_SEARCH_CANDIDATE_POOL = 100;
export const MAX_SEARCH_OFFSET = MAX_SEARCH_CANDIDATE_POOL - 1;

export interface WorkspaceSpeakerOption {
  id: string;
  meeting_id: string;
  meeting_title: string;
  label: string;
}

export interface SearchRequestPayload {
  query: string;
  meeting_id?: string | null;
  speaker_id?: string | null;
  date_from?: string | null;
  date_to?: string | null;
  mode?: SearchMode;
  limit?: number;
  offset?: number;
}

export interface SnippetHighlight {
  start: number;
  end: number;
}

export interface SearchSpeakerInfo {
  speaker_id: string;
  label: string;
}

export interface SearchScores {
  rrf: number;
  lexical_rank: number | null;
  semantic_rank: number | null;
}

export interface SearchResultItem {
  chunk_id: string;
  meeting_id: string;
  meeting_title: string;
  meeting_date: string;
  transcript_id: string;
  primary_segment_id: string;
  segment_ids: string[];
  start_ms: number;
  end_ms: number;
  speakers: SearchSpeakerInfo[];
  snippet: string;
  snippet_highlights: SnippetHighlight[];
  match_type: MatchType;
  embedding_stale: boolean;
  scores: SearchScores;
}

export interface SearchResponse {
  query: string;
  requested_mode: SearchMode;
  effective_mode: EffectiveSearchMode;
  degraded_reason: string | null;
  embedding_version: string;
  rrf_k: number;
  total_candidates: number;
  candidates_truncated: boolean;
  limit: number;
  offset: number;
  items: SearchResultItem[];
}

export interface SearchHealthResponse {
  status: "ok" | "degraded" | "unavailable";
  database_ok: boolean;
  fts_available: boolean;
  pgvector_available: boolean;
  semantic_available: boolean;
  model_name: string;
  embedding_dim: number;
  embedding_version: string;
  detail: string | null;
}

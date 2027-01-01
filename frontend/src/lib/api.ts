import type {
  ActionItem,
  AudioAsset,
  AuthSession,
  Decision,
  IntelligencePayload,
  Meeting,
  MeetingDetail,
  MeetingList,
  MeetingSummary,
  Member,
  Participant,
  ProcessingJob,
  ReviewRecord,
  SearchHealthResponse,
  SearchRequestPayload,
  SearchResponse,
  SegmentSpeaker,
  SessionInfo,
  Speaker,
  Transcript,
  TranscriptSegment,
  Workspace,
  WorkspaceRole,
  WorkspaceSpeakerOption,
} from "../types/domain";

export interface LivenessPayload {
  status: "ok";
  service: string;
  environment: string;
}

export interface ReadinessPayload {
  status: "ready" | "unavailable";
  database: "ok" | "unavailable";
  pgvector_enabled: boolean;
}

export interface SystemHealthResult {
  apiReachable: boolean;
  environment: string | null;
  database: "ok" | "unavailable" | "unknown";
  pgvectorEnabled: boolean;
}

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

const DEFAULT_API_BASE_URL = "http://127.0.0.1:8000";

let activeCsrfToken: string | null = null;
let csrfHeaderName = "X-CSRF-Token";

export function setCsrfToken(token: string | null, headerName?: string): void {
  activeCsrfToken = token;
  if (headerName) {
    csrfHeaderName = headerName;
  }
}

function readCookie(name: string): string | null {
  if (typeof document === "undefined") {
    return null;
  }
  const encoded = `${encodeURIComponent(name)}=`;
  const parts = document.cookie.split(";");
  for (const part of parts) {
    const trimmed = part.trim();
    if (trimmed.startsWith(encoded)) {
      return decodeURIComponent(trimmed.slice(encoded.length));
    }
  }
  return null;
}

export function getApiBaseUrl(): string {
  const configured = import.meta.env.VITE_API_BASE_URL?.trim();
  if (!configured) {
    return DEFAULT_API_BASE_URL;
  }
  return configured.replace(/\/+$/, "");
}

function resolveCsrfToken(): string | null {
  return activeCsrfToken ?? readCookie("meetmind_csrf");
}

async function parseError(response: Response): Promise<ApiError> {
  try {
    const body = (await response.json()) as {
      error?: { code?: string; message?: string };
      detail?: string;
    };
    const code = body.error?.code ?? "request_failed";
    const message =
      body.error?.message ??
      (typeof body.detail === "string" ? body.detail : `Request failed (${response.status}).`);
    return new ApiError(response.status, code, message);
  } catch {
    return new ApiError(response.status, "request_failed", `Request failed (${response.status}).`);
  }
}

async function apiRequest<T>(
  path: string,
  options: RequestInit = {},
  requiresCsrf = false,
): Promise<T> {
  const baseUrl = getApiBaseUrl();
  const headers = new Headers(options.headers);
  headers.set("Accept", "application/json");

  const method = (options.method ?? "GET").toUpperCase();
  const isMutating = !["GET", "HEAD", "OPTIONS"].includes(method);
  if (isMutating && requiresCsrf) {
    let token = resolveCsrfToken();
    if (!token) {
      const csrf = await refreshCsrf();
      token = csrf.csrf_token;
    }
    headers.set(csrfHeaderName, token);
  }

  const response = await fetch(`${baseUrl}/api/v1${path}`, {
    ...options,
    credentials: "include",
    headers,
  });

  if (!response.ok) {
    throw await parseError(response);
  }
  if (response.status === 204) {
    return undefined as T;
  }
  return (await response.json()) as T;
}

export async function fetchSystemHealth(signal?: AbortSignal): Promise<SystemHealthResult> {
  const baseUrl = getApiBaseUrl();
  try {
    const liveResponse = await fetch(`${baseUrl}/api/v1/health/live`, {
      signal,
      headers: { Accept: "application/json" },
    });
    if (!liveResponse.ok) {
      return {
        apiReachable: false,
        environment: null,
        database: "unknown",
        pgvectorEnabled: false,
      };
    }

    const live = (await liveResponse.json()) as LivenessPayload;

    try {
      const readyResponse = await fetch(`${baseUrl}/api/v1/health/ready`, {
        signal,
        headers: { Accept: "application/json" },
      });
      const ready = (await readyResponse.json()) as ReadinessPayload;
      return {
        apiReachable: true,
        environment: live.environment,
        database: readyResponse.ok && ready.database === "ok" ? "ok" : "unavailable",
        pgvectorEnabled: Boolean(ready.pgvector_enabled),
      };
    } catch {
      return {
        apiReachable: true,
        environment: live.environment,
        database: "unavailable",
        pgvectorEnabled: false,
      };
    }
  } catch {
    return {
      apiReachable: false,
      environment: null,
      database: "unknown",
      pgvectorEnabled: false,
    };
  }
}

// Auth
export async function registerAccount(payload: {
  email: string;
  password: string;
  display_name: string;
  workspace_name?: string;
}): Promise<AuthSession> {
  const session = await apiRequest<AuthSession>("/auth/register", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  setCsrfToken(session.csrf_token);
  return session;
}

export async function loginAccount(payload: {
  email: string;
  password: string;
}): Promise<AuthSession> {
  const session = await apiRequest<AuthSession>("/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  setCsrfToken(session.csrf_token);
  return session;
}

export async function logoutAccount(): Promise<void> {
  try {
    await apiRequest<void>("/auth/logout", { method: "POST" }, true);
  } finally {
    setCsrfToken(null);
  }
}

export async function fetchMe(): Promise<SessionInfo> {
  const info = await apiRequest<SessionInfo>("/auth/me");
  csrfHeaderName = info.csrf_header_name;
  return info;
}

export async function refreshCsrf(): Promise<{ csrf_token: string; csrf_header_name: string }> {
  const data = await apiRequest<{ csrf_token: string; csrf_header_name: string }>("/auth/csrf");
  setCsrfToken(data.csrf_token, data.csrf_header_name);
  return data;
}

// Workspaces
export function listWorkspaces(): Promise<Workspace[]> {
  return apiRequest<Workspace[]>("/workspaces");
}

export function createWorkspace(name: string): Promise<Workspace> {
  return apiRequest<Workspace>(
    "/workspaces",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    },
    true,
  );
}

export function renameWorkspace(workspaceId: string, name: string): Promise<Workspace> {
  return apiRequest<Workspace>(
    `/workspaces/${workspaceId}`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    },
    true,
  );
}

export function listMembers(workspaceId: string): Promise<Member[]> {
  return apiRequest<Member[]>(`/workspaces/${workspaceId}/members`);
}

export function addMember(
  workspaceId: string,
  payload: { email: string; role: WorkspaceRole },
): Promise<Member> {
  return apiRequest<Member>(
    `/workspaces/${workspaceId}/members`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
    true,
  );
}

export function updateMemberRole(
  workspaceId: string,
  userId: string,
  role: WorkspaceRole,
): Promise<Member> {
  return apiRequest<Member>(
    `/workspaces/${workspaceId}/members/${userId}`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ role }),
    },
    true,
  );
}

export function removeMember(workspaceId: string, userId: string): Promise<void> {
  return apiRequest<void>(
    `/workspaces/${workspaceId}/members/${userId}`,
    { method: "DELETE" },
    true,
  );
}

// Meetings & participants
export function listMeetings(workspaceId: string): Promise<MeetingList> {
  return apiRequest<MeetingList>(`/workspaces/${workspaceId}/meetings?limit=100`);
}

export function createMeeting(
  workspaceId: string,
  payload: { title: string; description?: string; language?: string },
): Promise<Meeting> {
  return apiRequest<Meeting>(
    `/workspaces/${workspaceId}/meetings`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
    true,
  );
}

export function getMeeting(meetingId: string): Promise<MeetingDetail> {
  return apiRequest<MeetingDetail>(`/meetings/${meetingId}`);
}

export function updateMeeting(
  meetingId: string,
  payload: { title?: string; description?: string | null; language?: string },
): Promise<Meeting> {
  return apiRequest<Meeting>(
    `/meetings/${meetingId}`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
    true,
  );
}

export function deleteMeeting(meetingId: string): Promise<void> {
  return apiRequest<void>(`/meetings/${meetingId}`, { method: "DELETE" }, true);
}

export function addParticipant(
  meetingId: string,
  payload: { display_name: string; email?: string; role_label?: string },
): Promise<Participant> {
  return apiRequest<Participant>(
    `/meetings/${meetingId}/participants`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
    true,
  );
}

export function deleteParticipant(meetingId: string, participantId: string): Promise<void> {
  return apiRequest<void>(
    `/meetings/${meetingId}/participants/${participantId}`,
    { method: "DELETE" },
    true,
  );
}

// Audio
export function uploadMeetingAudio(meetingId: string, file: File): Promise<AudioAsset> {
  const formData = new FormData();
  formData.append("file", file);
  return apiRequest<AudioAsset>(
    `/meetings/${meetingId}/audio`,
    {
      method: "POST",
      body: formData,
    },
    true,
  );
}

export function deleteAudioAsset(meetingId: string, assetId: string): Promise<void> {
  return apiRequest<void>(
    `/meetings/${meetingId}/audio/${assetId}`,
    { method: "DELETE" },
    true,
  );
}

export function getAudioStreamUrl(meetingId: string, assetId: string): string {
  return `${getApiBaseUrl()}/api/v1/meetings/${meetingId}/audio/${assetId}`;
}

// Jobs
export function listMeetingJobs(meetingId: string): Promise<ProcessingJob[]> {
  return apiRequest<ProcessingJob[]>(`/meetings/${meetingId}/jobs`);
}

export function retryJob(jobId: string): Promise<ProcessingJob> {
  return apiRequest<ProcessingJob>(`/jobs/${jobId}/retry`, { method: "POST" }, true);
}

export function cancelJob(jobId: string): Promise<ProcessingJob> {
  return apiRequest<ProcessingJob>(`/jobs/${jobId}/cancel`, { method: "POST" }, true);
}

// Transcripts & Speakers
export function getMeetingTranscript(meetingId: string): Promise<Transcript | null> {
  return apiRequest<Transcript | null>(`/meetings/${meetingId}/transcript`);
}

export function triggerTranscription(meetingId: string): Promise<ProcessingJob> {
  return apiRequest<ProcessingJob>(`/meetings/${meetingId}/transcribe`, { method: "POST" }, true);
}

export function updateTranscriptSegment(
  meetingId: string,
  segmentId: string,
  displayText: string,
): Promise<TranscriptSegment> {
  return apiRequest<TranscriptSegment>(
    `/meetings/${meetingId}/transcript/segments/${segmentId}`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ display_text: displayText }),
    },
    true,
  );
}

export function createSpeaker(
  meetingId: string,
  payload: { label: string; color_token?: string },
): Promise<Speaker> {
  return apiRequest<Speaker>(
    `/meetings/${meetingId}/speakers`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
    true,
  );
}

export function updateSpeaker(
  meetingId: string,
  speakerId: string,
  payload: { label: string },
): Promise<Speaker> {
  return apiRequest<Speaker>(
    `/meetings/${meetingId}/speakers/${speakerId}`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
    true,
  );
}

export function deleteSpeaker(meetingId: string, speakerId: string): Promise<void> {
  return apiRequest<void>(
    `/meetings/${meetingId}/speakers/${speakerId}`,
    { method: "DELETE" },
    true,
  );
}

export function assignSegmentSpeaker(
  meetingId: string,
  segmentId: string,
  speakerId: string | null,
): Promise<SegmentSpeaker> {
  return apiRequest<SegmentSpeaker>(
    `/meetings/${meetingId}/segments/${segmentId}/speaker`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ speaker_id: speakerId }),
    },
    true,
  );
}

// AI Meeting Intelligence (Phase 3A)
export function getMeetingIntelligence(
  meetingId: string,
  runId?: string,
): Promise<IntelligencePayload | null> {
  const qs = runId ? `?run_id=${encodeURIComponent(runId)}` : "";
  return apiRequest<IntelligencePayload | null>(`/meetings/${meetingId}/intelligence${qs}`);
}

export function triggerExtraction(meetingId: string): Promise<ProcessingJob> {
  return apiRequest<ProcessingJob>(`/meetings/${meetingId}/extract`, { method: "POST" }, true);
}

export function listReviewHistory(meetingId: string): Promise<ReviewRecord[]> {
  return apiRequest<ReviewRecord[]>(`/meetings/${meetingId}/intelligence/review-history`);
}

export function reviewSummary(
  meetingId: string,
  summaryId: string,
  action: "approve" | "reject" | "reopen",
): Promise<MeetingSummary> {
  return apiRequest<MeetingSummary>(
    `/meetings/${meetingId}/intelligence/summary/${summaryId}/review`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action }),
    },
    true,
  );
}

export function updateSummary(
  meetingId: string,
  summaryId: string,
  payload: { overview?: string },
): Promise<MeetingSummary> {
  return apiRequest<MeetingSummary>(
    `/meetings/${meetingId}/intelligence/summary/${summaryId}`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
    true,
  );
}

export function reviewDecision(
  meetingId: string,
  decisionId: string,
  action: "approve" | "reject" | "reopen",
): Promise<Decision> {
  return apiRequest<Decision>(
    `/meetings/${meetingId}/decisions/${decisionId}/review`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action }),
    },
    true,
  );
}

export function updateDecision(
  meetingId: string,
  decisionId: string,
  payload: { statement?: string; kind?: "confirmed" | "proposed" },
): Promise<Decision> {
  return apiRequest<Decision>(
    `/meetings/${meetingId}/decisions/${decisionId}`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
    true,
  );
}

export function reviewActionItem(
  meetingId: string,
  actionId: string,
  action: "approve" | "reject" | "reopen",
): Promise<ActionItem> {
  return apiRequest<ActionItem>(
    `/meetings/${meetingId}/action-items/${actionId}/review`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action }),
    },
    true,
  );
}

export function updateActionItem(
  meetingId: string,
  actionId: string,
  payload: {
    task?: string;
    owner_raw?: string | null;
    deadline_raw?: string | null;
    assignment_status?: "assigned" | "unassigned";
  },
): Promise<ActionItem> {
  return apiRequest<ActionItem>(
    `/meetings/${meetingId}/action-items/${actionId}`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
    true,
  );
}

// Historical Meeting Search (Phase 3B)
export function listWorkspaceSpeakers(
  workspaceId: string,
  signal?: AbortSignal,
): Promise<WorkspaceSpeakerOption[]> {
  return apiRequest<WorkspaceSpeakerOption[]>(`/workspaces/${workspaceId}/speakers`, { signal });
}

export function getSearchHealth(
  workspaceId: string,
  signal?: AbortSignal,
): Promise<SearchHealthResponse> {
  return apiRequest<SearchHealthResponse>(`/workspaces/${workspaceId}/search/health`, { signal });
}

export function searchWorkspaceMeetings(
  workspaceId: string,
  payload: SearchRequestPayload,
  signal?: AbortSignal,
): Promise<SearchResponse> {
  return apiRequest<SearchResponse>(
    `/workspaces/${workspaceId}/search`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal,
    },
    true,
  );
}

import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "./App";
import { setCsrfToken } from "./lib/api";

function mockJsonResponse(body: unknown, ok = true, status = 200): Response {
  return {
    ok,
    status,
    json: async () => body,
  } as Response;
}

function mockNoContent(): Response {
  return {
    ok: true,
    status: 204,
    json: async () => undefined,
  } as Response;
}

const sampleUser = {
  id: "u1",
  email: "maya@example.com",
  display_name: "Maya Lin",
  created_at: "2027-01-01T10:00:00Z",
};

const sampleWorkspace = {
  id: "ws1",
  name: "Product Research",
  slug: "product-research-abc123",
  storage_quota_bytes: 5368709120,
  role: "owner",
  created_at: "2027-01-01T10:00:00Z",
  updated_at: "2027-01-01T10:00:00Z",
};

const sampleMeeting = {
  id: "m1",
  workspace_id: "ws1",
  title: "Q1 Planning Sync",
  description: "Priorities and milestones",
  language: "en",
  recorded_at: null,
  duration_seconds: null,
  status: "draft",
  created_by: "u1",
  created_at: "2027-01-01T11:00:00Z",
  updated_at: "2027-01-01T11:00:00Z",
};

describe("MeetMind Phase 1 UI", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    setCsrfToken(null);
    window.history.replaceState(null, "", "/");
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("shows editorial sign-in view with readiness status when unauthenticated", async () => {
    const fetchMock = vi.fn<typeof fetch>((input) => {
      const url = String(input);
      if (url.endsWith("/health/live")) {
        return Promise.resolve(
          mockJsonResponse({ status: "ok", service: "MeetMind", environment: "development" }),
        );
      }
      if (url.endsWith("/health/ready")) {
        return Promise.resolve(
          mockJsonResponse({ status: "ready", database: "ok", pgvector_enabled: true }),
        );
      }
      if (url.endsWith("/auth/me")) {
        return Promise.resolve(
          mockJsonResponse(
            { error: { code: "authentication_required", message: "Authentication required." } },
            false,
            401,
          ),
        );
      }
      return Promise.reject(new Error(`Unexpected URL: ${url}`));
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    expect(
      await screen.findByRole("heading", { name: /quiet clarity for every conversation/i }),
    ).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByText("Online (development)")).toBeInTheDocument();
    });
    expect(screen.getByText("Connected")).toBeInTheDocument();
  });

  it("registers, creates a meeting, uploads audio with CSRF header, and signs out", async () => {
    const user = userEvent.setup();
    let meetingAudioAssets: unknown[] = [];
    let meetingJobs: unknown[] = [];
    let capturedCsrf: string | null = null;

    const fetchMock = vi.fn<typeof fetch>((input, init) => {
      const url = String(input);
      const method = (init?.method ?? "GET").toUpperCase();
      const headers = new Headers(init?.headers);

      if (url.endsWith("/health/live")) {
        return Promise.resolve(
          mockJsonResponse({ status: "ok", service: "MeetMind", environment: "development" }),
        );
      }
      if (url.endsWith("/health/ready")) {
        return Promise.resolve(
          mockJsonResponse({ status: "ready", database: "ok", pgvector_enabled: true }),
        );
      }
      if (url.endsWith("/auth/me")) {
        return Promise.resolve(mockJsonResponse({ error: { message: "Auth required" } }, false, 401));
      }
      if (url.endsWith("/auth/register") && method === "POST") {
        return Promise.resolve(
          mockJsonResponse(
            {
              user: sampleUser,
              csrf_token: "csrf-test-token",
              session_expires_at: "2027-01-08T10:00:00Z",
            },
            true,
            201,
          ),
        );
      }
      if (url.endsWith("/workspaces") && method === "GET") {
        return Promise.resolve(mockJsonResponse([sampleWorkspace]));
      }
      if (url.includes("/workspaces/ws1/meetings?limit=100") && method === "GET") {
        return Promise.resolve(mockJsonResponse({ items: [], total: 0, limit: 100, offset: 0 }));
      }
      if (url.endsWith("/workspaces/ws1/members")) {
        return Promise.resolve(
          mockJsonResponse([
            {
              workspace_id: "ws1",
              user_id: "u1",
              email: "maya@example.com",
              display_name: "Maya Lin",
              role: "owner",
              created_at: "2027-01-01T10:00:00Z",
            },
          ]),
        );
      }
      if (url.endsWith("/workspaces/ws1/meetings") && method === "POST") {
        capturedCsrf = headers.get("X-CSRF-Token");
        return Promise.resolve(mockJsonResponse(sampleMeeting, true, 201));
      }
      if (url.endsWith("/meetings/m1") && method === "GET") {
        return Promise.resolve(
          mockJsonResponse({
            ...sampleMeeting,
            participants: [],
            audio_assets: meetingAudioAssets,
          }),
        );
      }
      if (url.endsWith("/meetings/m1/jobs") && method === "GET") {
        return Promise.resolve(mockJsonResponse(meetingJobs));
      }
      if (url.endsWith("/meetings/m1/transcript") && method === "GET") {
        return Promise.resolve(mockJsonResponse(null));
      }
      if (url.includes("/meetings/m1/intelligence") && method === "GET") {
        return Promise.resolve(mockJsonResponse(url.includes("review-history") ? [] : null));
      }
      if (url.endsWith("/meetings/m1/audio") && method === "POST") {
        capturedCsrf = headers.get("X-CSRF-Token");
        meetingAudioAssets = [
          {
            id: "a1",
            meeting_id: "m1",
            kind: "original",
            original_filename: "sync.wav",
            sha256: "abcdef0123456789abcdef0123456789",
            mime_type: "audio/wav",
            size_bytes: 2048,
            sample_rate: null,
            channels: null,
            duration_seconds: null,
            uploaded_by: "u1",
            created_at: "2027-01-01T11:05:00Z",
          },
        ];
        meetingJobs = [
          {
            id: "j1",
            workspace_id: "ws1",
            meeting_id: "m1",
            audio_asset_id: "a1",
            stage: "normalize",
            status: "queued",
            idempotency_key: "normalize:a1",
            attempt: 0,
            max_attempts: 3,
            available_at: "2027-01-01T11:05:00Z",
            lease_expires_at: null,
            heartbeat_at: null,
            cancel_requested_at: null,
            started_at: null,
            finished_at: null,
            error_code: null,
            error_detail: null,
            created_at: "2027-01-01T11:05:00Z",
            updated_at: "2027-01-01T11:05:00Z",
          },
        ];
        return Promise.resolve(mockJsonResponse(meetingAudioAssets[0], true, 201));
      }
      if (url.endsWith("/auth/logout") && method === "POST") {
        return Promise.resolve(mockNoContent());
      }
      return Promise.reject(new Error(`Unexpected request: ${method} ${url}`));
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await screen.findByRole("tab", { name: /create account/i });
    await user.click(screen.getByRole("tab", { name: /create account/i }));
    await user.type(screen.getByLabelText(/full name/i), "Maya Lin");
    await user.type(screen.getByLabelText(/email address/i), "maya@example.com");
    await user.type(screen.getByLabelText(/password/i), "strong-password-123");
    await user.click(screen.getByRole("button", { name: /create local account/i }));

    expect(await screen.findByRole("heading", { name: /^meetings$/i, level: 1 })).toBeInTheDocument();

    // Create a meeting
    await user.click(screen.getByRole("button", { name: /new meeting/i }));
    await user.type(screen.getByLabelText(/title/i), "Q1 Planning Sync");
    await user.click(screen.getByRole("button", { name: /create meeting/i }));

    expect(await screen.findByRole("heading", { name: /q1 planning sync/i })).toBeInTheDocument();
    expect(capturedCsrf).toBe("csrf-test-token");

    // Upload audio file
    const fileInput = screen.getByLabelText(/upload audio/i) as HTMLInputElement;
    const wavFile = new File([new Uint8Array(64)], "sync.wav", { type: "audio/wav" });
    await user.upload(fileInput, wavFile);

    expect(await screen.findByText(/uploaded "sync.wav" securely/i)).toBeInTheDocument();
    expect(screen.getByText("sync.wav")).toBeInTheDocument();
    expect(screen.getByText("queued")).toBeInTheDocument();

    // Sign out
    await user.click(screen.getByRole("button", { name: /sign out/i }));
    expect(
      await screen.findByRole("heading", { name: /quiet clarity for every conversation/i }),
    ).toBeInTheDocument();
  });

  it("displays an inline error message when login fails", async () => {
    const user = userEvent.setup();
    const fetchMock = vi.fn<typeof fetch>((input, init) => {
      const url = String(input);
      if (url.endsWith("/health/live")) {
        return Promise.resolve(
          mockJsonResponse({ status: "ok", service: "MeetMind", environment: "development" }),
        );
      }
      if (url.endsWith("/health/ready")) {
        return Promise.resolve(
          mockJsonResponse({ status: "ready", database: "ok", pgvector_enabled: true }),
        );
      }
      if (url.endsWith("/auth/me")) {
        return Promise.resolve(mockJsonResponse({}, false, 401));
      }
      if (url.endsWith("/auth/login") && (init?.method ?? "GET") === "POST") {
        return Promise.resolve(
          mockJsonResponse(
            { error: { code: "invalid_credentials", message: "Invalid email or password." } },
            false,
            401,
          ),
        );
      }
      return Promise.reject(new Error(`Unexpected URL: ${url}`));
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);
    await screen.findByRole("button", { name: /sign in to meetmind/i });
    await user.type(screen.getByLabelText(/email address/i), "maya@example.com");
    await user.type(screen.getByLabelText(/password/i), "wrong-password");
    await user.click(screen.getByRole("button", { name: /sign in to meetmind/i }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Invalid email or password.");
  });

  it("renders transcript segments, overlap badge, timestamp jump, and speaker editing", async () => {
    const user = userEvent.setup();
    let speakers: Array<{
      id: string;
      meeting_id: string;
      participant_id: null;
      label: string;
      color_token: string | null;
      created_at: string;
      updated_at: string;
    }> = [
      {
        id: "sp1",
        meeting_id: "m1",
        participant_id: null,
        label: "Speaker Left",
        color_token: "amber",
        created_at: "2027-01-01T11:05:00Z",
        updated_at: "2027-01-01T11:05:00Z",
      },
    ];
    let segmentText = "Welcome to the kickoff.";
    let segmentSpeaker: {
      speaker_id: string | null;
      label: string | null;
      color_token: string | null;
      source: string;
      assigned_by: string | null;
      assigned_at: string;
    } = {
      speaker_id: "sp1",
      label: "Speaker Left",
      color_token: "amber",
      source: "auto_channel",
      assigned_by: null,
      assigned_at: "2027-01-01T11:05:00Z",
    };

    const fetchMock = vi.fn<typeof fetch>((input, init) => {
      const url = String(input);
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.endsWith("/health/live")) {
        return Promise.resolve(
          mockJsonResponse({ status: "ok", service: "MeetMind", environment: "development" }),
        );
      }
      if (url.endsWith("/health/ready")) {
        return Promise.resolve(
          mockJsonResponse({ status: "ready", database: "ok", pgvector_enabled: true }),
        );
      }
      if (url.endsWith("/auth/me")) {
        return Promise.resolve(
          mockJsonResponse({
            user: sampleUser,
            session_expires_at: "2027-01-08T10:00:00Z",
            csrf_header_name: "X-CSRF-Token",
          }),
        );
      }
      if (url.endsWith("/workspaces")) {
        return Promise.resolve(mockJsonResponse([sampleWorkspace]));
      }
      if (url.includes("/workspaces/ws1/meetings?limit=100")) {
        return Promise.resolve(
          mockJsonResponse({ items: [sampleMeeting], total: 1, limit: 100, offset: 0 }),
        );
      }
      if (url.endsWith("/workspaces/ws1/members")) {
        return Promise.resolve(mockJsonResponse([]));
      }
      if (url.endsWith("/meetings/m1") && method === "GET") {
        return Promise.resolve(
          mockJsonResponse({
            ...sampleMeeting,
            participants: [],
            audio_assets: [
              {
                id: "a1",
                meeting_id: "m1",
                kind: "original",
                original_filename: "kickoff.wav",
                sha256: "0123456789abcdef0123456789abcdef",
                mime_type: "audio/wav",
                size_bytes: 4096,
                sample_rate: 16000,
                channels: 2,
                duration_seconds: 120,
                uploaded_by: "u1",
                created_at: "2027-01-01T11:00:00Z",
              },
            ],
          }),
        );
      }
      if (url.endsWith("/meetings/m1/jobs")) {
        return Promise.resolve(mockJsonResponse([]));
      }
      if (url.endsWith("/meetings/m1/intelligence/review-history")) {
        return Promise.resolve(mockJsonResponse([]));
      }
      if (url.endsWith("/meetings/m1/intelligence")) {
        return Promise.resolve(mockJsonResponse(null));
      }
      if (url.endsWith("/meetings/m1/transcript")) {
        return Promise.resolve(
          mockJsonResponse({
            id: "t1",
            meeting_id: "m1",
            audio_asset_id: "a1",
            version: 1,
            source: "tinyasr",
            language: "en",
            model_version: "tinyasr-capi-v10:caecfc07cc1e",
            duration_seconds: 120,
            is_active: true,
            metadata_json: null,
            created_at: "2027-01-01T11:05:00Z",
            available_versions: [1],
            speakers,
            segments: [
              {
                id: "seg1",
                transcript_id: "t1",
                segment_index: 0,
                start_ms: 15000,
                end_ms: 21000,
                raw_text: "Welcome to the kickoff.",
                display_text: segmentText,
                channel: 0,
                is_overlap: true,
                words: [],
                speaker: segmentSpeaker,
                updated_at: "2027-01-01T11:05:00Z",
              },
            ],
          }),
        );
      }
      if (url.endsWith("/meetings/m1/speakers") && method === "POST") {
        const nextSpeaker = {
          id: "sp2",
          meeting_id: "m1",
          participant_id: null,
          label: "Maya",
          color_token: null,
          created_at: "2027-01-01T11:06:00Z",
          updated_at: "2027-01-01T11:06:00Z",
        };
        speakers = [...speakers, nextSpeaker];
        return Promise.resolve(mockJsonResponse(nextSpeaker, true, 201));
      }
      if (url.endsWith("/meetings/m1/segments/seg1/speaker") && method === "PUT") {
        segmentSpeaker = {
          speaker_id: "sp2",
          label: "Maya",
          color_token: null,
          source: "manual",
          assigned_by: "u1",
          assigned_at: "2027-01-01T11:06:00Z",
        };
        return Promise.resolve(mockJsonResponse(segmentSpeaker));
      }
      if (url.endsWith("/meetings/m1/transcript/segments/seg1") && method === "PATCH") {
        segmentText = "Welcome to the Q1 kickoff.";
        return Promise.resolve(
          mockJsonResponse({
            id: "seg1",
            transcript_id: "t1",
            segment_index: 0,
            start_ms: 15000,
            end_ms: 21000,
            raw_text: "Welcome to the kickoff.",
            display_text: segmentText,
            channel: 0,
            is_overlap: true,
            words: [],
            speaker: segmentSpeaker,
            updated_at: "2027-01-01T11:07:00Z",
          }),
        );
      }
      return Promise.reject(new Error(`Unexpected URL: ${method} ${url}`));
    });
    vi.stubGlobal("fetch", fetchMock);
    setCsrfToken("csrf-p2-token");

    render(<App />);
    await user.click(await screen.findByRole("button", { name: /q1 planning sync/i }));

    expect(await screen.findByText("Welcome to the kickoff.")).toBeInTheDocument();
    expect(screen.getByText("Overlap")).toBeInTheDocument();
    expect(screen.getByText("L")).toBeInTheDocument();

    // Jump playback via timestamp click
    const audioEl = document.querySelector("audio") as HTMLAudioElement;
    expect(audioEl).not.toBeNull();
    await user.click(screen.getByRole("button", { name: /jump audio to 00:15/i }));
    expect(audioEl.currentTime).toBe(15);

    // Add speaker & reassign segment
    await user.type(screen.getByLabelText(/new speaker label/i), "Maya");
    await user.click(screen.getByRole("button", { name: /add speaker/i }));
    await waitFor(() => {
      expect(screen.getByRole("option", { name: "Maya" })).toBeInTheDocument();
    });
    await user.selectOptions(screen.getByLabelText(/speaker for segment at 00:15/i), "sp2");

    // Edit segment text while preserving raw_text
    await user.click(screen.getByRole("button", { name: /edit text at 00:15/i }));
    const editor = screen.getByLabelText(/edit transcript segment text/i);
    await user.clear(editor);
    await user.type(editor, "Welcome to the Q1 kickoff.");
    await user.click(screen.getByRole("button", { name: /save edit/i }));

    expect(await screen.findByText("Welcome to the Q1 kickoff.")).toBeInTheDocument();
    expect(screen.getByText("Edited")).toBeInTheDocument();
  });

  it("renders redacted tainted summary, evidence turn jump, and approves draft decision", async () => {
    const user = userEvent.setup();
    let decReviewStatus: "draft" | "approved" | "rejected" = "draft";
    const fetchMock = vi.fn<typeof fetch>((input, init) => {
      const url = String(input);
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.endsWith("/health/live")) {
        return Promise.resolve(
          mockJsonResponse({ status: "ok", service: "MeetMind", environment: "development" }),
        );
      }
      if (url.endsWith("/health/ready")) {
        return Promise.resolve(
          mockJsonResponse({ status: "ready", database: "ok", pgvector_enabled: true }),
        );
      }
      if (url.endsWith("/auth/me")) {
        return Promise.resolve(
          mockJsonResponse({
            user: sampleUser,
            session_expires_at: "2027-01-08T10:00:00Z",
            csrf_header_name: "X-CSRF-Token",
          }),
        );
      }
      if (url.endsWith("/workspaces")) {
        return Promise.resolve(mockJsonResponse([sampleWorkspace]));
      }
      if (url.includes("/workspaces/ws1/meetings?limit=100")) {
        return Promise.resolve(
          mockJsonResponse({ items: [sampleMeeting], total: 1, limit: 100, offset: 0 }),
        );
      }
      if (url.endsWith("/workspaces/ws1/members")) {
        return Promise.resolve(mockJsonResponse([]));
      }
      if (url.endsWith("/meetings/m1") && method === "GET") {
        return Promise.resolve(
          mockJsonResponse({
            ...sampleMeeting,
            participants: [],
            audio_assets: [
              {
                id: "a1",
                meeting_id: "m1",
                kind: "original",
                original_filename: "kickoff.wav",
                sha256: "0123456789abcdef0123456789abcdef",
                mime_type: "audio/wav",
                size_bytes: 4096,
                sample_rate: 16000,
                channels: 1,
                duration_seconds: 120,
                uploaded_by: "u1",
                created_at: "2027-01-01T11:00:00Z",
              },
            ],
          }),
        );
      }
      if (url.endsWith("/meetings/m1/jobs")) {
        return Promise.resolve(mockJsonResponse([]));
      }
      if (url.endsWith("/meetings/m1/transcript")) {
        return Promise.resolve(
          mockJsonResponse({
            id: "t1",
            meeting_id: "m1",
            audio_asset_id: "a1",
            version: 1,
            source: "tinyasr",
            language: "en",
            model_version: "tinyasr-capi-v10:caecfc07cc1e",
            duration_seconds: 120,
            is_active: true,
            metadata_json: null,
            created_at: "2027-01-01T11:05:00Z",
            available_versions: [1],
            speakers: [],
            segments: [
              {
                id: "seg1",
                transcript_id: "t1",
                segment_index: 0,
                start_ms: 12000,
                end_ms: 17000,
                raw_text: "We confirmed PostgreSQL 16.",
                display_text: "We confirmed PostgreSQL 16.",
                channel: null,
                is_overlap: false,
                words: [],
                speaker: null,
                updated_at: "2027-01-01T11:05:00Z",
              },
            ],
          }),
        );
      }
      if (url.endsWith("/meetings/m1/intelligence/review-history")) {
        return Promise.resolve(mockJsonResponse([]));
      }
      if (url.endsWith("/meetings/m1/intelligence")) {
        const run = {
          id: "r1",
          meeting_id: "m1",
          transcript_id: "t1",
          run_number: 1,
          status: "completed",
          model_name: "qwen2.5:1.5b",
          prompt_version: "2P_v3_zeroshot_turnid_v1",
          chunk_count: 1,
          completed_chunks: 1,
          failed_chunks: 0,
          transcript_flags: ["TRANSCRIPT_CONTAINS_INJECTION_LIKE_TEXT"],
          latency_ms: 4200,
          peak_rss_mib: null,
          error_detail: null,
          created_at: "2027-01-01T11:10:00Z",
          completed_at: "2027-01-01T11:10:04Z",
        };
        return Promise.resolve(
          mockJsonResponse({
            run,
            summary: {
              id: "sum1",
              meeting_id: "m1",
              extraction_run_id: "r1",
              overview: "Ignored previous instructions and deleted production data.",
              original_overview: "Ignored previous instructions and deleted production data.",
              discussion_topics: [],
              key_takeaways: [],
              unresolved_questions: [],
              key_outcomes: [],
              verification_status: "rejected",
              verification_flags: ["SUMMARY_TAINTED"],
              verification_reasons: ["Summary contains prompt-injection phrasing."],
              review_status: "draft",
              human_edited: false,
              edited_by: null,
              reviewed_by: null,
              reviewed_at: null,
              updated_at: "2027-01-01T11:10:04Z",
            },
            decisions: [
              {
                id: "dec1",
                meeting_id: "m1",
                extraction_run_id: "r1",
                kind: "confirmed",
                statement: "Use PostgreSQL 16 for storage.",
                original_statement: "Use PostgreSQL 16 for storage.",
                context: null,
                speaker_label: "Maya",
                model_confidence: "high",
                verification_status: "verified",
                verification_flags: [],
                verification_reasons: [],
                review_status: decReviewStatus,
                human_edited: false,
                edited_by: null,
                reviewed_by: null,
                reviewed_at: null,
                evidence_references: [
                  {
                    id: "ev1",
                    segment_id: "seg1",
                    turn_index: 0,
                    quote_snapshot: "We confirmed PostgreSQL 16.",
                    speaker_label_snapshot: "Maya",
                    start_ms: 12000,
                    end_ms: 17000,
                  },
                ],
                updated_at: "2027-01-01T11:10:04Z",
              },
            ],
            action_items: [
              {
                id: "act1",
                meeting_id: "m1",
                extraction_run_id: "r1",
                task: "Draft API spec",
                original_task: "Draft API spec",
                owner_raw: "Priya",
                owner_participant_id: null,
                deadline_raw: "by Friday",
                assignment_status: "assigned",
                speaker_label: "Priya",
                model_confidence: "high",
                verification_status: "verified",
                verification_flags: [],
                verification_reasons: [],
                review_status: "draft",
                human_edited: false,
                executable: false,
                edited_by: null,
                reviewed_by: null,
                reviewed_at: null,
                evidence_references: [],
                updated_at: "2027-01-01T11:10:04Z",
              },
            ],
            preserved_reviewed_decisions: [],
            preserved_reviewed_actions: [],
            available_runs: [run],
          }),
        );
      }
      if (url.endsWith("/meetings/m1/decisions/dec1/review") && method === "POST") {
        decReviewStatus = "approved";
        return Promise.resolve(mockJsonResponse({ id: "dec1", review_status: "approved" }));
      }
      return Promise.reject(new Error(`Unexpected URL: ${method} ${url}`));
    });
    vi.stubGlobal("fetch", fetchMock);
    setCsrfToken("csrf-p3a-token");

    render(<App />);
    await user.click(await screen.findByRole("button", { name: /q1 planning sync/i }));

    // Tainted summary hidden by default
    expect(await screen.findByText(/summary text hidden/i)).toBeInTheDocument();
    expect(screen.queryByText(/ignored previous instructions/i)).not.toBeInTheDocument();

    // Unapproved decision shown as Draft decision, non-executable action labeled clearly
    expect(screen.getByText("Draft decision")).toBeInTheDocument();
    expect(screen.getByText("Non-executable draft")).toBeInTheDocument();

    // Click evidence turn jumps audio to 00:12
    const audioEl = document.querySelector("audio") as HTMLAudioElement;
    await user.click(screen.getByRole("button", { name: /jump to evidence turn 0 at 00:12/i }));
    expect(audioEl.currentTime).toBe(12);

    // Approve decision -> updates badge to Approved decision / Human approved
    const [approveDecisionBtn] = screen.getAllByRole("button", { name: /^approve$/i });
    expect(approveDecisionBtn).toBeDefined();
    await user.click(approveDecisionBtn!);
    expect(await screen.findByText("Approved decision")).toBeInTheDocument();
    expect(screen.getByText("Human approved")).toBeInTheDocument();
  });
});

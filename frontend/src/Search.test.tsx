import { StrictMode } from "react";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "./App";
import { setCsrfToken } from "./lib/api";
import type { SearchResponse } from "./types/domain";

function mockJson(body: unknown, ok = true, status = 200): Response {
  return {
    ok,
    status,
    json: async () => body,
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
  slug: "product-research-123",
  storage_quota_bytes: 5368709120,
  role: "owner",
  created_at: "2027-01-01T10:00:00Z",
  updated_at: "2027-01-01T10:00:00Z",
};

const sampleMeetings = [
  {
    id: "m1",
    workspace_id: "ws1",
    title: "Q1 Architecture Sync",
    description: "Database and API design",
    language: "en",
    recorded_at: "2027-01-05T10:00:00Z",
    duration_seconds: 1800,
    status: "ready",
    created_by: "u1",
    created_at: "2027-01-05T10:00:00Z",
    updated_at: "2027-01-05T10:00:00Z",
  },
  {
    id: "m2",
    workspace_id: "ws1",
    title: "Ops Review",
    description: "Backups",
    language: "en",
    recorded_at: "2027-01-08T10:00:00Z",
    duration_seconds: 900,
    status: "ready",
    created_by: "u1",
    created_at: "2027-01-08T10:00:00Z",
    updated_at: "2027-01-08T10:00:00Z",
  },
];

const sampleSpeakers = [
  { id: "sp1", meeting_id: "m1", meeting_title: "Q1 Architecture Sync", label: "Maya Lin" },
  { id: "sp2", meeting_id: "m2", meeting_title: "Ops Review", label: "Devon" },
];

const sampleTranscript = {
  id: "tx1",
  meeting_id: "m1",
  audio_asset_id: "a1",
  version: 1,
  source: "tinyasr",
  language: "en",
  model_version: "en-es-it-pt",
  duration_seconds: 60,
  is_active: true,
  metadata_json: null,
  created_at: "2027-01-05T10:30:00Z",
  speakers: [],
  available_versions: [1],
  segments: [
    {
      id: "seg-0",
      transcript_id: "tx1",
      segment_index: 0,
      start_ms: 0,
      end_ms: 5000,
      raw_text: "Welcome everyone.",
      display_text: "Welcome everyone.",
      channel: null,
      is_overlap: false,
      words: null,
      speaker: null,
      updated_at: "2027-01-05T10:30:00Z",
    },
    {
      id: "seg-target",
      transcript_id: "tx1",
      segment_index: 1,
      start_ms: 42000,
      end_ms: 49000,
      raw_text: "We agreed to switch list endpoints to cursor pagination.",
      display_text: "We agreed to switch list endpoints to cursor pagination.",
      channel: null,
      is_overlap: false,
      words: null,
      speaker: {
        speaker_id: "sp1",
        label: "Maya Lin",
        color_token: null,
        source: "manual",
        assigned_by: "u1",
        assigned_at: "2027-01-05T10:31:00Z",
      },
      updated_at: "2027-01-05T10:31:00Z",
    },
  ],
};

function makeSearchResponse(overrides: Partial<SearchResponse> = {}): SearchResponse {
  return {
    query: "cursor pagination",
    requested_mode: "hybrid",
    effective_mode: "hybrid",
    degraded_reason: null,
    embedding_version: "nomic-embed-text-v1.5-d768-v1",
    rrf_k: 60,
    total_candidates: 2,
    candidates_truncated: false,
    limit: 10,
    offset: 0,
    items: [
      {
        chunk_id: "c1",
        meeting_id: "m1",
        meeting_title: "Q1 Architecture Sync",
        meeting_date: "2027-01-05T10:00:00Z",
        transcript_id: "tx1",
        primary_segment_id: "seg-target",
        segment_ids: ["seg-target"],
        start_ms: 42000,
        end_ms: 49000,
        speakers: [{ speaker_id: "sp1", label: "Maya Lin" }],
        snippet: "Agreed on cursor pagination <script>alert(1)</script>.",
        snippet_highlights: [{ start: 10, end: 27 }],
        match_type: "hybrid",
        embedding_stale: false,
        scores: { rrf: 0.0328, lexical_rank: 1, semantic_rank: 1 },
      },
      {
        chunk_id: "c2",
        meeting_id: "m2",
        meeting_title: "Ops Review",
        meeting_date: "2027-01-08T10:00:00Z",
        transcript_id: "tx2",
        primary_segment_id: "seg-ops",
        segment_ids: ["seg-ops"],
        start_ms: 12000,
        end_ms: 18000,
        speakers: [],
        snippet: "Switch listing APIs to keyset tokens.",
        snippet_highlights: [],
        match_type: "semantic",
        embedding_stale: false,
        scores: { rrf: 0.0161, lexical_rank: null, semantic_rank: 2 },
      },
    ],
    ...overrides,
  };
}

function firstItem(): SearchResponse["items"][number] {
  const item = makeSearchResponse().items[0];
  if (!item) {
    throw new Error("Expected sample search item.");
  }
  return item;
}

function baseHandlers(
  url: string,
  options?: {
    hasAudio?: boolean;
    transcript?: unknown;
    meetingMissing?: boolean;
    searchHealth?: unknown;
  },
): Promise<Response> | null {
  if (url.endsWith("/health/live")) {
    return Promise.resolve(
      mockJson({ status: "ok", service: "MeetMind", environment: "test" }),
    );
  }
  if (url.endsWith("/health/ready")) {
    return Promise.resolve(
      mockJson({ status: "ready", database: "ok", pgvector_enabled: true }),
    );
  }
  if (url.endsWith("/auth/me")) {
    return Promise.resolve(
      mockJson({
        user: sampleUser,
        session_expires_at: "2027-02-01T00:00:00Z",
        csrf_header_name: "X-CSRF-Token",
      }),
    );
  }
  if (url.endsWith("/workspaces")) {
    return Promise.resolve(mockJson([sampleWorkspace]));
  }
  if (url.includes("/workspaces/ws1/meetings")) {
    return Promise.resolve(
      mockJson({ items: sampleMeetings, total: 2, limit: 100, offset: 0 }),
    );
  }
  if (url.endsWith("/workspaces/ws1/members")) {
    return Promise.resolve(mockJson([]));
  }
  if (url.endsWith("/workspaces/ws1/speakers")) {
    return Promise.resolve(mockJson(sampleSpeakers));
  }
  if (url.endsWith("/workspaces/ws1/search/health")) {
    return Promise.resolve(
      mockJson(
        options?.searchHealth ?? {
          status: "ok",
          database_ok: true,
          fts_available: true,
          pgvector_available: true,
          semantic_available: true,
          model_name: "nomic-embed-text:latest",
          embedding_dim: 768,
          embedding_version: "nomic-embed-text-v1.5-d768-v1",
          detail: null,
        },
      ),
    );
  }
  if (url.endsWith("/meetings/m1")) {
    if (options?.meetingMissing) {
      return Promise.resolve(
        mockJson({ error: { code: "meeting_not_found", message: "Meeting not found." } }, false, 404),
      );
    }
    return Promise.resolve(
      mockJson({
        ...sampleMeetings[0],
        participants: [],
        audio_assets:
          options?.hasAudio === false
            ? []
            : [
                {
                  id: "a1",
                  meeting_id: "m1",
                  kind: "original",
                  original_filename: "sync.wav",
                  sha256: "abcdef1234567890",
                  mime_type: "audio/wav",
                  size_bytes: 1024,
                  sample_rate: 16000,
                  channels: 1,
                  duration_seconds: 60,
                  uploaded_by: "u1",
                  created_at: "2027-01-05T10:00:00Z",
                },
              ],
      }),
    );
  }
  if (url.endsWith("/meetings/m1/jobs")) return Promise.resolve(mockJson([]));
  if (url.endsWith("/meetings/m1/transcript")) {
    return Promise.resolve(mockJson(options?.transcript ?? sampleTranscript));
  }
  if (url.endsWith("/meetings/m1/intelligence")) return Promise.resolve(mockJson(null));
  if (url.endsWith("/meetings/m1/intelligence/review-history")) {
    return Promise.resolve(mockJson([]));
  }
  return null;
}

describe("Phase 3B.5 Historical Meeting Search & Deep-Link Navigation", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    setCsrfToken("csrf-test-token");
    window.history.replaceState(null, "", "/");
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("submits search intentionally, renders safe snippets & match badges, and deep-links to transcript + audio", async () => {
    const user = userEvent.setup();
    const searchCalls: Array<{ body: Record<string, unknown>; csrf: string | null }> = [];
    const scrollSpy = vi.fn();
    Element.prototype.scrollIntoView = scrollSpy;

    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>((input, init) => {
        const url = String(input);
        if (url.endsWith("/workspaces/ws1/search")) {
          const headers = new Headers(init?.headers);
          searchCalls.push({
            body: JSON.parse(String(init?.body ?? "{}")),
            csrf: headers.get("X-CSRF-Token"),
          });
          return Promise.resolve(mockJson(makeSearchResponse()));
        }
        return baseHandlers(url) ?? Promise.reject(new Error(`Unexpected URL: ${url}`));
      }),
    );

    const { container } = render(<App />);
    const searchNav = await screen.findByRole("button", { name: /^search$/i });
    await user.click(searchNav);

    expect(
      await screen.findByRole("heading", { name: /search meetings/i }),
    ).toBeInTheDocument();
    expect(searchCalls).toHaveLength(0);

    // Typing alone must NOT trigger search requests.
    const input = screen.getByLabelText(/search meeting transcripts/i);
    await user.type(input, "cursor pagination");
    expect(searchCalls).toHaveLength(0);

    // Pressing Enter submits intentionally with CSRF header.
    await user.keyboard("{Enter}");

    await waitFor(() => expect(searchCalls).toHaveLength(1));
    expect(searchCalls[0]?.csrf).toBe("csrf-test-token");
    expect(searchCalls[0]?.body).toMatchObject({
      query: "cursor pagination",
      mode: "hybrid",
      limit: 10,
      offset: 0,
    });

    // Safe rendering: <script> appears as text node only, never an executable element.
    expect(await screen.findByText("Hybrid match")).toBeInTheDocument();
    expect(screen.getByText("Semantic match")).toBeInTheDocument();
    expect(container.querySelector("script")).toBeNull();
    expect(screen.getByText(/<script>alert\(1\)<\/script>/)).toBeInTheDocument();
    expect(screen.getByText("cursor pagination", { selector: "mark" })).toBeInTheDocument();

    // Clicking result card navigates directly to meeting, highlights segment & updates URL.
    await user.click(screen.getByRole("button", { name: /Q1 Architecture Sync/i }));

    await waitFor(() => {
      const targetRow = container.querySelector('[data-segment-id="seg-target"]');
      expect(targetRow).not.toBeNull();
      expect(targetRow).toHaveClass("transcript-row--search-target");
      expect(targetRow).toHaveAttribute("aria-current", "location");
    });
    expect(window.location.search).toContain("view=meeting");
    expect(window.location.search).toContain("meeting=m1");
    expect(window.location.search).toContain("segment=seg-target");
    expect(window.location.search).toContain("t=42000");
    expect(scrollSpy).toHaveBeenCalled();

    // Audio element seeks when metadata loads.
    const audioEl = container.querySelector("audio") as HTMLAudioElement | null;
    expect(audioEl).not.toBeNull();
    if (audioEl) {
      fireEvent.loadedMetadata(audioEl);
      expect(audioEl.currentTime).toBe(42);
    }

    // Back button returns to search view preserving previous query and results.
    await user.click(screen.getByRole("button", { name: /back to search/i }));
    expect(await screen.findByRole("heading", { name: /search meetings/i })).toBeInTheDocument();
    expect(screen.getByText("Hybrid match")).toBeInTheDocument();
  });

  it("supports filters, resets mismatched speaker when meeting changes, and validates dates", async () => {
    const user = userEvent.setup();
    const sentBodies: Array<Record<string, unknown>> = [];

    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>((input, init) => {
        const url = String(input);
        if (url.endsWith("/workspaces/ws1/search")) {
          sentBodies.push(JSON.parse(String(init?.body ?? "{}")));
          return Promise.resolve(mockJson(makeSearchResponse()));
        }
        return baseHandlers(url) ?? Promise.reject(new Error(`Unexpected URL: ${url}`));
      }),
    );

    render(<App />);
    await user.click(await screen.findByRole("button", { name: /^search$/i }));
    await screen.findByRole("heading", { name: /search meetings/i });

    // Select speaker belonging to m2, then change meeting to m1 -> speaker resets.
    await waitFor(() => expect(screen.getByRole("option", { name: /Devon/ })).toBeInTheDocument());
    await user.selectOptions(screen.getByLabelText("Filter by speaker"), "sp2");
    await user.selectOptions(screen.getByLabelText("Filter by meeting"), "m1");
    expect((screen.getByLabelText("Filter by speaker") as HTMLSelectElement).value).toBe("");

    await user.selectOptions(screen.getByLabelText("Search mode"), "fts");
    fireEvent.change(screen.getByLabelText("From date"), { target: { value: "2027-01-10" } });
    fireEvent.change(screen.getByLabelText("To date"), { target: { value: "2027-01-01" } });

    await user.type(screen.getByLabelText(/search meeting transcripts/i), "backup");
    await user.click(within(screen.getByRole("search")).getByRole("button", { name: /^search$/i }));

    expect(
      await screen.findByText(/start date must not be after the end date/i),
    ).toBeInTheDocument();
    expect(sentBodies).toHaveLength(0);

    fireEvent.change(screen.getByLabelText("From date"), { target: { value: "2027-01-01" } });
    fireEvent.change(screen.getByLabelText("To date"), { target: { value: "2027-01-10" } });
    await user.click(within(screen.getByRole("search")).getByRole("button", { name: /^search$/i }));

    await waitFor(() => expect(sentBodies).toHaveLength(1));
    expect(sentBodies[0]).toMatchObject({
      query: "backup",
      mode: "fts",
      meeting_id: "m1",
      speaker_id: null,
      date_from: "2027-01-01T00:00:00Z",
      date_to: "2027-01-10T23:59:59Z",
    });
  });

  it("shows FTS fallback banner, degraded health warning, errors, empty results, and pagination cap", async () => {
    const user = userEvent.setup();
    let callNum = 0;

    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>((input, init) => {
        const url = String(input);
        if (url.endsWith("/workspaces/ws1/search")) {
          callNum += 1;
          const body = JSON.parse(String(init?.body ?? "{}")) as { offset?: number };
          if (callNum === 1) {
            return Promise.resolve(
              mockJson(
                { error: { code: "server_error", message: "Search temporarily failed." } },
                false,
                500,
              ),
            );
          }
          if (callNum === 2) {
            return Promise.resolve(
              mockJson(
                makeSearchResponse({
                  effective_mode: "fts_fallback",
                  degraded_reason: "ollama_unreachable",
                  total_candidates: 100,
                  candidates_truncated: true,
                  offset: body.offset ?? 0,
                  items: [
                    {
                      ...firstItem(),
                      match_type: "lexical",
                    },
                  ],
                }),
              ),
            );
          }
          if (body.offset === 90) {
            return Promise.resolve(
              mockJson(
                makeSearchResponse({
                  effective_mode: "fts_fallback",
                  degraded_reason: "ollama_unreachable",
                  total_candidates: 100,
                  candidates_truncated: true,
                  offset: 90,
                  items: [firstItem()],
                }),
              ),
            );
          }
          return Promise.resolve(
            mockJson(
              makeSearchResponse({
                query: "nothing",
                total_candidates: 0,
                items: [],
              }),
            ),
          );
        }
        return (
          baseHandlers(url, {
            searchHealth: {
              status: "degraded",
              database_ok: true,
              fts_available: true,
              pgvector_available: true,
              semantic_available: false,
              model_name: "nomic-embed-text:latest",
              embedding_dim: 768,
              embedding_version: "v1",
              detail: "Embedding provider unreachable",
            },
          }) ?? Promise.reject(new Error(`Unexpected URL: ${url}`))
        );
      }),
    );

    render(<App />);
    await user.click(await screen.findByRole("button", { name: /^search$/i }));

    // Degraded health banner visible immediately.
    expect(
      await screen.findByText(/semantic search is currently unavailable/i),
    ).toBeInTheDocument();

    // First submit returns API error.
    await user.click(screen.getByRole("button", { name: /cursor pagination/i }));
    expect(await screen.findByText("Search temporarily failed.")).toBeInTheDocument();

    // Retry returns FTS fallback response — never labeled Hybrid search.
    await user.click(screen.getByRole("button", { name: /retry/i }));
    expect(
      await screen.findByText("FTS fallback (semantic unavailable)"),
    ).toBeInTheDocument();
    expect(screen.getByText(/ollama_unreachable/)).toBeInTheDocument();
    expect(screen.queryByText("Hybrid search")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /previous/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /next/i })).not.toBeDisabled();

    // No-results state.
    const input = screen.getByLabelText(/search meeting transcripts/i);
    await user.clear(input);
    await user.type(input, "nothing");
    await user.click(within(screen.getByRole("search")).getByRole("button", { name: /^search$/i }));
    expect(
      await screen.findByText(/no matching transcript segments found/i),
    ).toBeInTheDocument();
  });

  it("ignores stale responses when a newer search finishes first", async () => {
    const user = userEvent.setup();
    let resolveFirst!: (resp: Response) => void;
    let resolveSecond!: (resp: Response) => void;
    let callCount = 0;

    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>((input) => {
        const url = String(input);
        if (url.endsWith("/workspaces/ws1/search")) {
          callCount += 1;
          if (callCount === 1) {
            return new Promise<Response>((resolve) => {
              resolveFirst = resolve;
            });
          }
          return new Promise<Response>((resolve) => {
            resolveSecond = resolve;
          });
        }
        return baseHandlers(url) ?? Promise.reject(new Error(`Unexpected URL: ${url}`));
      }),
    );

    render(<App />);
    await user.click(await screen.findByRole("button", { name: /^search$/i }));
    const input = await screen.findByLabelText(/search meeting transcripts/i);

    await user.type(input, "first query");
    await user.click(within(screen.getByRole("search")).getByRole("button", { name: /^search$/i }));

    await user.clear(input);
    await user.type(input, "second query");
    await user.click(within(screen.getByRole("search")).getByRole("button", { name: /^search$/i }));

    // Resolve SECOND request first, then FIRST stale request.
    resolveSecond(
      mockJson(
        makeSearchResponse({
          query: "second query",
          items: [
            {
              ...firstItem(),
              chunk_id: "c-new",
              snippet: "Fresh second query result",
              snippet_highlights: [],
            },
          ],
        }),
      ),
    );
    expect(await screen.findByText("Fresh second query result")).toBeInTheDocument();

    resolveFirst(
      mockJson(
        makeSearchResponse({
          query: "first query",
          items: [
            {
              ...firstItem(),
              chunk_id: "c-old",
              snippet: "STALE first query result",
              snippet_highlights: [],
            },
          ],
        }),
      ),
    );
    await waitFor(() => {
      expect(screen.getByText("Fresh second query result")).toBeInTheDocument();
      expect(screen.queryByText("STALE first query result")).not.toBeInTheDocument();
    });
  });

  it("handles bookmark deep-links with missing audio, missing segment, and deleted meeting", async () => {
    // 1. Missing audio + missing segment notice.
    window.history.replaceState(
      null,
      "",
      "/?view=meeting&ws=ws1&meeting=m1&segment=nonexistent-seg&t=12000",
    );
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>((input) => {
        return (
          baseHandlers(String(input), { hasAudio: false }) ??
          Promise.reject(new Error(`Unexpected URL: ${String(input)}`))
        );
      }),
    );

    const { unmount } = render(<App />);
    expect(
      await screen.findByText(/linked transcript segment could not be found/i),
    ).toBeInTheDocument();
    expect(screen.getByText(/no audio uploaded/i)).toBeInTheDocument();
    unmount();

    // 2. Deleted / unavailable meeting shows clear error and stays on Meetings view.
    window.history.replaceState(null, "", "/?view=meeting&ws=ws1&meeting=m1&segment=seg-target");
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>((input) => {
        return (
          baseHandlers(String(input), { meetingMissing: true }) ??
          Promise.reject(new Error(`Unexpected URL: ${String(input)}`))
        );
      }),
    );

    render(<App />);
    expect(
      await screen.findByText(/requested meeting was deleted or is no longer accessible/i),
    ).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: /^meetings$/i })).toBeInTheDocument();
  });

  it("enforces pagination boundary at offset 90 (100-candidate cap)", async () => {
    const user = userEvent.setup();
    window.history.replaceState(null, "", "/?view=search&ws=ws1&q=cursor&offset=90");

    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>((input, init) => {
        const url = String(input);
        if (url.endsWith("/workspaces/ws1/search")) {
          const body = JSON.parse(String(init?.body ?? "{}")) as { offset: number };
          expect(body.offset).toBe(90);
          return Promise.resolve(
            mockJson(
              makeSearchResponse({
                total_candidates: 100,
                candidates_truncated: true,
                offset: 90,
                items: [firstItem()],
              }),
            ),
          );
        }
        return baseHandlers(url) ?? Promise.reject(new Error(`Unexpected URL: ${url}`));
      }),
    );

    render(<App />);
    expect(
      await screen.findByText(/reached the 100-candidate pool cap/i),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /next/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /previous/i })).not.toBeDisabled();
    // Avoid unused warning for user in lint.
    expect(user).toBeDefined();
  });

  it("completes bookmarked URL auto-search cleanly under React StrictMode", async () => {
    window.history.replaceState(null, "", "/?view=search&ws=ws1&q=cursor");
    const fetchSpy = vi.fn<typeof fetch>((input) => {
      const url = String(input);
      if (url.endsWith("/workspaces/ws1/search")) {
        return Promise.resolve(mockJson(makeSearchResponse()));
      }
      return baseHandlers(url) ?? Promise.reject(new Error(`Unexpected URL: ${url}`));
    });
    vi.stubGlobal("fetch", fetchSpy);

    render(
      <StrictMode>
        <App />
      </StrictMode>,
    );

    expect(await screen.findByText("Hybrid match")).toBeInTheDocument();
  });
});

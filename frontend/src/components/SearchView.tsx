import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type FormEvent,
  type ReactNode,
} from "react";
import {
  AlertTriangle,
  Calendar,
  ChevronLeft,
  ChevronRight,
  Clock,
  Filter,
  Loader2,
  Mic,
  Search,
  Sparkles,
  User,
  X,
} from "lucide-react";

import {
  ApiError,
  getSearchHealth,
  listWorkspaceSpeakers,
  searchWorkspaceMeetings,
} from "../lib/api";
import { SEARCH_PAGE_SIZE, type SearchUrlState } from "../lib/navigation";
import {
  MAX_SEARCH_CANDIDATE_POOL,
  type MatchType,
  type Meeting,
  type SearchHealthResponse,
  type SearchMode,
  type SearchResponse,
  type SearchResultItem,
  type SnippetHighlight,
  type WorkspaceSpeakerOption,
} from "../types/domain";
import { StatusPill, type PillTone } from "./StatusPill";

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

function formatMeetingDate(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }
  return date.toLocaleDateString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
  });
}

function matchPillMeta(matchType: MatchType): { label: string; tone: PillTone } {
  switch (matchType) {
    case "hybrid":
      return { label: "Hybrid match", tone: "ok" };
    case "semantic":
      return { label: "Semantic match", tone: "neutral" };
    case "lexical":
      return { label: "Keyword match", tone: "warn" };
  }
}

function renderHighlightedSnippet(snippet: string, highlights: SnippetHighlight[]): ReactNode {
  if (!highlights.length) {
    return snippet;
  }
  const sorted = [...highlights]
    .filter((span) => span.start >= 0 && span.end > span.start && span.end <= snippet.length)
    .sort((a, b) => a.start - b.start);

  if (!sorted.length) {
    return snippet;
  }

  const nodes: ReactNode[] = [];
  let cursor = 0;
  sorted.forEach((span, idx) => {
    if (span.start < cursor) {
      return;
    }
    if (span.start > cursor) {
      nodes.push(snippet.slice(cursor, span.start));
    }
    nodes.push(
      <mark key={`${span.start}-${span.end}-${idx}`} className="search-highlight">
        {snippet.slice(span.start, span.end)}
      </mark>,
    );
    cursor = span.end;
  });
  if (cursor < snippet.length) {
    nodes.push(snippet.slice(cursor));
  }
  return nodes;
}

const EXAMPLE_QUERIES = [
  "cursor pagination",
  "speaker diarization",
  "backup restore audit",
];

interface SearchViewProps {
  workspaceId: string;
  workspaceName: string;
  meetings: Meeting[];
  initialState: SearchUrlState;
  lastResponse: SearchResponse | null;
  onStateChange: (state: SearchUrlState) => void;
  onResponseChange: (response: SearchResponse | null) => void;
  onOpenResult: (item: SearchResultItem) => void;
}

export function SearchView({
  workspaceId,
  workspaceName,
  meetings,
  initialState,
  lastResponse,
  onStateChange,
  onResponseChange,
  onOpenResult,
}: SearchViewProps) {
  const [queryDraft, setQueryDraft] = useState(initialState.query);
  const [mode, setMode] = useState<SearchMode>(initialState.mode);
  const [meetingId, setMeetingId] = useState(initialState.meetingId);
  const [speakerId, setSpeakerId] = useState(initialState.speakerId);
  const [dateFrom, setDateFrom] = useState(initialState.dateFrom);
  const [dateTo, setDateTo] = useState(initialState.dateTo);
  const [offset, setOffset] = useState(initialState.offset);

  const [speakers, setSpeakers] = useState<WorkspaceSpeakerOption[]>([]);
  const [health, setHealth] = useState<SearchHealthResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [response, setResponse] = useState<SearchResponse | null>(lastResponse);

  const requestIdRef = useRef(0);
  const abortControllerRef = useRef<AbortController | null>(null);
  const resultsHeadingRef = useRef<HTMLDivElement | null>(null);
  const didFinishAutoSearchRef = useRef(false);

  // Sync local response when workspace resets parent cache.
  useEffect(() => {
    setResponse(lastResponse);
  }, [lastResponse]);

  // Load workspace speakers and search health on workspace switch.
  useEffect(() => {
    const controller = new AbortController();
    void listWorkspaceSpeakers(workspaceId, controller.signal)
      .then((rows) => {
        if (!controller.signal.aborted) {
          setSpeakers(rows);
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setSpeakers([]);
        }
      });

    void getSearchHealth(workspaceId, controller.signal)
      .then((status) => {
        if (!controller.signal.aborted) {
          setHealth(status);
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setHealth(null);
        }
      });

    return () => controller.abort();
  }, [workspaceId]);

  // Abort any in-flight search request on unmount.
  useEffect(() => {
    return () => {
      abortControllerRef.current?.abort();
    };
  }, []);

  const visibleSpeakers = useMemo(() => {
    if (!meetingId) {
      return speakers;
    }
    return speakers.filter((sp) => sp.meeting_id === meetingId);
  }, [meetingId, speakers]);

  const executeSearch = useCallback(
    async (
      nextState: SearchUrlState,
      options?: { scrollToResults?: boolean },
    ) => {
      const cleaned = nextState.query.trim();
      if (!cleaned) {
        setError("Enter a search phrase or keyword to search meetings.");
        return;
      }
      if (nextState.dateFrom && nextState.dateTo && nextState.dateFrom > nextState.dateTo) {
        setError("The start date must not be after the end date.");
        return;
      }

      abortControllerRef.current?.abort();
      const controller = new AbortController();
      abortControllerRef.current = controller;
      const reqId = ++requestIdRef.current;

      setLoading(true);
      setError(null);
      onStateChange({ ...nextState, query: cleaned });

      try {
        const result = await searchWorkspaceMeetings(
          workspaceId,
          {
            query: cleaned,
            mode: nextState.mode,
            meeting_id: nextState.meetingId || null,
            speaker_id: nextState.speakerId || null,
            date_from: nextState.dateFrom ? `${nextState.dateFrom}T00:00:00Z` : null,
            date_to: nextState.dateTo ? `${nextState.dateTo}T23:59:59Z` : null,
            limit: SEARCH_PAGE_SIZE,
            offset: nextState.offset,
          },
          controller.signal,
        );

        // Ignore stale responses if a newer request started or aborted.
        if (controller.signal.aborted || reqId !== requestIdRef.current) {
          return;
        }
        setResponse(result);
        onResponseChange(result);
        if (options?.scrollToResults && resultsHeadingRef.current) {
          const reduced =
            typeof window !== "undefined" &&
            typeof window.matchMedia === "function" &&
            window.matchMedia("(prefers-reduced-motion: reduce)").matches;
          if (typeof resultsHeadingRef.current.scrollIntoView === "function") {
            resultsHeadingRef.current.scrollIntoView({
              behavior: reduced ? "auto" : "smooth",
              block: "start",
            });
          }
        }
      } catch (err) {
        if (controller.signal.aborted || reqId !== requestIdRef.current) {
          return;
        }
        if (err instanceof DOMException && err.name === "AbortError") {
          return;
        }
        setError(
          err instanceof ApiError
            ? err.message
            : "Search request failed. Check your connection and try again.",
        );
      } finally {
        if (!controller.signal.aborted && reqId === requestIdRef.current) {
          setLoading(false);
        }
      }
    },
    [onResponseChange, onStateChange, workspaceId],
  );

  // Auto-run search once when arriving from a bookmarked/reloaded search URL with ?q=...
  // Setting the completion guard only after a non-aborted response ensures React 19 StrictMode
  // remounts still execute the bookmarked search cleanly.
  useEffect(() => {
    if (didFinishAutoSearchRef.current || lastResponse || !initialState.query.trim()) {
      return;
    }
    let cancelled = false;
    const controller = new AbortController();
    abortControllerRef.current = controller;
    const reqId = ++requestIdRef.current;

    setLoading(true);
    setError(null);
    void searchWorkspaceMeetings(
      workspaceId,
      {
        query: initialState.query.trim(),
        mode: initialState.mode,
        meeting_id: initialState.meetingId || null,
        speaker_id: initialState.speakerId || null,
        date_from: initialState.dateFrom ? `${initialState.dateFrom}T00:00:00Z` : null,
        date_to: initialState.dateTo ? `${initialState.dateTo}T23:59:59Z` : null,
        limit: SEARCH_PAGE_SIZE,
        offset: initialState.offset,
      },
      controller.signal,
    )
      .then((result) => {
        if (cancelled || controller.signal.aborted || reqId !== requestIdRef.current) {
          return;
        }
        didFinishAutoSearchRef.current = true;
        setResponse(result);
        onResponseChange(result);
      })
      .catch((err) => {
        if (cancelled || controller.signal.aborted || reqId !== requestIdRef.current) {
          return;
        }
        if (err instanceof DOMException && err.name === "AbortError") {
          return;
        }
        didFinishAutoSearchRef.current = true;
        setError(
          err instanceof ApiError
            ? err.message
            : "Search request failed. Check your connection and try again.",
        );
      })
      .finally(() => {
        if (!cancelled && !controller.signal.aborted && reqId === requestIdRef.current) {
          setLoading(false);
        }
      });

    return () => {
      cancelled = true;
      controller.abort();
    };
    // Run only for initial bookmarked URL state; subsequent searches are user-initiated.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  function currentDraftState(overrides: Partial<SearchUrlState> = {}): SearchUrlState {
    return {
      query: queryDraft,
      mode,
      meetingId,
      speakerId,
      dateFrom,
      dateTo,
      offset,
      ...overrides,
    };
  }

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setOffset(0);
    void executeSearch(currentDraftState({ offset: 0 }));
  }

  function handleMeetingFilterChange(nextMeetingId: string) {
    setMeetingId(nextMeetingId);
    const nextSpeakerId =
      nextMeetingId && speakerId
        ? speakers.some((sp) => sp.id === speakerId && sp.meeting_id === nextMeetingId)
          ? speakerId
          : ""
        : speakerId;
    if (nextSpeakerId !== speakerId) {
      setSpeakerId(nextSpeakerId);
    }
    const nextState = currentDraftState({
      meetingId: nextMeetingId,
      speakerId: nextSpeakerId,
      offset: 0,
    });
    setOffset(0);
    onStateChange(nextState);
  }

  function handleClearFilters() {
    setMode("hybrid");
    setMeetingId("");
    setSpeakerId("");
    setDateFrom("");
    setDateTo("");
    setOffset(0);
    const nextState: SearchUrlState = {
      query: queryDraft,
      mode: "hybrid",
      meetingId: "",
      speakerId: "",
      dateFrom: "",
      dateTo: "",
      offset: 0,
    };
    onStateChange(nextState);
    if (queryDraft.trim() && response) {
      void executeSearch(nextState);
    }
  }

  function handlePageChange(nextOffset: number) {
    const safeOffset = Math.max(0, Math.min(nextOffset, MAX_SEARCH_CANDIDATE_POOL - SEARCH_PAGE_SIZE));
    setOffset(safeOffset);
    void executeSearch(currentDraftState({ offset: safeOffset }), { scrollToResults: true });
  }

  const hasFilters = Boolean(meetingId || speakerId || dateFrom || dateTo || mode === "fts");
  const canPrev = Boolean(response && response.offset > 0 && !loading);
  const canNext = Boolean(
    response &&
      !loading &&
      response.offset + SEARCH_PAGE_SIZE < MAX_SEARCH_CANDIDATE_POOL &&
      response.offset + SEARCH_PAGE_SIZE < response.total_candidates,
  );
  const atPoolCeiling = Boolean(
    response &&
      response.candidates_truncated &&
      response.offset + SEARCH_PAGE_SIZE >= MAX_SEARCH_CANDIDATE_POOL,
  );
  const pageStart = response && response.items.length > 0 ? response.offset + 1 : 0;
  const pageEnd = response ? response.offset + response.items.length : 0;

  return (
    <section className="editorial-sheet" aria-labelledby="search-heading">
      <header className="sheet-header">
        <div>
          <p className="editorial-eyebrow">Historical Intelligence · {workspaceName}</p>
          <h1 id="search-heading" className="sheet-title">
            Search meetings
          </h1>
          <p className="sheet-description">
            Find exact quotes or conceptual discussions across indexed transcripts in this
            workspace. Results link straight to the supporting segment and audio timestamp.
          </p>
        </div>
      </header>

      {health && health.status === "degraded" && (
        <div className="status-banner status-banner--warn" role="status">
          <AlertTriangle size={15} aria-hidden="true" />
          <span>
            Semantic search is currently unavailable ({health.detail ?? "embedding model offline"}).
            Searches will fall back to exact keyword matching (FTS).
          </span>
        </div>
      )}

      {health && health.status === "unavailable" && (
        <div className="status-banner status-banner--error" role="alert">
          <AlertTriangle size={15} aria-hidden="true" />
          <span>
            {health.detail ?? "Search service is currently unavailable."}
          </span>
        </div>
      )}

      <form className="search-form" onSubmit={handleSubmit} role="search">
        <div className="search-bar">
          <div className="search-input-wrap">
            <Search size={17} className="search-input-wrap__icon" aria-hidden="true" />
            <label htmlFor="historical-search-input" className="sr-only">
              Search meeting transcripts
            </label>
            <input
              id="historical-search-input"
              type="search"
              className="search-input"
              placeholder="Search decisions, topics, or exact phrases…"
              value={queryDraft}
              maxLength={300}
              onChange={(e) => setQueryDraft(e.target.value)}
            />
            {queryDraft && (
              <button
                type="button"
                className="icon-button search-input-wrap__clear"
                aria-label="Clear search query"
                onClick={() => {
                  setQueryDraft("");
                  setError(null);
                }}
              >
                <X size={15} aria-hidden="true" />
              </button>
            )}
          </div>

          <button type="submit" className="btn btn--primary search-submit" aria-label="Search">
            {loading ? (
              <>
                <Loader2 size={15} className="spin" aria-hidden="true" />
                Searching…
              </>
            ) : (
              <>
                <Search size={15} aria-hidden="true" />
                Search
              </>
            )}
          </button>
        </div>

        <fieldset className="search-filters">
          <legend className="search-filters__legend">
            <Filter size={13} aria-hidden="true" />
            Refine results
          </legend>

          <div className="search-filters__grid">
            <label className="field field--compact">
              <span>Mode</span>
              <select
                aria-label="Search mode"
                value={mode}
                onChange={(e) => {
                  const nextMode = e.target.value as SearchMode;
                  setMode(nextMode);
                  setOffset(0);
                  onStateChange(currentDraftState({ mode: nextMode, offset: 0 }));
                }}
              >
                <option value="hybrid">Hybrid (keywords + meaning)</option>
                <option value="fts">Keyword only (FTS)</option>
              </select>
            </label>

            <label className="field field--compact">
              <span>Meeting</span>
              <select
                aria-label="Filter by meeting"
                value={meetingId}
                onChange={(e) => handleMeetingFilterChange(e.target.value)}
              >
                <option value="">All meetings</option>
                {meetings.map((mtg) => (
                  <option key={mtg.id} value={mtg.id}>
                    {mtg.title}
                  </option>
                ))}
              </select>
            </label>

            <label className="field field--compact">
              <span>Speaker</span>
              <select
                aria-label="Filter by speaker"
                value={speakerId}
                onChange={(e) => {
                  setSpeakerId(e.target.value);
                  setOffset(0);
                  onStateChange(currentDraftState({ speakerId: e.target.value, offset: 0 }));
                }}
              >
                <option value="">All speakers</option>
                {visibleSpeakers.map((sp) => (
                  <option key={sp.id} value={sp.id}>
                    {meetingId ? sp.label : `${sp.label} — ${sp.meeting_title}`}
                  </option>
                ))}
              </select>
            </label>

            <label className="field field--compact">
              <span>From date</span>
              <input
                type="date"
                aria-label="From date"
                value={dateFrom}
                onChange={(e) => {
                  setDateFrom(e.target.value);
                  setOffset(0);
                  onStateChange(currentDraftState({ dateFrom: e.target.value, offset: 0 }));
                }}
              />
            </label>

            <label className="field field--compact">
              <span>To date</span>
              <input
                type="date"
                aria-label="To date"
                value={dateTo}
                onChange={(e) => {
                  setDateTo(e.target.value);
                  setOffset(0);
                  onStateChange(currentDraftState({ dateTo: e.target.value, offset: 0 }));
                }}
              />
            </label>
          </div>

          {hasFilters && (
            <button
              type="button"
              className="btn btn--ghost btn--sm search-clear-filters"
              onClick={handleClearFilters}
            >
              Clear filters
            </button>
          )}
        </fieldset>
      </form>

      {error && (
        <div className="status-banner status-banner--error" role="alert">
          <AlertTriangle size={15} aria-hidden="true" />
          <span>{error}</span>
          {queryDraft.trim() && (
            <button
              type="button"
              className="btn btn--ghost btn--sm"
              onClick={() => void executeSearch(currentDraftState())}
            >
              Retry
            </button>
          )}
        </div>
      )}

      {loading && !response && (
        <div className="empty-state" role="status">
          <Loader2 size={18} className="spin" aria-hidden="true" />
          <p className="empty-state__title">Searching meeting transcripts locally…</p>
          <p className="empty-state__body">
            Running PostgreSQL full-text search and semantic ranking inside your workspace.
          </p>
        </div>
      )}

      {!loading && !response && !error && (
        <div className="empty-state search-initial-state">
          <p className="empty-state__title">Search across your meeting history</p>
          <p className="empty-state__body">
            Try an exact phrase, a participant&rsquo;s topic, or a conceptual question. Search runs
            only when you submit.
          </p>
          <div className="search-suggestions">
            {EXAMPLE_QUERIES.map((example) => (
              <button
                key={example}
                type="button"
                className="search-suggestion-chip"
                onClick={() => {
                  setQueryDraft(example);
                  setOffset(0);
                  void executeSearch(currentDraftState({ query: example, offset: 0 }));
                }}
              >
                <Sparkles size={12} aria-hidden="true" />
                {example}
              </button>
            ))}
          </div>
        </div>
      )}

      {response && (
        <div className="search-results-section" ref={resultsHeadingRef}>
          <div className="search-meta-bar">
            <div className="search-meta-bar__left">
              {response.effective_mode === "hybrid" && (
                <StatusPill tone="ok" label="Hybrid search" />
              )}
              {response.effective_mode === "fts" && (
                <StatusPill tone="neutral" label="Keyword search (FTS)" />
              )}
              {response.effective_mode === "fts_fallback" && (
                <StatusPill
                  tone="warn"
                  label="FTS fallback (semantic unavailable)"
                />
              )}
              <span className="search-meta-count">
                {response.items.length > 0
                  ? `Showing ${pageStart}–${pageEnd} of ${response.total_candidates} retrieved candidates`
                  : `0 matching results`}
              </span>
            </div>
            {response.candidates_truncated && (
              <span className="search-meta-hint">
                More matches may exist beyond the retrieved pool — narrow filters to refine.
              </span>
            )}
          </div>

          {response.effective_mode === "fts_fallback" && (
            <div className="status-banner status-banner--warn" role="status">
              <AlertTriangle size={15} aria-hidden="true" />
              <span>
                Semantic ranking could not run (
                <code>{response.degraded_reason ?? "embedding_unavailable"}</code>). Showing exact
                keyword matches from PostgreSQL full-text search instead of hybrid search.
              </span>
            </div>
          )}

          {response.items.length === 0 ? (
            <div className="empty-state">
              <p className="empty-state__title">No matching transcript segments found</p>
              <p className="empty-state__body">
                No indexed segments matched &ldquo;{response.query}&rdquo; with the current
                filters. Try broader keywords, switch search mode, or clear filters.
              </p>
              <div className="search-suggestions">
                {hasFilters && (
                  <button
                    type="button"
                    className="btn btn--secondary btn--sm"
                    onClick={handleClearFilters}
                  >
                    Clear filters
                  </button>
                )}
              </div>
            </div>
          ) : (
            <ol className="search-results" aria-label="Search results">
              {response.items.map((item) => {
                const matchMeta = matchPillMeta(item.match_type);
                return (
                  <li key={item.chunk_id}>
                    <button
                      type="button"
                      className="search-result-card"
                      onClick={() => onOpenResult(item)}
                    >
                      <div className="search-result-card__top">
                        <div className="search-result-card__title-group">
                          <h2 className="search-result-card__title">
                            <Mic size={14} aria-hidden="true" />
                            {item.meeting_title}
                          </h2>
                          <span className="search-result-card__date">
                            <Calendar size={12} aria-hidden="true" />
                            {formatMeetingDate(item.meeting_date)}
                          </span>
                        </div>
                        <div className="search-result-card__badges">
                          <StatusPill tone={matchMeta.tone} label={matchMeta.label} />
                          {item.embedding_stale && (
                            <span className="edited-tag">Embedding updating</span>
                          )}
                        </div>
                      </div>

                      <p className="search-result-card__snippet">
                        {renderHighlightedSnippet(item.snippet, item.snippet_highlights)}
                      </p>

                      <div className="search-result-card__meta">
                        <span className="search-result-meta-item">
                          <Clock size={12} aria-hidden="true" />
                          {formatTimestamp(item.start_ms)} – {formatTimestamp(item.end_ms)}
                        </span>
                        <span className="search-result-meta-item">
                          <User size={12} aria-hidden="true" />
                          {item.speakers.length > 0
                            ? item.speakers.map((sp) => sp.label).join(", ")
                            : "Unassigned speaker"}
                        </span>
                        <span className="search-result-meta-item search-result-meta-item--ranks">
                          RRF {item.scores.rrf.toFixed(4)}
                          {item.scores.lexical_rank !== null
                            ? ` · FTS #${item.scores.lexical_rank}`
                            : ""}
                          {item.scores.semantic_rank !== null
                            ? ` · Semantic #${item.scores.semantic_rank}`
                            : ""}
                        </span>
                      </div>
                    </button>
                  </li>
                );
              })}
            </ol>
          )}

          {response.items.length > 0 && (canPrev || canNext || atPoolCeiling) && (
            <nav className="search-pagination" aria-label="Search results pagination">
              <button
                type="button"
                className="btn btn--secondary btn--sm"
                disabled={!canPrev}
                onClick={() => handlePageChange(response.offset - SEARCH_PAGE_SIZE)}
              >
                <ChevronLeft size={14} aria-hidden="true" />
                Previous
              </button>
              <span className="search-pagination__info">
                Page {Math.floor(response.offset / SEARCH_PAGE_SIZE) + 1}
              </span>
              <button
                type="button"
                className="btn btn--secondary btn--sm"
                disabled={!canNext}
                onClick={() => handlePageChange(response.offset + SEARCH_PAGE_SIZE)}
              >
                Next
                <ChevronRight size={14} aria-hidden="true" />
              </button>
              {atPoolCeiling && (
                <p className="search-pagination__cap-note">
                  Reached the {MAX_SEARCH_CANDIDATE_POOL}-candidate pool cap. Narrow your query or
                  filters to see additional matches.
                </p>
              )}
            </nav>
          )}
        </div>
      )}
    </section>
  );
}

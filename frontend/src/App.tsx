import { useCallback, useEffect, useRef, useState } from "react";
import { Feather, FolderKanban, LogOut, Mic, Search, Settings } from "lucide-react";

import { AuthView } from "./components/AuthView";
import { MeetingDetailView } from "./components/MeetingDetailView";
import { MeetingsListView } from "./components/MeetingsListView";
import { SearchView } from "./components/SearchView";
import { WorkspacePanel } from "./components/WorkspacePanel";
import {
  ApiError,
  fetchMe,
  fetchSystemHealth,
  getMeeting,
  getMeetingIntelligence,
  getMeetingTranscript,
  listMeetingJobs,
  listMeetings,
  listMembers,
  listReviewHistory,
  listWorkspaces,
  logoutAccount,
  type SystemHealthResult,
} from "./lib/api";
import {
  buildMeetingsUrl,
  buildMeetingUrl,
  buildSearchUrl,
  buildWorkspaceUrl,
  parseAppUrl,
  type AppViewName,
  type DeepLinkTarget,
  type SearchUrlState,
} from "./lib/navigation";
import type {
  AuthSession,
  IntelligencePayload,
  Meeting,
  MeetingDetail,
  Member,
  ProcessingJob,
  ReviewRecord,
  SearchResponse,
  SearchResultItem,
  Transcript,
  User,
  Workspace,
} from "./types/domain";
import "./App.css";

const EMPTY_SEARCH_STATE: SearchUrlState = {
  query: "",
  mode: "hybrid",
  meetingId: "",
  speakerId: "",
  dateFrom: "",
  dateTo: "",
  offset: 0,
};

function replaceUrl(nextUrl: string): void {
  if (typeof window === "undefined") return;
  window.history.replaceState(null, "", nextUrl);
}

function pushUrl(nextUrl: string): void {
  if (typeof window === "undefined") return;
  window.history.pushState(null, "", nextUrl);
}

export function App() {
  const initialUrlRef = useRef(
    typeof window !== "undefined" ? parseAppUrl(window.location.search) : null,
  );

  const [healthLoading, setHealthLoading] = useState(true);
  const [health, setHealth] = useState<SystemHealthResult | null>(null);

  const [bootstrapping, setBootstrapping] = useState(true);
  const [user, setUser] = useState<User | null>(null);
  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [selectedWorkspaceId, setSelectedWorkspaceId] = useState<string | null>(null);
  const [meetings, setMeetings] = useState<Meeting[]>([]);
  const [meetingsLoading, setMeetingsLoading] = useState(false);

  const [activeView, setActiveView] = useState<AppViewName>("meetings");
  const [openedFromSearch, setOpenedFromSearch] = useState(false);
  const [deepLinkTarget, setDeepLinkTarget] = useState<DeepLinkTarget | null>(null);
  const [searchState, setSearchState] = useState<SearchUrlState>(
    initialUrlRef.current?.search ?? EMPTY_SEARCH_STATE,
  );
  const [lastSearchResponse, setLastSearchResponse] = useState<SearchResponse | null>(null);

  const [selectedMeeting, setSelectedMeeting] = useState<MeetingDetail | null>(null);
  const [selectedMeetingJobs, setSelectedMeetingJobs] = useState<ProcessingJob[]>([]);
  const [selectedTranscript, setSelectedTranscript] = useState<Transcript | null>(null);
  const [selectedIntelligence, setSelectedIntelligence] = useState<IntelligencePayload | null>(
    null,
  );
  const [selectedReviewHistory, setSelectedReviewHistory] = useState<ReviewRecord[]>([]);
  const [members, setMembers] = useState<Member[]>([]);
  const [appError, setAppError] = useState<string | null>(null);

  const refreshHealth = useCallback(async (signal?: AbortSignal) => {
    setHealthLoading(true);
    const result = await fetchSystemHealth(signal);
    if (!signal?.aborted) {
      setHealth(result);
      setHealthLoading(false);
    }
  }, []);

  const loadWorkspaceData = useCallback(async (workspaceId: string) => {
    setMeetingsLoading(true);
    setAppError(null);
    try {
      const [meetingList, memberList] = await Promise.all([
        listMeetings(workspaceId),
        listMembers(workspaceId),
      ]);
      setMeetings(meetingList.items);
      setMembers(memberList);
    } catch (err) {
      setAppError(err instanceof ApiError ? err.message : "Failed to load workspace data.");
    } finally {
      setMeetingsLoading(false);
    }
  }, []);

  const openMeeting = useCallback(
    async (
      meetingId: string,
      options?: {
        workspaceId?: string | null;
        deepLink?: DeepLinkTarget | null;
        fromSearch?: boolean;
        updateHistory?: "push" | "replace" | "none";
      },
    ) => {
      setAppError(null);
      try {
        const [detail, jobList, transcript, intelligence, history] = await Promise.all([
          getMeeting(meetingId),
          listMeetingJobs(meetingId),
          getMeetingTranscript(meetingId),
          getMeetingIntelligence(meetingId),
          listReviewHistory(meetingId),
        ]);
        const target = options?.deepLink ?? null;
        setSelectedMeeting(detail);
        setSelectedMeetingJobs(jobList);
        setSelectedTranscript(transcript);
        setSelectedIntelligence(intelligence);
        setSelectedReviewHistory(history);
        setDeepLinkTarget(target);
        setOpenedFromSearch(Boolean(options?.fromSearch));
        setActiveView("meeting-detail");

        const url = buildMeetingUrl(
          detail.id,
          detail.workspace_id || options?.workspaceId || null,
          target,
        );
        if (options?.updateHistory === "push") {
          pushUrl(url);
        } else if (options?.updateHistory === "replace") {
          replaceUrl(url);
        }
      } catch (err) {
        const message =
          err instanceof ApiError
            ? err.status === 404
              ? "The requested meeting was deleted or is no longer accessible."
              : err.message
            : "Failed to load meeting.";
        setAppError(message);
        setSelectedMeeting(null);
        setDeepLinkTarget(null);
        setActiveView("meetings");
        if (options?.updateHistory && options.updateHistory !== "none") {
          replaceUrl(buildMeetingsUrl(options.workspaceId ?? null));
        }
      }
    },
    [],
  );

  const loadAuthenticatedState = useCallback(async () => {
    try {
      const wsList = await listWorkspaces();
      setWorkspaces(wsList);

      const parsed =
        typeof window !== "undefined" ? parseAppUrl(window.location.search) : null;
      const requestedWs = parsed?.workspaceId
        ? wsList.find((ws) => ws.id === parsed.workspaceId)?.id ?? null
        : null;
      const nextId = requestedWs ?? wsList[0]?.id ?? null;
      setSelectedWorkspaceId(nextId);

      if (nextId) {
        await loadWorkspaceData(nextId);
      }

      if (parsed?.view === "search" && nextId) {
        setSearchState(parsed.search);
        setActiveView("search");
      } else if (parsed?.view === "workspace" && nextId) {
        setActiveView("workspace");
      } else if (parsed?.view === "meeting-detail" && parsed.meetingId) {
        await openMeeting(parsed.meetingId, {
          workspaceId: nextId,
          deepLink: parsed.deepLink,
          fromSearch: false,
          updateHistory: "none",
        });
      }
    } catch (err) {
      setAppError(err instanceof ApiError ? err.message : "Failed to load workspaces.");
    }
  }, [loadWorkspaceData, openMeeting]);

  useEffect(() => {
    const controller = new AbortController();
    void refreshHealth(controller.signal);

    async function bootstrap() {
      try {
        const session = await fetchMe();
        if (!controller.signal.aborted) {
          setUser(session.user);
          await loadAuthenticatedState();
        }
      } catch {
        if (!controller.signal.aborted) {
          setUser(null);
        }
      } finally {
        if (!controller.signal.aborted) {
          setBootstrapping(false);
        }
      }
    }

    void bootstrap();
    return () => controller.abort();
  }, [loadAuthenticatedState, refreshHealth]);

  // Synchronize with browser Back / Forward navigation.
  useEffect(() => {
    if (!user) return;
    function handlePopState() {
      const parsed = parseAppUrl(window.location.search);
      if (parsed.view === "meeting-detail" && parsed.meetingId) {
        void openMeeting(parsed.meetingId, {
          workspaceId: parsed.workspaceId ?? selectedWorkspaceId,
          deepLink: parsed.deepLink,
          updateHistory: "none",
        });
        return;
      }
      setSelectedMeeting(null);
      setDeepLinkTarget(null);
      setOpenedFromSearch(false);
      if (parsed.view === "search") {
        setSearchState(parsed.search);
        setActiveView("search");
      } else if (parsed.view === "workspace") {
        setActiveView("workspace");
      } else {
        setActiveView("meetings");
      }
    }
    window.addEventListener("popstate", handlePopState);
    return () => window.removeEventListener("popstate", handlePopState);
  }, [openMeeting, selectedWorkspaceId, user]);

  const activeWorkspace = workspaces.find((ws) => ws.id === selectedWorkspaceId) ?? null;

  async function handleAuthenticated(session: AuthSession) {
    setUser(session.user);
    setActiveView("meetings");
    setSelectedMeeting(null);
    setDeepLinkTarget(null);
    setOpenedFromSearch(false);
    await loadAuthenticatedState();
  }

  async function handleLogout() {
    try {
      await logoutAccount();
    } finally {
      setUser(null);
      setWorkspaces([]);
      setSelectedWorkspaceId(null);
      setMeetings([]);
      setSelectedMeeting(null);
      setSelectedMeetingJobs([]);
      setSelectedTranscript(null);
      setSelectedIntelligence(null);
      setSelectedReviewHistory([]);
      setMembers([]);
      setDeepLinkTarget(null);
      setOpenedFromSearch(false);
      setSearchState(EMPTY_SEARCH_STATE);
      setLastSearchResponse(null);
      setActiveView("meetings");
      replaceUrl(window.location.pathname);
    }
  }

  async function handleSelectWorkspace(workspaceId: string) {
    setSelectedWorkspaceId(workspaceId);
    setSelectedMeeting(null);
    setSelectedMeetingJobs([]);
    setSelectedTranscript(null);
    setSelectedIntelligence(null);
    setSelectedReviewHistory([]);
    setDeepLinkTarget(null);
    setOpenedFromSearch(false);
    setSearchState(EMPTY_SEARCH_STATE);
    setLastSearchResponse(null);
    setActiveView("meetings");
    pushUrl(buildMeetingsUrl(workspaceId));
    await loadWorkspaceData(workspaceId);
  }

  function handleNavigateMeetings() {
    setActiveView("meetings");
    setSelectedMeeting(null);
    setDeepLinkTarget(null);
    setOpenedFromSearch(false);
    pushUrl(buildMeetingsUrl(selectedWorkspaceId));
  }

  function handleNavigateSearch() {
    setActiveView("search");
    setSelectedMeeting(null);
    setDeepLinkTarget(null);
    setOpenedFromSearch(false);
    pushUrl(buildSearchUrl(selectedWorkspaceId, searchState));
  }

  function handleNavigateWorkspace() {
    setActiveView("workspace");
    setSelectedMeeting(null);
    setDeepLinkTarget(null);
    setOpenedFromSearch(false);
    pushUrl(buildWorkspaceUrl(selectedWorkspaceId));
  }

  function handleSearchStateChange(nextState: SearchUrlState) {
    setSearchState(nextState);
    if (activeView === "search") {
      replaceUrl(buildSearchUrl(selectedWorkspaceId, nextState));
    }
  }

  function handleOpenSearchResult(item: SearchResultItem) {
    void openMeeting(item.meeting_id, {
      workspaceId: selectedWorkspaceId,
      deepLink: {
        segmentId: item.primary_segment_id,
        seekMs: item.start_ms,
      },
      fromSearch: true,
      updateHistory: "push",
    });
  }

  function handleBackFromMeeting() {
    setSelectedMeeting(null);
    setSelectedTranscript(null);
    setSelectedIntelligence(null);
    setSelectedReviewHistory([]);
    setDeepLinkTarget(null);
    if (openedFromSearch) {
      setOpenedFromSearch(false);
      setActiveView("search");
      pushUrl(buildSearchUrl(selectedWorkspaceId, searchState));
      return;
    }
    setActiveView("meetings");
    pushUrl(buildMeetingsUrl(selectedWorkspaceId));
  }

  async function handleRefreshSelectedMeeting() {
    if (!selectedMeeting) return;
    const [detail, jobList, transcript, intelligence, history] = await Promise.all([
      getMeeting(selectedMeeting.id),
      listMeetingJobs(selectedMeeting.id),
      getMeetingTranscript(selectedMeeting.id),
      getMeetingIntelligence(selectedMeeting.id),
      listReviewHistory(selectedMeeting.id),
    ]);
    setSelectedMeeting(detail);
    setSelectedMeetingJobs(jobList);
    setSelectedTranscript(transcript);
    setSelectedIntelligence(intelligence);
    setSelectedReviewHistory(history);
    if (selectedWorkspaceId) {
      const list = await listMeetings(selectedWorkspaceId);
      setMeetings(list.items);
    }
  }

  async function handleMeetingDeleted() {
    setSelectedMeeting(null);
    setSelectedMeetingJobs([]);
    setSelectedTranscript(null);
    setSelectedIntelligence(null);
    setSelectedReviewHistory([]);
    setDeepLinkTarget(null);
    setOpenedFromSearch(false);
    setLastSearchResponse(null);
    setActiveView("meetings");
    pushUrl(buildMeetingsUrl(selectedWorkspaceId));
    if (selectedWorkspaceId) {
      await loadWorkspaceData(selectedWorkspaceId);
    }
  }

  if (bootstrapping) {
    return (
      <div className="auth-shell">
        <main className="auth-main">
          <p className="loading-caption">Opening MeetMind workspace...</p>
        </main>
      </div>
    );
  }

  if (!user) {
    return (
      <AuthView
        health={health}
        healthLoading={healthLoading}
        onRefreshHealth={() => void refreshHealth()}
        onAuthenticated={(session) => void handleAuthenticated(session)}
      />
    );
  }

  return (
    <div className="app-shell">
      <header className="app-header">
        <div className="app-header__inner app-header__inner--wide">
          <div className="header-left">
            <div className="brand">
              <span className="brand__mark" aria-hidden="true">
                <Feather size={16} strokeWidth={1.75} />
              </span>
              <span className="brand__name">MeetMind</span>
            </div>

            {workspaces.length > 0 && (
              <label className="workspace-switcher">
                <span className="sr-only">Active workspace</span>
                <FolderKanban size={14} aria-hidden="true" />
                <select
                  value={selectedWorkspaceId ?? ""}
                  onChange={(e) => void handleSelectWorkspace(e.target.value)}
                >
                  {workspaces.map((ws) => (
                    <option key={ws.id} value={ws.id}>
                      {ws.name}
                    </option>
                  ))}
                </select>
              </label>
            )}
          </div>

          <div className="header-right">
            <span className="user-label">{user.display_name}</span>
            <button
              type="button"
              className="btn btn--dark btn--sm"
              onClick={() => void handleLogout()}
            >
              <LogOut size={14} aria-hidden="true" />
              Sign out
            </button>
          </div>
        </div>
      </header>

      <div className="workspace-layout">
        <nav className="side-nav" aria-label="Workspace navigation">
          <button
            type="button"
            className={`side-nav__item ${
              activeView === "meetings" || (activeView === "meeting-detail" && !openedFromSearch)
                ? "side-nav__item--active"
                : ""
            }`}
            onClick={handleNavigateMeetings}
          >
            <Mic size={15} aria-hidden="true" />
            Meetings
          </button>
          <button
            type="button"
            className={`side-nav__item ${
              activeView === "search" || (activeView === "meeting-detail" && openedFromSearch)
                ? "side-nav__item--active"
                : ""
            }`}
            onClick={handleNavigateSearch}
          >
            <Search size={15} aria-hidden="true" />
            Search
          </button>
          <button
            type="button"
            className={`side-nav__item ${activeView === "workspace" ? "side-nav__item--active" : ""}`}
            onClick={handleNavigateWorkspace}
          >
            <Settings size={15} aria-hidden="true" />
            Workspace
          </button>
        </nav>

        <main className="workspace-main">
          {appError && (
            <p className="banner-error" role="alert">
              {appError}
            </p>
          )}

          {activeWorkspace && activeView === "meetings" && (
            <MeetingsListView
              workspace={activeWorkspace}
              meetings={meetings}
              loading={meetingsLoading}
              onOpenMeeting={(id) =>
                void openMeeting(id, {
                  workspaceId: activeWorkspace.id,
                  fromSearch: false,
                  updateHistory: "push",
                })
              }
              onMeetingCreated={(meeting) => {
                setMeetings((prev) => [meeting, ...prev]);
                void openMeeting(meeting.id, {
                  workspaceId: activeWorkspace.id,
                  fromSearch: false,
                  updateHistory: "push",
                });
              }}
            />
          )}

          {activeWorkspace && activeView === "search" && (
            <SearchView
              key={activeWorkspace.id}
              workspaceId={activeWorkspace.id}
              workspaceName={activeWorkspace.name}
              meetings={meetings}
              initialState={searchState}
              lastResponse={lastSearchResponse}
              onStateChange={handleSearchStateChange}
              onResponseChange={setLastSearchResponse}
              onOpenResult={handleOpenSearchResult}
            />
          )}

          {activeWorkspace && activeView === "meeting-detail" && selectedMeeting && (
            <MeetingDetailView
              meeting={selectedMeeting}
              jobs={selectedMeetingJobs}
              transcript={selectedTranscript}
              intelligence={selectedIntelligence}
              reviewHistory={selectedReviewHistory}
              role={activeWorkspace.role}
              initialSeekMs={deepLinkTarget?.seekMs ?? null}
              highlightSegmentId={deepLinkTarget?.segmentId ?? null}
              backLabel={openedFromSearch ? "Back to search" : "All meetings"}
              onBack={handleBackFromMeeting}
              onRefresh={handleRefreshSelectedMeeting}
              onDeleted={() => void handleMeetingDeleted()}
            />
          )}

          {activeWorkspace && activeView === "workspace" && (
            <WorkspacePanel
              key={activeWorkspace.id}
              workspace={activeWorkspace}
              members={members}
              currentUserId={user.id}
              onWorkspaceCreated={(ws) => {
                setWorkspaces((prev) => [...prev, ws]);
                void handleSelectWorkspace(ws.id);
              }}
              onWorkspaceUpdated={(updated) => {
                setWorkspaces((prev) => prev.map((ws) => (ws.id === updated.id ? updated : ws)));
              }}
              onMembersChanged={async () => {
                const updated = await listMembers(activeWorkspace.id);
                setMembers(updated);
              }}
            />
          )}
        </main>
      </div>

      <footer className="app-footer app-footer--wide">
        <span>MeetMind · Phase 3B Historical Meeting Search</span>
        <span>Local-first · Human review required</span>
      </footer>
    </div>
  );
}

export default App;

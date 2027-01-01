import { useCallback, useEffect, useState } from "react";
import { Feather, FolderKanban, LogOut, Mic, Settings } from "lucide-react";

import { AuthView } from "./components/AuthView";
import { MeetingDetailView } from "./components/MeetingDetailView";
import { MeetingsListView } from "./components/MeetingsListView";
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
import type {
  AuthSession,
  IntelligencePayload,
  MeetingDetail,
  Meeting,
  Member,
  ProcessingJob,
  ReviewRecord,
  Transcript,
  User,
  Workspace,
} from "./types/domain";
import "./App.css";

type ActiveView = "meetings" | "meeting-detail" | "workspace";

export function App() {
  const [healthLoading, setHealthLoading] = useState(true);
  const [health, setHealth] = useState<SystemHealthResult | null>(null);

  const [bootstrapping, setBootstrapping] = useState(true);
  const [user, setUser] = useState<User | null>(null);
  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [selectedWorkspaceId, setSelectedWorkspaceId] = useState<string | null>(null);
  const [meetings, setMeetings] = useState<Meeting[]>([]);
  const [meetingsLoading, setMeetingsLoading] = useState(false);

  const [activeView, setActiveView] = useState<ActiveView>("meetings");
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

  const loadAuthenticatedState = useCallback(async () => {
    try {
      const wsList = await listWorkspaces();
      setWorkspaces(wsList);
      const nextId = wsList[0]?.id ?? null;
      setSelectedWorkspaceId(nextId);
      if (nextId) {
        await loadWorkspaceData(nextId);
      }
    } catch (err) {
      setAppError(err instanceof ApiError ? err.message : "Failed to load workspaces.");
    }
  }, [loadWorkspaceData]);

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

  const activeWorkspace = workspaces.find((ws) => ws.id === selectedWorkspaceId) ?? null;

  async function handleAuthenticated(session: AuthSession) {
    setUser(session.user);
    setActiveView("meetings");
    setSelectedMeeting(null);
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
      setActiveView("meetings");
    }
  }

  async function handleSelectWorkspace(workspaceId: string) {
    setSelectedWorkspaceId(workspaceId);
    setSelectedMeeting(null);
    setSelectedMeetingJobs([]);
    setSelectedTranscript(null);
    setSelectedIntelligence(null);
    setSelectedReviewHistory([]);
    setActiveView("meetings");
    await loadWorkspaceData(workspaceId);
  }

  async function handleOpenMeeting(meetingId: string) {
    setAppError(null);
    try {
      const [detail, jobList, transcript, intelligence, history] = await Promise.all([
        getMeeting(meetingId),
        listMeetingJobs(meetingId),
        getMeetingTranscript(meetingId),
        getMeetingIntelligence(meetingId),
        listReviewHistory(meetingId),
      ]);
      setSelectedMeeting(detail);
      setSelectedMeetingJobs(jobList);
      setSelectedTranscript(transcript);
      setSelectedIntelligence(intelligence);
      setSelectedReviewHistory(history);
      setActiveView("meeting-detail");
    } catch (err) {
      setAppError(err instanceof ApiError ? err.message : "Failed to load meeting.");
    }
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
    setActiveView("meetings");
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
            <button type="button" className="btn btn--dark btn--sm" onClick={() => void handleLogout()}>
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
              activeView === "meetings" || activeView === "meeting-detail"
                ? "side-nav__item--active"
                : ""
            }`}
            onClick={() => {
              setActiveView("meetings");
              setSelectedMeeting(null);
            }}
          >
            <Mic size={15} aria-hidden="true" />
            Meetings
          </button>
          <button
            type="button"
            className={`side-nav__item ${activeView === "workspace" ? "side-nav__item--active" : ""}`}
            onClick={() => setActiveView("workspace")}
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
              onOpenMeeting={(id) => void handleOpenMeeting(id)}
              onMeetingCreated={(meeting) => {
                setMeetings((prev) => [meeting, ...prev]);
                void handleOpenMeeting(meeting.id);
              }}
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
              onBack={() => {
                setActiveView("meetings");
                setSelectedMeeting(null);
                setSelectedTranscript(null);
                setSelectedIntelligence(null);
                setSelectedReviewHistory([]);
              }}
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
        <span>MeetMind · Phase 3A AI Meeting Intelligence</span>
        <span>Local-first · Human review required</span>
      </footer>
    </div>
  );
}

export default App;

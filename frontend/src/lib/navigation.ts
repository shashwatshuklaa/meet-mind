import { MAX_SEARCH_OFFSET, type SearchMode } from "../types/domain";

export type AppViewName = "meetings" | "meeting-detail" | "workspace" | "search";

export interface DeepLinkTarget {
  segmentId: string | null;
  seekMs: number | null;
}

export interface SearchUrlState {
  query: string;
  mode: SearchMode;
  meetingId: string;
  speakerId: string;
  dateFrom: string;
  dateTo: string;
  offset: number;
}

export interface ParsedAppUrl {
  view: AppViewName;
  workspaceId: string | null;
  meetingId: string | null;
  deepLink: DeepLinkTarget | null;
  search: SearchUrlState;
}

export const SEARCH_PAGE_SIZE = 10;

const SAFE_DATE_RE = /^\d{4}-\d{2}-\d{2}$/;

function parseNonNegativeInt(raw: string | null): number | null {
  if (raw === null || !/^\d+$/.test(raw.trim())) {
    return null;
  }
  const value = Number.parseInt(raw.trim(), 10);
  if (!Number.isSafeInteger(value) || value < 0) {
    return null;
  }
  return value;
}

function cleanParam(raw: string | null): string {
  return raw ? raw.trim() : "";
}

export function parseAppUrl(searchString: string): ParsedAppUrl {
  const params = new URLSearchParams(searchString);
  const rawView = params.get("view");
  const workspaceId = cleanParam(params.get("ws")) || null;
  const meetingParam = cleanParam(params.get("meeting")) || null;
  const segmentParam = cleanParam(params.get("segment")) || null;
  const seekParam = parseNonNegativeInt(params.get("t"));

  const rawMode = params.get("mode");
  const mode: SearchMode = rawMode === "fts" ? "fts" : "hybrid";
  const rawDateFrom = cleanParam(params.get("from"));
  const rawDateTo = cleanParam(params.get("to"));
  const rawOffset = parseNonNegativeInt(params.get("offset")) ?? 0;
  const alignedOffset = Math.min(
    Math.floor(rawOffset / SEARCH_PAGE_SIZE) * SEARCH_PAGE_SIZE,
    Math.floor(MAX_SEARCH_OFFSET / SEARCH_PAGE_SIZE) * SEARCH_PAGE_SIZE,
  );

  const search: SearchUrlState = {
    query: cleanParam(params.get("q")),
    mode,
    meetingId: rawView === "search" ? (meetingParam ?? "") : "",
    speakerId: rawView === "search" ? cleanParam(params.get("speaker")) : "",
    dateFrom: SAFE_DATE_RE.test(rawDateFrom) ? rawDateFrom : "",
    dateTo: SAFE_DATE_RE.test(rawDateTo) ? rawDateTo : "",
    offset: alignedOffset,
  };

  if (rawView === "meeting" && meetingParam) {
    return {
      view: "meeting-detail",
      workspaceId,
      meetingId: meetingParam,
      deepLink:
        segmentParam !== null || seekParam !== null
          ? { segmentId: segmentParam, seekMs: seekParam }
          : null,
      search,
    };
  }
  if (rawView === "search") {
    return {
      view: "search",
      workspaceId,
      meetingId: null,
      deepLink: null,
      search,
    };
  }
  if (rawView === "workspace") {
    return {
      view: "workspace",
      workspaceId,
      meetingId: null,
      deepLink: null,
      search,
    };
  }

  return {
    view: "meetings",
    workspaceId,
    meetingId: null,
    deepLink: null,
    search,
  };
}

export function buildMeetingsUrl(workspaceId: string | null): string {
  const params = new URLSearchParams();
  if (workspaceId) {
    params.set("ws", workspaceId);
  }
  const qs = params.toString();
  return qs ? `?${qs}` : window.location.pathname;
}

export function buildWorkspaceUrl(workspaceId: string | null): string {
  const params = new URLSearchParams();
  params.set("view", "workspace");
  if (workspaceId) {
    params.set("ws", workspaceId);
  }
  return `?${params.toString()}`;
}

export function buildSearchUrl(workspaceId: string | null, state: SearchUrlState): string {
  const params = new URLSearchParams();
  params.set("view", "search");
  if (workspaceId) {
    params.set("ws", workspaceId);
  }
  if (state.query.trim()) {
    params.set("q", state.query.trim());
  }
  if (state.mode === "fts") {
    params.set("mode", "fts");
  }
  if (state.meetingId) {
    params.set("meeting", state.meetingId);
  }
  if (state.speakerId) {
    params.set("speaker", state.speakerId);
  }
  if (state.dateFrom) {
    params.set("from", state.dateFrom);
  }
  if (state.dateTo) {
    params.set("to", state.dateTo);
  }
  if (state.offset > 0) {
    params.set("offset", String(state.offset));
  }
  return `?${params.toString()}`;
}

export function buildMeetingUrl(
  meetingId: string,
  workspaceId: string | null,
  deepLink?: DeepLinkTarget | null,
): string {
  const params = new URLSearchParams();
  params.set("view", "meeting");
  params.set("meeting", meetingId);
  if (workspaceId) {
    params.set("ws", workspaceId);
  }
  if (deepLink?.segmentId) {
    params.set("segment", deepLink.segmentId);
  }
  if (deepLink?.seekMs !== null && deepLink?.seekMs !== undefined && deepLink.seekMs >= 0) {
    params.set("t", String(Math.floor(deepLink.seekMs)));
  }
  return `?${params.toString()}`;
}

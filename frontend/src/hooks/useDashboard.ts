import { useQuery } from "@tanstack/react-query";
import type { TimelineEvent } from "@/components/activity/timeline/types";
import { apiRequest } from "@/lib/api";
import { ACTIVITY_TIMELINE_QUERY_KEY } from "@/lib/activityKeys";
import { todayParam } from "@/lib/releaseWeek";

/**
 * One query per dashboard panel.
 *
 * There is no aggregate `/api/dashboard` read: a single fan-in payload makes
 * one broken source blank the whole page, and an unavailable panel then looks
 * exactly like an empty one. Each hook below backs exactly one panel, so a
 * failure is scoped to that panel and retried there
 * (docs/architecture/dashboard-spec.md §5).
 */

interface DashboardUpcoming {
  ComicName: string;
  IssueNumber: string;
  IssueDate: string;
  Publisher: string;
  ComicID: string;
  Status: string;
}

export interface DashboardLibraryStats {
  total_series: number;
  total_issues: number;
  total_expected: number;
  completion_pct: number;
}

interface DashboardLibraryResponse {
  stats: DashboardLibraryStats;
}

/** Narrative preview — same field contract as the Activity Center timeline. */
export interface DashboardActivityResponse {
  events: TimelineEvent[];
  days: number;
}

interface DashboardUpcomingResponse {
  releases: DashboardUpcoming[];
}

export interface DashboardScanTargets {
  comic: boolean;
  manga: boolean;
}

const PANEL_STALE_TIME = 2 * 60 * 1000;

/** KPI strip: series, issues held, and completion. */
export function useDashboardLibrary() {
  return useQuery<DashboardLibraryResponse>({
    queryKey: ["dashboard", "library"],
    queryFn: () =>
      apiRequest<DashboardLibraryResponse>("GET", "/api/dashboard/library"),
    staleTime: PANEL_STALE_TIME,
  });
}

/**
 * Recent activity preview from the narrative stream
 * (docs/architecture/dashboard-spec.md §3.4).
 *
 * Keyed under the timeline vocabulary so an `activity` SSE event stales this
 * panel with the Activity Center rather than leaving a snatched-shaped ghost
 * until the next poll.
 */
export function useDashboardActivity() {
  return useQuery<DashboardActivityResponse>({
    queryKey: [...ACTIVITY_TIMELINE_QUERY_KEY, "dashboard-preview"],
    queryFn: () =>
      apiRequest<DashboardActivityResponse>("GET", "/api/dashboard/activity"),
    staleTime: PANEL_STALE_TIME,
  });
}

/** This week's releases for series already in the library. */
export function useDashboardUpcoming() {
  return useQuery<DashboardUpcomingResponse>({
    queryKey: ["dashboard", "upcoming"],
    queryFn: () =>
      apiRequest<DashboardUpcomingResponse>(
        "GET",
        `/api/dashboard/upcoming?${todayParam()}`,
      ),
    staleTime: PANEL_STALE_TIME,
  });
}

/** Which libraries the header's scan action can start. */
export function useDashboardScanTargets() {
  return useQuery<DashboardScanTargets>({
    queryKey: ["dashboard", "scan-targets"],
    queryFn: () =>
      apiRequest<DashboardScanTargets>("GET", "/api/dashboard/scan-targets"),
    staleTime: PANEL_STALE_TIME,
  });
}

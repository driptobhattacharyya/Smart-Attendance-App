/**
 * Everything the console knows about the attendance part of the API: endpoint paths, response
 * shapes and the react-query hooks built on them. Matches backend/app/api/v1/{reports,requests}.py.
 *
 * `/requests` has a generated schema (RequestOut). The `/reports/*` endpoints declare no
 * response_model, so their shapes are hand-written below from backend/app/attendance/reports.py;
 * keep them in step with that file. Paged endpoints (`next_cursor`) are followed to the end.
 */
import { useQuery } from "@tanstack/react-query";
import { api, download } from "./client";
import type { components } from "./schema";

export const PATHS = {
  dashboard: "/reports/dashboard",
  presence: "/reports/presence",
  timesheet: "/reports/timesheet",
  timesheetExport: "/reports/export.csv",
  requests: "/requests",
  requestDecision: (id: string) => `/requests/${id}/decision`,
  session: (id: string) => `/reports/sessions/${id}`,
  day: (userId: string, day: string) => `/reports/people/${userId}/days/${day}`,
} as const;

/* ------------------------------------------------------------------- shapes */

export type PresenceStatus =
  | "present"
  | "remote"
  | "away"
  | "stale"
  | "outside"
  | "not_checked_in"
  | "on_leave";

export interface PresenceRow {
  user_id: string;
  name: string;
  employee_code: string;
  office_id: string | null;
  department_id: string | null;
  face_enrolled: boolean;
  today_minutes: number;
  checked_in: boolean;
  session_id: string | null;
  mode: "office" | "remote" | null;
  since: string | null;
  last_seen_at: string | null;
  best_rssi: number | null;
  /** near | no_signal | weak_signal | desk_locked | ... (free text from the backend). */
  reason: string | null;
  status: PresenceStatus;
}

export interface Dashboard {
  date: string;
  headcount: Record<PresenceStatus | "total", number>;
  daily: { date: string; worked_minutes: number; away_minutes: number; people: number }[];
  late_today: { user_id: string; name: string; first_in: string; late_minutes: number }[];
  /** null when the caller may not approve requests. */
  pending_requests: number | null;
  /** Each is null when it does not apply (module off, or not an org-wide viewer). */
  setup: {
    employees_without_face: number | null;
    employees_without_desk_device: number | null;
    unpaired_desk_apps: number | null;
  };
}

export interface TimesheetCell {
  /** null: no data (future day); also "weekend" / "holiday" on non-working days. */
  status: string | null;
  worked_minutes: number;
  first_in: string | null;
  last_out: string | null;
  late_minutes: number;
  flags: string[];
}

export interface TimesheetRow {
  user_id: string;
  name: string;
  employee_code: string;
  cells: Record<string, TimesheetCell>; // keyed by YYYY-MM-DD
  totals: { worked_minutes: number; present: number; half_day: number; absent: number; on_leave: number; late: number };
}

export interface Timesheet {
  start: string;
  end: string;
  days: string[];
  rows: TimesheetRow[];
}

export type SessionState = "present" | "away" | "outside";

export interface SessionSummary {
  id: string;
  mode: string;
  started_at: string;
  ended_at: string | null;
  closed_by: string | null;
  close_reason: string | null;
  worked_minutes: number;
  away_minutes: number;
  open: boolean;
}

/** `calculated` is the only part of the day detail the console reads. */
export interface DayDetail {
  day: string;
  calculated: { worked_minutes: number; away_minutes: number; status: string; sessions: SessionSummary[] };
}

export interface PresenceSample {
  at: string;
  state: SessionState;
  reason: string | null;
  distance_m: number | null;
  best_rssi: number | null;
  accuracy_m: number | null;
  mock_location: boolean;
}

export type AttendanceEvent = components["schemas"]["EventOut"];

export interface SessionDetail {
  user: { id: string; name: string; employee_code: string };
  session_id: string;
  day: string;
  events: AttendanceEvent[];
  samples: PresenceSample[];
}

export type AttendanceRequest = components["schemas"]["RequestOut"];

/* -------------------------------------------------------------------- hooks */

/** Follows `next_cursor` until the server has no more pages. */
async function allPages<P extends { next_cursor?: string | null }>(
  path: string,
  query: Record<string, string>,
): Promise<P[]> {
  const pages: P[] = [];
  let cursor: string | null | undefined;
  do {
    const page = await api<P>(path, { query: { ...query, limit: 200, cursor } });
    pages.push(page);
    cursor = page.next_cursor;
  } while (cursor);
  return pages;
}

export function useDashboard(enabled = true) {
  return useQuery({
    queryKey: ["dashboard"],
    enabled,
    queryFn: () => api<Dashboard>(PATHS.dashboard),
    refetchInterval: 60_000,
    retry: false,
  });
}

export function usePresence(officeId: string) {
  return useQuery({
    queryKey: ["presence", officeId],
    // "" = all offices: the client drops empty query values, so the param is omitted.
    queryFn: () => api<PresenceRow[]>(PATHS.presence, { query: { office_id: officeId } }),
    refetchInterval: 30_000,
    refetchIntervalInBackground: false, // pauses while the tab is hidden
    staleTime: 10_000,
  });
}

export function useTimesheet(start: string, end: string, enabled = true) {
  return useQuery({
    queryKey: ["timesheets", start, end],
    enabled,
    queryFn: async (): Promise<Timesheet> => {
      const pages = await allPages<Timesheet & { next_cursor: string | null }>(PATHS.timesheet, { start, end });
      return { ...pages[0], rows: pages.flatMap((p) => p.rows) };
    },
  });
}

export function exportTimesheets(start: string, end: string) {
  return download(PATHS.timesheetExport, `attendance_${start}_${end}.csv`, { start, end });
}

/** Only call when the user may approve requests; a 404 simply hides the nav badge. */
export function useRequests(enabled = true) {
  return useQuery({
    queryKey: ["requests"],
    enabled,
    retry: false,
    queryFn: async () =>
      (await allPages<components["schemas"]["Page_RequestOut_"]>(PATHS.requests, {})).flatMap((p) => p.items),
  });
}

export function decideRequest(id: string, action: "approve" | "reject", comment: string) {
  return api(PATHS.requestDecision(id), { method: "POST", body: { action, comment: comment || null } });
}

export function useSessionDetail(id: string) {
  return useQuery({
    queryKey: ["session", id],
    queryFn: () => api<SessionDetail>(PATHS.session(id)),
  });
}

export function useDayDetail(userId: string, day: string) {
  return useQuery({
    queryKey: ["day", userId, day],
    queryFn: () => api<DayDetail>(PATHS.day(userId, day)),
  });
}

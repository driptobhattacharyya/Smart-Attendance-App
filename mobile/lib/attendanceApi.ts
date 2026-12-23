// Attendance endpoints (API v1, docs/api-v1.md; backend/app/attendance/schemas.py).
//   GET  /attendance/status      -> AttendanceStatus
//   POST /attendance/check-in    -> {session, today}     body: CheckInBody
//   POST /attendance/heartbeat   -> HeartbeatResponse    body: HeartbeatBody
//   POST /attendance/check-out   -> {session, today}     body: CheckOutBody
//   GET  /attendance/integrity-nonce -> {nonce}          (nonce for Play Integrity; optional)
//   GET  /attendance/me?start=&end= -> AttendanceReport
//   POST /requests {kind, ...}   -> request;  GET /requests/me -> request[]
// Check-in, check-out and heartbeat send an Idempotency-Key (phones retry).
import { apiFetch } from "./api";
import { errorMessage, isApiError } from "./errors";
import { BeaconReading } from "./beacons";
import { TrustPayload } from "./trust";

export const ATTENDANCE_ENDPOINTS = {
  STATUS: "/attendance/status",
  CHECK_IN: "/attendance/check-in",
  HEARTBEAT: "/attendance/heartbeat",
  CHECK_OUT: "/attendance/check-out",
  INTEGRITY_NONCE: "/attendance/integrity-nonce",
  MY_ATTENDANCE: "/attendance/me",
  SUBMIT_REQUEST: "/requests",
  MY_REQUESTS: "/requests/me",
} as const;

export type PresenceState = "present" | "away" | "outside";

/** Backend SessionOut. */
export type SessionOut = {
  id: string;
  /** "office" (a check-in with mode "onsite") or "remote" (work from home). */
  mode: "office" | "remote" | string;
  started_at: string;
  ended_at: string | null;
  /** True while the server has the session open. */
  open: boolean;
  state?: PresenceState | null;
  reason?: string | null;
  last_seen_at?: string | null;
  worked_minutes: number;
  away_minutes: number;
};

/**
 * The app reports presence (heartbeats, background tracking) for a session the server has open.
 * Contract v2 also had sessions made from approved requests (`source: "request"`), which must not
 * be heart-beaten; in API v1 only the app's own check-in opens a session (corrections and approved
 * requests add closed intervals), so the open flag is the whole test.
 */
export const isTrackedSession = (session: SessionOut | null | undefined): session is SessionOut =>
  session?.open === true;

export type AttendanceStatus = {
  session: SessionOut | null;
  today_minutes: number;
  presence?: PresenceState | null;
  face_verified_until?: string | null;
  heartbeat_interval_seconds?: number;
};

export type HeartbeatResponse = {
  state: PresenceState;
  checked_in: boolean;
  /** Why the state is what it is, e.g. "mock_location" or "rooted_device" when the session was closed. */
  reason?: string;
  session: SessionOut | null;
  next_heartbeat_seconds: number;
};

export type CheckInMode = "onsite" | "remote";

export type CheckInBody = TrustPayload & {
  /** "remote" is work from home (module `wfh`): the server skips geofence and proximity, keeps face. */
  mode: CheckInMode;
  beacons: BeaconReading[];
};
export type HeartbeatBody = TrustPayload & { beacons: BeaconReading[] };
export type CheckOutBody = Partial<TrustPayload>;

export function buildCheckInBody(input: {
  trust: TrustPayload;
  beacons: BeaconReading[];
  mode?: CheckInMode;
}): CheckInBody {
  return { mode: input.mode ?? "onsite", ...input.trust, beacons: input.mode === "remote" ? [] : input.beacons };
}

export const buildHeartbeatBody = (input: { trust: TrustPayload; beacons: BeaconReading[] }): HeartbeatBody => ({
  ...input.trust,
  beacons: input.beacons,
});

export const buildCheckOutBody = (trust?: TrustPayload | null): CheckOutBody => (trust ? { ...trust } : {});

export const fetchStatus = () => apiFetch<AttendanceStatus>(ATTENDANCE_ENDPOINTS.STATUS);

export const checkIn = (body: CheckInBody, idempotencyKey: string) =>
  apiFetch<{ session?: SessionOut }>(ATTENDANCE_ENDPOINTS.CHECK_IN, { json: body, idempotencyKey });

export const sendHeartbeat = (body: HeartbeatBody, idempotencyKey: string) =>
  apiFetch<HeartbeatResponse>(ATTENDANCE_ENDPOINTS.HEARTBEAT, { json: body, idempotencyKey });

export const checkOut = (body: CheckOutBody, idempotencyKey: string) =>
  apiFetch<{ session?: SessionOut }>(ATTENDANCE_ENDPOINTS.CHECK_OUT, { json: body, idempotencyKey });

/** Check-in refusal codes (POST /attendance/check-in, docs/api-v1.md) and what the person can do. */
const CHECK_IN_MSG: Record<string, string> = {
  mock_location:
    "Your phone reported a mock (fake) location. Turn off any mock location app or developer option, then try again.",
  location_stale:
    "Your location fix was too old. Wait a moment for a fresh one (near a window or outdoors helps), then try again.",
  location_inaccurate:
    "Your location is not accurate enough. Turn on precise location and move near a window or outdoors, then try again.",
  location_required: "Attendify needs your location to check you in at the office. Turn on location, then try again.",
  rooted_device: "Your company does not allow check-in from a rooted or modified phone.",
  integrity_required:
    "Attendify could not prove that this is the genuine app on a trusted phone. Update Google Play services, then try again.",
  integrity_failed:
    "The device integrity check failed. Make sure Attendify is installed from Google Play, then try again.",
  integrity_unavailable: "The device check is unavailable right now. Try again in a few minutes.",
  face_required: "Your face check has expired. Scan your face again to check in.",
  no_office: "You are not assigned to an active office. Ask your admin.",
  module_disabled: "Working from home is not enabled for your company.",
  wfh_not_allowed: "Working from home is not approved for you today. Send a work-from-home request first.",
  already_checked_in: "You are already checked in.",
};

/** Codes where trying again at once cannot help (the face screen is the retry for face_required). */
const CHECK_IN_NO_RETRY = new Set([
  "rooted_device",
  "face_required",
  "no_office",
  "module_disabled",
  "wfh_not_allowed",
  "no_desk_device",
  "already_checked_in",
  "consent_required",
]);

/**
 * What to tell the person when a check-in is refused. outside_geofence, no_desk_device and the
 * desk codes keep the server's message, which already names the distance or the desk problem.
 */
export function describeCheckInFailure(error: unknown): { code: string; message: string; retry: boolean } {
  const code = isApiError(error) ? error.code : "error";
  return { code, message: CHECK_IN_MSG[code] ?? errorMessage(error), retry: !CHECK_IN_NO_RETRY.has(code) };
}

/** Server nonce used as the Play Integrity request hash. Null when the server has none. */
export async function fetchIntegrityNonce(): Promise<string | null> {
  try {
    const data = await apiFetch<{ nonce?: string }>(ATTENDANCE_ENDPOINTS.INTEGRITY_NONCE);
    return data?.nonce ?? null;
  } catch {
    return null;
  }
}

/** One entry of DayOut.sessions. */
export type DaySession = {
  id: string;
  mode: "office" | "remote" | string;
  started_at: string;
  ended_at: string | null;
  closed_by: string | null;
  close_reason: string | null;
  worked_minutes: number;
  away_minutes: number;
  open: boolean;
};

/** Backend DayOut (the fields the app reads). `day` is a date in the office's time zone. */
export type DayOut = {
  day: string;
  status: string;
  worked_minutes: number;
  away_minutes: number;
  sessions: DaySession[];
};

/** Backend MeOut. */
export type AttendanceReport = {
  start: string;
  end: string;
  days: DayOut[];
  totals: Record<string, number>;
};

export type AttendanceRecord = {
  date: string;
  /** Worked minutes. */
  total_time: number;
  entry_times: string[];
  /** null while still checked in. */
  exit_times: (string | null)[];
};

/** The days with worked time, as the dashboard lists them. */
export const attendanceRecords = (report: AttendanceReport): AttendanceRecord[] =>
  report.days
    .filter((day) => day.worked_minutes > 0)
    .map((day) => ({
      date: day.day,
      total_time: day.worked_minutes,
      entry_times: day.sessions.map((s) => s.started_at),
      exit_times: day.sessions.map((s) => s.ended_at),
    }));

export const fetchMyAttendance = (range?: { start: string; end: string }) =>
  apiFetch<AttendanceReport>(
    range
      ? `${ATTENDANCE_ENDPOINTS.MY_ATTENDANCE}?start=${range.start}&end=${range.end}`
      : ATTENDANCE_ENDPOINTS.MY_ATTENDANCE
  );

/** Request kinds in architecture section 7. `leave` and `wfh` need their modules. */
export type RequestKind = "correction" | "leave" | "wfh";

export type RequestBody = {
  kind: RequestKind;
  reason: string;
  start_date: string;
  end_date: string;
  entry_time?: string;
  exit_time?: string;
};

export const submitRequest = (body: RequestBody) =>
  apiFetch(ATTENDANCE_ENDPOINTS.SUBMIT_REQUEST, { json: body });

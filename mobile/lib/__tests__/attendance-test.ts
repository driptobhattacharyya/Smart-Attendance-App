jest.mock("../api", () => ({ apiFetch: jest.fn() }));

import {
  AttendanceReport,
  attendanceRecords,
  describeCheckInFailure,
  isTrackedSession,
  SessionOut,
} from "../attendanceApi";
import { ApiError, networkError } from "../errors";

// A session exactly as GET /attendance/status returns it (backend SessionOut).
const serverSession = {
  id: "0b7f6a52-3c1e-4f0e-9a51-1d2e3f4a5b6c",
  mode: "office",
  started_at: "2026-12-15T09:00:00Z",
  ended_at: null,
  open: true,
  state: "present",
  reason: "check_in",
  last_seen_at: "2026-12-15T09:00:00Z",
  worked_minutes: 0,
  away_minutes: 0,
} as unknown as SessionOut;

describe("isTrackedSession", () => {
  it("tracks an open session as the server sends it (no source field)", () => {
    expect(isTrackedSession(serverSession)).toBe(true);
    expect(isTrackedSession({ ...serverSession, mode: "remote" } as SessionOut)).toBe(true);
  });

  it("does not track a closed session or no session", () => {
    expect(isTrackedSession({ ...serverSession, open: false, ended_at: "2026-12-15T17:00:00Z" })).toBe(false);
    expect(isTrackedSession(null)).toBe(false);
    expect(isTrackedSession(undefined)).toBe(false);
  });
});

// GET /attendance/me as the server sends it (backend MeOut / DayOut, sessions from engine.SessionInfo).
const day = (d: string, worked: number, sessions: object[] = []) => ({
  day: d,
  status: worked ? "present" : "absent",
  first_in: null,
  last_out: null,
  worked_minutes: worked,
  away_minutes: 0,
  break_minutes: 0,
  late_minutes: 0,
  early_leave_minutes: 0,
  overtime_minutes: 0,
  flags: [],
  sessions,
});
const meOut = {
  start: "2026-12-14",
  end: "2026-12-15",
  days: [
    day("2026-12-14", 0),
    day("2026-12-15", 95, [
      {
        id: "s1",
        mode: "office",
        started_at: "2026-12-15T09:00:00Z",
        ended_at: "2026-12-15T10:35:00Z",
        closed_by: "user",
        close_reason: null,
        worked_minutes: 95,
        away_minutes: 0,
        open: false,
      },
      {
        id: "s2",
        mode: "office",
        started_at: "2026-12-15T11:00:00Z",
        ended_at: null,
        closed_by: null,
        close_reason: null,
        worked_minutes: 0,
        away_minutes: 0,
        open: true,
      },
    ]),
  ],
  totals: { worked_minutes: 95 },
} as unknown as AttendanceReport;

describe("attendanceRecords", () => {
  it("lists the days with worked time from day and worked_minutes", () => {
    expect(attendanceRecords(meOut)).toEqual([
      {
        date: "2026-12-15",
        total_time: 95,
        entry_times: ["2026-12-15T09:00:00Z", "2026-12-15T11:00:00Z"],
        exit_times: ["2026-12-15T10:35:00Z", null],
      },
    ]);
  });
});

describe("describeCheckInFailure", () => {
  // Every refusal POST /attendance/check-in can return (service._check_in, trust.check_device).
  const retryable = [
    "mock_location",
    "location_stale",
    "location_inaccurate",
    "location_required",
    "integrity_required",
    "integrity_failed",
    "integrity_unavailable",
    "outside_geofence",
    "desk_not_near",
    "desk_locked",
    "desk_idle",
    "desk_offline",
  ];
  const final = [
    "rooted_device",
    "face_required",
    "no_office",
    "module_disabled",
    "wfh_not_allowed",
    "no_desk_device",
    "already_checked_in",
  ];

  it.each(retryable)("offers a retry for %s", (code) => {
    const failure = describeCheckInFailure(new ApiError("server text", 403, code));
    expect(failure).toMatchObject({ code, retry: true });
    expect(failure.message.length).toBeGreaterThan(10);
  });

  it.each(final)("does not offer a retry for %s", (code) => {
    expect(describeCheckInFailure(new ApiError("server text", 403, code))).toMatchObject({ code, retry: false });
  });

  it("explains the location codes instead of echoing the server", () => {
    for (const code of ["mock_location", "location_stale", "location_inaccurate"]) {
      expect(describeCheckInFailure(new ApiError("server text", 403, code)).message).not.toBe("server text");
    }
  });

  it("keeps the server's message where it carries the detail", () => {
    const err = new ApiError("You are 340 m from HQ; check-in is allowed within 150 m", 403, "outside_geofence");
    expect(describeCheckInFailure(err).message).toBe(err.message);
  });

  it("lets the person retry after a network error", () => {
    expect(describeCheckInFailure(networkError())).toMatchObject({ retry: true, message: expect.stringMatching(/Cannot reach/) });
  });
});

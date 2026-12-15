jest.mock("../api", () => ({ apiFetch: jest.fn() }));

import { isTrackedSession, SessionOut } from "../attendanceApi";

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

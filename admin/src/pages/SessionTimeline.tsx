import { useMemo } from "react";
import { useSessionDetail } from "../api/attendance";
import type { SessionDetail, SessionState } from "../api/attendance";
import { fmtTime, formatMinutes, SESSION_STATE_LABEL, signalLevel } from "../lib/format";
import { Badge, ErrorState, SignalBars, Skeleton } from "../ui/misc";
import type { Tone } from "../ui/misc";

type SegState = SessionState;

const COLOR: Record<SegState, string> = {
  present: "var(--success)",
  away: "var(--warn)",
  outside: "var(--danger)",
};
const TONE: Record<SessionState, Tone> = { present: "success", away: "warn", outside: "danger" };

interface Segment {
  from: number;
  to: number;
  state: SegState;
}

/** Start and end of the session, read from its (non-voided) events. */
function bounds(d: SessionDetail): { started_at: string; ended_at: string | null } {
  const live = d.events.filter((e) => !e.voided);
  const open = live.find((e) => e.type === "check_in" || e.type === "remote_check_in");
  const close = live.find((e) => e.type === "check_out" || e.type === "auto_check_out");
  return {
    started_at: (open ?? d.events[0])?.occurred_at ?? d.samples[0]?.at ?? new Date().toISOString(),
    ended_at: close?.occurred_at ?? null,
  };
}

/**
 * Segments follow the session's presence_changed events, the same cuts the server's engine uses to
 * count worked and away minutes, so the bar agrees with the day totals and survives sample retention.
 */
function buildSegments(
  d: SessionDetail,
  started_at: string,
  ended_at: string | null,
): { segments: Segment[]; start: number; end: number } {
  const start = new Date(started_at).getTime();
  const changes = d.events
    .filter((e) => e.type === "presence_changed" && !e.voided)
    .map((e) => ({ at: new Date(e.occurred_at).getTime(), state: e.payload.state as SessionState }))
    .sort((a, b) => a.at - b.at);
  const lastSample = d.samples.reduce((m, x) => Math.max(m, new Date(x.at).getTime()), start);
  const last = Math.max(lastSample, changes.length ? changes[changes.length - 1].at : start);
  const end = Math.max(ended_at ? new Date(ended_at).getTime() : last, start + 60_000);

  const segments: Segment[] = [];
  let from = start;
  let state: SessionState = "present"; // a session opens at the desk (or remote, which never changes)
  for (const c of changes) {
    if (c.at > from) segments.push({ from, to: Math.min(c.at, end), state });
    from = Math.max(from, c.at);
    state = c.state;
  }
  if (end > from) segments.push({ from, to: end, state });
  return { segments, start, end };
}

function hourTicks(start: number, end: number): number[] {
  const span = end - start;
  const step = span > 6 * 3600_000 ? 2 * 3600_000 : 3600_000;
  const out: number[] = [];
  for (let t = Math.ceil(start / step) * step; t < end; t += step) out.push(t);
  // Too crowded on very short sessions
  return span < 30 * 60_000 ? [] : out;
}

export function SessionTimeline({ sessionId }: { sessionId: string }) {
  const q = useSessionDetail(sessionId);

  const built = useMemo(() => {
    if (!q.data) return null;
    const b = bounds(q.data);
    return { ...b, ...buildSegments(q.data, b.started_at, b.ended_at) };
  }, [q.data]);

  if (q.isLoading) return <Skeleton className="h-28 w-full" />;
  if (q.isError || !q.data || !built) {
    return <ErrorState error={q.error} onRetry={() => q.refetch()} feature="The session timeline" />;
  }
  const d = q.data;
  const { segments, start, end, started_at, ended_at } = built;
  const minutes = (state: SegState) =>
    segments.filter((x) => x.state === state).reduce((n, x) => n + (x.to - x.from) / 60_000, 0);
  const span = end - start;
  const ticks = hourTicks(start, end);
  const used = new Set(segments.map((s) => s.state));

  return (
    <div className="space-y-4">
      <div className="grid grid-cols-3 gap-2 text-center">
        <Stat label="At desk" value={formatMinutes(minutes("present"), "0m")} tone="success" />
        <Stat label="Away" value={formatMinutes(minutes("away"), "0m")} tone="warn" />
        <Stat label="Outside" value={formatMinutes(minutes("outside"), "0m")} tone="neutral" />
      </div>

      <div>
        <div
          className="relative h-9 overflow-hidden rounded-lg bg-surface-2"
          role="img"
          aria-label={`Timeline from ${fmtTime(started_at)} to ${fmtTime(new Date(end).toISOString())}`}
        >
          {segments.map((s, i) => (
            <div
              key={i}
              title={`${SESSION_STATE_LABEL[s.state]}: ${fmtTime(new Date(s.from).toISOString())} – ${fmtTime(new Date(s.to).toISOString())}`}
              className="absolute inset-y-0"
              style={{
                left: `${((s.from - start) / span) * 100}%`,
                width: `${Math.max(((s.to - s.from) / span) * 100, 0.3)}%`,
                background: COLOR[s.state],
              }}
            />
          ))}
        </div>
        <div className="relative mt-1 h-4 text-[11px] text-muted tabular-nums">
          <span className="absolute left-0">{fmtTime(started_at)}</span>
          {ticks.map((t) => {
            const pos = ((t - start) / span) * 100;
            if (pos < 12 || pos > 88) return null;
            return (
              <span key={t} className="absolute -translate-x-1/2" style={{ left: `${pos}%` }}>
                {fmtTime(new Date(t).toISOString())}
              </span>
            );
          })}
          <span className="absolute right-0">{fmtTime(ended_at ?? new Date(end).toISOString())}</span>
        </div>
        <ul className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted">
          {(["present", "away", "outside"] as SegState[])
            .filter((s) => used.has(s))
            .map((s) => (
              <li key={s} className="flex items-center gap-1.5">
                <span className="size-2.5 rounded-sm" style={{ background: COLOR[s] }} />
                {SESSION_STATE_LABEL[s]}
              </li>
            ))}
        </ul>
      </div>

      {d.samples.length > 0 ? (
        <div>
          <h4 className="mb-2 text-xs font-medium tracking-wide text-muted uppercase">Presence log</h4>
          <div className="scroll-thin max-h-72 overflow-auto rounded-lg border border-line">
            <table className="w-full text-left text-[13px]">
              <thead className="sticky top-0 bg-surface-2 text-xs text-muted">
                <tr>
                  <th className="px-3 py-2 font-medium">Time</th>
                  <th className="px-3 py-2 font-medium">State</th>
                  <th className="px-3 py-2 text-right font-medium">Distance</th>
                  <th className="px-3 py-2 font-medium">Signal</th>
                </tr>
              </thead>
              <tbody>
                {d.samples.map((e, i) => (
                  <tr key={i} className="border-t border-line">
                    <td className="px-3 py-1.5 tabular-nums">{fmtTime(e.at)}</td>
                    <td className="px-3 py-1.5">
                      <Badge tone={TONE[e.state] ?? "neutral"} dot>
                        {SESSION_STATE_LABEL[e.state] ?? e.state}
                      </Badge>
                    </td>
                    <td className="px-3 py-1.5 text-right text-muted tabular-nums">
                      {e.distance_m != null ? `${Math.round(e.distance_m)} m` : "—"}
                    </td>
                    <td className="px-3 py-1.5">
                      <SignalBars level={signalLevel(e.best_rssi)} rssi={e.best_rssi} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      ) : (
        <p className="text-sm text-muted">
          No presence log is stored for this session (remote or corrected time has none, and old logs are removed after the retention period).
        </p>
      )}
    </div>
  );
}

function Stat({ label, value, tone }: { label: string; value: string; tone: "success" | "warn" | "neutral" }) {
  const color = tone === "success" ? "text-success" : tone === "warn" ? "text-warn" : "text-fg";
  return (
    <div className="rounded-lg border border-line px-2 py-2">
      <p className={`text-base font-semibold tabular-nums ${color}`}>{value}</p>
      <p className="text-xs text-muted">{label}</p>
    </div>
  );
}

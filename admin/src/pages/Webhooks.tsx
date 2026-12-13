import { useState } from "react";
import type { FormEvent } from "react";
import { useInfiniteQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { Check, Copy, History, Pause, Play, Plus, Send, Trash2, Webhook } from "lucide-react";
import { api, ApiError } from "../api/client";
import type { components } from "../api/schema";
import type { Page } from "../api/types";
import { fmtDateTime, timeAgo } from "../lib/format";
import { useToast } from "../lib/toast";
import { Badge, Card, CardHeader, EmptyState, ErrorState, Table, TableSkeleton, Td, Th } from "../ui/misc";
import type { Tone } from "../ui/misc";
import { Button, IconButton } from "../ui/Button";
import { Field, Input } from "../ui/form";
import { Dialog } from "../ui/Dialog";

type Hook = components["schemas"]["WebhookOut"];
type HookCreated = components["schemas"]["WebhookCreated"];
type Delivery = components["schemas"]["WebhookDeliveryOut"];
type EventName = components["schemas"]["WebhookIn"]["events"][number];

const EVENTS: { key: EventName; body: string }[] = [
  { key: "person.created", body: "Fires when someone is added to your organization." },
  { key: "person.updated", body: "Fires when a person's details change, or they are re-enabled." },
  { key: "person.disabled", body: "Fires when a person is deactivated." },
  { key: "attendance.checked_in", body: "Fires when someone checks in." },
  { key: "attendance.checked_out", body: "Fires when someone checks out, including automatic check-outs." },
  { key: "attendance.day_corrected", body: "Fires when a day's attendance changes through a correction, void, or approved request." },
  { key: "request.decided", body: "Fires when a correction or leave request is approved or rejected." },
  { key: "attendance.period_locked", body: "Fires when the payroll lock date moves or is cleared." },
];

function hookStatus(h: Hook): { label: string; tone: Tone; note?: string } {
  if (h.active) return { label: "Active", tone: "success" };
  if (h.disabled_reason === "paused") return { label: "Paused", tone: "neutral" };
  return { label: "Deactivated", tone: "danger", note: h.disabled_reason ?? "Too many failed deliveries." };
}

const DELIVERY_TONE: Record<string, Tone> = { delivered: "success", failed: "danger", pending: "warn" };

// The server's error already starts with "HTTP <status>" for a non-2xx answer: show the status once.
function deliveryResult(d: Delivery): string {
  if (d.last_status == null) return d.last_error ?? "Not tried yet";
  const status = `HTTP ${d.last_status}`;
  if (!d.last_error) return status;
  return d.last_error.startsWith(status) ? d.last_error : `${status}: ${d.last_error}`;
}

function hookError(e: unknown): string {
  if (e instanceof ApiError) {
    if (e.code === "webhook_limit_reached") return "Your organization already has 10 webhooks. Delete one before adding another.";
    if (e.code === "webhook_inactive") return "This webhook is paused or deactivated. Resume it before sending a test.";
    if (e.code === "invalid_webhook_url") return `${e.message.replace(/\.$/, "")}.`;
    return e.message;
  }
  return e instanceof Error ? e.message : "Something went wrong.";
}

export function Webhooks() {
  const [creating, setCreating] = useState(false);
  const [deleting, setDeleting] = useState<Hook | null>(null);
  const [viewing, setViewing] = useState<Hook | null>(null);
  const qc = useQueryClient();
  const toast = useToast();
  const q = useInfiniteQuery({
    queryKey: ["webhooks"],
    queryFn: ({ pageParam }) => api<Page<Hook>>("/integrations/webhooks", { query: { cursor: pageParam || undefined } }),
    initialPageParam: "",
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });
  const rows = q.data?.pages.flatMap((p) => p.items) ?? [];

  // Responses of PATCH and test are not list rows, so every mutation just refreshes the list.
  const toggle = useMutation({
    mutationFn: (h: Hook) => api<unknown>(`/integrations/webhooks/${h.id}`, { method: "PATCH", body: { active: !h.active } }),
    onSuccess: (_r, h) => {
      toast.success(h.active ? "Webhook paused" : "Webhook resumed");
      qc.invalidateQueries({ queryKey: ["webhooks"] });
    },
    onError: (e: unknown) => toast.error(hookError(e)),
  });
  const test = useMutation({
    mutationFn: (h: Hook) => api<unknown>(`/integrations/webhooks/${h.id}/test`, { method: "POST" }),
    onSuccess: (_r, h) => {
      toast.success("Test event queued. It is sent with the next delivery run.");
      qc.invalidateQueries({ queryKey: ["webhook-deliveries", h.id] });
    },
    onError: (e: unknown) => toast.error(hookError(e)),
  });

  return (
    <Card as="section">
      <CardHeader
        title="Webhooks"
        description="Attendify sends a signed message to your URL when something changes, so your HRMS does not need to poll."
        action={
          <Button variant="primary" icon={<Plus className="size-4" />} onClick={() => setCreating(true)}>
            New webhook
          </Button>
        }
      />
      {q.isLoading ? (
        <TableSkeleton cols={4} />
      ) : q.isError ? (
        <ErrorState error={q.error} onRetry={() => q.refetch()} feature="webhooks" />
      ) : rows.length === 0 ? (
        <EmptyState icon={<Webhook />} title="No webhooks yet" description="Add a URL to be told when people or attendance change." />
      ) : (
        <Table>
          <thead>
            <tr>
              <Th>URL</Th>
              <Th className="max-md:hidden">Events</Th>
              <Th>Status</Th>
              <Th className="max-lg:hidden">Created</Th>
              <Th align="right">
                <span className="sr-only">Actions</span>
              </Th>
            </tr>
          </thead>
          <tbody>
            {rows.map((h) => {
              const s = hookStatus(h);
              return (
                <tr key={h.id} className="hover:bg-surface-2/50">
                  <Td>
                    <p className="font-mono text-xs break-all">{h.url}</p>
                  </Td>
                  <Td className="max-md:hidden">
                    <div className="flex flex-wrap gap-1">
                      {h.events.slice(0, 2).map((ev) => (
                        <Badge key={ev} tone="neutral">
                          {ev}
                        </Badge>
                      ))}
                      {h.events.length > 2 && (
                        <Badge tone="neutral" title={h.events.slice(2).join(", ")}>
                          +{h.events.length - 2} more
                        </Badge>
                      )}
                    </div>
                  </Td>
                  <Td>
                    <Badge tone={s.tone} dot>
                      {s.label}
                    </Badge>
                    {s.note && <p className="mt-1 max-w-56 text-xs text-muted">{s.note}</p>}
                  </Td>
                  <Td className="text-muted whitespace-nowrap max-lg:hidden">{fmtDateTime(h.created_at)}</Td>
                  <Td align="right">
                    <div className="flex justify-end">
                      <IconButton label={`Show deliveries for ${h.url}`} onClick={() => setViewing(h)}>
                        <History className="size-4" />
                      </IconButton>
                      <IconButton label={`Send test to ${h.url}`} disabled={!h.active || test.isPending} onClick={() => test.mutate(h)}>
                        <Send className="size-4" />
                      </IconButton>
                      <IconButton label={`${h.active ? "Pause" : "Resume"} ${h.url}`} disabled={toggle.isPending} onClick={() => toggle.mutate(h)}>
                        {h.active ? <Pause className="size-4" /> : <Play className="size-4" />}
                      </IconButton>
                      <IconButton label={`Delete ${h.url}`} onClick={() => setDeleting(h)}>
                        <Trash2 className="size-4" />
                      </IconButton>
                    </div>
                  </Td>
                </tr>
              );
            })}
          </tbody>
        </Table>
      )}
      {q.hasNextPage && (
        <div className="flex justify-center border-t border-line p-3">
          <Button loading={q.isFetchingNextPage} onClick={() => q.fetchNextPage()}>
            Load more
          </Button>
        </div>
      )}
      {creating && <CreateDialog onClose={() => setCreating(false)} />}
      {deleting && <DeleteDialog hook={deleting} onClose={() => setDeleting(null)} />}
      {viewing && <DeliveriesDialog hook={viewing} onClose={() => setViewing(null)} />}
    </Card>
  );
}

function CreateDialog({ onClose }: { onClose: () => void }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [url, setUrl] = useState("");
  const [events, setEvents] = useState<EventName[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [created, setCreated] = useState<HookCreated | null>(null);
  const [copied, setCopied] = useState(false);

  const m = useMutation({
    mutationFn: () => api<HookCreated>("/integrations/webhooks", { method: "POST", body: { url: url.trim(), events } }),
    onSuccess: (h) => {
      setCreated(h);
      qc.invalidateQueries({ queryKey: ["webhooks"] });
    },
    onError: (e: unknown) => setError(hookError(e)),
  });

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(created!.secret);
      setCopied(true);
    } catch {
      toast.error("Could not copy. Select the secret and copy it by hand.");
    }
  };

  if (created) {
    return (
      <Dialog
        open
        onClose={onClose}
        title="Copy your signing secret"
        description={`${created.url} is ready.`}
        footer={
          <Button variant="primary" onClick={onClose}>
            Done
          </Button>
        }
      >
        <div className="space-y-3">
          <p className="rounded-lg bg-warn-soft px-3 py-2 text-sm text-warn" role="alert">
            This is the only time the secret is shown. It cannot be shown again. Your system uses it to verify the signature on every message from Attendify; if you lose it, delete this webhook and create a new one.
          </p>
          <p aria-label="Webhook signing secret" className="rounded-lg border border-line bg-surface-2 px-3 py-2 font-mono text-sm break-all select-all">
            {created.secret}
          </p>
          <Button size="sm" onClick={copy} icon={copied ? <Check className="size-4" /> : <Copy className="size-4" />}>
            {copied ? "Copied" : "Copy secret"}
          </Button>
        </div>
      </Dialog>
    );
  }

  return (
    <Dialog
      open
      onClose={onClose}
      title="New webhook"
      description="Choose where to send messages and which changes to send."
      footer={
        <>
          <Button onClick={onClose}>Cancel</Button>
          <Button type="submit" form="webhook-form" variant="primary" loading={m.isPending} disabled={!url.trim() || events.length === 0}>
            Create webhook
          </Button>
        </>
      }
    >
      <form
        id="webhook-form"
        className="space-y-4"
        onSubmit={(e: FormEvent) => {
          e.preventDefault();
          setError(null);
          m.mutate();
        }}
      >
        {error && (
          <p role="alert" className="rounded-lg bg-danger-soft px-3 py-2 text-sm text-danger">
            {error}
          </p>
        )}
        <Field label="URL" hint="Must be https. Attendify sends a POST request to it.">
          {(p) => <Input {...p} type="url" value={url} onChange={(e) => setUrl(e.target.value)} required autoFocus placeholder="https://hr.example.com/attendify" />}
        </Field>
        <fieldset className="space-y-2">
          <legend className="mb-1.5 text-[13px] font-medium">Events</legend>
          {EVENTS.map((ev) => (
            <label key={ev.key} className="flex cursor-pointer items-start gap-2.5 text-sm">
              <input
                type="checkbox"
                className="mt-0.5 size-4 accent-accent"
                checked={events.includes(ev.key)}
                onChange={(e) => setEvents((s) => (e.target.checked ? [...s, ev.key] : s.filter((x) => x !== ev.key)))}
              />
              <span>
                <span className="font-mono font-medium">{ev.key}</span>
                <span className="block text-xs text-muted">{ev.body}</span>
              </span>
            </label>
          ))}
        </fieldset>
      </form>
    </Dialog>
  );
}

function DeleteDialog({ hook, onClose }: { hook: Hook; onClose: () => void }) {
  const qc = useQueryClient();
  const toast = useToast();
  const m = useMutation({
    mutationFn: () => api(`/integrations/webhooks/${hook.id}`, { method: "DELETE" }),
    onSuccess: () => {
      toast.success("Webhook deleted");
      qc.invalidateQueries({ queryKey: ["webhooks"] });
      onClose();
    },
    onError: (e: unknown) => toast.error(hookError(e)),
  });
  return (
    <Dialog
      open
      onClose={onClose}
      size="sm"
      title="Delete this webhook?"
      footer={
        <>
          <Button onClick={onClose}>Cancel</Button>
          <Button variant="danger" loading={m.isPending} onClick={() => m.mutate()}>
            Delete
          </Button>
        </>
      }
    >
      <p className="text-sm text-muted text-pretty break-all">
        Attendify stops sending messages to {hook.url}, and its delivery history is removed. This cannot be undone.
      </p>
    </Dialog>
  );
}

function DeliveriesDialog({ hook, onClose }: { hook: Hook; onClose: () => void }) {
  const q = useInfiniteQuery({
    queryKey: ["webhook-deliveries", hook.id],
    queryFn: ({ pageParam }) => api<Page<Delivery>>(`/integrations/webhooks/${hook.id}/deliveries`, { query: { cursor: pageParam || undefined } }),
    initialPageParam: "",
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });
  const rows = q.data?.pages.flatMap((p) => p.items) ?? [];
  return (
    <Dialog
      open
      onClose={onClose}
      size="lg"
      title="Recent deliveries"
      description={hook.url}
      footer={
        <>
          <Button onClick={() => q.refetch()} loading={q.isRefetching && !q.isFetchingNextPage}>
            Refresh
          </Button>
          <Button variant="primary" onClick={onClose}>
            Close
          </Button>
        </>
      }
    >
      {q.isLoading ? (
        <TableSkeleton cols={5} rows={4} />
      ) : q.isError ? (
        <ErrorState error={q.error} onRetry={() => q.refetch()} feature="deliveries" />
      ) : rows.length === 0 ? (
        <p className="text-sm text-muted">Nothing sent yet. Deliveries go out shortly after an event happens.</p>
      ) : (
        <Table>
          <thead>
            <tr>
              <Th>Event</Th>
              <Th>Status</Th>
              <Th>Attempts</Th>
              <Th>Last result</Th>
              <Th>Time</Th>
            </tr>
          </thead>
          <tbody>
            {rows.map((d) => (
              <tr key={d.id}>
                <Td className="font-mono text-xs">{d.event_type}</Td>
                <Td>
                  <Badge tone={DELIVERY_TONE[d.status] ?? "neutral"} dot>
                    {d.status.charAt(0).toUpperCase() + d.status.slice(1)}
                  </Badge>
                </Td>
                <Td>{d.attempts}</Td>
                <Td className="text-xs text-muted">
                  {deliveryResult(d)}
                </Td>
                <Td className="text-muted whitespace-nowrap">
                  <span title={fmtDateTime(d.created_at)}>{timeAgo(d.created_at)}</span>
                </Td>
              </tr>
            ))}
          </tbody>
        </Table>
      )}
      {q.hasNextPage && (
        <div className="flex justify-center pt-3">
          <Button loading={q.isFetchingNextPage} onClick={() => q.fetchNextPage()}>
            Load more
          </Button>
        </div>
      )}
    </Dialog>
  );
}

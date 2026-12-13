import { useState } from "react";
import type { FormEvent } from "react";
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, Copy, KeyRound, Plus, Trash2 } from "lucide-react";
import { api, ApiError } from "../api/client";
import type { components } from "../api/schema";
import type { Page } from "../api/types";
import { P } from "../api/types";
import { fmtDateTime, fmtDay, isoDate, timeAgo } from "../lib/format";
import { useAuth } from "../lib/auth";
import { useToast } from "../lib/toast";
import { Badge, Card, CardHeader, EmptyState, ErrorState, PageHeader, Table, TableSkeleton, Td, Th } from "../ui/misc";
import type { Tone } from "../ui/misc";
import { Button, IconButton } from "../ui/Button";
import { Field, Input } from "../ui/form";
import { Dialog } from "../ui/Dialog";
import { Webhooks } from "./Webhooks";

type ApiKey = components["schemas"]["ApiKeyOut"];
type ApiKeyCreated = components["schemas"]["ApiKeyCreated"];
type Permission = components["schemas"]["ApiKeyIn"]["permissions"][number];

const PERMISSIONS: { key: Permission; label: string; body: string }[] = [
  { key: "people.manage", label: "Manage people", body: "Add, edit and deactivate people, and set their HRMS IDs." },
  { key: "attendance.view.org", label: "Read attendance", body: "Read everyone's attendance records." },
  { key: "reports.export", label: "Export reports", body: "Download attendance and payroll reports." },
  { key: "integrations.read", label: "Read integration data", body: "Read people and settings needed to match records between systems." },
];
const permLabel = (k: string) => PERMISSIONS.find((p) => p.key === k)?.label ?? k;

function keyStatus(k: ApiKey): { label: string; tone: Tone } {
  if (k.revoked_at) return { label: "Revoked", tone: "neutral" };
  if (k.expires_at && new Date(k.expires_at).getTime() <= Date.now()) return { label: "Expired", tone: "warn" };
  return { label: "Active", tone: "success" };
}

export function Integrations() {
  const { can } = useAuth();
  return (
    <>
      <PageHeader title="Integrations" description="Connect your HR or payroll system, and keep payroll numbers final." />
      <div className="space-y-6">
        {can(P.orgManage) && (
          <>
            <ApiKeys />
            <Webhooks />
          </>
        )}
        <PayrollLock canEdit={can(P.policiesManage)} />
      </div>
    </>
  );
}

function ApiKeys() {
  const [creating, setCreating] = useState(false);
  const [revoking, setRevoking] = useState<ApiKey | null>(null);
  const q = useInfiniteQuery({
    queryKey: ["api-keys"],
    queryFn: ({ pageParam }) => api<Page<ApiKey>>("/integrations/api-keys", { query: { cursor: pageParam || undefined } }),
    initialPageParam: "",
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });
  const rows = q.data?.pages.flatMap((p) => p.items) ?? [];

  return (
    <Card as="section">
      <CardHeader
        title="API keys"
        description="Keys let your HRMS or payroll system call Attendify. Each key only gets the access you choose."
        action={
          <Button variant="primary" icon={<Plus className="size-4" />} onClick={() => setCreating(true)}>
            New key
          </Button>
        }
      />
      {q.isLoading ? (
        <TableSkeleton cols={6} />
      ) : q.isError ? (
        <ErrorState error={q.error} onRetry={() => q.refetch()} feature="API keys" />
      ) : rows.length === 0 ? (
        <EmptyState icon={<KeyRound />} title="No API keys yet" description="Create a key when you are ready to connect your HRMS." />
      ) : (
        <Table>
          <thead>
            <tr>
              <Th>Name</Th>
              <Th className="max-md:hidden">Access</Th>
              <Th className="max-lg:hidden">Created</Th>
              <Th className="max-lg:hidden">Last used</Th>
              <Th className="max-xl:hidden">Expires</Th>
              <Th>Status</Th>
              <Th align="right">
                <span className="sr-only">Actions</span>
              </Th>
            </tr>
          </thead>
          <tbody>
            {rows.map((k) => {
              const s = keyStatus(k);
              return (
                <tr key={k.id} className="hover:bg-surface-2/50">
                  <Td>
                    <p className="font-medium">{k.name}</p>
                    <p className="font-mono text-xs text-muted">{k.prefix}…</p>
                  </Td>
                  <Td className="max-md:hidden">
                    <div className="flex flex-wrap gap-1">
                      {k.permissions.map((p) => (
                        <Badge key={p} tone="neutral" title={p}>
                          {permLabel(p)}
                        </Badge>
                      ))}
                    </div>
                  </Td>
                  <Td className="text-muted whitespace-nowrap max-lg:hidden">{fmtDateTime(k.created_at)}</Td>
                  <Td className="text-muted whitespace-nowrap max-lg:hidden">{k.last_used_at ? timeAgo(k.last_used_at) : "Never"}</Td>
                  <Td className="text-muted whitespace-nowrap max-xl:hidden">{k.expires_at ? fmtDateTime(k.expires_at) : "Never"}</Td>
                  <Td>
                    <Badge tone={s.tone} dot>
                      {s.label}
                    </Badge>
                  </Td>
                  <Td align="right">
                    {!k.revoked_at && (
                      <IconButton label={`Revoke ${k.name}`} onClick={() => setRevoking(k)}>
                        <Trash2 className="size-4" />
                      </IconButton>
                    )}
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
      {revoking && <RevokeDialog apiKey={revoking} onClose={() => setRevoking(null)} />}
    </Card>
  );
}

function CreateDialog({ onClose }: { onClose: () => void }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [name, setName] = useState("");
  const [perms, setPerms] = useState<Permission[]>([]);
  const [expires, setExpires] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [created, setCreated] = useState<ApiKeyCreated | null>(null);
  const [copied, setCopied] = useState(false);

  const m = useMutation({
    mutationFn: () =>
      api<ApiKeyCreated>("/integrations/api-keys", {
        method: "POST",
        // Expires at the end of the chosen day, local time.
        body: { name: name.trim(), permissions: perms, expires_at: expires ? new Date(`${expires}T23:59:59`).toISOString() : null },
      }),
    onSuccess: (k) => {
      setCreated(k);
      qc.invalidateQueries({ queryKey: ["api-keys"] });
    },
    onError: (e: Error) => setError(e.message),
  });

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(created!.token);
      setCopied(true);
    } catch {
      toast.error("Could not copy. Select the key and copy it by hand.");
    }
  };

  if (created) {
    return (
      <Dialog
        open
        onClose={onClose}
        title="Copy your new key"
        description={`${created.name} is ready.`}
        footer={
          <Button variant="primary" onClick={onClose}>
            Done
          </Button>
        }
      >
        <div className="space-y-3">
          <p className="rounded-lg bg-warn-soft px-3 py-2 text-sm text-warn" role="alert">
            This is the only time the key is shown. It cannot be shown again. Store it in your HRMS now; if you lose it, revoke it and create a new one.
          </p>
          <p aria-label="New API key" className="rounded-lg border border-line bg-surface-2 px-3 py-2 font-mono text-sm break-all select-all">
            {created.token}
          </p>
          <Button size="sm" onClick={copy} icon={copied ? <Check className="size-4" /> : <Copy className="size-4" />}>
            {copied ? "Copied" : "Copy key"}
          </Button>
        </div>
      </Dialog>
    );
  }

  return (
    <Dialog
      open
      onClose={onClose}
      title="New API key"
      description="Give it the least access your HRMS needs."
      footer={
        <>
          <Button onClick={onClose}>Cancel</Button>
          <Button type="submit" form="key-form" variant="primary" loading={m.isPending} disabled={!name.trim() || perms.length === 0}>
            Create key
          </Button>
        </>
      }
    >
      <form
        id="key-form"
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
        <Field label="Name" hint="For example, the name of your HRMS.">
          {(p) => <Input {...p} value={name} onChange={(e) => setName(e.target.value)} required maxLength={120} autoFocus />}
        </Field>
        <fieldset className="space-y-2">
          <legend className="mb-1.5 text-[13px] font-medium">Access</legend>
          {PERMISSIONS.map((p) => (
            <label key={p.key} className="flex cursor-pointer items-start gap-2.5 text-sm">
              <input
                type="checkbox"
                className="mt-0.5 size-4 accent-accent"
                checked={perms.includes(p.key)}
                onChange={(e) => setPerms((s) => (e.target.checked ? [...s, p.key] : s.filter((x) => x !== p.key)))}
              />
              <span>
                <span className="font-medium">{p.label}</span>
                <span className="block text-xs text-muted">{p.body}</span>
              </span>
            </label>
          ))}
        </fieldset>
        <Field label="Expires on (optional)" hint="Left blank, the key works until you revoke it.">
          {(p) => <Input {...p} type="date" min={isoDate(new Date())} value={expires} onChange={(e) => setExpires(e.target.value)} />}
        </Field>
      </form>
    </Dialog>
  );
}

function RevokeDialog({ apiKey, onClose }: { apiKey: ApiKey; onClose: () => void }) {
  const qc = useQueryClient();
  const toast = useToast();
  const m = useMutation({
    mutationFn: () => api(`/integrations/api-keys/${apiKey.id}`, { method: "DELETE" }),
    onSuccess: () => {
      toast.success(`Revoked ${apiKey.name}`);
      qc.invalidateQueries({ queryKey: ["api-keys"] });
      onClose();
    },
    onError: (e: Error) => toast.error(e.message),
  });
  return (
    <Dialog
      open
      onClose={onClose}
      size="sm"
      title="Revoke this key?"
      footer={
        <>
          <Button onClick={onClose}>Cancel</Button>
          <Button variant="danger" loading={m.isPending} onClick={() => m.mutate()}>
            Revoke
          </Button>
        </>
      }
    >
      <p className="text-sm text-muted text-pretty">
        {apiKey.name} stops working straight away, and any system using it will be refused. It stays in this list as revoked. This cannot be undone.
      </p>
    </Dialog>
  );
}

function lockError(e: unknown): string {
  if (e instanceof ApiError) {
    if (e.code === "lock_in_future") {
      const d = e.details.latest_allowed;
      return typeof d === "string" ? `The lock date cannot be in the future. The latest you can choose is ${fmtDay(d, { day: "numeric", month: "short", year: "numeric" })}.` : "The lock date cannot be in the future.";
    }
    if (e.code === "open_sessions") return "Someone is still checked in on or before that date. Close their open sessions first, then try again.";
    if (e.code === "lock_step_too_large") return "That moves the lock too far in one step. Choose a date closer to the current one and repeat as needed.";
    return e.message;
  }
  return e instanceof Error ? e.message : "Something went wrong.";
}

function PayrollLock({ canEdit }: { canEdit: boolean }) {
  const qc = useQueryClient();
  const toast = useToast();
  const q = useQuery({ queryKey: ["attendance-lock"], queryFn: () => api<{ locked_through: string | null }>("/orgs/current/attendance-lock") });
  const [date, setDate] = useState("");
  const [error, setError] = useState<string | null>(null);
  const current = q.data?.locked_through ?? null;

  const save = useMutation({
    // PUT answers with the whole organization, so the date shown comes from what was sent.
    mutationFn: (locked_through: string | null) => api<unknown>("/orgs/current/attendance-lock", { method: "PUT", body: { locked_through } }),
    onSuccess: (_r, locked_through) => {
      toast.success(locked_through ? "Payroll lock saved" : "Payroll lock cleared");
      setDate("");
      qc.setQueryData(["attendance-lock"], { locked_through });
    },
    onError: (e: unknown) => setError(lockError(e)),
  });
  const run = (v: string | null) => {
    setError(null);
    save.mutate(v);
  };

  return (
    <Card as="section">
      <CardHeader
        title="Payroll lock"
        description="Attendance on or before this date can no longer be changed, so payroll numbers stay final."
      />
      <div className="space-y-4 px-4 pb-5 sm:px-5">
        {q.isError ? (
          <ErrorState error={q.error} onRetry={() => q.refetch()} feature="Payroll lock" />
        ) : (
          <>
            <p className="text-sm" aria-live="polite">
              Locked through:{" "}
              <span className="font-medium">
                {q.isLoading ? "…" : current ? fmtDay(current, { day: "numeric", month: "short", year: "numeric" }) : "Not locked"}
              </span>
            </p>
            {error && (
              <p role="alert" className="rounded-lg bg-danger-soft px-3 py-2 text-sm text-danger">
                {error}
              </p>
            )}
            {canEdit ? (
              <form
                className="flex flex-wrap items-end gap-2"
                onSubmit={(e: FormEvent) => {
                  e.preventDefault();
                  run(date);
                }}
              >
                <Field label="Lock through" className="w-48">
                  {(p) => <Input {...p} type="date" value={date} onChange={(e) => setDate(e.target.value)} />}
                </Field>
                <Button type="submit" variant="primary" loading={save.isPending && !!date} disabled={!date || save.isPending}>
                  Save
                </Button>
                <Button disabled={!current || save.isPending} onClick={() => run(null)}>
                  Clear
                </Button>
              </form>
            ) : (
              <p className="text-xs text-muted">You need permission to manage policies to change this.</p>
            )}
          </>
        )}
      </div>
    </Card>
  );
}

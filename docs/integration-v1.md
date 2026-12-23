# Integration API v1: coupling Attendify to an HRMS

Status: design, being built on branch `admin-backend-reconcile`. This file is the specification the
implementation tasks work from; where it and the code disagree after the work lands, fix this file.

## Goal

Attendify is the system of record for *attendance* (who was present, when, and how that was
verified). The customer's HRMS or payroll system stays the system of record for *people*, leave
balances and pay. The two are loosely coupled: the HRMS never needs Attendify's internals, and
Attendify works without any HRMS attached.

An integration needs four things, none of which existed before this work:

1. A way to call the API as a machine, not as a person (API keys).
2. A stable join key between the two systems' employee records (`external_id`), and a way to push
   the employee list in bulk.
3. A way to learn that something happened without polling (webhooks).
4. A guarantee that numbers already handed to payroll do not change afterwards (period lock).

Out of scope for v1, on purpose: SSO/SCIM, leave types and balances, importing leave from the
HRMS, per-vendor connectors, OAuth client credentials, rate limiting per key (there is no per-key limit on valid calls; failed key lookups are limited per address, see section 2). Leave approved inside
Attendify keeps working as today.

## Conventions

All endpoints are under `/api/v1`, use the existing error envelope and cursor pagination, are
tenant-scoped by row-level security, and write an audit entry for every change. Every new tenant
table goes through `tenant_table_statements` in its migration. One Alembic migration per task
(`0003`, `0004`, ...), each with a working downgrade.

## 1. External IDs

- `users.external_id text NULL`, unique per organization when set
  (`UNIQUE (org_id, external_id) WHERE external_id IS NOT NULL`). Max 120 characters, trimmed,
  never an empty string.
- Accepted on `POST /people` and `PATCH /people/{id}` (null clears it), returned in `UserOut`,
  filterable with `GET /people?external_id=`.
- A duplicate is a 409 with code `external_id_taken`.
- The attendance CSV export gains a final column `external_id` (appended, so existing column
  positions do not move), quoted the same formula-safe way as every other text cell. Timesheet
  rows gain `external_id` next to `employee_code`.

## 2. API keys

- Table `api_keys`: `id`, `org_id`, `name`, `prefix` (first 12 characters of the token, shown in
  lists), `token_hash` (SHA-256 hex, unique), `permissions text[]`, `created_by` (user id),
  `created_at`, `last_used_at`, `expires_at` (nullable), `revoked_at` (nullable).
- Token format: `atk_` followed by 43 URL-safe random characters. Shown exactly once, in the
  response that creates it. Only the hash is stored.
- Sent as `Authorization: Bearer atk_...`. `get_ctx` recognises the prefix, resolves the key to
  its organization with the system session (the same pattern desk devices use), then opens the
  normal tenant session. A revoked, expired or unknown key is a 401 `invalid_api_key`; a suspended
  organization is the same 403 as for users.
- Guessing limit: this is a per-address limit on failures, not a per-key limit. A valid key always
  works, whatever the failure count of the address it comes from (so a customer's integration
  cannot be locked out by another sender behind the same office NAT or shared integration
  platform, or by its own old process retrying a revoked key). After 20 failed key lookups
  (unknown, revoked, expired or malformed token) from one client address in 15 minutes, a request
  with an invalid key from that address gets `429 rate_limited` with `Retry-After` set to the
  seconds until the address's oldest counted failure leaves the window, and is not recorded.
  Below the limit it gets the usual 401 and is recorded. Refused requests are not counted, so the
  table holds at most 20 rows per address per window. IPv4 counts per address; IPv6 per /64
  network, so rotating addresses inside one network does not help. Failures are counted in
  `auth_attempts` (Postgres) and purged by the daily retention job after a day. Counting and
  recording are separate statements, so parallel requests can overshoot the limit slightly. Tokens
  carry 256 bits of randomness; the limit bounds the work and ledger writes an abusive sender can
  cause, it is not what keeps tokens safe. A valid key costs no extra query. The address is
  `CF-Connecting-IP`, trusted only on requests that carry a valid `X-Origin-Auth`.
- The request context for a key has `principal.kind == "api_key"`, `principal.user_id` set to the
  key's id, and the key's own permission list. Audit rows written under a key carry
  `actor_kind = 'api_key'` (the check constraint on `audit_log.actor_kind` is widened) and the key
  id in `actor_user_id`.
- A key may hold only these permissions: `people.manage`, `attendance.view.org`,
  `reports.export`, and the new `integrations.read`. Anything else is rejected when the key is
  created, so a key can never hold `org.manage`, `attendance.self` or a team-scoped permission.
- Endpoints that record the caller as a person (approving requests, corrections, anything under
  `/auth`, `/people/me`, `/attendance` self-service, key and webhook management) reject key
  principals with 403 `user_required`. The rule is enforced centrally (a dependency), and a test
  walks the route table to prove no user-only route accepts a key.
- Routes are closed to keys by default. A route admits keys only when its guard is built with
  `api_key=True`. The routes that do: `GET /org`; `GET, POST /people`; `PUT /people/bulk`;
  `PATCH /people/{id}`;
  `POST /people/{id}/disable|enable`; `POST /departments`; `PATCH, DELETE /departments/{id}`;
  `GET /reports/dashboard|timesheet|export.csv`. The live presence board (`/reports/presence`) is
  for signed-in users only.
- Role ceiling: a key may create, edit, disable or assign only roles no stronger than employee or
  manager, judged by the permissions the stored role holds, not by its name. Anything else is 403
  `role_not_manageable`. Without this a `people.manage` key could mint an administrator, or take
  one over by changing their e-mail and asking for a password reset.
- Whenever a person's e-mail changes (any caller), the old address gets a notice with no link and
  that person's unused invite and reset tokens are voided.
- `integrations.read` is held by the owner role only. When the user who created a key is disabled
  or loses the authority to create it, their keys are revoked in the same transaction, one audit
  row each.
- The app role may `SELECT`, `INSERT` and `UPDATE (revoked_at)` on `api_keys`, nothing more.
- `last_used_at` is updated at most once a minute per key.
- Management, user principals with `org.manage` only:
  `GET /integrations/api-keys`, `POST /integrations/api-keys` (`name`, `permissions`,
  `expires_at?`), `DELETE /integrations/api-keys/{id}` (revokes; rows are kept).

## 3. Bulk people sync

`PUT /people/bulk`, permission `people.manage`, usable with an API key.

```json
{
  "send_invites": true,
  "people": [
    {
      "external_id": "HR-1042",
      "name": "Asha Rao",
      "email": "asha@example.com",
      "employee_code": "E0005",
      "phone": null,
      "department": "Engineering",
      "office": "Bengaluru HQ",
      "manager_external_id": "HR-1001",
      "role_key": "employee",
      "active": true
    }
  ]
}
```

- At most 200 people per call. `external_id`, `name` and `email` are required per person; the rest
  are optional, and an omitted optional field leaves the stored value unchanged on update.
- Matching: by `external_id`; if none matches, by e-mail within the organization, which also
  stamps the `external_id` on that existing user (this is how a customer links people they created
  by hand before integrating).
- `department` and `office` are names, matched case-insensitively. An unknown department is
  created. An unknown office is a row error (offices need coordinates, so they cannot be invented).
- Managers are resolved in a second pass so order inside the batch does not matter. An unknown
  `manager_external_id` is a row error (`unknown_manager`); the person stays created or updated
  without the manager change. Reporting loops are refused with the single-person code
  `reporting_cycle`.
- A person who does not exist yet and is sent with `active: false` is not imported: the row is
  `unchanged` with `user_id` null. People who never had an account and are inactive in the HRMS are
  not imported. Re-enabling a person mails an invite only when `send_invites` is true.
- `active: false` disables the user through the existing disable path (sessions revoked);
  `active: true` re-enables a disabled user. The last owner cannot be disabled or demoted, as today.
- `role_key` may not be `owner` through this endpoint, and the API key role ceiling of section 2
  applies to every row (both the role being assigned and the role the person already holds).
- New users are created in the `invited` state through the existing create path; invites are sent
  only when `send_invites` is true. The employee limit of the plan applies.
- The call takes the shared payroll-period lock (section 4) before anything else, so it can never
  deadlock with a lock move, and the organization row lock taken for the employee limit is
  `FOR NO KEY UPDATE`, so check-ins and logins are not held up while it runs. Webhook subscribers
  are looked up once per event type per call. Invites go out after the commit over one SMTP
  connection.
- Each person is applied in its own savepoint. The response is 200 with one result per input row,
  in input order: `{"external_id", "status": "created" | "updated" | "unchanged" | "error",
  "user_id", "error": {"code", "message"} | null}`. Calling it twice with the same body changes
  nothing the second time.
- A row with a NUL byte (`\u0000`) in any text field is a row error, `invalid_row`; the other
  rows are processed as usual, including a NUL in `email`. (A NUL anywhere else in the API is a
  `422`, see api-v1.md.) Other invalid values (blank, too long, a malformed e-mail address) still
  fail the whole request with `422`.

## 4. Payroll period lock

- `organizations.attendance_locked_through date NULL`. Every attendance day on or before this date
  is frozen.
- `PUT /orgs/current/attendance-lock` with `{"locked_through": "2026-11-30" | null}`, permission
  `policies.manage`, user principals only. The date must be strictly before today in `Etc/GMT+12`
  (UTC−12, the last place on Earth for a date to end), whatever the offices, so an office added or
  re-zoned later, or a person moved, never finds their today locked; otherwise 400 `lock_in_future`
  with `latest_allowed`. A session still open on a day the lock would cover
  is 409 `open_sessions`. Moving the lock backwards or clearing it is allowed and audited as
  `attendance.lock_moved` with before and after.
- Moving the lock forward stores the day row of every person for every newly locked day, so the
  numbers payroll read can never be recomputed differently later. Reports never compute a locked
  day live; they read the stored row.
- A person has a row for every day from the day they were created through the day they were
  disabled (inclusive, in their office's timezone) and none outside that, unless one is stored
  from their events. Someone disabled and later re-enabled has no row on the days strictly
  between the disable day and the re-enable day, for every such gap: each person has employment
  periods (`employment_periods`, migration 0008), and disabling closes the open one and
  re-enabling opens a new one, in the same transaction as the status change. The lock move, the recompute job and every report
  (timesheet, CSV, day detail, my days) apply this one rule, so a day reads the same immediately
  before and after it is locked. The timesheet lists every active person plus anyone else with a
  row in the range (a disabled person included), exactly the people the CSV has rows for.
- A stored day row keeps the name and timezone of the office it was computed for. The CSV shows
  that office name and those times for stored rows, so a locked CSV stays the same after the
  office is renamed, re-zoned or deleted, or the person moves. Rows stored before this existed
  fall back to the office as it is now.
- Writers of attendance data take a shared advisory lock on the organization and the lock move
  takes it exclusively, so a write cannot slip in between the check and the move.
- A policy whose `effective_from` falls on or before the lock is refused with 409 `period_locked`.
- Read with `GET /orgs/current/attendance-lock` (`policies.manage`, `reports.export` or
  `attendance.view.org`; signed-in users). Also returned as `attendance_locked_through` by
  `GET /org`, which keys holding `integrations.read` can call.
- While a day is locked: manual corrections, voids, and the approval of a correction, leave or WFH
  request touching that day are refused with 409 `period_locked` (the response names the lock
  date). Creating a request for a locked day is refused the same way. Nothing else is blocked:
  check-in, check-out and heartbeats only ever touch today.
- The recompute job skips locked days, so a policy change made later cannot rewrite them.
- The CSV export and timesheet are unchanged; a consumer that wants only final numbers reads up to
  `attendance_locked_through`.

## 5. Webhooks

- Tables: `webhook_endpoints` (`id`, `org_id`, `url`, `secret_enc` encrypted with the data key
  (AES-GCM, bound to the endpoint id), `events text[]`, `active`, `created_by`, `created_at`,
  `disabled_reason`, `consecutive_failures`, `failing_since`) and `webhook_deliveries` (`id`, `org_id`,
  `endpoint_id`, `event_id`, `event_type`, `payload jsonb`, `status` pending | delivered | failed,
  `attempts`, `next_attempt_at`, `last_status`, `last_error`, `created_at`, `delivered_at`).
  Deleting an endpoint deletes its deliveries. The app role may insert deliveries but never change
  them; the delivery and retention jobs write the rest with the system role.
- Events are written to `webhook_deliveries` inside the same transaction as the change that
  caused them (an outbox), one row per subscribed active endpoint, all rows of one event sharing
  one `event_id`. If the change rolls back, so does the event (a failed bulk-sync row's savepoint
  included). With no subscribed endpoint, emitting costs one query and writes nothing.
- Event types in v1: `person.created`, `person.updated` (also accepting an invite, re-enabling,
  and a person editing their own name or phone), `person.disabled`, `attendance.checked_in`, `attendance.checked_out`
  (including automatic check-out: heartbeat, expiry, the stale-session job, disabling a person),
  `attendance.day_corrected` (a correction, void or approved correction or leave request changed a
  day; one event per day), `request.decided` (approved or rejected), `attendance.period_locked`
  (every move of the lock, including backwards or clearing). `ping` is sent only by the test route.
- Payload envelope: `{"id": "<event uuid>", "type": "...", "created_at": "...",
  "org_id": "...", "data": {...}}`. `data` always identifies people by `user_id`,
  `employee_code` and `external_id`. No coordinates, face data, device details or IP addresses
  are sent. Person events add `name`, `email`, `status`, `role_key`, `department`, `office` and
  `manager_external_id`. Check-in and check-out add `office`, `day`, `at`, `session_id` and
  `remote` or `automatic` plus `reason`. `day_corrected` adds `office`, `day`, `cause` (correction
  | void | request) and the day's stored totals (`status`, `first_in`, `last_out`, the `*_minutes`
  columns, `flags`). `request.decided` adds `request_id`, `kind`, `start_date`, `end_date`,
  `status`, `decided_at`. `period_locked` is `{"locked_through", "previous_locked_through"}`.
- Delivery: `POST /internal/jobs/deliver-webhooks` (job secret), meant to run every minute. It
  claims due rows with `FOR UPDATE SKIP LOCKED` in a short transaction that also moves
  `next_attempt_at` 2 minutes ahead (a lease: a run that dies mid-flight leaves its rows due again),
  posts at most 10 at a time, refilling as each finishes, with never more than 2 in flight for one
  endpoint (so a slow receiver cannot starve the others), a 10 second timeout for the whole exchange
  and no redirects, and treats any 2xx as delivered. It stops claiming after 15 seconds and after 500 rows, so it ends
  inside the Lambda's 30 second timeout. Otherwise it retries with backoff (1m, 5m, 30m, 2h, 6h,
  12h, 24h), so 8 attempts in all, and marks the row failed after the last attempt. The first
  failure of a streak sets `failing_since`; any success clears it and resets the count. An endpoint
  is deactivated only when it has at least 50 consecutive failed attempts *and* `failing_since` is
  at least 24 hours old, so a short receiver outage during a burst never switches it off. A
  deactivation stores a reason, is audited as `webhook.deactivated`, and sends one plain-text
  e-mail to each active owner naming the URL, why it was switched off and where to turn it back
  on (no payload, no secret). Rows of an inactive endpoint or a suspended organization are held,
  not sent, and never even considered by the claim. Only the response status and the first 200
  printable characters of a non-2xx body are kept (control characters are stripped); if recording
  an attempt fails anyway, it is recorded again with the error class only, so it always counts.
- Delivery order is not guaranteed: retries, backoff and parallel posts reorder events, and a
  delivery can arrive more than once. Receivers must deduplicate on `X-Attendify-Delivery` and use
  the envelope's `created_at` where order matters.
- Signature: header `X-Attendify-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256 of "t.body">`
  using the endpoint's secret (the `whsec_...` string as UTF-8 bytes), plus `X-Attendify-Event` and
  `X-Attendify-Delivery` (the delivery id, stable across retries, for the receiver's
  deduplication).
- URL rules: `https` only, unless `ENVIRONMENT` is `development` or `test`; no user name or
  password in the URL. Outside those two every address the host resolves to must be global unicast: loopback, private,
  link-local, CGNAT (100.64.0.0/10), multicast, reserved, unspecified and the metadata addresses
  (169.254.169.254, fd00:ec2::254) are refused, including IPv6 forms that embed an IPv4 address.
  Checked when the endpoint is saved and again at each delivery, which resolves the host once,
  connects to that vetted address (not a second lookup, so DNS rebinding cannot swap it) and keeps
  the hostname for the Host header, TLS SNI and the certificate check. Proxies from the
  environment are ignored. In `development` and `test`, `http` and any host are allowed so local
  testing works (`Settings.webhook_urls_strict`); any other environment name, including a
  misspelt one, is strict. The save-time lookup has a 5 second limit. Any port is allowed.
- Management, user principals with `org.manage`: `GET/POST /integrations/webhooks`,
  `PATCH/DELETE /integrations/webhooks/{id}`, `POST /integrations/webhooks/{id}/test` (queues a
  `ping` event; 409 `webhook_inactive` while paused; 5 per organization per minute, then 429
  `rate_limited`), `GET /integrations/webhooks/{id}/deliveries`
  (recent attempts, paged, without payloads). The secret is generated by the server and shown once
  on creation. At most 10 endpoints per organization (409 `webhook_limit_reached`). Pausing sets
  `disabled_reason` to `paused`; resuming clears it, the failure count and `failing_since`.
- The existing retention job removes delivered rows 30 days after delivery, and every other row
  (failed, or held for a paused endpoint or a suspended organization) 30 days after it was queued.

## 6. Admin console

A new **Integrations** page (visible with `org.manage` or `policies.manage`): API keys (create
with a permission picker, copy-once token, revoke) and webhooks (create, pause, test, recent
deliveries with status), both shown only with `org.manage`, and the payroll lock date. The People page shows and edits `external_id`.

## Build order

Each task is one implementer, one or more commits, then an independent review before the next
task starts.

1. External IDs (migration 0003, people API, CSV column).
2. API keys (migration 0005, `get_ctx`, user-only guard, management endpoints).
3. Bulk people sync.
4. Payroll period lock (migration 0004).
5. Webhooks (migration 0006, outbox, delivery job, schedule in `infra/aws/template.yaml`).
6. Admin Integrations page and regenerated API types.
7. Refresh `README.md`, `docs/api-v1.md` and `docs/deploy.md` (they still describe MongoDB).

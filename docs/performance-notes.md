# Performance notes: timing against the Lambda 30 second limit

Production runs on AWS Lambda with `Timeout: 30` and `MemorySize: 1024` (`infra/aws/template.yaml`).
Two operations had never been timed. This page holds the measurement; nothing in the application changed.

Reproduce: from `backend/`, with a throwaway Postgres 16 superuser URL,
`TEST_DATABASE_URL=postgresql://postgres:PW@127.0.0.1:PORT/attendify_test uv run python -m scripts.perf_timing --runs 3`.
The script drops the `public` schema, runs Alembic, seeds 200 people with 60 days of attendance
(16 800 events), then drives the real `PUT /people/bulk` handler and the real
`PUT /orgs/current/attendance-lock` service through the application over an in-process HTTP client.

## Conditions

- CPU: 12th Gen Intel Core i5-12450H, 12 logical CPUs, 14 GB RAM. Postgres 16 in Docker on loopback (round trip well under 1 ms).
- The machine was shared with other agents running test suites. 1-minute load average at the runs: 10 to 20 on 12 CPUs, so every figure is inflated by an unknown amount. A first single-run trial at load 7 to 15 gave bulk create 5.6 s, re-sync 1.4 s and lock 60 days (rows absent) 6.8 s.
- Mail: tests use `email_backend="capture"` (messages to a list in memory); the script does the same for the first runs. Capture time is inside the measurement and is about zero. The extra "smtp" rows use the real `SmtpEmailSender` against a fake SMTP server on loopback that waits a fixed time before every reply, which models the network. In production this is a network call per person, and it is inside the request, so it counts toward the 30 s.
- Queries are counted as statements SQLAlchemy sends. BEGIN and COMMIT are not in the count.

## Results (3 runs each; every run listed, seconds)

| Operation | Run 1 | Run 2 | Run 3 | Median | Queries |
|---|---|---|---|---|---|
| bulk import, 200 new people, invites captured | 9.11 | 10.06 | 21.13 | 10.06 | 4797 |
| bulk re-sync, no change | 3.14 | 2.78 | 3.26 | 3.14 | 1800 |
| bulk import, real SMTP, 0 ms per reply | 11.50 | 11.55 | 12.16 | 11.55 | 4797 |
| bulk import, real SMTP, 5 ms per reply | 14.74 | 16.66 | 15.17 | 15.17 | 4797 |
| bulk import, real SMTP, 20 ms per reply | 28.90 | 28.40 | 30.16 | 28.90 | 4797 |
| lock move 1 day, rows already stored | 0.21 | 0.11 | 0.23 | 0.21 | 15 |
| lock move 7 days, rows already stored | 0.12 | 0.18 | 0.10 | 0.12 | 15 |
| lock move 31 days, rows already stored | 0.35 | 0.17 | 0.20 | 0.20 | 15 |
| lock move 60 days, rows already stored | 0.39 | 0.21 | 0.24 | 0.24 | 15 |
| lock move 1 day, rows absent (201 rows written) | 0.41 | 0.36 | 0.47 | 0.41 | 19 |
| lock move 7 days, rows absent (1 407 rows) | 2.06 | 1.79 | 1.90 | 1.90 | 23 |
| lock move 31 days, rows absent (6 231 rows) | 5.26 | 6.01 | 7.65 | 6.01 | 43 |
| lock move 60 days, rows absent (12 060 rows) | 9.49 | 8.33 | 10.20 | 9.49 | 67 |

"Rows already stored": day rows of the 200 people exist, only the 201st person's rows are written (run 1), later runs write nothing.
"Rows absent" is the worst case: no day row exists after the old lock date, so the move creates all of them. The query count of the bulk import is about 24 per person; the re-sync about 9 per person. The lock move costs few queries but 12 000 rows of CPU work in Python and Postgres.

## Estimate for Lambda (an estimate, not a measurement)

Two things differ from this machine.

1. CPU. At 1024 MB a function gets about 0.58 vCPU (1769 MB is one full vCPU). The work here is mostly single-threaded Python, and this machine ran at a load of 10 to 20 while measuring, so it already had less than a full core per process; its cores are also fast desktop cores. I assume Lambda CPU time is 1.5 to 2.5 times the CPU part measured here.
2. Network to the database. The function runs in ap-south-1; the database is a hosted Postgres (Supabase, Neon or RDS) behind a transaction pooler (`docs/deploy.md`), whose region is not fixed. I assume 1 to 3 ms per round trip in the same region and 10 to 30 ms if it is elsewhere. Every statement is one round trip, plus BEGIN and COMMIT per transaction, and the app runs without a pool (`DB_NULL_POOL`).

| Operation | Same-region database (1 to 3 ms) | Database 10 to 30 ms away |
|---|---|---|
| bulk import 200 new, no mail | 15 to 35 s | 60 to 150 s |
| plus mail, 6 round trips per message at 5 to 20 ms | add 6 to 24 s | same |
| bulk re-sync 200 | 6 to 14 s | 25 to 60 s |
| lock move 60 days, rows absent | 14 to 26 s | 15 to 28 s |
| lock move 31 days, rows absent | 9 to 17 s | 10 to 18 s |
| lock move 7 days or less | 3 s or less | 3 s or less |
| lock move, rows already stored | under 1 s | under 1 s |

Reasoning: bulk time is (4797 x round trip) + CPU. At 10.06 s median here, with 4797 x 2 ms = 10 s of network on top of 1.5 to 2.5 x CPU, a same-region 200 row import with invites is around or over 30 s, and a distant database makes it certain to fail. The lock move is 43 to 67 queries, so network is irrelevant; it is limited by CPU, and 60 days with nothing stored is under 30 s only with a margin of roughly 1.2 to 2x.

Conclusions: the 200-row bulk import of new people with invites is likely too slow for Lambda and must not be relied on. The re-sync is borderline when the database is distant. The lock move is inside the limit for up to about 60 days if the rows are absent, but with little margin; in practice most days are already stored.

When the request passes 30 s, Lambda stops it; the whole bulk request is one transaction that holds the organisation's period lock, so it rolls back and no person is created, but invite mail already sent stays sent.

## Proposed fix (not implemented; this task changes no application code)

- Bulk import: the per-row loop in `app/people/bulk.py` does about 24 statements per person (lookups for external id, e-mail and employee code, the insert, role, audit, webhook, invite token, one savepoint each). Preload the existing users of the batch in one query (by external id, e-mail, employee code), insert new people with one multi-row `INSERT ... RETURNING`, write audit and invite tokens with multi-row inserts, and resolve managers from memory. That cuts the count to a few dozen per request. Send invites in one SMTP connection after the commit, or hand them to the existing outbox for a background send. Until then, documented client limit: send at most 50 rows per request (about a quarter of the cost).
- Lock move: write the day rows for all people in one set-based `INSERT ... SELECT` per chunk instead of recomputing per person, or move the lock forward in chunks of 14 days per request, each call finishing in a few seconds.

## What this does not tell you

No real Lambda, no real remote database, no real SMTP provider was used; the Lambda numbers are an estimate. The machine was loaded, so the absolute seconds are noisy (note run 3 of the bulk create at 21 s). The statement count excludes BEGIN and COMMIT. Cold start and request parsing are not included.

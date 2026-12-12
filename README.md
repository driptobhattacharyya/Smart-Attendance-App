# Attendify

Attendify is a smart attendance system. An employee's time only counts while three things hold at once: the phone is inside the office geofence, the employee has passed a face check to start a session, and the phone hears their desk Bluetooth beacon. The server stamps every session with its own timestamps and decides what counts, so being in the building but away from your desk is recorded as away time, not worked time. Desk beacons (iBeacon) are described in [`docs/architecture-v5.md`](docs/architecture-v5.md).

## Repository layout

| Path | Contents |
|---|---|
| `backend/` | FastAPI API on PostgreSQL 16 with row-level security (one database, many organizations). Auth and sessions, organization signup, people and departments, offices and desk devices, the attendance engine (check-in, heartbeat, check-out, policies, corrections), face enrolment and verification (OpenCV), leave, work-from-home and correction requests, reports and CSV export, audit log, scheduled jobs. Migrations are Alembic. |
| `admin/` | Admin console for owners, admins and managers (React and Vite). |
| `mobile/` | Employee app (React Native with Expo). |
| `desk/` | Attendify Desk: Windows tray app that makes an office computer the Bluetooth beacon (Python). |
| `docs/` | Design documents, the API reference and the deployment runbook. |
| `infra/` | AWS SAM template (Lambda) and Cloudflare Pages notes. |

## Quick start (local development)

You need Python 3.11+ with [uv](https://docs.astral.sh/uv/), [bun](https://bun.sh/), and Docker (for PostgreSQL).

### 1. Database

```bash
docker run --name attendify-pg -p 5432:5432 \
  -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=attendify postgres:16
```

### 2. Backend

```bash
cd backend
cp .env.example .env
uv sync
sh scripts/download_models.sh
```

`.env.example` works for local development as it is. It holds three database URLs:

- `DATABASE_URL`: role `attendify_app`, used by request handlers. Row-level security applies to it.
- `DATABASE_SYSTEM_URL`: role `attendify_system` (bypasses row-level security), used only by signup, login lookups and desk device calls.
- `DATABASE_OWNER_URL`: role `postgres`, the table owner. Alembic uses it.

The two roles are created by the first migration. Their passwords come from environment variables, which must match the URLs in `.env` (Alembic does not read them from `.env`):

```bash
export ATTENDIFY_APP_PASSWORD=attendify_app ATTENDIFY_SYSTEM_PASSWORD=attendify_system
uv run alembic upgrade head
uv run python -m scripts.seed
uv run uvicorn app.main:app --reload
```

The API is served at `http://localhost:8000` under `/api/v1`, with interactive docs at `/docs`. Without the face models the API still starts, but face verification is disabled. To reach the API from a phone on your network, add `--host 0.0.0.0`.

The seed creates the organization `demo` (owner, admin, two managers, twelve employees, two offices, desk devices and 14 days of attendance). It does nothing if `demo` already exists. It prints a summary: `org_slug`, `owner_email`, `password`, user, office and department counts, event counts, `desk_pairing_code` and `desk_device_id`. Every demo account uses the printed password. Sign in with the owner e-mail, or with `org_slug` plus an employee code such as `E0001`.

E-mail (invites, password reset) is printed to the backend log while `EMAIL_BACKEND=console`, which is the default in `.env.example`. To see real messages, run an SMTP catcher such as [Mailpit](https://mailpit.axllent.org/) and set this in `backend/.env`:

```bash
EMAIL_BACKEND=smtp
SMTP_HOST=127.0.0.1
SMTP_PORT=1025
SMTP_STARTTLS=false
```

The backend refuses to start with `ENVIRONMENT=production` and `EMAIL_BACKEND=console`.

### 3. Admin console

```bash
cd admin
bun install
bun run dev
```

Open `http://localhost:5173` and sign in with the demo owner. The dev server proxies `/api` to `http://127.0.0.1:8000`, so you do not need `admin/.env`. Set `VITE_API_URL` only to point the console at a different API (see `admin/.env.example`).

### 4. Mobile app

```bash
cd mobile
cp .env.example .env    # set EXPO_PUBLIC_API_URL
npm install
npx expo run:android
```

- Build a **development build**, not Expo Go. Bluetooth and the camera do not work in Expo Go. `npx expo run:android` builds and installs one.
- `EXPO_PUBLIC_API_URL` must point at your computer's LAN IP, for example `http://192.168.1.10:8000/api/v1`. `localhost` means the phone itself. On the Android emulator, use `http://10.0.2.2:8000/api/v1`.
- More in [`mobile/README.md`](mobile/README.md).

## Tests

Backend tests run against a real PostgreSQL. There is no database mock. The test fixture in `backend/tests/conftest.py` does one of two things:

- If `TEST_DATABASE_URL` is set, it uses that database. Give it a superuser URL of a throwaway database. The fixture drops and recreates the `public` schema.
- Otherwise it starts a temporary cluster from local PostgreSQL binaries (`/usr/lib/postgresql/*/bin`, or the directory in `PG_BIN`). If neither is available, the tests are skipped.

```bash
cd backend
TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/attendify_test uv run pytest
uv run ruff check .
```

Create `attendify_test` first, for example with `docker exec attendify-pg createdb -U postgres attendify_test`.

```bash
cd mobile && npx jest           # single run; `npm test` starts watch mode
cd admin && bun run build       # the admin console has no unit tests yet
```

## Documentation

- [`docs/api-v1.md`](docs/api-v1.md): the current API reference (`/api/v1`). The running backend also serves `/docs` and `/openapi.json`.
- [`docs/architecture-v5.md`](docs/architecture-v5.md): architecture and design decisions of the Postgres backend.
- [`docs/integration-v1.md`](docs/integration-v1.md): planned integration API (API keys, external IDs, bulk sync, period lock, webhooks). Not built yet.
- [`docs/deploy.md`](docs/deploy.md): deployment runbook (AWS Lambda, Cloudflare Pages, PostgreSQL).
- Historical, for the MongoDB-era API: [`api-contract-v2.md`](docs/api-contract-v2.md), [`api-contract-v3-admin.md`](docs/api-contract-v3-admin.md), [`api-contract-v4-desk-agent.md`](docs/api-contract-v4-desk-agent.md).

## History

This repository consolidates earlier projects into one monorepo:

- **AttendifyBackend** and **wolverine-deadpool**: earlier Flask backends, replaced by `backend/`.
- **adminsmartattendance**: an earlier admin panel mock-up, replaced by `admin/`.
- **SmartAttendance** and **Smart-Attendance**: unrelated Flutter experiments.

The older repositories are to be archived.

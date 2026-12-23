# Attendify: deployment runbook

Do the steps in order. Each step says what you get and what to write down.

```
phone app / browser
      |  https://smartattendance.driptobhattacharyya.com
      v
Cloudflare Pages  (admin SPA, /download, and the /api proxy Function)
      |  /api/*  + header X-Origin-Auth
      v
AWS Lambda Function URL (ap-south-1, container image, FastAPI)
      |
      v
PostgreSQL 16 (Supabase / Neon / RDS, via a transaction pooler)
```

Detail pages: `infra/aws/README.md`, `infra/cloudflare/README.md`. Architecture: `docs/architecture-v5.md`. Tools you need locally: `git`, Docker, `uv`, `bun`, AWS CLI, AWS SAM CLI, and accounts on AWS, Cloudflare, a managed PostgreSQL provider, an SMTP provider, GitHub and Expo (expo.dev).

## 1. PostgreSQL

The backend uses PostgreSQL 16 only. The database is the only state.

1. Create a Postgres 16 database (Supabase, Neon or RDS). From Lambda use the provider's **transaction-mode pooler** endpoint (Supabase pooler port 6543, Neon pooled host, RDS Proxy). The app disables asyncpg's prepared statement cache (`statement_cache_size=0`) and sets tenant context with `SET LOCAL` inside a transaction, which is what transaction poolers need. The SAM template sets `DB_NULL_POOL=true`, so the app keeps no pool of its own.
2. Run migrations as the table **owner** role over a **direct** (non-pooled) connection, from your machine or CI:

   ```bash
   cd backend
   export ALEMBIC_DATABASE_URL='postgresql://<owner>:<owner-password>@db-host:5432/postgres'
   export ATTENDIFY_APP_PASSWORD='<random>' ATTENDIFY_SYSTEM_PASSWORD='<random>'
   uv sync
   uv run alembic upgrade head
   ```

   The first migration creates the two login roles if they do not exist and, when the two password variables are set, sets their passwords. It creates every table, the row-level security policies (`FORCE ROW LEVEL SECURITY`) and the grants. Migration `0002` adds the attendance tables.
3. The two roles. `attendify_app` serves requests: it is not the table owner, has no `BYPASSRLS`, and every transaction starts with `SET LOCAL app.org_id`. `attendify_system` has `BYPASSRLS` and is used only by organization signup, pre-login auth lookups (login, refresh, reset, invite) and desk device-token calls. If your provider does not let the migration user create a `BYPASSRLS` role (on Supabase, use the dashboard SQL editor as `postgres`), create the roles first and re-run the migration:

   ```sql
   CREATE ROLE attendify_app LOGIN PASSWORD '...' NOBYPASSRLS;
   CREATE ROLE attendify_system LOGIN PASSWORD '...' BYPASSRLS;
   ```

   Supabase pooler user names look like `attendify_app.<project-ref>`; put that in the URL.
4. Write down four URLs: **DATABASE_URL** (app role, pooler), **DATABASE_SYSTEM_URL** (system role, pooler), **DATABASE_MIGRATION_URL** (owner role, direct; used by CI as `ALEMBIC_DATABASE_URL`), and the two role passwords.
5. Backups: use the provider's point-in-time recovery. Check what your plan includes.

## 2. Generate secrets

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"                # run three times
python3 -c "import os,base64; print(base64.b64encode(os.urandom(32)).decode())"   # once
```

The three token outputs are **JWT_SECRET**, **ORIGIN_SECRET** and **INTERNAL_JOB_SECRET** (each needs at least 32 characters). The base64 output is **DATA_KEY**. Keep them in a password manager.

- Changing `JWT_SECRET` logs everyone out.
- `ORIGIN_SECRET` must be identical in AWS and Cloudflare.
- `DATA_KEY` encrypts desk-device secrets and face embeddings. If you lose it, every desk app must be re-paired and every face re-enrolled.

## 3. E-mail (SMTP)

The backend sends invite and password-reset e-mail. With `ENVIRONMENT=production` it refuses to start if `EMAIL_BACKEND=console` or `SMTP_HOST` is empty, and the SAM template sets `ENVIRONMENT=production`. You therefore need an SMTP server before the first deploy. Any provider works. Amazon SES is one choice: create SMTP credentials in the SES console (these are not IAM access keys) and verify your sender address or domain. Confirm the current SES steps and sandbox limits in the AWS documentation.

Write down: **EMAIL_FROM** (for example `Attendify <no-reply@example.com>`), **SMTP_HOST**, **SMTP_PORT** (587 for STARTTLS, 465 for implicit TLS; default 587), **SMTP_USERNAME**, **SMTP_PASSWORD**. They map to the SAM parameters `EmailFrom`, `SmtpHost`, `SmtpPort`, `SmtpUsername`, `SmtpPassword`. The backend verifies the server certificate and refuses to send a login over an unencrypted connection to a remote host.

## 3a. Face anti-spoofing: choose on or off

With `ENVIRONMENT=production` the backend refuses to start unless `FACE_PASSIVE_LIVENESS` is `on` or `off` (SAM parameter `FacePassiveLiveness`, no default). The old default `auto` ran without anti-spoofing whenever the model files were missing, without telling anyone, and no build ships them today.

- `on`: the passive anti-spoofing model (MiniFASNet) must be in the image (`FACE_MODELS_DIR`). Without it every face check answers `503 face_unavailable`, so nobody can check in where the face is required. Its licence, download source and checksums are not settled (`backend/scripts/download_models.sh`), so the current images do not contain it.
- `off`: face checks run with the identity match and the head-turn challenge only. A video of the person played on a screen can pass. Every `face_verified` event and every `face.enroll` audit row records `"passive_liveness": "off"`, so administrators see it in the day's events and in the audit log.

Choose `off` only knowingly, and tell the organisations that use work from home: there the face check is the only proof of who checked in.

## 4. Deploy the API to AWS

```bash
aws configure sso            # or: aws configure   (admin-level profile for this first deploy)
cd infra/aws
sam build
sam deploy --guided          # stack attendify-api, region ap-south-1
```

The prompts ask for the template parameters: `DatabaseUrl`, `DatabaseSystemUrl`, `DataKey`, `InternalJobSecret`, `JwtSecret`, `OriginSecret`, `EmailFrom`, `SmtpHost`, `SmtpPort`, `SmtpUsername`, `SmtpPassword`, `FacePassiveLiveness` (section 3a), plus `AllowSignup` and `PublicOrigin` (defaults exist). Answers to the other prompts are in `infra/aws/README.md`. When it finishes, copy the `FunctionUrl` output (it looks like `https://abcd1234.lambda-url.ap-south-1.on.aws/`).

The stack also creates four EventBridge schedules: `close-stale-sessions` every 5 minutes, `deliver-webhooks` every minute, and `retention` and `recompute` daily (`recompute` rebuilds the last 3 UTC days so absences get recorded).

Check it:

```bash
URL=https://abcd1234.lambda-url.ap-south-1.on.aws
curl -s $URL/api/v1/health                                                    # {"status":"ok","database":"up"}
curl -s -o /dev/null -w "%{http_code}\n" $URL/api/v1/people/me               # 403 (no secret: working as intended)
```

`503` with `"database":"down"` means the app cannot reach PostgreSQL: check `DatabaseUrl`. The first call after idle can take several seconds (cold start). The Docker image bakes in the OpenCV face detection and recognition models, not the anti-spoofing model (section 3a).

Write down: **API_ORIGIN** (the Function URL).

## 5. Cloudflare Pages and DNS

Full detail in `infra/cloudflare/README.md`. Short version:

```bash
cd admin
bun install --frozen-lockfile && VITE_API_URL=/api bun run build
bunx wrangler login
bunx wrangler pages project create smartattendance --production-branch main
bunx wrangler pages secret put API_ORIGIN    --project-name smartattendance   # step 4 URL
bunx wrangler pages secret put ORIGIN_SECRET --project-name smartattendance   # step 2 value
bunx wrangler pages deploy dist --project-name smartattendance --branch main
```

Then add the custom domain `smartattendance.driptobhattacharyya.com` to the Pages project and accept the DNS record (dashboard click-paths change; follow `infra/cloudflare/README.md` and confirm in Cloudflare's current UI). Wait for Active.

```bash
curl -s https://smartattendance.driptobhattacharyya.com/api/v1/health
```

must return the same JSON as step 4. This proves Cloudflare, the secret and Lambda are wired.

## 6. Create the first organization

There is no seed in production (`scripts.seed` creates demo data with a fixed password). Sign up the real organization through the API. `AllowSignup` must be `true` (the default) for this call:

```bash
curl -s -X POST https://smartattendance.driptobhattacharyya.com/api/v1/orgs/signup \
  -H 'content-type: application/json' \
  -d '{"org_name":"<company>","name":"<your name>","email":"<your e-mail>","password":"<10 to 128 characters>"}'
```

The response holds the tokens and the new organization. You become its `owner`. Sign in to the admin panel at `https://smartattendance.driptobhattacharyya.com/`, then create offices and invite people from there. Invites are sent by e-mail, so this also tests SMTP.

Once your organization exists, consider redeploying with `AllowSignup=false` so nobody else can create organizations. `deploy-backend.yml` does not pass `AllowSignup`; confirm what your next CI deploy does to this parameter (the template default is `true`).

## 7. Turn on continuous deployment (GitHub)

1. Create the AWS OIDC deploy role as described in `infra/aws/README.md` ("Continuous deployment").
2. GitHub repo, Settings, Secrets and variables, Actions:
   - Variables: `AWS_DEPLOY_ROLE_ARN`, `EMAIL_FROM`, `SMTP_HOST`, `FACE_PASSIVE_LIVENESS` (`on` or `off`, section 3a; the deploy fails without it), and optionally `SMTP_PORT` (defaults to 587).
   - Secrets for the backend: `DATABASE_URL`, `DATABASE_SYSTEM_URL`, `DATABASE_MIGRATION_URL`, `DATA_KEY`, `INTERNAL_JOB_SECRET`, `JWT_SECRET`, `ORIGIN_SECRET`, `SMTP_USERNAME`, `SMTP_PASSWORD`. Optional: `ATTENDIFY_APP_PASSWORD`, `ATTENDIFY_SYSTEM_PASSWORD`.
   - Secrets for the admin panel: `CLOUDFLARE_API_TOKEN` (a token that can edit Cloudflare Pages) and `CLOUDFLARE_ACCOUNT_ID`.
   - Secret for mobile builds: `EXPO_TOKEN` (an access token from expo.dev).
3. Pushing to `main` runs `ci.yml`. It also runs `deploy-backend.yml` when `backend/` or `infra/aws/` changed, and `deploy-admin.yml` when `admin/` changed. `deploy-backend.yml` runs ruff and pytest, builds the image, runs `alembic upgrade head`, deploys the stack and hits `/api/v1/health`.

## 8. Build and publish the Android app (EAS)

One time:

```bash
cd mobile
npm ci
npx eas-cli login
npx eas-cli init               # links the project to your Expo account (updates app.json with a project id; commit it)
npx eas-cli env:create --name GOOGLE_MAPS_API_KEY --value '<your Google Maps key>' --visibility secret --environment preview --environment production
```

(The Maps key is read by `app.config.js` at build time. Without it, map views in the app will be blank.)

Build an installable APK (`preview` profile, `buildType: apk`, API URL already set in `eas.json`):

```bash
npx eas-cli build --platform android --profile preview
```

or run the GitHub workflow "Mobile build (EAS)" from the Actions tab. When it finishes, the log shows the build page and an artifact `.apk` URL.

Publish the download link:

1. Download the APK from the EAS build page. (EAS artifact links expire, so do not link to them directly.)
2. Create a GitHub Release (for example `v1.0.0`) and attach the APK. Copy the asset's URL (private repos: make a public release repo, or host the file on Cloudflare R2/any static host instead).
3. Edit `admin/public/download/latest.json`:

   ```json
   { "version": "1.0.0", "url": "https://github.com/<owner>/<repo>/releases/download/v1.0.0/attendify.apk", "updated": "2026-11-07" }
   ```

4. Commit and push to `main` (the admin workflow redeploys). Share `https://smartattendance.driptobhattacharyya.com/download` with staff. They must allow "install unknown apps" for their browser once.

iOS: needs the Apple Developer Program ($99/year). Then `npx eas-cli build --platform ios --profile production` and `npx eas-cli submit --platform ios` to TestFlight. Play Store (optional): `--platform android --profile production` produces an AAB; `eas submit --platform android` uploads it (Google Play developer account, one-time $25).

## 9. Smoke tests

```bash
D=https://smartattendance.driptobhattacharyya.com

curl -s  $D/api/v1/health                                    # {"status":"ok","database":"up"}
curl -s -o /dev/null -w "%{http_code}\n" $D/                 # 200 admin SPA
curl -s -o /dev/null -w "%{http_code}\n" $D/some/route       # 200 (SPA fallback)
curl -s -o /dev/null -w "%{http_code}\n" $D/download/        # 200 download page
curl -s -o /dev/null -w "%{http_code}\n" $D/api/v1/people/me # 401 (reached the API, needs a token)

# bypass check: the raw Lambda URL must refuse requests without the secret
curl -s -o /dev/null -w "%{http_code}\n" https://abcd1234.lambda-url.ap-south-1.on.aws/api/v1/people/me   # 403

# login (the account you created in step 6)
curl -s -X POST $D/api/v1/auth/login -H 'content-type: application/json' \
  -d '{"email":"<your e-mail>","password":"<password>"}'
```

A JSON body containing `access_token` means login works. Login also accepts `{"org_slug":"...","employee_code":"...","password":"..."}`. Finally, install the APK on a phone, sign in, and run a check-in at the office location.

## 10. Operations

- Logs: CloudWatch log group `/aws/lambda/attendify-api-api` (30 days retention).
- Uptime: point a monitor at `$D/api/v1/health` every 5 minutes; this also keeps a Lambda container warm.
- Scheduled jobs: see "Scheduled jobs" in `infra/aws/README.md`.
- Rotate a secret: update the GitHub secret and re-run `deploy-backend`. For `ORIGIN_SECRET`, also update the Cloudflare secret and redeploy the admin, ideally within the same minute.
- Roll back: `git revert` and push. Migrations only move forward; undo a schema change with a new migration.
- Backups: rely on the PostgreSQL provider's backups and test a restore once.

## 11. Costs

Prices are not verified here. Check each provider's pricing page before you commit. What costs money:

| Item | Notes |
|---|---|
| AWS Lambda | Free tier likely covers a small company; confirm. |
| ECR image storage | Small. Keep few images (see Housekeeping in `infra/aws/README.md`). |
| CloudWatch Logs | Ingestion and storage; 30-day retention is set in the template. |
| PostgreSQL provider | The largest line. Depends on provider and plan. |
| SMTP provider | Per-message pricing or free tier, depending on provider. |
| Cloudflare Pages, Functions, DNS | Free plan limits apply (see `infra/cloudflare/README.md`). |
| Domain | Yearly renewal. |
| EAS (Expo) builds | Free tier has a limited build allowance. |
| Apple Developer Program | Yearly fee, only if you ship iOS. |
| Google Play developer account | One-time fee, only if you publish on Play Store. |

Optional extras: Lambda provisioned concurrency (removes cold starts, costs per month) and a NAT gateway with a fixed IP for database allow-listing.

# Deployment runbook: Render + Supabase (staging first)

Preparation only. Nothing here has been deployed, no Render service or Supabase project was created, and no
credential exists. Follow it only when the release owner decides to stand up **staging**, after the gates in
"Before anything is created" are met. Owner: Nipun (N3). Companion files: `deploy/render.yaml` (template),
`docs/deploy/ENVIRONMENT.md` (variables), `docs/DOCKER.md` (images), `docs/CI.md` (quality gates).

Provider facts below were read from the official docs on 2026-12-14 and are marked **[verified]** with the page.
Everything else is **[assumption]** or **[pending]** (needs unmerged backend work) and must be confirmed.

## 1. Before anything is created (hard gates)

1. Milestones 5.4 (auth) and 5.5 (workspace lifecycle) are merged to `main`, and the backend owner confirms the
   hosted policy that replaces today's "localhost only" protections. **The API on `main` today has no login: it must
   never be reachable from the internet.**
2. Hosted execution stays disabled (5.3 fail-closed boundary) until milestone 5.12 acceptance.
3. CI is green on the release commit (`docs/CI.md`), including `docker`.
4. `docker/smoke_test.py --postgres` passes on the release commit.
5. The release owner has approved creating paid resources, in writing.

## 2. Target architecture

```
browser --HTTPS--> Render (TLS ends at Render's proxy)
                     |-- udyogsaathi-web   (Next.js, docker/web.Dockerfile)
                     |-- udyogsaathi-api   (FastAPI, docker/api.Dockerfile, 1 instance)
                                |
                                +--TLS--> Supabase Postgres via the shared pooler (Supavisor)
                                           runtime: restricted role, schema per workspace   [pending 5.2/5.3]
                                           auth control plane: separate restricted role     [pending 5.4]
                                           migrations: admin role, run manually             [pending]
WhatsApp: manual, owner-confirmed sending only (Click-to-Chat). No automated outbound delivery.
```

### Same-origin routing [pending decision]

The hosted design wants the dashboard and API on one origin (secure cookies without cross-site rules, no CORS).
Today the browser calls `NEXT_PUBLIC_API_URL` directly. Options, in order of preference:

| Option | How | Trade-offs |
|---|---|---|
| A. Next.js proxies `/api/*` to the API | `rewrites()` in `web/next.config.ts` to the API's internal URL; `NEXT_PUBLIC_API_URL=/api` | One public service. Needs Priyanshu's change and a path prefix agreed with Tarang. The API can be a private service (paid; free services cannot receive private-network traffic **[verified: render.com/docs/free]**). |
| B. One custom domain, path routing at a proxy | e.g. a small reverse-proxy service in front of both | Extra service to run. |
| C. Static-site rewrite to the API | Render static-site `routes` | Our dashboard is a Node server, not a static site; whether a rewrite to another service proxies content is **not stated** in the docs. Not recommended. |

Until this lands, staging can only run cross-origin (API CORS is `*` in cloud mode on `main`), which is acceptable
for a private, auth-less smoke at most. Decide A vs B with Tarang (API) and Priyanshu (web) before 5.9.

## 3. Render

**[verified]** (render.com/docs/blueprint-spec, /docker, /free, /deploys, /health-checks, /web-services,
/environment-variables, /disks, /rollbacks):

- A web service must bind `0.0.0.0` on `PORT` (default **10000**). Both images read `$PORT`.
- Docker services are built with **BuildKit**; `.dockerignore` is honoured. Dockerfile-specific ignore files
  (`docker/*.Dockerfile.dockerignore`) are **not mentioned** in the docs **[assumption: BuildKit honours them]**.
  Render builds from a git clone, so `.env` and `.venv` are absent anyway; verify on the first build by checking the
  image size and that `web/node_modules` was not sent.
- Environment variables are passed to Docker builds as build args (so `NEXT_PUBLIC_*` reach `next build`).
- TLS is terminated at Render's load balancer, which forwards plain HTTP to the service.
- Free instances: 0.1 CPU / 512 MB, spin down after 15 minutes idle (about a minute to wake), 750 hours per month,
  single instance, no persistent disk, no private-network inbound, may be restarted at any time. **Not suitable for
  the API.** Pre-deploy commands are for paid services only.
- Filesystem is ephemeral. A persistent disk disables zero-downtime deploys. The app needs no disk: all state is in
  PostgreSQL (`DATABASE_URL`). Never run with an empty `DATABASE_URL` on a host (in-memory data is lost).
- Zero-downtime deploys: the new instance must pass health checks; 60 s after it is live the old one gets
  **SIGTERM**, then **SIGKILL** after `maxShutdownDelaySeconds` (default 30, max 300).
- Health checks: HTTP 2xx/3xx within 5 s. During a deploy, traffic moves only when all new instances pass; after
  15 minutes of failing, the deploy is cancelled and the old version keeps serving. At runtime: 15 s of failures
  removes an instance from routing, 60 s restarts it.
- Rollback: Deploys page, "Rollback" reuses a previous build artifact and its env vars; a dashboard rollback turns
  auto-deploy off. Free services can roll back only to the two most recent deploys.
- `autoDeployTrigger`: `commit`, `checksPass` or `off`. The template uses `off`: deploys are manual.
- Regions include Singapore (closest to India).

**[assumption]** Render sets `FORWARDED_ALLOW_IPS=*` for Python services (listed among Python defaults on the
environment-variables page); whether `X-Forwarded-For` / `X-Forwarded-Proto` are sent is **not stated**. Login
throttling (5.4) and secure-cookie logic must not trust client IPs or scheme until this is verified on staging.

### Sizing **[assumption, verify with staging metrics]**

| Service | Plan in template | Why |
|---|---|---|
| API | `1c-2g` | Python + SQLAlchemy + google-genai, one uvicorn worker; agent runs are CPU-light but memory spikes on large prompts. `0.5c-512mb` is likely too tight. |
| Web | `0.5c-512mb` | `next start` for a small dashboard. Raise if memory alerts fire. |

Scale the API only after 5.8 (durable execution, quotas, restart safety); until then `numInstances: 1`.

## 4. Supabase

**[verified]** (supabase.com/docs/guides/database/connecting-to-postgres, /connection-management,
/platform/compute-and-disk, /platform/ipv4-address, /platform/billing-on-supabase, /pricing,
/database/postgres/roles, /platform/backups):

| Connection | Host : port | User | Use for |
|---|---|---|---|
| Direct | `db.<ref>.supabase.co:5432` | `postgres` (or a role) | Migrations, dumps. **IPv6 only** unless the paid IPv4 add-on (Pro+). |
| Shared pooler, session mode | `aws-<n>-<region>.pooler.supabase.com:5432` (copy from the Connect dialog) | `<role>.<ref>` | Persistent servers when direct is not reachable. IPv4. |
| Shared pooler, transaction mode | same host, `:6543` | `<role>.<ref>` | Many short connections. IPv4. No prepared statements, no session state (SET, advisory locks, LISTEN/NOTIFY, temp tables). |
| Dedicated pooler (PgBouncer) | `db.<ref>.supabase.co:6543` | `postgres` | Pro+ only, transaction mode. |

- `api/store_sql.py` already disables server-side prepared statements for PostgreSQL (`prepare_threshold=None`),
  so transaction mode is compatible on `main`.
- Use `sslmode=require` at least; `verify-full` with the CA certificate from Database settings is better. Turn on
  "enforce SSL" in Database settings.
- Custom roles connect through the pooler as `<role>.<ref>`. Create one restricted role per purpose (runtime,
  control plane, admin) **[pending: exact grants come from the 5.2-5.4 work]**.
- Percent-encode special characters in passwords inside URLs.

**[assumption]** Render's outbound connections are IPv4, so the direct IPv6 host may be unreachable from Render:
plan on the shared pooler for runtime and run migrations from a machine with IPv6 (or buy the IPv4 add-on).
Verify with a one-off connection test from staging before the first migration.

### Connection budget

| Compute | Max DB connections | Pooler max clients | Default pool size (per role) |
|---|---|---|---|
| Nano (Free) | 60 | 200 | 15 |
| Micro | 60 | 200 | 15 |
| Small | 90 | 400 | 15 |
| Medium | 120 | 600 | 15 |

SQLAlchemy's default pool is 5 connections + 10 overflow per process. One API instance therefore uses at most 15
pooler clients per role today; with schema-per-workspace on one role, the budget does not grow with workspaces.
Keep `instances x (pool_size + max_overflow)` well under the pool size for that role, leave headroom for
migrations and the dashboard, and revisit when 5.3's request-scoped access is merged **[pending]**.

### Plan limits

Free: 500 MB database, **paused after 1 week of inactivity**, 2 active projects, **no automatic backups**, 1-day
logs. Pro: daily backups kept 7 days; PITR is a paid add-on. **Free is fine for a throwaway staging; production
needs Pro** (no pausing, backups), plus `supabase db dump` exports before every migration on any plan.

## 5. Step-by-step: first staging deployment (when the gates in section 1 are met)

1. **Supabase (staging project, Singapore / Mumbai region).** Create it in the agreed organisation. Enforce SSL.
   Create the restricted roles from the backend's role script **[pending]**. Record the pooler host and roles in the
   team's secret store (not in git, not in chat).
2. **Schema.** Run the backend's migration step manually with the admin connection **[pending: command from 5.3]**.
   CI never migrates. Take `supabase db dump` first once data exists.
3. **Render blueprint.** Copy `deploy/render.yaml`, fill the PENDING items agreed by then, review it in a PR,
   then create the services from it in the Render dashboard (New, Blueprint, path `deploy/render.yaml`)
   **[assumption: the Blueprint path is selectable; otherwise copy it to the root on a release branch]**.
4. **Secrets.** Enter every `sync: false` value in the dashboard: `DATABASE_URL` (runtime role, pooler, `sslmode=require`),
   `OWNER_PHONE`, `UNIT_NAME`, later `GEMINI_API_KEY`. Keep `USE_FAKE_LLM=1`, `WHATSAPP_DRY_RUN=1` for the first deploy.
5. **Deploy manually** (autoDeploy is off) the API, then the dashboard with the API's URL.
6. **Run the staging acceptance checklist** (section 8). Only then switch `USE_FAKE_LLM=0` with a key, as a
   separate, recorded change.

## 5a. Free-tier staging with a keep-alive monitor (demo / staging only)

The team may run staging on free plans, with an external uptime monitor (e.g. any HTTP uptime service) pinging the
app so it does not sleep. What that fixes and what it does not:

| Problem | Fixed by pinging? | What to do |
|---|---|---|
| Render free web service spins down after 15 min idle **[verified: render.com/docs/free]** | Yes, with a ping every 5-10 min | Ping the API |
| Render free hours: 750 per workspace per month **[verified]**; one always-on service uses ~744 | **No: pinging two services exceeds it** and both get suspended until next month | Keep only the API awake (the dashboard may sleep, about 1 min to wake), or run both on one paid plan |
| Supabase Free pauses a project after 1 week of inactivity **[verified: supabase.com/pricing]** | Only if the ping reaches the database. `/health` does **not** query it | Ping a route that reads the database (today `GET /rates`). Once 5.4 puts it behind login, the backend must provide a read-only, unauthenticated database health route **[pending]**, that returns no data |
| 512 MB RAM / 0.1 CPU on Render Free **[verified]** | No | Expect slow agent runs; watch memory; move to `1c-2g` if it is restarted for memory |
| Render may restart free services at any time **[verified]** | No | An agent run in progress is lost until 5.8 (durable execution) |
| No automatic backups on Supabase Free **[verified]** | No | Scheduled `supabase db dump` (e.g. daily) to storage the team controls; test a restore once |

**[assumption]** Neither provider's docs, as read on 2026-12-14, forbid keep-alive pings; re-check their terms
before relying on it. Use this only for demo and staging data. **Production stays on paid plans** (Render paid
instance for the API, Supabase Pro): no sleeping, no pausing, daily backups.

## 6. Startup and shutdown

- API start: `uvicorn api.main:app --host 0.0.0.0 --port $PORT --workers 1 --timeout-graceful-shutdown 20`. The
  lifespan opens (and on an empty database creates and seeds) the store before `/health` answers; a database it
  cannot open stops the process (exit code 3, `StoreInitError` naming only the error class, never the URL), so
  Render keeps the previous version **[verified locally 2026-12-14 with an unreachable `DATABASE_URL`]**.
- API stop: SIGTERM, in-flight requests finish (max 20 s), the store closes its connections. `maxShutdownDelaySeconds:
  30` leaves margin before SIGKILL. Long agent runs are not resumable yet (5.8): a deploy during a run can cut it off.
- Dashboard: `next start` on `$PORT`; SIGTERM exits immediately (exit 143), it holds no state.
- Deploy order when the API contract changes: API first (backward compatible), then dashboard.

## 7. Monitoring, logs and secrets

- **Health:** Render HTTP health checks on `/health` (API) and `/activity` (web). External uptime check on the same
  paths every 5 minutes, alerting the release owner.
- **What to watch:** 5xx rate, `/health` latency, memory against the plan, restarts, Supabase connections in use vs
  pool size, database size against the plan limit, Gemini 429s / 503s (`AgentUnavailable`).
- **Log hygiene (already in the code):** phone numbers masked to the last 4 digits (`api/whatsapp.py mask_phone`),
  no message bodies, no tokens; `AgentUnavailable` returns our own message, never provider text.
- **Checklist before every release:** no `print`/log of `DATABASE_URL`, keys or full numbers in new code; secret
  scan green in CI; `.env` never in an image (smoke test); `NEXT_PUBLIC_*` contain nothing private; Render log
  streams (if added) go only to a destination the team controls; rotate any secret that appears in a log, a
  screenshot or a chat, immediately.

## 8. Staging acceptance checklist

- [ ] `GET /health` 200 over HTTPS; HTTP redirects to HTTPS.
- [ ] `GET /capabilities` shows `dry_run: true`, `simulation: false`, `assisted_import: false`.
- [ ] `POST /simulate/message` answers 404/403 (simulate is off).
- [ ] The dashboard loads, shows "Simulated / dry run", and loads the rate book from the API (no mock badge).
- [ ] Restart the API from the dashboard: data survives (PostgreSQL, not in-memory).
- [ ] Database connections from the API stay within the budget in section 4.
- [ ] No secret, full phone number or message body in Render logs after a test flow.
- [ ] Unauthenticated requests are refused on every protected route **[pending 5.4 policy tests]**.
- [ ] Session cookies are `Secure`, `HttpOnly`, `SameSite` as designed behind Render's proxy **[pending 5.4]**.
- [ ] Workspace isolation holds across two test workspaces **[pending 5.3/5.5 acceptance tests]**.
- [ ] Nothing was sent to WhatsApp (dry run log lines only).
- [ ] A rollback to the previous deploy works and the database is untouched.

## 9. Rollback

1. **Application:** Render, service, Deploys, "Rollback" on the last good deploy (reuses its build and env vars;
   turns auto-deploy off, which is already off). Do the API and dashboard separately; roll back the dashboard
   first if a contract change is involved.
2. **Configuration mistake:** restore the previous env var value, then redeploy the same commit.
3. **Database:** application rollbacks never touch the database. Migrations must be backward compatible for one
   release (expand, then contract later). If a migration must be undone: stop the API (scale to 0 or suspend),
   restore from the `supabase db dump` taken before the migration (or Pro daily backup / PITR), then deploy the
   matching application version. Practise this on staging before the first production migration.
4. **Leaked secret:** rotate it at the provider first, update it in Render, redeploy, then investigate.

## 10. Remaining integration requirements

| Item | Owner | Blocks |
|---|---|---|
| Hosted-execution gate, session/CSRF secrets, control-plane DB URL: names and semantics | Backend (Tarang) | Final `render.yaml`, staging |
| Hosted replacement for manual mode's localhost Host/Origin check (verified: `/health` with `Host: *.onrender.com` gets 403 in manual mode, so Render health checks would fail) | Backend | Any hosted `manual` mode |
| Migration command and restricted role grants (runtime, control plane, admin) | Backend | Supabase setup |
| Same-origin routing (option A or B) and `NEXT_PUBLIC_API_URL` | Web (Priyanshu) + backend | Secure cookies, 5.9 |
| `output: "standalone"` in `web/next.config.ts` (smaller image, faster deploys) | Web | Nice to have |
| Trusted-proxy / client-IP rules for throttling behind Render | Backend | 5.4 throttling on hosted |
| Pooler mode choice (transaction vs session) with request-scoped access | Backend | Connection budget |
| Durable execution before scaling or frequent deploys | Backend (5.8) | `numInstances > 1` |

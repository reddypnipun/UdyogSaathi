# Hosted staging runbook: Render and Supabase

Owner: Nipun (infrastructure). This reconciles Nipun's Docker and deployment template with the accepted hosted
backend and frontend through milestone 5.10. **Preparation only:** no cloud resource was created. The normal
`api.main:app` still has `HOSTED_ACTIVATION_ENABLED = False` and refuses `STORAGE_MODE=hosted`, even if an
environment variable or a test toggles a gate. Cloud staging needs the separate 5.11 provider verification and
the later explicit hosted activation decision. Do not apply `deploy/render.yaml` yet.

## Architecture and release boundary

Browser HTTPS -> one public Next.js web service -> same-origin `/api/*` route handler -> private FastAPI service
(`/*`, `/api` stripped) -> PostgreSQL. The API has one instance, one bounded durable worker pool, and a UTC clock
synchronized by the host. The web proxy forwards the session cookie, exact browser Origin, CSRF token and intended
workspace header. It does not expose the private API address to browser JavaScript. A `__Host-udyog_session` cookie
is Secure, HttpOnly, SameSite=Lax and Path=/; the browser can only set/use it through HTTPS on the web host. No
cross-origin browser API access is configured in hosted mode.

Three application database URLs have different roles and purposes:

| Variable | Role and endpoint | Application use |
|---|---|---|
| `CONTROL_ADMIN_DATABASE_URL` | **Non-superuser** control-schema owner, direct PostgreSQL only | Self-service registration and schema provisioning. No operator superuser credential in the app. |
| `CONTROL_RUNTIME_DATABASE_URL` | Restricted control role, transaction pooler | Sessions, membership, directory and job control state. |
| `WORKSPACE_RUNTIME_DATABASE_URL` | Restricted workspace role, transaction pooler | Workspace data and fenced writes. No control-schema grants. |

The runtime URL factories disable server-side prepared statements (`prepare_threshold=None`) and use request/transaction
scoped connections. No session-level `SET`, temporary table, session advisory lock or `LISTEN` is used in pooled
requests. The provisioner uses a transaction advisory lock on the **direct** connection. Verify the exact chosen
pooler and custom-role connection behavior in 5.11; a successful local PgBouncer test does not establish Supabase
feasibility.

> **Budget hold (2026-12-15):** the Render private-service path in this runbook requires paid compute and is not
> authorized under the absolute ₹0 out-of-pocket limit. Use the current feasibility decision in
> `docs/deploy/STAGING_5_11_5_12.md` section 8 before any operator step. This runbook remains a technical
> reference; no cloud resources have been created.

## Privileged operator procedure (not application startup)

1. Create a separate staging project and backup policy. Record the database name and the **direct** administrative
   endpoint. The operator keeps the bootstrap superuser credential outside Render and outside the application.
   Before changes, take a restorable database backup. Verify UTC time synchronization and that the API will have
   exactly one instance.
2. Using the privileged direct connection, create three distinct SCRAM login roles: a non-superuser owner, a
   restricted control runtime role and a restricted workspace runtime role. Revoke database TEMPORARY and CREATE on
   `public` from PUBLIC; grant database CREATE only to the owner. **Supabase:** TEMPORARY and CONNECT on its default
   `postgres` database must stay granted to PUBLIC (platform services need them), and the control and provisioning
   checks refuse a role that can reach TEMP, so hosted data needs a dedicated database where TEMPORARY is revoked;
   keep CONNECT for PUBLIC until the pooler experiment shows it can be narrowed. See
   `docs/deploy/STAGING_5_11_5_12.md`. Each role must be NOSUPERUSER, NOCREATEDB, NOCREATEROLE, NOREPLICATION,
   NOBYPASSRLS, NOINHERIT, with no membership in a more privileged role and an empty search path. Set passwords
   through a protected secret path, never a shell argument, SQL log or repository file. The local reference implementation and its identity checks
   are `api/tests/auth_pg_provision.py` and `api/tests/auth_pg_env.py`; cloud role creation must be reviewed against
   the provider's actual privilege model in 5.11.
3. Configure `CONTROL_ADMIN_DATABASE_URL` for that **owner** on the direct endpoint. With the approved application
   code and its CLI, execute these commands in order from a privileged operator shell. They are explicit steps,
   never startup hooks or Render pre-deploy commands:

   ```text
   python -m api.auth_admin migrate
   python -m api.auth_admin grant-control-role --role <control-runtime-role>
   python -m api.auth_admin install-authorization --runtime-role <workspace-runtime-role>
   python -m api.auth_admin check-privileges
   python -c "import os; from api.workspace_storage import make_runtime_engine; from api.authorization_sql import verify_authorization; e=make_runtime_engine(os.environ['WORKSPACE_RUNTIME_DATABASE_URL']); verify_authorization(e); e.dispose()"
   ```

   `migrate` creates or upgrades the **control schema to v3** (the released v2->v3 path); it refuses unknown,
   damaged or unstamped schemas. `install-authorization` creates/verifies the hardened `udyog_authz` SECURITY
   DEFINER functions and grants EXECUTE only to the workspace runtime role. `check-privileges` needs both restricted
   URLs and verifies exact effective control grants and workspace-role exclusion. Also call
   `api.authorization_sql.verify_authorization` using the workspace runtime engine before opening staging: that verifies
   function ownership, definition, search path and EXECUTE grants against the installed release. A mismatch blocks
   consequential writes; do not bypass it.
4. Set an initial operator account through `python -m api.auth_admin create-user --username <name>` (password is
   prompted securely). Provision a business or trial workspace with
   `python -m api.auth_admin provision-workspace --kind business|trial --runtime-role <workspace-runtime-role> --owner <name>`;
   optionally supply `--unit-name`, `--city` and `--gstin` for a business. Record the returned workspace ID, then
   verify it with `workspace-status --workspace-id <id>`. To add a member, use
   `add-membership --username <name> --workspace-id <id> --role member`. If an existing released workspace is v1,
   suspend it, run `migrate-workspace --workspace-id <id> --runtime-role <workspace-runtime-role>` to reach
   **workspace schema v2** and restore runtime grants, verify it, then reactivate it. Migration refuses unknown
   stamps and incompatible layout; do not manually edit its version counter. A newly provisioned workspace uses
   the current schema version. Public registration, when enabled, uses the same guarded provisioner atomically.
5. Configure the application variables in the host secret store. Set an exact HTTPS `UDYOG_PUBLIC_ORIGINS` entry
   for the web host, the three database URLs, `REGISTRATION_KINDS` plus all three explicit registration caps, and
   `AGENT_EXECUTION_ENABLED=1` plus provider/workspace/trial unit budgets, units per job and concurrency/queue
   limits. Choose values from the staging capacity plan; the code refuses missing values. Keep `USE_FAKE_LLM=1`,
   `WHATSAPP_DRY_RUN=1`, simulation/media/assisted routes off and market lookup off for the initial smoke. The
   production hosted activation constant remains False until its own release. Do not set a public activation env
   var: none exists.
6. Build the web image with `NEXT_PUBLIC_HOSTED_MODE=1`, `NEXT_PUBLIC_USE_MOCKS=0` and
   `NEXT_PUBLIC_API_URL=/api`. Set `UDYOG_API_INTERNAL_URL` at **web runtime only** to the private API root ending
   in `/`. It is not a `NEXT_PUBLIC_*` value. No database URL, provider key, password, token, full recipient or
   private service address is bundled into the frontend.

## Health, shutdown and release

- API `/health` answers 200 only after hosted startup verification and while control and workspace roles can each
  run a database probe and at least one configured worker is alive. It answers 503 on unavailable runtime or DB.
  Web `/api/health` traverses the same proxy; watch it with an external monitor. Render private services support only
  TCP health checks, so the template sets no API `healthCheckPath` (uvicorn binds only after the hosted lifespan
  succeeds), and the web service checks its own `/activity` page so an API outage never restarts the web service.
- The API image runs one Uvicorn worker. Uvicorn has a 20-second request drain; hosted runtime shutdown then stops
  and joins agent workers before disposing engines, with a total 30-second runtime deadline. The template reserves
  60 seconds for API shutdown. If work remains past the deadline, engines stay open rather than being disposed
  underneath an active request or worker; the host then terminates the process. Confirm the provider's actual
  signal and grace behavior in 5.11.
- Deploy web and API only after code activation and a green staging acceptance. Verify HTTPS, host-only cookie,
  exact Origin refusal, CSRF refusal, workspace header refusal, restricted pooled roles, schema versions, atomic
  function readiness, registration and quota caps, and no provider operation. Inspect logs for secret leakage.
- Roll back the web build first when a frontend/API contract changes, then API. Application rollback never
  reverses schema migrations. Stop traffic before restoring the database backup and deploy the matching release.
  Test rollback on staging. Never run the privileged migration commands automatically at each app restart.

## Local acceptance and CI

The ordinary `docker/smoke_test.py` retains the local in-memory/PostgreSQL paths. The genuine hosted suite uses
only the accepted disposable `udyogsaathi-pg-auth` and `udyogsaathi-pgbouncer-auth` containers. It checks their
identity, ACLs, ownership and cleanup report; it never touches the 5.2 PoC. Build the hosted web first, then:

```powershell
$env:NEXT_PUBLIC_HOSTED_MODE='1'; $env:NEXT_PUBLIC_API_URL='/api'; $env:NEXT_PUBLIC_USE_MOCKS='0'
cd web; npm run build; cd ..
.\.venv\Scripts\python.exe -m api.tests.auth_pg_provision preflight
.\.venv\Scripts\python.exe -m api.tests.auth_pg_provision up
.\.venv\Scripts\python.exe -m api.tests.auth_pg_provision run --pooled --suite browser
.\.venv\Scripts\python.exe -m api.tests.auth_pg_provision status
.\.venv\Scripts\python.exe -m api.tests.auth_pg_provision teardown
```

The browser suite uses installed Chrome via `playwright-core` (`UDYOG_ACCEPTANCE_CHROME` can select another
installed executable), a disposable local HTTPS certificate, actual Next production server, real HTTP, the
test-only `api.tests.hosted_test_server` entry point, FakeLLM and restricted PostgreSQL/PgBouncer roles. It mocks
only external providers and never opens the generated WhatsApp URL. The test entry point is excluded from the API
image and requires an explicit test marker, loopback origin, FakeLLM and dry run. The normal API entry point remains
closed. CI runs offline Python, frontend checks, both builds, Docker smoke and secret scan. The database/browser
suite is opt-in because it requires the guarded disposable environment and an installed browser; its run evidence
must be attached to the 5.10 acceptance.

## 5.11 provider verification gates

Confirm private-service routing and Blueprint field support, direct owner access, custom role support through the
chosen transaction pooler, role and function grants, exact TLS/Origin behavior, health and termination semantics,
NTP/UTC and budget sizing on an isolated staging provider setup. No Render or Supabase resource is created by 5.10.

## Client address for throttling

Login and registration throttle per client address (`api/auth.py`; IPv6 grouped by /64) and per username. The API
never reads forwarded headers itself; it uses the ASGI client address, which uvicorn rewrites from
`X-Forwarded-For` only for peers in `FORWARDED_ALLOW_IPS`. With `*`, uvicorn takes the **leftmost** entry, which a
browser can write. The web proxy therefore never relays the browser's `X-Forwarded-For`:

- `UDYOG_TRUST_EDGE_FORWARDED_FOR=0` (template default): no client address is sent. Every login and registration
  shares the web service's address bucket. This is safe (more throttling, never less) but one abusive client can
  delay sign-ins for everyone; the per-username bucket still limits guessing on each account.
- `UDYOG_TRUST_EDGE_FORWARDED_FOR=1`: the proxy sends exactly one value, the rightmost `X-Forwarded-For` entry,
  and only if it is a plain IP literal. Enable it only after 5.11 verifies on staging that the edge in front of the
  web service **appends** the connecting address (send a forged header and confirm the API buckets by the real
  address), and that the API is reachable only from the web service.

## Retained provider reference (Nipun, read from official docs on 2026-12-14)

Kept from the original runbook because the hosted design did not change these facts. **[verified]** items cite the
page read then; **[assumption]** items must still be confirmed in 5.11. Where the hosted design superseded a line,
the hosted rule above wins and the line is adapted here.

### Render

**[verified]** (render.com/docs/blueprint-spec, /docker, /free, /deploys, /health-checks, /web-services,
/environment-variables, /disks, /rollbacks):

- A web service must bind `0.0.0.0` on `PORT` (default **10000**). Both images read `$PORT`.
- Docker services are built with **BuildKit**; `.dockerignore` is honoured. Dockerfile-specific ignore files
  (`docker/*.Dockerfile.dockerignore`) are **not mentioned** in the docs **[assumption: BuildKit honours them]**.
  Verify on the first build that `web/node_modules`, `.env` and the API test-only entry point are absent.
- Environment variables are passed to Docker builds as build args (so `NEXT_PUBLIC_*` reach `next build`).
- TLS is terminated at Render's load balancer, which forwards plain HTTP to the service.
- Free instances: 0.1 CPU / 512 MB, spin down after 15 minutes idle, 750 hours per month, single instance, no
  persistent disk, **no private-network inbound**, may be restarted at any time. **Not suitable for the API**, and
  the hosted design needs a private (paid) API service. Pre-deploy commands are for paid services only (and the
  privileged migration steps above must never be one).
- Filesystem is ephemeral; the app needs no disk (all state is in PostgreSQL). A persistent disk disables
  zero-downtime deploys.
- Zero-downtime deploys: the new instance must pass health checks; 60 s after it is live the old one gets
  **SIGTERM**, then **SIGKILL** after `maxShutdownDelaySeconds` (default 30, max 300).
- Health checks: HTTP 2xx/3xx within 5 s. During a deploy, traffic moves only when all new instances pass; after
  15 minutes of failing, the deploy is cancelled and the old version keeps serving. At runtime: 15 s of failures
  removes an instance from routing, 60 s restarts it.
- Rollback: Deploys page, "Rollback" reuses a previous build artifact and its env vars; a dashboard rollback turns
  auto-deploy off. Free services can roll back only to the two most recent deploys.
- `autoDeployTrigger`: `commit`, `checksPass` or `off`. The template uses `off`: deploys are manual.
- Regions include Singapore (closest to India).

**[assumption]** Render sets `FORWARDED_ALLOW_IPS=*` for Python services; whether `X-Forwarded-For` /
`X-Forwarded-Proto` are sent is **not stated**. Throttling and secure-cookie behaviour must not trust client
addresses or scheme until verified on staging (see "Client address for throttling").

Sizing **[assumption, verify with staging metrics]**: API `1c-2g` (Python, SQLAlchemy, Argon2id hashing and the
agent worker pool; `0.5c-512mb` is likely too tight), web `0.5c-512mb` (`next start` plus the `/api` proxy; raise if
memory alerts fire). Keep the API at `numInstances: 1` (the hosted design assumes a single instance).

### Supabase

**[verified]** (supabase.com/docs/guides/database/connecting-to-postgres, /connection-management,
/platform/compute-and-disk, /platform/ipv4-address, /platform/billing-on-supabase, /pricing,
/database/postgres/roles, /platform/backups):

| Connection | Host : port | User | Use for |
|---|---|---|---|
| Direct | `db.<ref>.supabase.co:5432` | `postgres` (or a role) | Operator steps, owner URL, dumps. **IPv6 only** unless the paid IPv4 add-on (Pro+). |
| Shared pooler, session mode | `aws-<n>-<region>.pooler.supabase.com:5432` (copy from the Connect dialog) | `<role>.<ref>` | Persistent servers when direct is not reachable. IPv4. |
| Shared pooler, transaction mode | same host, `:6543` | `<role>.<ref>` | Hosted restricted runtime roles. IPv4. No prepared statements, no session state. |
| Dedicated pooler (PgBouncer) | `db.<ref>.supabase.co:6543` | `postgres` | Pro+ only, transaction mode. |

- Use `sslmode=require` at least; `verify-full` with the CA certificate from Database settings is better. Turn on
  "enforce SSL" in Database settings. Percent-encode special characters in passwords inside URLs.
- **[assumption]** Render's outbound connections are IPv4, so the direct IPv6 host may be unreachable from Render.
  `CONTROL_ADMIN_DATABASE_URL` must be direct (the provisioner's transaction advisory lock and DDL), so registration
  may need the IPv4 add-on, or stay disabled (`REGISTRATION_KINDS` empty) with operator provisioning from a machine
  with IPv6. Verify with a one-off connection test in 5.11.

Connection budget:

| Compute | Max DB connections | Pooler max clients | Default pool size (per role) |
|---|---|---|---|
| Nano (Free) | 60 | 200 | 15 |
| Micro | 60 | 200 | 15 |
| Small | 90 | 400 | 15 |
| Medium | 120 | 600 | 15 |

The single hosted API process holds at most 10 pooled clients per restricted role (control and workspace engines:
`pool_size=5` + `max_overflow=5` each). The owner (admin) engine uses NullPool in the bootstrap: one direct
connection per concurrent registration, held only for that operation and not pooled. Keep `instances x 10` under each role's pool size, and leave headroom for operator sessions and backups.

Plan limits: Free has a 500 MB database, is **paused after 1 week of inactivity**, 2 active projects, **no automatic
backups**, 1-day logs. Pro has daily backups kept 7 days; PITR is a paid add-on. **Free is fine for a throwaway
staging; production needs Pro**, plus `supabase db dump` exports before every migration on any plan.

### Free-tier staging with a keep-alive monitor (demo / staging only)

| Problem | Fixed by pinging? | What to do |
|---|---|---|
| Render free web service spins down after 15 min idle **[verified]** | Yes, every 5-10 min | Ping the web `/api/health` |
| Render free hours: 750 per workspace per month **[verified]** | **No: pinging two services exceeds it** | The hosted API must be a paid private service anyway |
| Supabase Free pauses after 1 week of inactivity **[verified]** | Yes now: hosted `/health` probes both runtime roles | Ping the web `/api/health` (it reaches the API's database probe) |
| Render may restart free services at any time **[verified]** | No | Durable jobs recover (5.8); an interrupted attempt is retried or reported |
| No automatic backups on Supabase Free **[verified]** | No | Scheduled `supabase db dump` to storage the team controls; test a restore once |

**[assumption]** Neither provider's docs, as read on 2026-12-14, forbid keep-alive pings; re-check their terms.
Demo and staging data only. **Production stays on paid plans.**

### Monitoring, logs and secrets

- **Health:** Render checks `/health` (API) and `/api/health` (web, hosted). An external uptime check on the web
  path every 5 minutes alerts the release owner.
- **What to watch:** 5xx rate, health latency, memory against the plan, restarts, pooled connections per role vs
  pool size, database size against the plan limit, 429s (quotas, throttling), job states `failed`/`interrupted`.
- **Log hygiene (already in the code):** phone numbers masked to the last 4 digits, no message bodies, no tokens,
  no database URLs; provider errors are replaced by our own messages.
- **Before every release:** no log of database URLs, keys, session tokens or full numbers in new code; secret scan
  green in CI; `.env` never in an image (smoke test); `NEXT_PUBLIC_*` contain nothing private; rotate any secret
  that appears in a log, a screenshot or a chat, immediately.

### Staging acceptance checklist (hosted)

- [ ] Web `/api/health` 200 over HTTPS; HTTP redirects to HTTPS; the API has no public URL.
- [ ] Hosted-refused routes (`/capabilities`, `/simulate/*`, `/market`, local decide, settings changes) answer 403.
- [ ] Login sets `__Host-udyog_session` with `Secure`, `HttpOnly`, `SameSite=Lax`, `Path=/`; wrong Origin, missing
      CSRF and a foreign workspace header are refused.
- [ ] Registration discloses mock verification; trial workspaces show fictional data and no outbound actions.
- [ ] Workspace isolation holds across two test workspaces; a member gets no owner controls.
- [ ] Throttling buckets by the real client address, or deliberately by one shared bucket (see above).
- [ ] Restart the API: data, sessions and queued jobs survive; shutdown leaves no worker or open transaction.
- [ ] Pooled connections stay within the budget above.
- [ ] No secret, full phone number or message body in Render logs after a test flow; nothing was sent to WhatsApp.
- [ ] A rollback to the previous deploy works and the database is untouched.

### Rollback detail

1. **Application:** Render, service, Deploys, "Rollback" on the last good deploy (reuses its build and env vars).
   Roll back the web service first if a contract change is involved, then the API.
2. **Configuration mistake:** restore the previous env var value, then redeploy the same commit.
3. **Database:** application rollbacks never touch the database. Migrations must be backward compatible for one
   release. To undo one: stop the API, restore the dump taken before the migration (or Pro backup / PITR), then
   deploy the matching application version. Practise this on staging before the first production migration.
4. **Leaked secret:** rotate it at the provider first, update it in Render, redeploy, then investigate.

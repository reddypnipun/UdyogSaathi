# 5.11-5.12: cloud staging and hosted acceptance (preparation)

Owner of record: Tarang (backend), on behalf of Nipun (infrastructure) and Priyanshu (web), whose runbook,
template and dashboard work this builds on. Prepared on 2026-12-15 after the 5.10 checkpoint `33604f1`.
**Azure for Students is activated with an initial $100 credit allocation, reported spend of $0 and spending limit On.**
The Malaysia West staging VM and Docker host are prepared; no application container is deployed. Remaining balance
and both P6 disk billing lines remain unverified. No deployment credential was generated, and
`HOSTED_ACTIVATION_ENABLED` is `False`. The operator
performs every dashboard and credential step. **Budget: ₹0
out of pocket. No paid service, subscription, add-on, automatic usage charge, or uncapped payment method is approved.**

> 2026-12-15 takeover correction: sections 2-7 below retain Claude's technical Supabase/Render investigation as
> historical preparation. Their paid Render private service, paid database fallback, payment-method step, and
> public-release assumptions are **withdrawn**. Do not execute that sequence. The current decision and next action
> are in sections 8-9. The VM preparation reported by the owner is recorded below; this handover does not
> authorize further cloud changes or staging activation.

## 0. Handover (read first; self-contained)

- **Repository:** branch `tarang/cloud-deployment`. 5.10 HEAD `33604f1` is followed by the accepted narrow-fix
  checkpoint `8ae2876` (exactly four implementation/test files). Uncommitted deployment work is in
  `deploy/render.yaml`, `docs/deploy/RUNBOOK.md`, this file and `deploy/azure/`. Never stage `.test_tmp/`,
  `.claude/`, `docs/MASTER_PLAN.md`, `docs/Tarang.md`, `.env*`, credentials, builds or test artifacts.
- **Accepted checkpoints:** `3a2c0ca` auth, `a731efc` onboarding, `0e38b73` contacts, `3f5cad3` hosted approvals +
  durable execution, `a151ff4` atomic authorization + tool allowlist, `0c58e87` hosted frontend, `9c93579` merge of
  main (Nipun PRs #52-#56, #60), `33604f1` 5.10 infrastructure (all local validation recorded in its message).
- **Remaining milestones:** first pass the ₹0 feasibility gates in section 8. The historical E0-E6 and hosted
  acceptance steps in sections 4 and 7 apply only after choosing a compliant host and separate activation review.
- **Decisions already made by the owner (Tarang):** the TEMP requirement is absolute; the default Supabase
  `postgres` database cannot be used if PUBLIC retains TEMP. A dedicated `udyog` database remains an experiment,
  not a selected host. The entire deployment must have **zero out-of-pocket cost** with a hard spending cap.
- **Two small fixes:** the test-only fake URL has the scanner's line-scoped exception; the hosted dashboard has a
  visible voice/market-unavailable notice and a focused test. Both were accepted and committed at `8ae2876`.
- **Azure status:** student credits obtained, spending limit On, Standard_B2als_v2 VM prepared. The owner must
  confirm remaining credit and complete VM/two-disk/IP/egress estimate before application deployment. See section 9.
- **Restrictions:** no push, merge, force-push, hard reset, stash, clean or history rewrite; commit only with the
  owner's approval, on this branch. `HOSTED_ACTIVATION_ENABLED` stays `False`; review any staging gate only after
  the ₹0 feasibility experiments pass. FakeLLM only, `WHATSAPP_DRY_RUN=1`, never open WhatsApp links or message
  anyone. Never print, log, commit or paste passwords, URLs with credentials, tokens or full phone numbers (mask to
  last 4). The agent never creates cloud resources or handles production credentials; the owner types secrets into
  provider dashboards / their own shell. Preserve the 5.2 PoC containers (`udyogsaathi-pg-poc`,
  `udyogsaathi-pgbouncer-poc`, network `udyog-poc-pgb-5-2b`). If any cleanup, identity or ownership gate refuses,
  stop and report; never bypass it. Tests: `pytest -q agent api engine shared` with `STORAGE_MODE` unset (no API
  keys); web: `npm test`, `npx tsc --noEmit`, `npm run lint`. Do not rerun the full suites unless code changes.
- **Ownership:** `web/` is Priyanshu's, `docs/deploy` and `deploy/` Nipun's, `api/` Tarang's; the owner has
  authorized work on their behalf; keep attribution.

Provider facts were read from official pages on 2026-12-15. **[V]** = verified there, **[C]** = community report
only, **[A]** = assumption, **[E#]** = settled only by the named staging experiment below. Local PgBouncer acceptance
does not prove Supabase (Supavisor) compatibility.

## 1. Provider facts that decide the design

### Render
| Fact | Status |
|---|---|
| Private services have no Free instance type; Free is limited to web services, static sites, Postgres and Key Value (render.com/docs/free) | [V] |
| Free web services can **send** private-network requests to paid services in the same region but cannot receive them (render.com/docs/free, /private-network) | [V] |
| Smallest paid instance `0.5c-512mb` $7/month; `1c-2g` $25/month; Hobby workspace $0 + compute, private services allowed on Hobby (render.com/pricing) | [V] |
| Free web: 0.1 CPU / 512 MB, spins down after 15 idle minutes, about one minute to wake, 750 instance hours/month, may restart at any time | [V] |
| Internal address `<host>:<port>` from the service's Connect > Internal tab; scheme may need to be explicit (`http://`) | [V] |
| **Private services support only TCP health checks**; HTTP `healthCheckPath` is for web services (2xx/3xx within 5 s; 15 s failing removes from routing, 60 s restarts; deploy cancelled after 15 min) | [V] |
| SIGTERM to the old instance 60 s after the new one is live, SIGKILL after `maxShutdownDelaySeconds` (default 30, max 300); zero-downtime without a persistent disk | [V] |
| **No outbound IPv6** from Render (render.com article on connecting to Supabase) | [V] |
| The edge **appends** to `X-Forwarded-For` and does not strip client-sent values | [C] -> [E5] |
| `FORWARDED_ALLOW_IPS=*` default for Python native runtimes (older docs snapshot; our API is a Docker service) | [A] -> [E5] |
| Blueprint accepts `plan: 0.5c-512mb` / `free` identifiers for these services | [A] -> [R2] |

### Supabase
| Fact | Status |
|---|---|
| Free: $0, 500 MB database, **paused after 1 week of inactivity**, 2 active projects, **no automatic backups**, 1-day logs, Nano compute (60 DB connections, pooler 200 clients, pool size 15 **per role**) | [V] |
| Pro: from $25/month with $10 compute credit (Micro), 7 daily backups, PITR from $100/month | [V] |
| Direct connection is **IPv6** unless the Pro-only IPv4 add-on (not dual-stack); the **shared pooler is always IPv4**, session mode 5432, transaction mode 6543 | [V] |
| Custom roles through the shared pooler log in as `<role>.<project-ref>`; transaction mode has no prepared statements and no session state | [V] |
| SCRAM passwords required; a past `rolvaliduntil` breaks pooler auth; MD5 rejected | [C] |
| After a password change the pooler briefly caches old credentials; rotate by creating a new role and migrating | [V] |
| `postgres` owns the `postgres` database and `public` schema; **CONNECT and TEMPORARY on the `postgres` database must stay granted to PUBLIC** (Supabase services need them) | [V] |
| `noinherit` does not affect PUBLIC grants; extensions such as `pg_net` can grant more to PUBLIC | [V] |
| Additional databases can be created and named in pooler URLs (`/<database>`); the dashboard, Auth, Storage and Data API work only on `postgres` | [V] |
| Custom-role pooler authentication to a database other than `postgres` | [C: reported failures] -> [E2] |
| Default PostgreSQL major version for new projects | not stated -> [E0] |

## 2. Genuine incompatibility found (decision needed before E4)

`api.auth.build_hosted_runtime` calls `verify_control_privileges` at hosted startup, and registration calls
`verify_provisioning_boundary`. Both **refuse** a role that can reach TEMPORARY on the database (5.4 closure: a
temporary relation could shadow an unqualified name; on a transaction pooler a temp table survives on a shared
server connection). On Supabase's `postgres` database PUBLIC must keep TEMPORARY, and PostgreSQL cannot exclude one
role from a PUBLIC grant. **The current code would refuse to start against Supabase's `postgres` database.**
(The workspace runtime check treats TEMP as a warning only.)

| Option | Security | Cost | Proven by |
|---|---|---|---|
| **A (recommended). Dedicated database `udyog` in the project** where `postgres` (its owner) revokes TEMPORARY from PUBLIC. No code change; the 5.4 closure holds. | unchanged | $0 | E1-E4 |
| A2. Same, but if the shared pooler cannot authenticate custom roles to `udyog`: Pro + IPv4 add-on and direct connections (our pools fit: 10 + 10 per role + NullPool owner, under 60). | unchanged | $25/month + add-on (price not stated on the pages read) + Render $7 | E2 fallback |
| B. Downgrade TEMP to a warning for the control and provisioning roles. **Rejected by the owner (2026-12-15).** | weaker | $0 | - |
| C. Another PostgreSQL host where we own the database and run our own transaction pooler. | unchanged | not researched | - |

## 3. Smallest viable secure architecture (option A)

```
browser --HTTPS--> Render web, Free (Next.js, NEXT_PUBLIC_HOSTED_MODE=1; same-origin /api route)
                     | private network (free web may send to a paid service, same region)
                     v
                   Render private service 0.5c-512mb, $7/month (FastAPI, 1 uvicorn worker, 1 instance)
                     | TLS, IPv4 shared pooler (Supavisor)
                     v
                   Supabase Free project, database `udyog` (not `postgres`)
                     owner        -> session pooler   :5432  (registration provisioning only)
                     control role -> transaction pooler :6543
                     workspace role -> transaction pooler :6543
```

Monthly cost: **about $7** (Render API instance, prorated by the second; web and database free). Why paid: the API
must be a private service (no public URL; the web proxy is its only client) and private services have no Free
type. Making the API a public Free web service instead would expose it to the internet and lose the private-network
boundary the proxy design relies on; that is not proposed. Staging caveats accepted: the web service sleeps (about a
minute to wake), Supabase Free pauses after a week without traffic and has no backups (run `pg_dump` of `udyog`
manually). **Production needs Supabase Pro and an always-on web instance ($7) at least.**

Connection budget: per role at most 10 pooled clients (control and workspace engines: `pool_size=5`,
`max_overflow=5`), against a per-role pool size of 15 and 60 database connections on Nano.

## 4. Experiments (each a recorded pass/fail; stop at the first failure)

| Id | Experiment | Pass condition |
|---|---|---|
| E0 | Create the Free project in an India-near region; record PostgreSQL version and pooler host | PG >= 15 |
| E1 | As `postgres`, `CREATE DATABASE udyog;` then `REVOKE TEMPORARY ON DATABASE udyog FROM PUBLIC;` | both succeed |
| E2 | Create a throwaway SCRAM login role (no grants beyond CONNECT); connect as `<role>.<ref>` to `/udyog` through **transaction (6543) and session (5432)** pooler with `sslmode=require`; run `SELECT current_user, current_database()` | both modes authenticate and report `udyog`; else option A2 or a decision |
| E3 | With PUBLIC CONNECT kept, confirm `has_database_privilege('<role>','udyog','TEMPORARY')` is false for the three real roles | false |
| E4 | Operator CLI through the pooler: `migrate`, `grant-control-role`, `install-authorization`, `check-privileges`, then `verify_authorization` on the workspace runtime URL | all pass, no problems listed |
| E5 | Render: deploy the stack with hosted still refused, confirm the web proxy reaches the private API (`/api/health` answers 503 "hosted unavailable" or the API refusal, not a proxy 503); then send `X-Forwarded-For: 203.0.113.1` and record what the API's request sees (via a temporary log line in a throwaway branch, never committed) | edge appends the real address last |
| E6 | SIGTERM behaviour: redeploy the API during a long request and a queued job; confirm drain and no engine disposal under work in logs | clean shutdown lines |

## 5. Operator setup sequence (you perform each step; nothing is invented here)

**Supabase**
1. Create a Supabase organisation/project for staging only (Free plan, Singapore or Mumbai region). Generate the
   `postgres` password in the dashboard and keep it only in your password manager. Enable "Enforce SSL".
   Record the project ref, pooler host and PG version (E0). Do not enable `pg_net` or other extensions.
2. In the SQL editor (runs as `postgres`): E1 (`CREATE DATABASE udyog;`, then connected to `udyog`:
   `REVOKE TEMPORARY ON DATABASE udyog FROM PUBLIC; REVOKE CREATE ON SCHEMA public FROM PUBLIC;`).
3. Create three roles **without passwords in SQL text** (choose your own names; examples are placeholders):
   ```sql
   CREATE ROLE <owner_role>   LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
   CREATE ROLE <control_role> LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
   CREATE ROLE <runtime_role> LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
   ALTER ROLE <owner_role>   SET search_path = '';
   ALTER ROLE <control_role> SET search_path = '';
   ALTER ROLE <runtime_role> SET search_path = '';
   GRANT CREATE ON DATABASE udyog TO <owner_role>;
   ```
   Set each password from your own machine with `psql` connected as `postgres` through the session pooler, using
   `\password <role>` (the verifier is computed client-side; the password never appears in SQL text or logs).
   Use long random passwords from your password manager; never reuse the `postgres` password.
4. Run E2 with the real roles and E3.
5. From your machine (IPv4 session pooler, `sslmode=require`), with only these variables set in that shell:
   `CONTROL_ADMIN_DATABASE_URL` (owner, session pooler, `/udyog`), `CONTROL_RUNTIME_DATABASE_URL` and
   `WORKSPACE_RUNTIME_DATABASE_URL` (transaction pooler, `/udyog`):
   ```text
   python -m api.auth_admin migrate
   python -m api.auth_admin grant-control-role --role <control_role>
   python -m api.auth_admin install-authorization --runtime-role <runtime_role>
   python -m api.auth_admin check-privileges
   python -c "import os; from api.workspace_storage import make_runtime_engine; from api.authorization_sql import verify_authorization; e=make_runtime_engine(os.environ['WORKSPACE_RUNTIME_DATABASE_URL']); verify_authorization(e); e.dispose()"
   ```
   Then `create-user`, `provision-workspace --kind trial|business --runtime-role <runtime_role> --owner <name>` and
   `workspace-status` for fictional staging accounts only. Close the shell (the variables go with it).

**Render**
6. Create a Render workspace on the Hobby plan and add a payment method (the private service is paid).
7. New > Blueprint from this repository, path `deploy/render.yaml`, region Singapore (Render validates plan
   identifiers here: R2). Enter every `sync: false` value in the dashboard only. Keep the template values
   `USE_FAKE_LLM=1`, `WHATSAPP_DRY_RUN=1`, `WHATSAPP_OUTBOUND_MODE=manual`, simulate/assisted/media `0`,
   `STT_PROVIDER=fake`, `MARKET_FX_SOURCE=off`, `UDYOG_TRUST_EDGE_FORWARDED_FOR=0`. Leave `GEMINI_API_KEY` empty.
   Registration caps small (for example accounts/workspaces 20, trial 10) and agent budgets small.
8. Deploy the **API first**, copy its Connect > Internal address into the web service's `UDYOG_API_INTERNAL_URL` as
   `http://<host>:<port>/`, then deploy the web service. Put the web service's exact `https://...onrender.com`
   origin into the API's `UDYOG_PUBLIC_ORIGINS` and redeploy the API.
9. Until the staging gate (section 6) is in a release, the API **refuses** `STORAGE_MODE=hosted` and the private
   service will fail its start: that is expected and is E5's first observation. Do not change it from the dashboard.

**Secrets**: only the provider dashboards and your password manager. Never in git, chat, screenshots, shell history
(`$env:` in a shell you close; no command-line passwords), CI or `NEXT_PUBLIC_*`. Rotate anything exposed at once:
create a new role, move the URL, drop the old role (pooler credential caching makes in-place rotation flaky).

**Rollback / cleanup**: suspend the Render services (stops billing for compute), roll back from Deploys, or delete the
services; `DROP DATABASE udyog` and `DROP ROLE` the three roles in Supabase, or pause/delete the staging project.
Application rollback never touches the database; dump `udyog` before any migration.

## 6. Activation boundary (implemented; image-scoped, not a production switch)

Today: `HOSTED_ACTIVATION_ENABLED = False` (code constant) and `api.main.lifespan` calls `refuse_hosted_startup()`
whenever `STORAGE_MODE=hosted`. The test-only `api.tests.hosted_test_server` is excluded from the image
(`**/tests/` in `docker/api.Dockerfile.dockerignore`; the smoke test checks no tests are inside).

**Implemented staging gate** (`api/staging_activation.py`, `api/staging_main.py`; Dockerfile `staging` target):
1. `docker/api.Dockerfile` has a named `staging` target that writes the full Git SHA into a root-owned `0444`
   `/opt/udyog/staging-release` marker, refuses any value that is not exactly 40 lowercase hex characters, and runs
   `uvicorn api.staging_main:app --lifespan on --workers 1`. The **last** stage is `FROM runtime AS production` with
   `api.main:app`, no marker and the closed guard, so it remains the default build target.
2. `staging_lifespan` refuses a second open gate, reads the marker, runs `validate_staging` **before** any engine,
   worker or listener exists, and only then opens `HOSTED_ACTIVATION_ENABLED` for this process and delegates to
   `workspace_context.hosted_lifespan`.
3. `validate_staging` requires `STORAGE_MODE=hosted`, `UDYOG_STAGING_ONLY=1`, `UDYOG_STAGING_RELEASE` equal to the
   marker, one exact `https://<UDYOG_HOSTNAME>.cloudapp.azure.com` origin, the ingress allowlist (one operator
   `/32` plus a bounded `<UDYOG_TESTER_CIDRS>` list of public `/32` hosts), three distinct `udyog` URLs
   (`owner@postgres:5432`; `control`/`workspace@pgbouncer:6432`; never `postgres`/`udyog_operator`),
   `USE_FAKE_LLM=1`, `WHATSAPP_DRY_RUN=1`, manual outbound, simulation/assisted/media off, fake STT, market off,
   no provider credential, explicit registration caps and the bounded agent policy.
4. `build_from_environment(start_workers=False)` verifies control v3, control-role privileges, workspace-role
   exclusion, the provisioning boundary and the atomic authorization functions; then the workspace runtime role and
   **every** workspace directory entry are checked, and only then does exactly one worker start. Any failure closes
   the runtime (engines and workers) and the process exits without a listener.
5. `python -m api.staging_activation --check-ingress` is the operator preflight for the allowlist only: no database,
   no provider, no application startup.
6. Tests: `api/tests/test_staging_activation.py` covers rows 1-10 (and 14) of the matrix in
   `deploy/azure/README.md`, plus the Dockerfile entry point, startup ordering, worker cleanup and the Caddy
   direct-peer/403 boundary. The production constant stays `False`; no environment variable alone can open it.

**Public-release gate (separate later commit and decision):** set `HOSTED_ACTIVATION_ENABLED = True` only after the
staging acceptance below passes, backups exist, quotas and isolation are re-verified, and the owner authorizes it.
Real Gemini (`USE_FAKE_LLM=0`) and any non-dry-run delivery each need their own explicit authorization after that.

## 7. Hosted acceptance plan (staging, FakeLLM, fictional data, no WhatsApp)

Already proven locally by genuine browser (5.10): registration both kinds, login/logout, restoration, cookie flags,
Origin/CSRF/workspace refusals, contact create, stale revision, permission attest/withdraw, approval with reviewed
revision and stale review, explicit manual link (never opened), owner report, audit, durable job with reload and
idempotent retry, trial isolation, member restrictions and switching. Repeat these once on staging (same script,
`UDYOG_ACCEPTANCE_ORIGIN=<staging origin>`, after adding a staging mode that skips local servers and seeding).

| Gap from 5.10 | Existing automated coverage | Staging browser step needed |
|---|---|---|
| Contact editing, phone-validation errors | backend `test_contacts*` (422, revisions) | **yes**: edit a contact, enter an invalid number, see the 422 message, no change saved |
| Owner business contact | `test_contacts.py::test_owner_contact_is_workspace_specific_and_trial_cannot_set_one`, `test_contacts_pg` | **yes**: set owner phone in business; trial shows refusal |
| Missing contact | backend 404 path | **yes**: open a deleted/foreign id via URL state; "not found" shown, no crash |
| Approval rejection | `actions.test.ts` (trial may reject) | **yes**: reject a fictional approval; status and audit show rejected; no link action |
| Link refusal after withdrawal | `test_hosted_approvals` withdrawal tests, `test_hosted_pg::test_r3_*` | **yes**: approve, withdraw permission, request link -> refusal message; no URL |
| Job cancel / fail / interrupt | `test_hosted_execution` cancel and shutdown tests, `test_hosted_pg::test_x5_*` | cancel: **yes** (UI). fail/interrupt: backend only (cannot be forced deterministically through the UI without a test hook) |
| Successful completion while polling | backend job tests | **yes**: submit, wait for `succeeded` with FakeLLM, result link appears |
| Quota (429) / unavailable (503) | `test_hosted_execution` quota, `test_hosted_pg::test_x1_*` | **yes** for 429: staging trial budget small (e.g. 1 job) -> second submission shows quota message; 503: unit-level only |
| Session expiry during use | `runtime.test.ts` expiry, `test_auth_http::test_sessions_expire_server_side` | **yes**: revoke the session server-side (operator CLI or log out in a second tab), next action returns to login |
| Network interruption | `runtime.test.ts` (network loss preserves account) | **yes**: browser offline mode during a poll, then online: same job, no second submission |
| Switching with requests in flight | `runtime.test.ts` stale-response tests, `test_auth_http` tab switching | **yes**: member switches workspace while a job poll is pending; old workspace data never appears |
| Hosted voice and market unavailable | backend only: `test_hosted_authz` e1/e3/e5 (tools not offered, `/market` 403). **The hosted UI shows no notice** (`web/src/components/hosted/` has none): a 5.9 requirement gap to fix before staging | **yes, after the UI fix**: visible "not available in the hosted service" text; `/api/market` returns 403 |

Deterministic fixtures: usernames `stg-owner-NNN`, `stg-member-NNN`, `stg-trial-NNN`; unit names prefixed
"Fictional"; phone numbers from the reserved fictional range already used in tests; FakeLLM scripted reply; one
seeded approval per business workspace created through the operator path. After acceptance: export results, then
delete the staging accounts (or drop `udyog`) and record the cleanup.

## 8. ₹0 deployment reassessment (current decision; supersedes sections 2-7)

No paid Render private service, Supabase Pro/IPv4 add-on, paid VM, pay-as-you-go upgrade, or uncapped card is
approved. Free tiers are suitable for **staging experiments**, not an availability promise. All provider facts below
were checked against official documentation on 2026-12-15; application fit and provider SQL privileges remain to be
measured. Keep `HOSTED_ACTIVATION_ENABLED = False`; this document does not authorize cloud creation or activation.

### Ranked paths and recommendation

1. **Azure for Students, one Linux VM, private Postgres and PgBouncer, existing Docker/same-origin proxy** is the
   preferred *architecture* because it changes the accepted application least. The offer requires eligible student
   status, no card, and includes $100 credit for 12 months. The spending limit must remain **On**; it stops and
   deallocates resources when credit is exhausted. Its included B1s/B2ats v2/B2pts v2 shapes each have only 1 GiB
   RAM, which is a serious fit risk for Next.js, FastAPI, Postgres, PgBouncer and the OS together. A larger VM would
   consume finite student credit, so only a portal estimate showing the complete VM, managed OS disk, public IP,
   backup storage and egress within the remaining credit and hard cap could justify a short staging run. Persistent
   Postgres volume, restricted roles, local-only API/DB ports, TLS reverse proxy, UTC sync, backups off the VM,
   health checks and bounded shutdown are required. A credit-exhaustion shutdown is expected, not an invitation to
   remove the cap. [Azure offer](https://azure.microsoft.com/en-us/pricing/offers/ms-azr-0170p/),
   [VM sizes](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/general-purpose/bv1-series),
   [spending limit](https://learn.microsoft.com/en-us/azure/billing/billing-spending-limit).
2. **Oracle Always Free A1 ARM VM** is the strongest zero-recurring-cost compute fallback if an account and A1
   capacity are available. The official allowance is 2 OCPU/12 GiB total, 200 GB block volumes, and 1,500 OCPUh /
   9,000 GBh monthly. It can run the same private Postgres/PgBouncer and proxy topology after ARM image validation.
   Account signup may require a card for verification (Oracle says it is not charged absent upgrade), so the owner
   must decide whether that is compatible with the ₹0/no-personal-payment constraint. A1 capacity is not guaranteed
   and idle instances can be reclaimed; never upgrade to pay-as-you-go. Verify boot-volume size, backups, egress
   allowance, public IPv4 and firewall before provisioning.
   [Oracle Free Tier](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier.htm),
   [Always Free resources](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm).
3. **One combined Render Free web service plus a Free managed PostgreSQL provider** is an experiment, not a
   deployment recommendation yet. The single public service would run Next.js and an internally bound FastAPI;
   the existing `/api` proxy, exact Origin, secure cookies, CSRF and workspace headers stay intact. Render Free has
   0.1 CPU/512 MB RAM, sleeps after 15 minutes idle, may restart, has ephemeral disk, and cannot run a separate
   Free private service or persistent worker. SQL jobs survive only if the database persists; in-flight work must
   recover by lease/fencing after cold start. No payment method may be added: Render says excess bandwidth then
   suspends Free services rather than billing. A **Linux cgroup measurement of the combined hosted application**
   under browser acceptance, including cold start, idle, job execution and SIGTERM, must fit 512 MB/0.1 CPU with
   margin before this path proceeds. The current Windows environment lacks the Docker CLI, so that measurement is
   **not yet recorded**; no inference from frontend build success is valid.
   [Render Free](https://render.com/docs/free), [plan limits](https://render.com/docs/compute-plans).
4. **Free managed Postgres choices** are database components, not complete deployment paths. Supabase Free offers
   500 MB and can pause after a week of low activity; its default `postgres` database must retain PUBLIC TEMP,
   which fails our accepted privilege gate. Only a dedicated database with TEMP revoked and custom-role login
   through both pooler modes can qualify (E1-E4 below); no paid IPv4 fallback. Neon Free offers 1 GB, 100 CUh and
   5 GB transfer per project/month, direct and PgBouncer transaction endpoints, and SQL-created restricted roles.
   It suspends a project at quota rather than billing. Our durable worker polls every 1 second by default; if this
   keeps Neon awake at its minimum 0.25 CU, continuous 30-day operation would use ~180 CUh, exceeding Free's 100.
   The actual wake/suspend behavior and accepted privilege checks must be measured. No plan upgrade is a ₹0
   fallback. [Supabase Free](https://supabase.com/docs/guides/platform/billing-on-supabase),
   [pause policy](https://supabase.com/docs/guides/platform/free-project-pausing),
   [Neon limits](https://neon.com/docs/introduction/plans),
   [restricted roles](https://neon.com/docs/manage/roles),
   [transaction pooling](https://neon.com/docs/connect/connection-pooling).

### Exact feasibility experiments (all fictional data; no providers/messages)

| ID | Action | Pass condition / stop rule |
|---|---|---|
| Z0 | Owner checks Azure for Students subscription, spending limit **On**, credit, eligible VM quotas and region; no resource creation. | No card or uncapped plan. Otherwise stop Azure path. |
| Z1 | Locally run the accepted stack under Linux cgroup limits; record per-process RSS, cgroup peak memory, CPU throttling, cold start, job latency, disk growth, restart and SIGTERM. Test 512 MB/0.1 CPU (Render) and 1 GiB/eligible Azure shape. | Complete genuine browser acceptance with safe margin and no OOM or lost admitted job. Otherwise reject that size. |
| Z2 | Use Azure portal estimate for one VM, OS/data disks, public IP, outbound traffic and backup storage in the chosen region; inspect spending limit and alerts. | Within available credit for the planned duration with hard limit still On. No Marketplace item outside credit. |
| Z3 | On a disposable **Free** Supabase project only, run historical E0-E4 against dedicated `udyog`, direct/session provisioning and transaction runtime URLs, including `check-privileges` and authorization verification. | Every role lacks TEMP; restricted role/pooler/function checks pass. Otherwise reject Supabase; no paid add-on. |
| Z4 | On a disposable **Free** Neon project only, create roles by SQL without granting `neon_superuser`, use Neon's protected password workflow, revoke PUBLIC TEMP, run direct owner and pooled runtime migrations, `check-privileges`, and authorization verification. Measure one-second worker polling over a representative window. | All accepted privilege/function checks pass and projected CUh stays under 100/month. Otherwise reject Neon. |
| Z5 | If Azure fit/cost fails, verify Oracle A1 availability and Always Free labels without upgrade, build both Docker images for ARM, and repeat Z1 plus backup/firewall/shutdown checks. | A1 capacity and all resources remain Always Free; no payment exposure. Otherwise stop. |
| Z6 | Only after a viable zero-cost path and a separate staging activation review: deploy FakeLLM/dry-run staging, run section 7 browser acceptance, secure proxy checks, worker recovery and cleanup. | All evidence recorded; hosted production guard remains False. |

**Next dashboard check for the owner:** Azure for Students is active. Open **Azure Portal → Subscriptions → Azure for
Students → Overview** and verify **Spending limit: On** and the remaining credit. Inspect the candidate region's VM
quota and the full VM/disk/public-IP/egress estimate; do not create resources or add a payment method. Share only
the nonsecret sizing and cost facts.

The pre-existing `deploy/render.yaml` is a **paid, historical staging template** and must not be applied under this
budget. The same applies to its steps in `docs/deploy/RUNBOOK.md`. Their technical findings and Nipun's attribution
remain preserved pending a zero-cost architecture decision.

## 9. Azure preparation after student-credit activation (current 5.11 state)

- **Checkpoint:** `8ae2876` commits only the accepted scanner and hosted-notice changes. No deployment file has been
  staged or committed. `HOSTED_ACTIVATION_ENABLED` remains False.
- **Docker:** the CLI is installed at
  `C:\Users\hiimt\AppData\Local\Programs\DockerDesktop\resources\bin\docker.exe` (client/server 29.10.1,
  Compose 5.8.1). Original 5.2 PoC Postgres and PgBouncer were observed running and left intact.
- **Earlier disposable lower-bound probe:** three cached local-mode images (Next.js, FastAPI, PostgreSQL 17) consumed
  ~254 MiB aggregate at idle; a 15-second, eight-client bounded load completed 5,011 web and 1,038 API HTTP 200
  requests and peaked at 326.2 MiB and 313% of one CPU. A separate PgBouncer 1.26.1 process consumed 7.43 MiB
  idle. This is **not** a hosted PG16/Argon2/workspace/worker measurement; it cannot qualify a VM size. The existing
  cached web image was compiled for a different local API port, so the smoke harness reported 22 passed / 1 failed
  on that compiled-port assertion; this is a stale-image test setup mismatch, not a hosted application defect.
  The disposable project (`udyogsaathi-smoke-d2f36c`) and its volume/network, plus the separate benchmark
  PgBouncer, were removed after identity checks; zero benchmark containers remain. The 5.2 PoC still runs.
- **Genuine hosted sizing:** the accepted disposable PostgreSQL 16/PgBouncer harness, test-only API image,
  rebuilt `/api` hosted web and a local Linux-container TLS proxy passed 3/3 memory/CPU budget cases. Idle sampled
  277/293/287 MiB, active sampled 305/333/320 MiB, sum of individual cgroup peaks 377/404/392 MiB for 1/2/4
  GiB scenarios; zero OOM kills. Business registration/login exercised Argon2, workspace provisioning, 16
  concurrent authenticated reads and FakeLLM execution; a queued job admitted while API was stopped was claimed
  after restart. API stopped in 1.2-1.7 s. The 1-core scenarios throttled substantially. App caps were per
  container, PG/PgBouncer uncapped, Ubuntu/Docker reserve 512 MiB planning only; the test proxy was Python, not
  Caddy, and the database was tmpfs rather than an Azure managed disk. See `deploy/azure/BENCHMARK_5_11.md`.
  **Smallest defensible staging candidate:** 2 vCPU / 4 GiB (B2s or B2als v2), conditional on regional quota,
  complete credit estimate and later Azure-host verification. The owner has now provisioned B2als_v2 in
  Malaysia West; see the provisioned-host update below.
- **Prepared architecture:** `deploy/azure/compose.yaml`, `Caddyfile`, `pgbouncer.ini`, benchmark helpers and
  `README.md` reuse the accepted images, isolate internal `front`/`app`/`data` networks from Caddy's outbound
  `edge`, expose only Caddy 80/443, persist PG16
  on a managed data disk, require encrypted off-VM backups and leave the API startup guard closed. No dedicated
  backup disk exists; short-retention local backups share the data disk only if every dump is exported and
  restore-tested off-VM. PostgreSQL and Caddy each bind a sentinel present only on the mounted managed disk, so a
  reboot without that disk fails closed rather than initializing data on the OS filesystem. Compose syntax passed
  `docker compose config --no-env-resolution --quiet` using placeholders. The operator sequence, cost formula,
  secret handling, role/migration procedure, TLS, backup/restore and shutdown checks are in the Azure README.

### Provisioned host and final preparation (owner report, 2026-12-15)

- **Host:** Malaysia West, Standard_B2als_v2 (2 vCPU, 4 GiB), Ubuntu 24.04.5 LTS amd64. Two 64 GiB Premium
  SSD P6 disks exist: one Ubuntu OS disk and one persistent data disk. The ext4 data disk is mounted at
  `/srv/udyog` by UUID and `/etc/fstab` was verified. There is no third or dedicated backup disk. The billing
  eligibility of the two disks still needs portal verification. No UUID, personal IP, key or credential is recorded.
- **Runtime preflight:** Docker Engine 29.10.2, Compose 5.8.1 and `hello-world` passed on the VM. Baseline
  memory was 585 MiB used with 3.2 GiB available. SSH key authentication works; the NSG limits port 22 to
  the operator's IP. HTTP, HTTPS, database and app ports are closed; no application container exists.
- **Operator directories:** `/etc/udyog` is root:root 0700; `/opt/udyogsaathi` is root:root 0755;
  `/srv/udyog/backups` is root:root 0700. No application container is running.
- **Final operator preparation:** `deploy/azure/README.md` now gives exact disk mount/sentinel, container UID,
  local image build/hash/SSH-transfer, role/migration, backup and release commands. The published PgBouncer
  Dockerfile declares non-root `postgres`; the operator must confirm the pinned image's UID before assigning
  its bind-mounted SCRAM userlist mode 0400. Root-owned mode 0600 would refuse startup for that image user.
  The parent `/etc/udyog` remains root-only.
- **Restart safeguard:** the proposed `deploy/azure/verify-managed-disk.sh` and
  `deploy/azure/docker.service.d/udyog-managed-disk.conf` require the exact ext4 UUID and root-owned sentinel
  before the systemd Docker daemon starts. This gates Docker's automatic container restarts after a reboot or
  daemon restart. Compose still requires the sentinel bind for individual container starts. Installation and
  actual VM restart/reboot evidence are pending; do not claim them from local static checks.
- **Recovery correction:** a single `pg_dump` does not capture roles. The Azure guide now pairs a database
  archive (`pg_dump -Fc --create`) with password-free global roles (`pg_dumpall --globals-only
  --no-role-passwords`), and requires fresh-cluster recovery of database ACL, role flags, v3/v2 stamps and
  atomic-authorization functions. Role passwords must be restored from the operator's password manager.
- **Hold points:** verify remaining Azure credit, both P6 billing lines and complete duration cost; review a
  **code-level, staging-only activation gate** separately; then release
  from a clean Git checkpoint with FakeLLM and dry-run. No provider, message or public port is authorized now.
- **Next gate:** verify remaining credit and the full existing VM/two-disk/public-IP/egress estimate; prepare
  a reviewed staging-only activation release. After separate approval, measure actual Caddy, managed-disk I/O,
  B-series CPU credits, host overhead and backup/restore on this VM. No application container, public web port,
  cloud credential, external provider call or message has been created or used by this preparation.

### 5.11-5.12 checkpoint allowlist (staged and committed)

Azure preparation: `deploy/azure/compose.yaml`, `Caddyfile`, `pgbouncer.ini`, `README.md`,
`verify-managed-disk.sh`, `docker.service.d/udyog-managed-disk.conf`, `BENCHMARK_5_11.md`,
`bench_local.py`, `benchmark_proxy.py`, `benchmark-api.Dockerfile`,
`benchmark-api.Dockerfile.dockerignore`. Accepted benchmark support:
`api/tests/auth_pg_provision.py`, `api/tests/test_azure_benchmark_pg.py`. Deployment handover:
`docs/deploy/STAGING_5_11_5_12.md`.

5.11/5.12 activation checkpoint (this commit): `api/staging_activation.py`, `api/staging_main.py`,
`api/hosted_bootstrap.py`, `docker/api.Dockerfile`, `deploy/azure/compose.yaml`,
`deploy/azure/staging.compose.yaml`, `deploy/azure/Caddyfile`, `api/tests/test_staging_activation.py`,
`deploy/azure/README.md`, `docs/deploy/STAGING_5_11_5_12.md`. These are **10 explicit paths**; stage by path only.
Exclude the pre-existing `deploy/render.yaml` and `docs/deploy/RUNBOOK.md` changes from this checkpoint. Never stage
`.claude/`, `.test_tmp/`, `docs/MASTER_PLAN.md`, `docs/Tarang.md`, environment/credential files, images, tars or
build output.

## 10. 5.12 restricted teammate testing (implemented checkpoint)

Owner of record for the ingress change: Tarang (backend/hosted boundary); the Azure runbook, `deploy/azure/` files
and operator commands remain Nipun's, completed on his behalf with his attribution preserved. No cloud resource,
credential, provider call or message was created or used for this checkpoint, and nothing was deployed.

- **Ingress boundary.** `deploy/azure/Caddyfile` keeps one direct-peer matcher, `@approved remote_ip
  {$UDYOG_OPERATOR_CIDR} {$UDYOG_TESTER_CIDRS}`. Caddy's default is the TCP peer address only, so a client-supplied
  forwarding header is never consulted and cannot widen access. The operator `/32` is unchanged. Testers are a
  separate bounded allowlist: `0..20` public `/32` hosts, space- or comma-separated, present but empty for
  operator-only. `api.staging_activation.ingress_allowlist` refuses a missing value, any range (`/0`, `/8`, `/16`,
  `/24`), a wildcard, IPv6, loopback/private/link-local/CGNAT, duplicates and the operator address repeated in the
  list; `validate_staging` calls it at API startup too, so an unsafe list fails closed. Automatic HTTPS and ACME are
  untouched (a real DNS site address, no `auto_https`/`tls internal`), SSH stays operator-only, and an admitted
  tester still passes application login, Origin/CSRF, workspace isolation, quotas and the route allowlist.
- **No image rebuild for access changes.** `UDYOG_OPERATOR_CIDR` and `UDYOG_TESTER_CIDRS` are Compose interpolation
  values in root-only `/etc/udyog/compose.env`; changing them recreates the `proxy` and `api` containers from the
  same reviewed images. The documented sequence is preflight
  (`python -m api.staging_activation --check-ingress`) then `up -d --no-build proxy api`. Every Caddy 403 and API
  refusal is the only failure mode; there is no fallback to unrestricted access.
- **Ordering reconciled.** PostgreSQL initialization, the three runtime roles with interactive `\password`, and the
  SCRAM userlist export all precede PgBouncer, whose `create_host_path: false` userlist bind and per-login
  authentication make a missing or wrongly-owned file a hard failure. Control v3 and workspace v2 migrations follow
  PgBouncer, then API/web/proxy. Migrations are never startup hooks.
- **Evidence.** `pytest -q api/tests/test_staging_activation.py` → 100 passed (previously 81; the 19 new cases are
  the tester/ingress boundary, the preflight and the Caddy direct-peer assertions). The combined focused suite stayed
  green at 197 passed with 3 PostgreSQL-dependent skips, unchanged.
- **Remaining gates.** Unchanged and still operator actions: credit/P6 billing confirmation, commit-pinned staging
  image build with a recorded SHA and archive hashes, host daemon-guard restart evidence, database init and
  migrations, fresh-cluster backup recovery plus encrypted off-VM copy, trusted TLS/NSG verification, and the
  section 7 hosted acceptance on the VM. The hosted voice/market notice and the 5.12 UI/UX redesign are the next
  milestone and are deliberately **not** part of this checkpoint.

## 11. 5.13 hosted sign-in usability fixes (this batch; nothing deployed)

Scope: only the defects that blocked hosted acceptance. No cloud resource, credential, provider request, WhatsApp
message or contract shape changed; the release baseline stays `c84a081`.

### 11.1 Root causes found (all reproduced in code or tests)

1. **The reported "50-character minimum" was not a password rule.** The API has always bounded a password at
   128 code points (`PASSWORD_MAX`) and required 10 (`PASSWORD_MIN`); no code path asks for 50. The browser's
   password manager offered a long generated value, the form showed no requirement, and a rejected value produced
   only the generic browser/server message. The rule is now eight characters, shown before typing, with the same
   number in the API, the operator CLI and the screen, and a show/hide control so a pasted value can be checked.
2. **The only 4-5 threshold in the system was registration, not login.** `RegistrationThrottle.reg_addr_limit` was
   **5** attempts per client address in a **one-hour** window with a **one-hour** block, while login allowed 10 per
   username and 50 per address per 15 minutes. An operator creating a handful of fictional accounts therefore
   blocked their own address for an hour, and every later attempt (including the next registration after a typo)
   looked like a sign-in lockout. Failed attempts and `503 busy` answers also consumed attempts, and a 429 carried
   no indication of how long it would last.
3. **Registration required a second, manual sign-in.** After a 201 the screen asked for the same credentials again;
   a mistyped second entry or a cooldown at that point looked like a failed registration. The fictional sample was a
   separate button instead of a clearly labelled trial option, so the trial path looked like a demo, not a workspace.
4. **Navigation lived only in component state.** The section was a `useState` value, so refresh, Back/Forward, a
   bookmark and a direct link all reset to Agent activity.
5. **The sign-in screen had usability/accessibility gaps.** Labels were implicit wrappers, there was no show/hide,
   no per-field explanation, no `aria-invalid`/described-by wiring, no hint of the password rule, duplicate button
   names, and a lone "Log in" toggle when registration was closed.

### 11.2 Fixes (files changed)

- `api/auth.py`: `PASSWORD_MIN = 8` (one constant for registration, reset and the CLI); `AuthThrottled` carries
  `retry_after`; a `503` from the hash limiter releases its reservation (a busy moment is not a password guess).
- `api/control_plane.py`: `Reservation.retry_at` on a refusal, `retry_after_seconds()` (rounded up, never below 1),
  `ControlPlane.release_attempt()`, `ControlAdmin.clear_throttle()`.
- `api/auth_routes.py`: 429 answers from login and registration set `Retry-After` (body unchanged, so no client
  breakage).
- `api/workspace_lifecycle.py`: registration throttle now 10 per address and 100 globally per 30-minute window,
  block 10 minutes; `RegistrationThrottled` reports `retry_after`; a `503` from the concurrency slot gives its
  reserved attempts back (a busy moment is not a registration attempt).
- `api/auth_admin.py`: `clear-throttle --username U [--address IP]` (temporary counters only).
- `web/src/components/hosted/dashboard.tsx`: URL-driven sections (`?tab=`), refresh/Back/Forward/bookmark safe;
  role-clamped deep links; trial checkbox "I'm just trying out UdyogSaathi"; automatic sign-in after registration;
  labelled fields, show/hide, per-field messages, `aria-invalid`/`aria-describedby`, loading and error states,
  operator-assisted recovery note, unique button names.
- `web/src/lib/hosted/onboarding.ts` (and `.test.ts`): the shared password/username rules, section URL helpers and
  retry wording, unit-tested.
- `web/src/lib/api-error.ts`, `web/src/lib/hosted/runtime.ts`, `web/src/lib/hosted/proxy.ts`: `ApiError.retryAfter`
  read from the response and relayed through the same-origin proxy.
- `docs/AUTH.md`, `docs/ONBOARDING.md`, `deploy/azure/README.md`, this section: policy, contract and procedure.

### 11.3 Validation actually run (no API key, FakeLLM/dry-run)

- `pytest -q api/tests/test_auth.py api/tests/test_auth_http.py api/tests/test_auth_admin.py
  api/tests/test_workspace_lifecycle.py api/tests/test_control_plane.py`: **203 passed**.
- `pytest -q api agent engine`: **3603 passed, 965 skipped** (no key, no network, no dry-run message).
- `npm test` (hosted pure modules): **101 passed**; `npx tsc --noEmit`: clean; `npm run lint`: clean;
  `NEXT_PUBLIC_HOSTED_MODE=1 npm run build`: success (all routes static/dynamic as before).
- Real Chrome (Playwright, installed browser) against the built hosted app with the API mocked at the proxy boundary:
  sign-in screen **19/19** checks (labels, autofill attributes, show/hide, 8-character message, `aria-invalid`,
  no horizontal overflow at 390 px, actionable API alert) and sign-up/navigation **20/20** checks (trial checkbox,
  minimal trial body, automatic sign-in, business fields and normalisation, refresh keeps the section, Back/Forward,
  member deep link clamped and removed from the URL). A third run covered recovery and rate-limit wording **7/7**
  (the recovery note names the operator path and promises no self-service route; a `429` with `Retry-After: 120`
  renders "Try again in about 2 minutes."; a plain `401` never invents a wait). The scripts live outside the
  repository (`%TEMP%\opencode`).

The eleven scenarios this batch was asked to verify, and what actually proved each one:

| # | Scenario | Evidence |
|---|---|---|
| 1 | Sign in with an existing account | `test_auth.py::test_login_issues_a_session_whose_token_is_never_stored`, `::test_login_upgrades_a_weaker_hash_and_keeps_working`; Chrome sign-in run |
| 2 | Sign in with an account whose password predates today's minimum | `::test_the_minimum_new_password_length_is_eight_and_login_never_applies_it` |
| 3 | 4-5 attempts across different accounts must not lock the operator out | `::test_the_default_throttle_does_not_lock_an_operator_out_after_five_attempts` (defaults 10/50; five misses, then a real sign-in succeeds) |
| 4 | Brute force is still bounded | `::test_username_throttle_blocks_even_the_right_password_then_expires`, `::test_address_throttle_limits_spraying_across_usernames` |
| 5 | A rate-limited attempt says how long to wait | `::test_a_throttled_login_reports_when_the_cooldown_ends`, `test_auth_http.py` `retry-after`, `runtime.test.ts` 429, `proxy.test.ts` 429 relay |
| 6 | A busy server is not counted as a wrong password or registration | `::test_a_busy_hasher_does_not_consume_a_login_attempt`, `test_workspace_lifecycle.py::test_a_busy_registration_costs_no_attempt`, `test_control_plane.py::test_a_released_busy_reservation_leaves_no_attempt_behind` |
| 7 | Registration with an 8-character password works; 7 characters is refused by name | `test_workspace_lifecycle.py` policy tests, `onboarding.test.ts` (`PASSWORD_MIN` 8, 7 refused, 128/129 boundary) |
| 8 | "I'm just trying out UdyogSaathi" creates a real trial workspace and signs in | Chrome run: `kind=trial`, no `business` object, automatic `/auth/login`; `test_workspace_lifecycle.py::test_the_default_registration_throttle_allows_a_small_team_and_is_still_bounded` |
| 9 | Business registration is unchanged | Chrome run: unit name required before any request, `kind=business`, GSTIN normalised, automatic sign-in |
| 10 | Section survives refresh, Back/Forward, direct link and bookmark; a member cannot open an owner link | Chrome run: refresh keeps Contacts, Back/Forward work, `?tab=approvals` for a member falls back to activity **and** is removed from the URL; `onboarding.test.ts` URL helpers |
| 11 | The sign-in screen is accessible and usable on a phone | Chrome run 19/19 at 390 px: real labels, `autocomplete`, show/hide with `aria-pressed`, `aria-invalid`/`aria-describedby`, no horizontal overflow, one actionable alert |

Scenario 3 in particular is only true with the shipped defaults: a deployment that lowers `user_limit`/`addr_limit`
below a small team's testing volume can still throttle them, and that is a configuration decision, not a code one.


### 11.4 Exact staging-account recovery procedure (operator)

Self-service recovery does **not** exist: no email, SMS, recovery code, security question or username-only reset.
The operator path is the only one, and it is auditable because it sets a final password and revokes sessions.

1. Confirm the request out of band; never reset on an unverified message.
2. On the VM, in the API release directory, with the root-owned env file loaded exactly as for other operator
   commands (`CONTROL_ADMIN_DATABASE_URL`), run in the released image/venv:
   `python -m api.auth_admin reset-password --username <account>`
   (interactive `getpass`, twice; or pipe exactly one line with `--password-stdin` from a manager).
   The password must pass `check_new_password` (8-128 code points, not blocklisted, not derived from the username).
3. Hand the replacement password to the owner through the same private channel; the account's existing sessions are
   revoked in the same transaction, so every device must sign in again.
4. If the account is also in a cooldown: `python -m api.auth_admin clear-throttle --username <account>` (and
   `--address <tester public IP>` when their address bucket is the blocked one). This deletes temporary counters only.
5. Verify: sign in from the allowlisted address; `429` answers now say how long to wait, `503` answers no longer
   consume an attempt.
6. Never place a password in shell history, an issue, a commit or a chat. Never run these commands on `main`.

### 11.5 Remaining limitations and security notes

- Login without self-service recovery remains an operator dependency; single-use recovery codes would need a new
  control-plane table, migration, hashed single-use codes, its own throttle and an out-of-band delivery decision.
  That is deliberately not smuggled into this batch.
- The 8-character minimum is NIST's floor for a single factor, not a recommendation; the blocklist, Argon2id and the
  throttle do the rest. The UI no longer hides the rule.
- The registration throttle still counts failed registrations (no free username enumeration), so ten rejections in
  30 minutes can still cause a short cooldown; `Retry-After` and `clear-throttle` make it visible and recoverable.
  Busy answers (`503`) create nothing and now cost nothing, on both the login and the registration path.
- The address bucket depends on the verified proxy address; if `UDYOG_TRUST_EDGE_FORWARDED_FOR` is wrong, everyone
  shares one bucket (more throttling, never less).
- Tabs are URL state, but the selected workspace remains server-side by design; a bookmarked section opens inside
  whichever workspace the session has selected.
- The hosted build still exposes no voice transcription or live market prices (notice unchanged).

### 11.6 Next batch plan (read-only; no implementation here)

1. **Real LLM (Gemini) for hosted agent execution.** Keep `agent/llm.py` the only provider boundary. Add a hosted
   `llm_factory` that refuses to start without `GEMINI_API_KEY`, cap units per job, log only model id and unit
   counts, and test with `FakeLLM` plus a recorded-response adapter. No tool may gain an outbound side effect.
2. **Voice transcription.** Keep the existing size/format/signature checks, add a provider adapter behind a policy
   that is off until a key and budget exist, never store the audio beyond the request, and show the transcript
   limit and failure states the API already defines.
3. **Live market rates.** Allow `agent/market.py` only when `COMMODITY_PRICE_API_KEY` is set; unit/currency maths
   already lives in `engine/market.py`. Present a rate as a benchmark with its timestamp and source, never as a
   supplier rate, and keep the hosted notice truthful while it is off.
4. **Public (non-allowlisted) access.** Requires abuse controls before removing the Caddy allowlist: per-address
   limits at the edge, an operator kill switch, TLS/NSG review, and a written decision on registration caps. Do not
   couple this to the usability batch.
5. **Recovery codes (optional).** If self-service recovery is approved: new control-plane migration, single-use
   hashed codes shown once at creation, independent throttle, no account-existence signal, and tests for reuse,
   expiry and revocation.

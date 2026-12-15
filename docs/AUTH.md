# Hosted authentication and authorization (Milestone 5.4)

Owner: Tarang. Status: implemented, tested offline, and passed the acceptance suite on a disposable **local**
PostgreSQL 16 server, directly and through a local PgBouncer 1.26 in transaction mode (`api/tests/test_auth_pg.py`,
run via `api/tests/auth_pg_provision.py`). Nothing has been verified on a cloud database or pooler.
**Hosted mode is still disabled** (`HOSTED_ACTIVATION_ENABLED = False`).
Local mode (the default) is unchanged: no login, `/auth/*` answers 404, and the API must stay on 127.0.0.1.

## Where things come from

| Fact | Source | Never from |
|---|---|---|
| Who the user is | server-side session row (`__Host-udyog_session` cookie: opaque 256-bit token; only its SHA-256 is stored) | headers, body, URL, frontend state |
| Which workspace they may use | `memberships` row for (user, the session's server-side selected workspace) | `X-Udyog-Workspace` (a *claim*, checked for equality) |
| What they may do | role in that membership → `ROLE_CAPABILITIES` (`owner`: read, operate, decide, configure, manage_members; `member`: read, operate) | authentication alone |
| Schema and business identity | trusted directory (`udyog_control.workspaces`) → `WorkspaceRecord` | the client (a schema name is never accepted) |

## Modules

- `api/control_plane.py`: the `udyog_control` schema (six tables), versioned migrations, `ControlPlane`
  (control-role repository), `ControlPlaneDirectory` (read-only `WorkspaceDirectory`), `ControlAdmin` (operator
  writes), `HostedEngines` (composite owner: the accepted `SharedEngines` plus the control engine), grants, and
  effective-privilege checks.
- `api/auth.py`: username/password policy, Argon2id hashing with a bounded limiter, tokens, CSRF, `OriginPolicy`,
  `SessionAuth` (the production `MembershipResolver` + `PrincipalResolver`), `build_hosted_runtime`.
- `api/auth_routes.py`: `POST /auth/login`, `POST /auth/logout`, `GET /auth/session`, `POST /auth/workspace`.
- `api/auth_admin.py`: operator CLI (`python -m api.auth_admin --help`).
- `api/workspace_context.py`: `Principal`, `PrincipalScope`, `RouteAccess`/`ROUTE_POLICY`, capability checks in
  `HostedRuntime.open_scope`, `open_principal`, counted `operation()`.

## Route policy (hosted; deny by default)

`public`: `GET /health`, `POST /auth/login`. `authenticated` (no workspace): `POST /auth/logout`,
`GET /auth/session`, `POST /auth/workspace`. `workspace + read`: the 12 read-only business routes of 5.3. Everything
else, including every business mutation, provider call, agent run, simulation, webhook, delivery route, the docs
endpoints, `OPTIONS` and WebSockets, is refused (403) before it runs. Every hosted response is
`Cache-Control: no-store` and `X-Content-Type-Options: nosniff`.

## Frontend contract (for 5.9)

Same-origin deployment behind one reverse proxy (dashboard and API on one origin; no CORS is granted in hosted mode).

1. `POST /auth/login` with `Content-Type: application/json` and `{"username", "password"}` (at most 4 KiB). The
   browser sends `Origin` itself; it must equal a configured `UDYOG_PUBLIC_ORIGINS` entry exactly. The response sets
   the HttpOnly cookie and returns `{user, memberships, selected_workspace_id, csrf_token}`. The token never appears in
   JSON, so never try to read or store it.
2. Keep `csrf_token` in memory only (not localStorage). Send it as `X-CSRF-Token` on every POST/PUT/PATCH/DELETE.
3. If `selected_workspace_id` is null (several memberships), call `POST /auth/workspace {"workspace_id": ...}`.
4. Send `X-Udyog-Workspace: <the workspace this screen shows>` on every workspace-scoped request. A 409 means another
   tab changed the selection: reload `GET /auth/session` and re-render. Never retry the request blindly.
5. Status codes: 401 signed out (show login), 403 refused, 409 workspace changed, 413/415/400 bad request,
   429 throttled, 503 try again later.

## Sessions and passwords (summary)

- Idle expiry is 8 h, sliding at most every 5 min and never past the absolute expiry of 7 days. Expiry is enforced
  server-side, and activity never revives a revoked or expired session.
- Logout revokes the current session only. A password reset or any status change bumps `credential_version` and
  revokes every session of the user in the same transaction.
- Passwords are normalised to NFC, must be 8–128 code points and at most 512 bytes, and are never truncated. There
  are no composition rules and no expiry. The local blocklist (`api/password_blocklist.txt`) and checks against the
  username apply.
- The 8-character minimum matches NIST SP 800-63B's floor for a single factor and is the one constant shared by
  registration, the operator CLI and the registration form (`PASSWORD_MIN`). It is **below** the 15-character guidance for
  a password used alone, so the blocklist, the Argon2id cost and the throttle remain part of the defence. Signing in
  only verifies the stored credential and never re-applies the minimum (the sign-in form only requires a value), so an
  account created under an older rule still works.
- Hashing uses Argon2id with m=19456 KiB, t=2, p=1. At most 2 hashes run concurrently, with up to 8 waiting for at
  most 5 s each. Stored hash parameters are checked against bounds before verification.
- Login attempts are reserved atomically per client address and per username *before* hashing (in-flight attempts
  count). A bucket over its limit is blocked for 15 minutes. No database connection or transaction is held while
  hashing.
- A successful login releases only **its own** reservation: one attempt per bucket it counted, only in the exact
  window it was counted in, never in a blocked bucket. Earlier failures and parallel guesses still count, so a
  correct login never refills a guesser's budget.
- A password reset, suspension, or a block of the username bucket **or** of the address bucket that the login
  counted in, committed while the login was verifying, wins: the login is refused like a wrong password. Therefore
  more simultaneous attempts than the limit (even with the correct password) block the username. A rehash after
  login is a compare-and-set on the hash it verified.

### Login responses

- **Generic failure: 401 "Invalid username or password."** Used for an unknown account, a wrong password, an
  inactive account, and a login refused because of a concurrent reset, suspension or block. All of these perform
  the same Argon2id work and get the same message.
- **Deliberate throttling: 429.** Returned *before* any hashing, with its own message, when a bucket is blocked or
  over its limit. It reveals that the address or username is throttled, never whether the account exists: buckets
  exist for any submitted username. The response carries `Retry-After` (whole seconds until that block ends), so a
  person can tell a temporary cooldown from a permanent refusal; the block is never permanent.
- **Busy: 503.** The hashing limiter is full; try again later. A busy answer checked no credential, so its reserved
  attempt is given back: a slow moment never counts as a wrong password and cannot cause a lockout.
- **Operator relief.** A stuck temporary cooldown can be cleared without touching a password or session:
  `python -m api.auth_admin clear-throttle --username U [--address IP]`.

## Time

- Every expiry, idle slide, throttle window and revocation is decided by the **application clock read after the
  row was read or locked**. The activity slide is decided a second time on the *locked* session row at a time read
  after that lock, so a session that expires while a request waits for the lock is refused, not extended.
- Activity updates are monotonic: `last_seen_at` and `idle_expires_at` only move forward, so a slower request
  carrying an older time cannot shorten a session or move it backwards.
- The application clock is used, not `now()` in the database, so tests stay deterministic.
- **Accepted for a single application instance only.** It requires NTP-synchronised UTC. Running several instances
  is **not** accepted: their clocks would make the decisions, and their skew has not been bounded, measured or
  tested. Doing so needs its own review and acceptance (a deployment milestone).

## Recovery

Recovery is operator-only: `python -m api.auth_admin reset-password --username U` sets a final replacement password
through a secure prompt and revokes all of that user's sessions. There is no self-service password recovery, email,
SMS, recovery code or security question, and no route accepts a username alone. A password reset never bypasses the
login throttle or the blocklist. The exact staging procedure is in `docs/deploy/STAGING_5_11_5_12.md` section 11.
Batch 5.5 adds optional public registration, disabled by default; see `docs/ONBOARDING.md` for its exact API
contract and mock business verification. Registration creates no session; the client signs in afterward, and the
hosted screen does that automatically with the credentials just used.

## Database roles

| Role | udyog_control | workspace schemas |
|---|---|---|
| admin (owner) | owns; migrations, operator commands | provisioning (5.5) |
| control runtime | exactly `CONTROL_GRANTS` + `UPDATE(password_hash, last_login_at, updated_at)` on users; no CREATE or TEMP on the database, no CREATE on `public` | none |
| workspace runtime | **none** (checked as an effective privilege, PUBLIC and inherited roles included) | DML via the store |

`python -m api.auth_admin migrate` creates the schema; it never runs at application startup. Startup only verifies
(read-only) the schema with the same decision as the migration (exact tables, exact columns, version) and the exact
privileges, and refuses to start on any problem.

Privilege checks cover every role a login can **reach**: roles it inherits from, PUBLIC, and roles it may only
`SET ROLE` to (a NOINHERIT login or a membership `WITH INHERIT FALSE`). A privilege reachable by SET ROLE counts as
held. Tables are checked by catalogue OID, so the check also works for a role with no access to the schema.
The control role must have no effective or reachable TEMP privilege on the database. PostgreSQL grants TEMP to
PUBLIC by default, so `REVOKE TEMPORARY ON DATABASE <db> FROM PUBLIC` is a provisioning step. A temporary table
lives in `pg_temp`, which is searched even with an empty `search_path`. `build_hosted_runtime` refuses to start
otherwise.
Hosted HTTP responses always carry exactly `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`; a route
cannot override them.

## What has been verified, and where

| Verified | Not verified |
|---|---|
| Offline suites (SQLite control plane, FakeLLM, `WHATSAPP_DRY_RUN=1`) | Any cloud or managed PostgreSQL service |
| A disposable **local** PostgreSQL 16 container, directly and through a local PgBouncer 1.26 in transaction mode, with genuine SCRAM login roles (`api/tests/test_auth_pg.py`) | The production pooler, TLS to the database, network latency and failover |
| Row-lock contention, races and privilege leaks on that local server | Several application instances, clock skew between them |
| | Argon2id cost on the hosted instance class, the real public origin, reverse-proxy forwarded addresses |

The local results are evidence for the code paths, not for any hosted environment.

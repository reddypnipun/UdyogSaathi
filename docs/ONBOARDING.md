# Workspace onboarding, lifecycle and migrations (Batch 5.5)

Owner: Tarang. Code: `api/workspace_lifecycle.py`, `api/control_plane.py` (control schema version 2; 5.8 upgrades it to 3, see `docs/HOSTED_APPROVALS.md`),
`api/auth_routes.py` (two onboarding routes), `api/auth_admin.py` (operator commands).
Hosted mode is still **disabled** (`HOSTED_ACTIVATION_ENABLED = False`). Everything here was accepted on a
**disposable local** PostgreSQL 16 + PgBouncer 1.26.1 environment only.

## Paths to a workspace

| Path | Who | Creates | Data |
|---|---|---|---|
| Business registration | anyone, if enabled | account + new workspace, registrant = owner | clean (no orders, parties, rates) |
| Trial ("I just want to try it out") | anyone, if enabled | account + new trial workspace, owner | a clearly fictional sample business |
| Operator provisioning | operator CLI | a workspace, optionally owned by an existing account | business: clean; trial: fictional sample |
| Shared team workspace | operator CLI | `provision-workspace --kind business` with no owner, then `add-membership` per person | clean |

No usernames, passwords or personal data are built in. Team members are added one at a time by the operator.

**Mock verification.** A business can declare a unit name, a city and a GSTIN. GSTIN is checked for format only.
The outcome (`pending`, `mock_verified`, `mock_rejected`) is a **mock**. It reads no document, calls no registry or
API, and proves nothing about the business. Clients must show it as a mock check. Trials have `not_applicable`.

**Trial sample.** The names say "(fictional)". Phone fields are non-routable placeholders (`000000000xxx`). The owner
phone is empty. Rates are dated relative to the day of provisioning.

## Atomic provisioning

Provisioning uses one transaction on the admin engine over a **direct** connection (never the pooler):

```
pg_advisory_xact_lock(registration) -> capacity and username admission ->
CREATE SCHEMA ws_<16 hex> -> tables + counter -> runtime grants -> extension:
  [new account] -> directory row (schema_version 1,
  generation 1, kind, state active, verification) -> activity row -> owner membership -> [trial sample]
  -> the schema's own version stamp (meta: udyog.workspace_schema_version) -> COMMIT
```

The server generates every identifier: the workspace id `wsp_<24 hex>`, the schema name and the user id. A client
never names a schema, a role or a workspace.

Any failure rolls everything back. This was verified at every provisioning phase, inside the extension, during
seeding, and when the server terminated the backend mid-transaction.

Defined outcomes:
- A generated identifier that collides (schema `42P06`, or a key `23505`) is retried with fresh identifiers, at most 3 attempts.
- A taken username gets `409`.
- A capacity cap gets `503`; capacity and taken usernames are refused before schema DDL.
- The password is hashed (Argon2id) **before** the transaction starts.

### The provisioning boundary

Self-service registration runs only if `verify_provisioning_boundary` accepts the admin role. The role must be
a **non-superuser**:
- it owns the control and workspace schemas;
- it has CONNECT and CREATE on the database, and nothing else;
- it has no CREATEROLE, CREATEDB, REPLICATION or BYPASSRLS;
- it is a member of no other role.
- it has no effective TEMP privilege on the database and no CREATE privilege on `public`.

A superuser administrator is refused at startup, and the engines are closed. Operator provisioning through the CLI
may still use the bootstrap administrator.

The local acceptance proved this with `udyog_auth_owner`:
- It created and owned the control schema and every workspace schema.
- The server refused it CREATE ROLE, CREATE DATABASE, ALTER ROLE ... SUPERUSER, TEMP, CREATE in `public` and GRANT of a role (`42501`).
- PgBouncer does not know it.

The role still owns the control and application schemas. A compromise of that role can alter or destroy data in
those schemas; the boundary limits cluster privileges, not that schema-owner blast radius. The admin endpoint must
be configured as a direct PostgreSQL connection and verified against the production pooler in 5.11; the role check
alone cannot prove network topology.

## Registration API (frontend contract)

`GET /auth/registration` is public. It returns `200 {"enabled": bool, "kinds": [...], "business_verification": "mock"}`.

`POST /auth/register` is public. It requires an exact `Origin`, `Content-Type: application/json` and a body of at most 4096 bytes:

```json
{"kind": "business" | "trial", "username": "...", "password": "...",
 "business": {"unit_name": "...", "city": "...", "gstin": "..."}}
```

`business` is only for `kind: "business"`, and only `unit_name` is required. Any other key gets `400`.

| Status | Meaning |
|---|---|
| 201 | `{"username", "workspace_id", "kind", "verification", "verification_is_mock": true, "next": "login"}`. **No session or cookie**: call `POST /auth/login` next (the hosted screen does this automatically with the same credentials) |
| 400 / 413 / 415 | malformed, too large, not JSON |
| 403 | Origin refused |
| 404 | registration disabled, or that kind not offered |
| 409 | username unavailable (generic; also the answer to a repeated registration) |
| 422 | policy (username form, password at least 8 characters and the other password rules, business fields). The rule is named; the value is never echoed |
| 429 | throttled (durable, per client address and global). `Retry-After` gives the seconds until the temporary block ends |
| 503 | capacity reached, busy (bounded concurrency), or failed; nothing was kept |

**Lost response:** log in with the same credentials. If login succeeds, the registration completed.
A taken username at registration is observable through `409`; this endpoint is not enumeration resistant.
Registration throttling bounds how fast one client address can probe, while the global bucket limits overall attempts.
The defaults are 10 attempts per client address and 100 globally per 30-minute window, with a 10-minute block when a
bucket is exceeded; failed attempts count (no free enumeration), and the block is temporary. A `503` (concurrency
slot full) creates nothing and gives its reserved attempts back, so two people starting at once cannot push each
other into a cooldown; `Retry-After` on a `429` says how long the cooldown lasts. Deployment must configure
and verify the trusted proxy client address (5.11) so the address limit has its intended effect. Login never reveals
whether an account exists.

**Trial onboarding in the dashboard:** one checkbox, "I'm just trying out UdyogSaathi", replaces the former sample
button. It sends `{"kind": "trial", "username", "password"}` with no `business` object; the server fills the workspace
with `TRIAL_UNIT_NAME` and the clearly fictional sample parties, rates and freight. Only a username and password are
typed. After a 201 the browser signs in with the same credentials and opens the workspace; if that sign-in fails the
form falls back to the normal sign-in with the values still filled in. Business registration keeps its `unit_name`
(required), `city` and `gstin` fields.

`GET /auth/session` and the login response give each membership `verification` as well.

## Configuration

Registration is disabled unless `REGISTRATION_KINDS` is set to `business`, `trial` or `business,trial`. When it is
set, `REGISTRATION_MAX_ACCOUNTS`, `REGISTRATION_MAX_WORKSPACES` and `REGISTRATION_MAX_TRIAL_WORKSPACES` are all
required, as non-negative integers. There is no default capacity, and none is derived from the 5.2 proof of concept.
Provider quotas and the operating reserve belong to 5.8.

## Lifecycle (operator only, no HTTP route)

`python -m api.auth_admin`:

| Command | Effect |
|---|---|
| `provision-workspace` | creates a workspace as described above |
| `suspend-workspace` | active -> suspended |
| `reactivate-workspace` | suspended -> active, state only: removed memberships, disabled accounts and revoked sessions stay as they are |
| `retire-workspace --confirm ID` | -> `deleted`, terminal and **logical**: the schema and data are kept, nothing is dropped |
| `workspace-status` | shows the workspace's state |
| `migrate-workspace` | applies released schema migrations |
| `inactive-trials [--days 30]` | **report only**; no automatic cleanup exists |

- Every state change is row-locked, idempotent (a repeat reports "already") and increments the workspace
  **generation**.
- A suspended or retired workspace refuses its members' next request, because state is re-read on every request.
- Adding a member to a retired workspace is refused.

## Workspace-schema versions and migrations

- `WORKSPACE_SCHEMA_VERSION = 2` since 5.7 (version 1 is the 5.5 layout). The directory row is authoritative, and the schema's own stamp is a cross-check written in the same transaction.
- The hosted resolver is strict. It refuses a record whose version differs from the code's. It also refuses a missing or different stamp.
- Its verification cache is keyed by `(schema, version, generation)`, so a lifecycle change or a migration forces re-verification in every process.
- **Known limitation:** damage made *outside* the lifecycle operations (no generation change) is caught only by the failing statement.
- Migration row locks and generation changes do not drain existing requests. Agent jobs are fenced (5.8: every agent
  write re-checks the workspace's state and schema version), but ordinary requests are not drained until 5.10; keep any
  destructive or incompatible step out of `WORKSPACE_MIGRATIONS` until then.
- `migrate_workspace` runs in one transaction:
  1. locks the directory row;
  2. refuses unknown, newer, gapped, unstamped or damaged versions, and refuses offline steps unless the workspace is suspended;
  3. applies the steps in order;
  4. verifies the result against this code's layout;
  5. updates the stamp, version and generation together.
- Concurrent runs serialise: one applies, the other finds it current.
- `WORKSPACE_MIGRATIONS` has one step, 1 → 2 (5.7). It is offline (suspend the workspace first), adds only the three hosted tables and needs `--runtime-role`, so the runtime role gets exactly the grants of a fresh workspace (including the append-only `hosted_audit`). Data is untouched.
- Control schema version `"1"` (the unreleased 5.4 checkpoint) is refused, with no upgrade path. Version `"2"` is upgraded to `"3"` by the operator `migrate` (5.8 adds `agent_jobs` and `quota_budgets` only); re-run the control runtime grant afterwards. Legacy local single-database mode is unchanged.

## Not in 5.5

- Contacts (5.6).
- Approvals (5.7) and durable agent execution and quotas (5.8): see `docs/HOSTED_APPROVALS.md`. Trials never get an
  outbound authorization.
- Frontend screens.
- Deployment.
- Physical deletion and retention cleanup.
- Real business verification.

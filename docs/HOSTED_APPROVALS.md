# Hosted approvals (5.7) and durable agent execution (5.8)

Owner: Tarang. Status: implemented and accepted LOCALLY (offline suites plus the disposable restricted-role
PostgreSQL 16 + PgBouncer acceptance in `api/tests/test_hosted_pg.py`). Hosted mode stays closed
(`HOSTED_ACTIVATION_ENABLED = False`). The remaining prerequisites are listed in
`api/workspace_context.py: HOSTED_ACTIVATION_REQUIREMENTS`.

Every route below exists only in hosted mode. In local mode each answers 404, and the local approval flow
(`/approvals/...`, WhatsApp dry-run) is unchanged. Each request needs the session cookie, the workspace header
and (for POST/PUT) the CSRF header, as described in `docs/AUTH.md`.

## 5.7: manual WhatsApp delivery

Nothing is sent by the app, ever. The app produces a Click-to-Chat link; the owner sends the message from their own
WhatsApp and then says so. **Opening the link is not proof of sending, and the owner's confirmation is not verified
by any provider.** The UI must say this in words (`sent_verified` is always `false`).

Trial workspaces never get outbound authorization: attesting permission, approving and link requests all answer 403.
Rejecting an approval is allowed.

### State machine
```
approval pending --decide(approved)--> approved + binding awaiting_manual_send
                 --decide(rejected)--> rejected (no binding)
binding awaiting_manual_send --whatsapp-link--> (opened_at set) --manual-sent--> owner_confirmed_sent
binding awaiting_manual_send --permission withdrawn / contact edited (immediately)--> invalidated
binding awaiting_manual_send --any other bound fact changed (found at the next link request)--> invalidated
binding invalidated AFTER a link was issued --manual-sent--> owner_confirmed_sent (after_invalidation: true)
```
The binding is fixed at the moment of the decision. It covers the recipient party, the canonical phone, the contact
revision, the permission generation, the exact message text and the recomputed business values (rates, settings,
enquiry, the re-costed result). The link request re-derives all of them; if anything changed, it invalidates the
binding (and commits that) and answers 409. An invalidated approval cannot be revived; the agent must draft a new one.

Editing a contact (any real change) ends its recipient permission and every awaiting authorization to it in the same
transaction as the edit. Restoring the old values later (A → B → A) revives nothing: the owner must attest again.

**What the application cannot control.** Once the link has been returned to the owner it cannot be retracted, and
nothing that happens after WhatsApp opens is controlled or observed by the app. A later invalidation stops new links
only. If the owner then reports that they sent it, the report is recorded truthfully and flagged
(`after_invalidation: true`, also in the audit), never refused. Without an issued link there is nothing to confirm.

### Guarantees: what enforces them
| Guarantee | Enforced by |
|---|---|
| One authorization per approval | database (primary key on the binding) |
| Audit cannot be edited or deleted by the app's runtime role | database privilege (runtime: SELECT + INSERT on `hosted_audit` only), applied at provisioning and by the v1→v2 migration |
| Business values, recipient and permission bound and re-checked; G5/G7/G8 and the re-cost run on the decision's own transaction | application code (tested with the real guardrails) |
| Authority (account, session, membership, role, workspace) still valid when the write commits | application protocol over TWO transactions (see below) |
| Trial workspaces never authorize outbound | application code (403) |
| Delivery | not enforced or verified at all: the owner sends manually |

**Authorization is two transactions, verified, not one atomic transaction.** The authority lives in the control
schema, the write in the workspace schema, and neither database role may touch the other's tables. The control
transaction locks the account, session and workspace rows; the workspace transaction runs inside it. Just before and
just after the workspace COMMIT, the app checks that the *same* control transaction is still open (so its locks were
held across the commit and every revocation had to wait). If the control connection is lost before the commit, the
write rolls back (409). If it is lost in the short window around the commit, the write has happened and the response
is a 409 "authorization changed or unavailable" after a restrictive correction: the decision's authorization is
invalidated, an attestation is withdrawn, or the link is withheld (never returned). The UI should reload the approval.

### Routes (role: owner only, capability DECIDE; permission: CONFIGURE)
| Route | Body | Answer |
|---|---|---|
| `PUT /contacts/{party_id}/permission` | `{"attest": true\|false, "expected_revision": "<contact revision>"}` | `{party_id, owner_attested, generation, invalidated_authorizations}` |
| `GET /hosted/approvals/{id}/review` | none | `{approval_id, action, status, preview_text, workspace_kind, can_approve, refusal, review_revision, recipient: {party_id, name, phone, contact_revision} \| null, recipient_permission}` |
| `POST /hosted/approvals/{id}/decide` | `{"approved": bool, "expected_review": "<review_revision>", "note"?: str}` | `{ok, status, delivery_status, sent_verified: false}` |
| `POST /hosted/approvals/{id}/whatsapp-link` | none | `{approval_id, url, recipient: {party_id, name, phone_masked}, delivery_status, sent_verified: false, notice}` (`Cache-Control: no-store`) |
| `POST /hosted/approvals/{id}/manual-sent` | none | `{ok, approval_id, delivery_status: "owner_confirmed_sent", sent_verified: false, repeated, after_invalidation}` |
| `GET /hosted/approvals/{id}/audit` | none | newest-first list (at most 50) of `{at, actor, event, detail}` (phones masked to the last 4 digits) |

The UI flow is: show the review → if `refusal` is "recipient permission required", ask the owner to attest that this
supplier agreed to be contacted on WhatsApp → approve with the `review_revision` the owner saw → open the link → ask
"Did you send it?" → manual-sent. A valid phone number is never treated as permission.

Status codes: 403 (trial, or not the owner), 404 (unknown approval or other workspace), 409 (already decided,
review changed, binding invalidated, authority changed mid-request), 413/422 (body), 503 (database unavailable).

## 5.8: durable agent execution

The agent no longer runs in the request. A job is admitted, queued and executed by a bounded worker pool. The pool is
OFF unless `AGENT_EXECUTION_ENABLED=1` and every budget variable (`AGENT_PROVIDER_BUDGET_UNITS`,
`AGENT_WORKSPACE_BUDGET_UNITS`, `AGENT_TRIAL_BUDGET_UNITS`) is set explicitly. No production value is invented.
Optional variables: `AGENT_UNITS_PER_JOB`, `AGENT_MAX_CONCURRENT`, `AGENT_MAX_CONCURRENT_PER_WORKSPACE`,
`AGENT_MAX_QUEUED_PER_WORKSPACE`, `AGENT_PROVIDER_RESERVE_PERCENT` (default 25), `AGENT_LEASE_SECONDS`,
`AGENT_MAX_ATTEMPTS`, `AGENT_MAX_RUN_SECONDS`.

**What the quota counts.** A unit is one LLM call: not tokens and not money. Each job reserves
`AGENT_UNITS_PER_JOB` units when it is admitted, in the same control transaction as the authority check, so a job
that was never admitted can never call the provider. A worker counts each call *before* making it and stops at the
reservation. At the end the units actually called are charged and the rest is released. An attempt that crashed or
lost its lease is charged its whole reservation (a call in flight may have happened). A retry happens only if the
attempt wrote nothing, needs a new reservation, and is limited by `AGENT_MAX_ATTEMPTS`. Budgets are per UTC day: an
attempt is always settled against the day it reserved in, and a retry reserves in the day it starts. The database
enforces `reserved + used <= limit` for every budget row. The global budget keeps the reserve
(`AGENT_PROVIDER_RESERVE_PERCENT`) unspendable. Agent tools that call other services themselves (market price, FX)
are **not** counted by this quota (an activation prerequisite).

### Routes (owner and member: OPERATE; reading: READ)
| Route | Body | Answer |
|---|---|---|
| `POST /hosted/agent/jobs` | `{"text": str, "idempotency_key": str}` | 201 new / 200 repeat: `{created, job_id, kind, state, attempts, cancel_requested, result_run_id, error, quota_used, created_at, finished_at}` |
| `GET /hosted/agent/jobs/{job_id}` | none | the same view (never executes, claims or settles anything) |
| `POST /hosted/agent/jobs/{job_id}/cancel` | none | the same view |

States: `queued → running → succeeded | failed | cancelled | interrupted`. `interrupted` means the worker lost
its lease (or its write authority could not be confirmed) after the run had started writing. It is never replayed
automatically; the owner decides. Every agent write uses the same before-and-after commit check as approvals, against
the job's lease, fencing token, cancellation and the initiator's membership; a stale worker cannot commit after
another worker took over (it cannot take over while a write is in flight). Claims run oldest first, by admission order. Send the same
`idempotency_key` again after a network error: you get the same job. Reusing a key with different text gives 409.
Other answers: 429 (quota or queue full), 404, 422, 503 (execution not enabled or database unavailable).

## Operator migrations (offline, by the operator only)
1. `auth_admin migrate` upgrades the control schema 2 → 3 (adds `agent_jobs`, `quota_budgets` only). Then grant the
   control runtime role again (`grant_control_runtime`).
2. For each workspace: suspend it, `auth_admin migrate-workspace <id> --runtime-role <runtime role>` (adds the three
   hosted tables only; data untouched; grants the runtime role exactly what a fresh workspace gets, including the
   append-only `hosted_audit`), then reactivate it.

Local (legacy single-tenant) databases never get the hosted tables.

# Hosted workspace contacts (Batch 5.6)

The phone parser is Nipun's `shared/phone.py`, copied unchanged from commit `5def778` on the unmerged N4 phone-validation
branch, with its tests and `phonenumbers>=9.0` dependency. Its original 87 tests passed before import and after import.
When the stacked PRs are integrated, reconcile these exact files and the dependency rather than applying them twice.

## Storage and authority

Contacts are existing `Party` rows in each workspace schema. Their stable IDs remain the IDs referenced by rates,
enquiries, notes and approvals. No schema migration or destructive deletion is needed. A missing phone is stored as
the existing empty string and returned by the contact API as JSON `null`. Repeated numbers across different party IDs
remain allowed by the existing party contract; recipient resolution uses a party ID, never an ambiguous phone lookup.

Hosted `GET /parties` remains the existing redacted read for owners and members. The new `/contacts` routes require
the authenticated **owner** capability (`configure`) in the selected active workspace. The middleware checks the
intended workspace header, current session, membership, Origin and CSRF for unsafe requests. Request bodies are at
most 2,048 bytes. A client cannot supply a workspace ID or schema name in a contact body.

The owner number remains separate from account identity. `PATCH /contacts/owner` stores it on that business workspace's
control-plane row through a restricted column grant. Trial workspaces cannot set an owner contact. The next request
reads the new per-workspace value; no hosted path falls back to process-global `OWNER_PHONE` or
`MANUAL_WHATSAPP_CONTACTS`. Local mode keeps its existing configuration and routes.

## Frontend contract

All paths below are **hosted only**. Send the secure session cookie and `X-Udyog-Workspace` on every request. For
POST/PATCH, also send the exact Origin and session CSRF token (`X-CSRF-Token`). Responses have `Cache-Control: no-store`.

| Route | Request | Result |
|---|---|---|
| `GET /contacts?limit=50&offset=0` | `limit` 1–100, `offset` 0–10000 | ordered contact array, owner only |
| `GET /contacts/{party_id}` | stable party ID | one contact, owner only |
| `POST /contacts` | `{name, type, phone?, region?, city?}` | `201` contact; type is `buyer`, `supplier` or `transporter` |
| `PATCH /contacts/{party_id}` | `{expected_revision, name?, phone?, region?, city?}` | updated contact; `409` on a stale revision |
| `GET /contacts/owner` | — | `{phone, fictional_trial, identity_verified:false, consent_recorded:false}` |
| `PATCH /contacts/owner` | `{phone, region?}` | updated business owner contact; `phone:null` clears it |

Contact responses are `{id, name, type, phone, city, fictional_trial, identity_verified:false,
consent_recorded:false, revision}`. `phone` is E.164 digits without `+`, or `null`; the phone utility accepts a typed
international number or a national number with an explicit ISO region. It does not infer a country. Supply the latest
`revision` on PATCH to avoid overwriting another edit. The type and ID cannot be changed. There is no delete or
deactivate endpoint; historical references are preserved.

Status codes: `401` unauthenticated; `403` not an owner, inactive workspace, or trial owner-contact mutation; `404`
missing contact (also local mode); `409` wrong selected workspace or stale contact revision; `413` oversized body;
`415` non-JSON body; `422` invalid fields or phone; `503` unavailable storage. Errors do not echo input values or
database details.

## Recipient boundary and later gates

`api.contact_management.resolve_contact_address(scope, party_id)` is the reusable 5.7 input. It reads only the
authorized workspace's stored party, refuses missing or malformed phones, owner-as-recipient and every trial, and
returns a canonical number with `identity_verified=False` and `consent_recorded=False`. It neither authorizes nor
sends a message. A syntactically valid phone is not proof of ownership, consent or WhatsApp availability.

5.7 must add explicit consent and approval-bound recipient checks, bind the exact recipient at the approval decision,
and retain the hosted trial outbound refusal. Membership and workspace state are checked when the request scope opens;
owner-phone updates also require the workspace to remain active when the row is updated. Contact party updates are
serialized by row lock and a revision comparison. A concurrently removed membership is **not** fenced at commit:
5.7/5.8 must add a durable authorization fence before opening any consequential delivery workflow. Contact counts and
worker execution quotas belong to 5.8. Hosted activation remains disabled.

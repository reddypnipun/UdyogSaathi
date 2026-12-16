"""Hosted owner approvals and the manual WhatsApp delivery workflow (Batch 5.7). OWNER: Tarang.

Nothing here sends anything, calls a provider or opens WhatsApp. The app's part ends at a Click-to-Chat link; the owner
sends the message themselves. Opening the link is not proof of sending, and the owner's "I sent it" is recorded as
owner_confirmed_sent: an owner report, never a provider-verified delivery (sent_verified is always False).

State machine (one workspace transaction each, every write inside api.consequential.authorized_write: on
PostgreSQL the authority check, its row locks and the write are ONE transaction; see api.authorization_sql):

  recipient permission   (none) --attest--> active(g=1) --withdraw--> inactive(g+1) --attest--> active(g+1) ...
  approval               pending --decide(approved)--> approved + binding(awaiting_manual_send) + delivery record
                         pending --decide(rejected)--> rejected                           (no binding, ever)
  binding                awaiting_manual_send --link (all checks pass)--> awaiting_manual_send, opened_at set
                         awaiting_manual_send --link (anything changed)--> invalidated  (delivery: refused; terminal)
                         awaiting_manual_send --withdraw / contact edit-> invalidated  (delivery: refused)
                         awaiting_manual_send (opened) --manual-sent----> owner_confirmed_sent (terminal)
                         invalidated AFTER opened     --manual-sent----> owner_confirmed_sent, after_invalidation
                         (a disclosed link cannot be retracted: the owner's report is recorded truthfully, flagged)

Binding. An approval is decided against a REVIEW REVISION: SHA-256 over the exact workspace, approval, action and args,
message text, recipient party, canonical phone, contact revision, recipient-permission generation and the business
values the existing guardrails check (stored and freshly recosted quote, settings). The owner must present the revision
they reviewed; any change in between refuses the decision ("review again"). The binding row (PK = approval id) is the
ONE manual-delivery authorization the approval can ever have: no duplicate decision, no second authorization. Every
link request re-derives the revision and compares it with the binding: a contact edit, a withdrawn or re-attested
permission, a changed text or business value invalidates the authorization durably.

Consent. A recipient is eligible only with an explicit, ACTIVE owner attestation for exactly that contact revision and
phone (PUT /contacts/{id}/permission). A syntactically valid number is never consent. Trial workspaces never get an
outbound authorization (no attestation, no approval, no link), whatever number a contact holds; they may reject.

Guardrails. The existing read-only checks (api.approvals._refusal: quote expiry, G5/G7/G8, the current recost) run on
the decision transaction's own connection, so they see exactly the rows the decision commits against.

Consistency (decision and link). Both run at REPEATABLE READ: the guardrails, the re-cost and the digest read ONE
snapshot. A concurrent rate / settings / enquiry change committed after that snapshot is ordered AFTER the decision or
link (it was not visible to it; that order is a valid serial order because the change reads nothing the decision
or link writes); a link re-derives everything at its own snapshot, so a change committed before it is caught
there (the binding is invalidated). A concurrent update to a row they lock makes them fail (409: retry), never
proceed on stale data. What cannot be ordered: a link already returned to the owner cannot be retracted.

Locks. Every workspace transaction here takes row locks in ONE order: approval -> party -> permission -> binding
(a path that skips a level keeps the order of the rest). The genuine PostgreSQL race between a withdrawal (party ->
permission -> binding) and a link request found an inverted order once (binding before party: a deadlock); see
test_hosted_pg.py R3.

Audit. hosted_audit gets one row per decision, attestation, withdrawal, link, invalidation and confirmation (actor =
user id; phone shown as its last 4 digits only), written in the same transaction as the change it records.
"""
from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from typing import Optional
from urllib.parse import quote

from sqlalchemy import and_, insert, select, update

from api import approvals, contact_management as cm, workspace_context as wc
from api import control_plane as cp
from api.consequential import AuthorizationUnconfirmed, authorized_write
from api.store_sql import (SqlStore, approval_deliveries, approvals as approval_rows,
                           hosted_approval_bindings as bindings, hosted_audit, hosted_contact_permissions as permissions,
                           parties)
from shared.models import ApprovalRequest, ApprovalStatus, DeliveryStatus, Party

REVISION = re.compile(r"[0-9a-f]{64}\Z")
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
NOTE_MAX = 300
AWAITING, CONFIRMED, INVALIDATED = "awaiting_manual_send", "owner_confirmed_sent", "invalidated"


class HostedApprovalRefused(Exception):
    def __init__(self, status: int, message: str):
        self.status, self.message = status, message
        super().__init__(message)


class _InTransactionStore(SqlStore):
    """The workspace store bound to ONE open transaction: the existing read-only guardrails run on the decision's own
    connection (they must never open a second transaction that could see other data)."""

    def __init__(self, base: SqlStore, conn):  # noqa: D107 - a view of `base`, no engine of its own is used
        self.__dict__.update(base.__dict__)
        self._bound = conn

    @contextmanager
    def _read(self):
        yield self._bound

    @contextmanager
    def _write(self):
        yield self._bound


def _mask(phone: str) -> str:
    return f"******{phone[-4:]}" if phone else ""


def _store(scope) -> SqlStore:
    if (not isinstance(scope, wc.WorkspaceScope) or not scope.active or not isinstance(scope.store, SqlStore)
            or scope.store.workspace is None or scope.principal is None or scope.kind not in ("business", "trial")):
        raise HostedApprovalRefused(403, "approval unavailable")
    return scope.store


def _identifier(value: object, status: int, message: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise HostedApprovalRefused(status, message)
    return value


def _audit(conn, now, actor: str, event: str, subject: str, **detail) -> None:
    conn.execute(insert(hosted_audit).values(at=now, actor=actor, event=event, subject=subject, detail=detail))


def _approval(conn, approval_id: str, *, lock: bool) -> ApprovalRequest:
    _identifier(approval_id, 404, "approval not found")
    q = select(approval_rows).where(approval_rows.c.id == approval_id)
    row = conn.execute(q.with_for_update() if lock else q).first()
    if row is None:
        raise HostedApprovalRefused(404, "approval not found")
    m = row._mapping
    return ApprovalRequest.model_validate({k: m[k] for k in ApprovalRequest.model_fields if k in m})


def _party(conn, party_id: str, *, lock: bool) -> Optional[Party]:
    q = select(parties).where(parties.c.id == party_id)
    row = conn.execute(q.with_for_update() if lock else q).first()
    return None if row is None else Party.model_validate({k: row._mapping[k] for k in Party.model_fields})


def _permission(conn, party_id: str, *, lock: bool):
    q = select(permissions).where(permissions.c.party_id == party_id)
    return conn.execute(q.with_for_update() if lock else q).first()


def _business_snapshot(store, approval: ApprovalRequest) -> Optional[dict]:
    """The business values a send_quote decision rests on: the enquiry, the stored result, the result recosted NOW
    through the same engine path the guardrails use, and the settings. Deterministic (no clock fields)."""
    if approval.action != "send_quote":
        return None
    eid = approval.args.get("enquiry_id") if isinstance(approval.args, dict) else None
    if not isinstance(eid, str) or not IDENTIFIER.fullmatch(eid):
        return None
    from api.main import recost_enquiries
    current = recost_enquiries(store, [eid], approvals._today())  # noqa: SLF001 - the guardrails' own engine path
    enquiry, stored, result = store.get_enquiry(eid), store.get_result(eid), current["results"].get(eid)
    return {"enquiry": enquiry.model_dump(mode="json") if enquiry else None,
            "stored_result": stored.model_dump(mode="json") if stored else None,
            "current_result": result.model_dump(mode="json") if result else None,
            "failed": current["failed"].get(eid), "settings": store.settings().model_dump(mode="json")}


class _Review:
    """Everything a decision or link is bound to, derived from rows read in ONE transaction."""
    __slots__ = ("approval", "party", "phone", "contact_revision", "permission", "refusal", "digest")

    def __init__(self, scope, conn, approval: ApprovalRequest, *, lock: bool):
        self.approval, self.party, self.phone, self.permission = approval, None, None, None
        self.contact_revision, self.refusal, self.digest = None, None, None
        if approval.to_party_id is None or not IDENTIFIER.fullmatch(approval.to_party_id):
            self.refusal = "recipient unavailable"
            return
        self.party = _party(conn, approval.to_party_id, lock=lock)
        if self.party is None:
            self.refusal = "recipient unavailable"
            return
        if scope.kind == "trial":
            self.contact_revision = cm.revision(self.party)
            txstore = _InTransactionStore(scope.store, conn)
            from agent.business_identity import BusinessIdentity, bind_business_identity
            with bind_business_identity(BusinessIdentity(scope.schema.name, scope.config.unit_name,
                                                        scope.store.settings().workshop_city)):
                refused = approvals._refusal(txstore, approval)  # noqa: SLF001 - same quote/rate guardrails
            if refused:
                self.refusal = "approval business values changed or failed a guardrail"
                return
            payload = {"workspace_id": scope.workspace_id, "kind": "trial", "approval_id": approval.id,
                       "run_id": approval.run_id, "action": approval.action, "args": approval.args,
                       "preview_text": approval.preview_text, "party_id": self.party.id,
                       "contact_revision": self.contact_revision, "business": _business_snapshot(txstore, approval)}
            self.digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                                    ensure_ascii=True, default=str).encode("utf-8")).hexdigest()
            return
        try:
            self.phone = cm.validated_address(scope.workspace_id, scope.kind, scope.config.owner_phone,
                                              self.party).whatsapp_id
        except cm.ContactMissing:
            self.refusal = "recipient unavailable"
            return
        self.contact_revision = cm.revision(self.party)
        self.permission = _permission(conn, self.party.id, lock=lock)
        if (self.permission is None or not self.permission.active or self.permission.phone != self.phone
                or self.permission.contact_revision != self.contact_revision):
            self.refusal = "recipient permission required"
            return
        txstore = _InTransactionStore(scope.store, conn)
        # The guardrails re-render the outbound template with THIS workspace's business name (never the process
        # environment): bind the trusted identity from the directory record for exactly this check.
        from agent.business_identity import BusinessIdentity, bind_business_identity
        with bind_business_identity(BusinessIdentity(scope.schema.name, scope.config.unit_name,
                                                    scope.store.settings().workshop_city)):
            refused = approvals._refusal(txstore, approval)  # noqa: SLF001 - the existing read-only guardrail checks
        if refused:
            self.refusal = "approval business values changed or failed a guardrail"
            return
        payload = {"workspace_id": scope.workspace_id, "approval_id": approval.id, "run_id": approval.run_id,
                   "action": approval.action, "args": approval.args, "preview_text": approval.preview_text,
                   "party_id": self.party.id, "phone": self.phone, "contact_revision": self.contact_revision,
                   "permission_generation": int(self.permission.generation),
                   "business": _business_snapshot(txstore, approval)}
        self.digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                                                default=str).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- operations
def review(scope, approval_id: str) -> dict:
    """Read-only (no lock, no write): what the owner is about to decide and whether it can be authorized now."""
    store = _store(scope)
    with store._read() as conn:  # noqa: SLF001 - the store's own mapped read transaction
        approval = _approval(conn, approval_id, lock=False)
        r = _Review(scope, conn, approval, lock=False) if approval.status == ApprovalStatus.pending else None
        out = {"approval_id": approval.id, "action": approval.action, "status": approval.status.value,
               "preview_text": approval.preview_text, "workspace_kind": scope.kind,
               "can_approve": bool(r and r.digest), "refusal": r.refusal if r else "approval already decided",
               "review_revision": r.digest if r else None, "recipient": None, "recipient_permission": False}
        if r and r.party is not None:
            out["recipient"] = {"party_id": r.party.id, "name": r.party.name, "phone": r.phone or "",
                                "contact_revision": r.contact_revision}
            out["recipient_permission"] = bool(r.permission is not None and r.permission.active
                                               and r.refusal != "recipient permission required")
        return out


def set_permission(scope, control, party_id: str, *, attest: bool, expected_revision: str, clock=None) -> dict:
    """The owner's explicit attestation (attest=True) that this contact, at exactly this revision and number, agreed
    to receive WhatsApp messages from the business; or its withdrawal (attest=False), which also invalidates every
    manual-delivery authorization still awaiting a send to that contact."""
    store = _store(scope)
    _identifier(party_id, 404, "contact not found")
    if not isinstance(expected_revision, str) or not REVISION.fullmatch(expected_revision) or type(attest) is not bool:
        raise HostedApprovalRefused(422, "permission request invalid")
    if attest and scope.kind != "business":
        raise HostedApprovalRefused(403, "trial workspaces never send outbound messages")
    clock = clock or cp.utc_now
    try:
        return _set_permission(scope, control, store, party_id, attest, expected_revision, clock)
    except AuthorizationUnconfirmed:
        if attest:  # restrictive compensation: an attestation whose authority is unconfirmed never stands
            _compensate(store, scope, clock, lambda conn, now, actor: _deactivate_permission(
                conn, party_id, now, actor, "authorization unconfirmed"))
        raise


def _set_permission(scope, control, store, party_id, attest, expected_revision, clock) -> dict:
    with authorized_write(control, scope, store, capability=wc.CONFIGURE, clock=clock) as conn:
        party = _party(conn, party_id, lock=True)
        if party is None:
            raise HostedApprovalRefused(404, "contact not found")
        if cm.revision(party) != expected_revision:
            raise HostedApprovalRefused(409, "contact changed; reload it")
        phone = ""
        if attest:
            try:
                phone = cm.validated_address(scope.workspace_id, scope.kind, scope.config.owner_phone,
                                             party).whatsapp_id
            except cm.ContactMissing:
                raise HostedApprovalRefused(409, "this contact cannot receive messages") from None
        old = _permission(conn, party_id, lock=True)
        now, actor = clock(), scope.principal.user_id
        generation = (int(old.generation) + 1) if old else 1
        values = {"phone": phone, "contact_revision": expected_revision, "attested_by": actor, "attested_at": now,
                  "active": attest, "generation": generation}
        if old:
            conn.execute(update(permissions).where(permissions.c.party_id == party_id).values(**values))
        else:
            conn.execute(insert(permissions).values(party_id=party_id, **values))
        invalidated = 0 if attest else _invalidate_party(conn, party_id, now, actor)
        _audit(conn, now, actor, "permission_attested" if attest else "permission_withdrawn", party_id,
               generation=generation, contact_revision=expected_revision, phone_last4=phone[-4:] if phone else "",
               invalidated=invalidated)
        return {"party_id": party_id, "owner_attested": attest, "generation": generation,
                "invalidated_authorizations": invalidated}


def _invalidate_party(conn, party_id: str, now, actor: str, reason: str = "permission withdrawn") -> int:
    ids = list(conn.execute(select(bindings.c.approval_id).where(and_(
        bindings.c.party_id == party_id, bindings.c.status == AWAITING)).order_by(bindings.c.approval_id)
        .with_for_update()).scalars())
    for aid in ids:
        _invalidate(conn, aid, now, actor, reason)
    return len(ids)


def _deactivate_permission(conn, party_id: str, now, actor: str, reason: str) -> int:
    """Restrictive: the recipient permission (if active) is deactivated (new generation) and every awaiting
    authorization to that contact invalidated. Lock order: permission -> bindings (the party, when the caller holds it,
    was locked first)."""
    old = _permission(conn, party_id, lock=True)
    deactivated = False
    if old is not None and old.active:
        conn.execute(update(permissions).where(permissions.c.party_id == party_id).values(
            active=False, generation=int(old.generation) + 1))
        deactivated = True
    invalidated = _invalidate_party(conn, party_id, now, actor, reason)
    if deactivated or invalidated:
        _audit(conn, now, actor, "permission_invalidated", party_id, reason=reason, invalidated=invalidated)
    return invalidated


def contact_changed(conn, party_id: str, before_revision: str, after_revision: str, actor: str) -> None:
    """Called by api.contact_management.replace INSIDE the contact edit's own transaction (the party row is locked).
    Any real change to the contact ends its recipient permission and every awaiting authorization to it, durably:
    the contact revision is a content hash, so a later restoration of the previous values (A -> B -> A) must find
    nothing left to revive. A fresh, explicit attestation is required afterwards."""
    if before_revision != after_revision:
        _deactivate_permission(conn, party_id, cp.utc_now(), actor, "contact changed")


def _compensate(store, scope, clock, action) -> None:
    """After AuthorizationUnconfirmed: apply a RESTRICTIVE correction in a new workspace transaction (no fence is
    needed to take authority away). If even this fails, the stale state still cannot reach a recipient: every link
    request re-checks the authority under its own fence."""
    try:
        with store._write() as conn:  # noqa: SLF001
            action(conn, clock(), scope.principal.user_id)
    except Exception as exc:  # noqa: BLE001 - type only; the unconfirmed outcome is still reported to the caller
        import logging
        logging.getLogger(__name__).error("restrictive compensation failed (%s)", type(exc).__name__)


def _invalidate(conn, approval_id: str, now, actor: str, reason: str) -> None:
    conn.execute(update(bindings).where(and_(bindings.c.approval_id == approval_id, bindings.c.status == AWAITING))
                 .values(status=INVALIDATED))
    conn.execute(update(approval_deliveries).where(and_(
        approval_deliveries.c.approval_id == approval_id,
        approval_deliveries.c.delivery_status == DeliveryStatus.awaiting_manual_send.value))
        .values(delivery_status=DeliveryStatus.refused.value, delivery_error=reason[:120], delivery_updated_at=now))
    _audit(conn, now, actor, "authorization_invalidated", approval_id, reason=reason)


def decide(scope, control, approval_id: str, *, approved: bool, expected_review: Optional[str] = None,
           note: Optional[str] = None, clock=None) -> dict:
    """One owner decision, atomically, at most once. Approval needs the review revision the owner saw."""
    store = _store(scope)
    if type(approved) is not bool or (note is not None and (not isinstance(note, str) or len(note) > NOTE_MAX)):
        raise HostedApprovalRefused(422, "decision request invalid")
    if approved:
        if not isinstance(expected_review, str) or not REVISION.fullmatch(expected_review):
            raise HostedApprovalRefused(422, "decision request invalid")
    clock = clock or cp.utc_now
    try:
        approval = _decide(scope, control, store, approval_id, approved, expected_review, note, clock)
    except AuthorizationUnconfirmed:
        if approved:  # restrictive compensation: the authorization never becomes usable
            _compensate(store, scope, clock, lambda conn, now, actor: _invalidate(
                conn, approval_id, now, actor, "authorization unconfirmed"))
        raise
    approvals._settle_quietly(store, approval.run_id)  # noqa: SLF001 - run status bookkeeping after the commit
    return {"ok": True, "status": "approved" if approved else "rejected",
            "delivery_status": AWAITING if approved and scope.kind == "business" else None,
            "sent_verified": False}


def _decide(scope, control, store, approval_id, approved, expected_review, note, clock) -> ApprovalRequest:
    # REPEATABLE READ: the guardrails, the re-cost and the bound digest read ONE snapshot (no torn read across a
    # concurrent rate / settings / enquiry change); a concurrent change to a row this locks fails it (409, retry).
    with authorized_write(control, scope, store, capability=wc.DECIDE, clock=clock, isolation="REPEATABLE READ") \
            as conn:
        approval = _approval(conn, approval_id, lock=True)  # serialises every decision on this approval
        if approval.status != ApprovalStatus.pending:
            raise HostedApprovalRefused(409, "approval already decided")
        now, actor = clock(), scope.principal.user_id
        if approved:
            r = _Review(scope, conn, approval, lock=True)
            if r.digest is None:
                raise HostedApprovalRefused(409, r.refusal or "approval unavailable")
            if r.digest != expected_review:
                raise HostedApprovalRefused(409, "approval changed; review again")
            if scope.kind == "business":
                conn.execute(insert(bindings).values(
                    approval_id=approval.id, review_revision=r.digest, action=approval.action, party_id=r.party.id,
                    phone=r.phone, contact_revision=r.contact_revision, permission_generation=r.permission.generation,
                    preview_text=approval.preview_text, status=AWAITING, decided_by=actor, decided_at=now))
                conn.execute(insert(approval_deliveries).values(
                    approval_id=approval.id, delivery_status=DeliveryStatus.awaiting_manual_send.value,
                    delivery_updated_at=now))
        moved = conn.execute(update(approval_rows).where(and_(
            approval_rows.c.id == approval.id, approval_rows.c.status == ApprovalStatus.pending.value)).values(
            status=(ApprovalStatus.approved if approved else ApprovalStatus.rejected).value,
            decided_at=now, decided_by=actor, owner_note=note)).rowcount
        if moved != 1:
            raise HostedApprovalRefused(409, "approval already decided")
        _audit(conn, now, actor, "approval_approved" if approved else "approval_rejected", approval.id,
               review_revision=expected_review if approved else None)
    return approval


def whatsapp_link(scope, control, approval_id: str, clock=None) -> dict:
    """The Click-to-Chat link for an authorized manual delivery, after re-deriving every binding fact. Anything changed
    since the decision invalidates the authorization durably (then 409: decide a new approval)."""
    store = _store(scope)
    if scope.kind != "business":
        raise HostedApprovalRefused(403, "trial workspaces never send outbound messages")
    clock = clock or cp.utc_now
    try:
        return _whatsapp_link(scope, control, store, approval_id, clock)
    except AuthorizationUnconfirmed:
        def withhold(conn, now, actor):  # the URL was never returned: no "opened" link may be confirmed later
            conn.execute(update(bindings).where(and_(bindings.c.approval_id == approval_id,
                                                     bindings.c.status == AWAITING)).values(opened_at=None))
            _invalidate(conn, approval_id, now, actor, "authorization unconfirmed; link withheld")
        _compensate(store, scope, clock, withhold)
        raise


def _whatsapp_link(scope, control, store, approval_id, clock) -> dict:
    stale = False
    with authorized_write(control, scope, store, capability=wc.DECIDE, clock=clock, isolation="REPEATABLE READ") \
            as conn:
        approval = _approval(conn, approval_id, lock=True)
        if approval.status != ApprovalStatus.approved:
            raise HostedApprovalRefused(409, "manual delivery unavailable")
        r = _Review(scope, conn, approval, lock=True)  # party, then permission (the one workspace lock order)
        binding = conn.execute(select(bindings).where(bindings.c.approval_id == approval.id)
                               .with_for_update()).first()  # binding LAST: withdrawal locks party -> binding too
        if binding is None or binding.status != AWAITING:
            raise HostedApprovalRefused(409, "manual delivery unavailable")
        now, actor = clock(), scope.principal.user_id
        if (r.digest is None or r.digest != binding.review_revision or r.phone != binding.phone
                or r.party.id != binding.party_id or int(r.permission.generation) != int(binding.permission_generation)
                or approval.preview_text != binding.preview_text):
            _invalidate(conn, approval.id, now, actor, r.refusal or "recipient or business values changed")
            stale = True
        else:
            conn.execute(update(bindings).where(bindings.c.approval_id == approval.id).values(opened_at=now))
            _audit(conn, now, actor, "manual_link_issued", approval.id, phone_last4=binding.phone[-4:])
            phone, text = binding.phone, binding.preview_text
            party_id, name = r.party.id, r.party.name
    if stale:  # committed above: the authorization is gone for good
        approvals._settle_quietly(store, approval.run_id)  # noqa: SLF001
        raise HostedApprovalRefused(409, "recipient or business values changed; the approval was invalidated")
    return {"approval_id": approval.id, "url": f"https://wa.me/{phone}?text={quote(text, safe='')}",
            "recipient": {"party_id": party_id, "name": name, "phone_masked": _mask(phone)},
            "delivery_status": AWAITING, "sent_verified": False,
            "notice": "Opening WhatsApp does not send the message. Send it yourself, then confirm here."}


def owner_confirmed_sent(scope, control, approval_id: str, clock=None) -> dict:
    """Record the OWNER's report that they sent it (after a link was issued). Not a delivery verification. A repeat
    of the same confirmation answers the same outcome (idempotent); anything else is refused."""
    store = _store(scope)
    clock = clock or cp.utc_now
    with authorized_write(control, scope, store, capability=wc.DECIDE, clock=clock) as conn:
        approval = _approval(conn, approval_id, lock=True)
        binding = conn.execute(select(bindings).where(bindings.c.approval_id == approval.id)
                               .with_for_update()).first()
        if binding is not None and binding.status == CONFIRMED:
            last = conn.execute(select(hosted_audit.c.detail).where(and_(
                hosted_audit.c.subject == approval.id, hosted_audit.c.event == "owner_confirmed_sent"))
                .order_by(hosted_audit.c.seq.desc()).limit(1)).scalar()
            return {"ok": True, "approval_id": approval.id, "delivery_status": CONFIRMED, "sent_verified": False,
                    "repeated": True, "after_invalidation": bool((last or {}).get("after_invalidation"))}
        # A link already DISCLOSED cannot be retracted: if the authorization was invalidated after it was issued, the
        # owner's report that they sent it is still recorded (truthfully flagged), never refused. Without an issued
        # link there is nothing the owner could have sent from this approval.
        if approval.status != ApprovalStatus.approved or binding is None \
                or binding.status not in (AWAITING, INVALIDATED) or binding.opened_at is None:
            raise HostedApprovalRefused(409, "manual delivery unavailable")
        after = binding.status == INVALIDATED
        now, actor = clock(), scope.principal.user_id
        conn.execute(update(bindings).where(bindings.c.approval_id == approval.id)
                     .values(status=CONFIRMED, confirmed_at=now))
        conn.execute(update(approval_deliveries).where(and_(
            approval_deliveries.c.approval_id == approval.id,
            approval_deliveries.c.delivery_status.in_((DeliveryStatus.awaiting_manual_send.value,
                                                       DeliveryStatus.refused.value))))
            .values(delivery_status=DeliveryStatus.owner_confirmed_sent.value, delivery_updated_at=now))
        _audit(conn, now, actor, "owner_confirmed_sent", approval.id, **({"after_invalidation": True} if after else {}))
    approvals._settle_quietly(store, approval.run_id)  # noqa: SLF001
    return {"ok": True, "approval_id": approval.id, "delivery_status": CONFIRMED, "sent_verified": False,
            "repeated": False, "after_invalidation": after}


def audit_trail(scope, subject: str, *, limit: int = 50) -> list:
    """Read-only audit history for one approval or contact (newest first)."""
    store = _store(scope)
    _identifier(subject, 404, "not found")
    with store._read() as conn:  # noqa: SLF001
        rows = conn.execute(select(hosted_audit).where(hosted_audit.c.subject == subject)
                            .order_by(hosted_audit.c.seq.desc()).limit(max(1, min(int(limit), 200)))).all()
    return [{"at": r.at.isoformat() if r.at else None, "actor": r.actor, "event": r.event, "detail": r.detail}
            for r in rows]

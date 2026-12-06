"""Human approval: the ONLY code path that sends anything to a supplier, transporter or buyer. OWNER: Tarang.

GET  /approvals?status=pending   approval inbox for the dashboard
POST /approvals/{id}/decide      {"approved": true|false, "note": "..."}
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from shared.models import AgentEvent, ApprovalStatus, EventKind

router = APIRouter()
log = logging.getLogger(__name__)

# Claims a pending approval for one decision. Process-local, enough for InMemoryStore in one process.
# T2.3 (SqlStore) must do the same atomically in the database, e.g.
#   UPDATE approvals SET status=:new, decided_at=:at, decided_by=:by, owner_note=:note
#   WHERE id=:id AND status='pending'     -- exactly one row updated = this request won; 0 rows = 409
# Never held while sending or running the agent.
_claim_lock = threading.Lock()

# What the agent is told about the send (approval_decided event text). Never claims more than is known.
_DELIVERY_NOTE = {
    "dry_run": "dry run: the message was not actually sent",
    "sent": "WhatsApp accepted the message (delivery to the recipient is not confirmed yet)",
    "failed": "the message was NOT sent: WhatsApp did not accept it, and it will not be resent automatically",
    "unknown": "WhatsApp delivery is uncertain: the message may or may not have been delivered; "
               "it will not be resent automatically and must not be resent until the owner has checked",
    None: "nothing was sent: no recipient on file",
}


def _send_failure_detail(outcome: str, reason: str) -> str:
    """The 502 explanation for the owner: the approval stands, nothing is resent, what to do next."""
    if outcome == "unknown":
        return ("Approved, but WhatsApp did not confirm the message: it may already have been delivered. "
                "Check with the recipient before sending it again by hand. It will not be resent automatically.")
    return (f"Approved, but the message was not sent: WhatsApp did not accept it ({reason}). "
            "It will not be resent automatically. Fix the problem, then send it yourself.")


class DecideIn(BaseModel):
    approved: bool
    note: str | None = None


@router.get("/approvals")
def list_approvals(status: str = "pending"):
    from api.deps import get_store
    return [a.model_dump(mode="json") for a in get_store().approvals.values() if a.status.value == status]


@router.post("/approvals/{approval_id}/decide")
def decide_route(approval_id: str, body: DecideIn):
    return decide(approval_id, body.approved, by="owner_dashboard", note=body.note)


def decide(approval_id: str, approved: bool, by: str, note: str | None = None):
    from agent import guardrails
    from api.deps import get_store, process_event
    from api.whatsapp import OutboundError, send_text
    s = get_store()
    with _claim_lock:  # check and claim together: only one request can move a pending approval (no I/O held here)
        a = s.approvals.get(approval_id)
        if not a or a.status != ApprovalStatus.pending:
            raise HTTPException(409, "not pending")  # also stops a second approval from sending again
        a.status = ApprovalStatus.approved if approved else ApprovalStatus.rejected
        a.decided_at, a.decided_by, a.owner_note = datetime.now(), by, note
    sent = failure = None
    outcome = None  # dry_run | sent | failed | unknown | None (no recipient); only when approved
    if approved:
        # Last line of defence: leak check again on the exact text, just before sending (G7)
        r = s.get_result(a.args.get("enquiry_id", "")) if a.action == "send_quote" else None
        secrets = [r.walk_away, r.worst_cost, r.expected_cost] if r else []
        block = guardrails.check_outbound(a.preview_text, [x for x in secrets if str(x) != a.args.get("price_per_piece")])
        if block:
            a.status = ApprovalStatus.rejected
            raise HTTPException(422, f"blocked by {block.guardrail}: {block.reason}")
        party = s.get_party(a.to_party_id) if a.to_party_id else None
        if party:
            try:
                sent = send_text(party.phone, a.preview_text)  # one attempt; send_text never retries
                outcome = "dry_run" if sent.get("dry_run") else "sent"
            except OutboundError as e:  # the approval stands; the owner decides what to do next
                outcome, failure = e.status, str(e)
                log.warning("approval %s approved but the message was %s (not resent)", a.id, outcome)
    text = f"owner {'approved' if approved else 'rejected'} {a.action}" + (f" with note: {note}" if note else "")
    if approved:
        text += f"; {_DELIVERY_NOTE[outcome]}"
    event = AgentEvent(id=s.new_id("ev"), kind=EventKind.approval_decided, approval_id=a.id, text=text,
                       created_at=datetime.now())
    if outcome is None:
        process_event(event)  # nothing was sent: errors surface as before
    else:
        try:
            process_event(event)
        except Exception as e:  # noqa: BLE001 - a send was attempted: its outcome must reach the caller, not a 500
            log.error("approval %s: follow-up agent run failed (%s); the %s send outcome stands",
                      a.id, type(e).__name__, outcome)
    if failure is not None:
        raise HTTPException(502, _send_failure_detail(outcome, failure.split(": ", 1)[-1]))
    return {"ok": True, "status": a.status.value, "sent": sent}

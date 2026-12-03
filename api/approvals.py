"""Human approval: the ONLY code path that sends anything to a supplier, transporter or buyer. OWNER: Tarang.

GET  /approvals?status=pending   approval inbox for the dashboard
POST /approvals/{id}/decide      {"approved": true|false, "note": "..."}
"""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from shared.models import AgentEvent, ApprovalStatus, EventKind

router = APIRouter()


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
    from api.whatsapp import send_text
    s = get_store()
    a = s.approvals.get(approval_id)
    if not a or a.status != ApprovalStatus.pending:
        raise HTTPException(409, "not pending")
    a.status = ApprovalStatus.approved if approved else ApprovalStatus.rejected
    a.decided_at, a.decided_by, a.owner_note = datetime.now(), by, note
    sent = None
    if approved:
        # Last line of defence: leak check again on the exact text, just before sending (G7)
        r = s.get_result(a.args.get("enquiry_id", "")) if a.action == "send_quote" else None
        secrets = [r.walk_away, r.worst_cost, r.expected_cost] if r else []
        block = guardrails.check_outbound(a.preview_text, [x for x in secrets if str(x) != a.args.get("price_per_piece")])
        if block:
            a.status = ApprovalStatus.rejected
            raise HTTPException(422, f"blocked by {block.guardrail}: {block.reason}")
        party = s.get_party(a.to_party_id) if a.to_party_id else None
        sent = send_text(party.phone, a.preview_text) if party else None
    process_event(AgentEvent(id=s.new_id("ev"), kind=EventKind.approval_decided, approval_id=a.id,
                             text=f"owner {'approved' if approved else 'rejected'} {a.action}"
                                  + (f" with note: {note}" if note else ""), created_at=datetime.now()))
    return {"ok": True, "status": a.status.value, "sent": sent}

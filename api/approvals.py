"""Human approval: the ONLY code path that sends anything to a supplier, transporter or buyer. OWNER: Tarang.

GET  /approvals?status=pending   approval inbox for the dashboard
POST /approvals/{id}/decide      {"approved": true|false, "note": "..."}
"""
from __future__ import annotations

import logging
import threading
from datetime import date, datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from shared.models import AgentEvent, ApprovalStatus, EventKind

router = APIRouter()
log = logging.getLogger(__name__)

# One decision per approval: AgentStore.decide_approval moves it from pending atomically (InMemoryStore: a store lock;
# SqlStore: UPDATE ... WHERE id = :id AND status = 'pending'). It returns None to every request but the one that
# moved it (HTTP 409). Nothing is held while the leak check runs, while sending, or while the agent runs.

# What the agent is told about the send (approval_decided event text). Never claims more than is known.
_DELIVERY_NOTE = {
    "dry_run": "dry run: the message was not actually sent",
    "sent": "WhatsApp accepted the message (delivery to the recipient is not confirmed yet)",
    "failed": "the message was NOT sent: WhatsApp did not accept it, and it will not be resent automatically",
    "unknown": "WhatsApp delivery is uncertain: the message may or may not have been delivered; "
               "it will not be resent automatically and must not be resent until the owner has checked",
    None: "nothing was sent: no recipient on file",
    "manual": "approved for manual sending: the app sent nothing; the owner may open WhatsApp and send it "
              "themselves, and it is not known whether they have",
}


def _send_failure_detail(outcome: str, reason: str) -> str:
    """The 502 explanation for the owner: the approval stands, nothing is resent, what to do next."""
    if outcome == "unknown":
        return ("Approved, but WhatsApp did not confirm the message: it may already have been delivered. "
                "Check with the recipient before sending it again by hand. It will not be resent automatically.")
    return (f"Approved, but the message was not sent: WhatsApp did not accept it ({reason}). "
            "It will not be resent automatically. Fix the problem, then send it yourself.")


def _today() -> date:
    """The decision date for quote expiry (tests pin it)."""
    return date.today()


def _quote_expiry_problem(args, today: date) -> str | None:
    """Why a quote must not be sent today, or None. valid_until is the stored YYYY-MM-DD written by draft_quote;
    valid until today is still valid today. Missing or unreadable (e.g. a record from before T3.2) = not sent:
    its expiry cannot be established."""
    from agent.tools.action_tools import parse_valid_until
    raw = args.get("valid_until") if isinstance(args, dict) else None
    until = parse_valid_until(raw)
    if until is None:
        return ("Not sent: this quote has no readable validity date, so it cannot be checked for expiry. "
                "It is rejected; draft a new quote.")
    if until < today:
        return (f"Not sent: this quote expired on {until} (valid till {until}). It is rejected; draft a new quote "
                "with a fresh validity date.")
    return None


class DecideIn(BaseModel):
    approved: bool
    note: str | None = None


@router.get("/approvals")
def list_approvals(status: str = "pending"):
    from api.deps import get_store
    return [a.model_dump(mode="json") for a in get_store().list_approvals(status)]


@router.get("/quotes")
def list_quotes():
    """T3.4 quote lifecycle, derived from the send_quote approvals and their delivery records (no second source of
    truth). Quote fields + delivery_status / delivery_message_id / delivery_error. status: pending_approval
    (expired once valid_until has passed), rejected (by the owner or refused by a check), sent ONLY when WhatsApp
    accepted it, approved otherwise (dry run, failed, unknown, or no record: see delivery_status). Oldest first."""
    from api.deps import get_store
    from shared.models import Basis, DeliveryStatus, Quote, QuoteStatus
    s, today, out = get_store(), _today(), []
    for a in s.list_approvals():
        args = a.args if isinstance(a.args, dict) else {}
        if a.action != "send_quote":
            continue
        e = s.get_enquiry(args.get("enquiry_id")) if isinstance(args.get("enquiry_id"), str) else None
        from agent.tools.action_tools import _as_decimal, parse_valid_until
        price, until = _as_decimal(args.get("price_per_piece")), parse_valid_until(args.get("valid_until"))
        if e is None or price is None or until is None:
            continue  # not readable as a quote (e.g. a hand-made or older record); it stays visible in /approvals
        if a.status == ApprovalStatus.pending:
            status = QuoteStatus.expired if until < today else QuoteStatus.pending_approval
        elif a.status == ApprovalStatus.rejected:
            status = QuoteStatus.rejected
        else:
            status = QuoteStatus.sent if a.delivery_status == DeliveryStatus.accepted else QuoteStatus.approved
        q = Quote(id=a.id, enquiry_id=e.id, buyer_id=a.to_party_id, price_per_piece=price, qty=e.qty,
                  basis=Basis.delivered if e.freight_payer == "seller" else Basis.ex_works, valid_until=until,
                  status=status, approval_id=a.id)
        out.append(q.model_dump(mode="json") | {
            "delivery_status": a.delivery_status.value if a.delivery_status else None,
            "delivery_message_id": a.delivery_message_id, "delivery_error": a.delivery_error})
    return out


@router.post("/approvals/{approval_id}/decide")
def decide_route(approval_id: str, body: DecideIn):
    return decide(approval_id, body.approved, by="owner_dashboard", note=body.note)


def _block_text(block) -> str | None:
    return f"blocked by {block.guardrail}: {block.reason}" if block else None


def _refusal(s, pending) -> str | None:
    """Why this approved message must not be sent, or None. Read-only: nothing is written here."""
    from agent import guardrails
    from agent.tools.action_tools import check_quote_approval, check_rates_approval
    if pending.action == "send_quote":
        refusal = _quote_expiry_problem(pending.args, _today())  # T3.2: never send an expired quote
        if refusal is None:
            refusal = _block_text(check_quote_approval(s, pending))  # stored data: result, validity, preview, G7
        if refusal is None:
            # T3.4: cost the enquiry again now (today's rates, settings and date) through the same engine path,
            # writing nothing, and check the quote against that too (G8, current walk-away, G7).
            from api.main import recost_enquiries
            eid = pending.args["enquiry_id"]
            out = recost_enquiries(s, [eid], _today())
            if eid in out["failed"] or eid not in out["results"]:
                refusal = (f"Not sent: the enquiry cannot be costed with today's data "
                           f"({out['failed'].get(eid, 'no result')}). It is rejected; draft a new quote.")
            else:
                refusal = _block_text(check_quote_approval(s, pending, current=out["results"][eid]))
        return refusal
    if pending.action == "request_rates":
        return _block_text(check_rates_approval(s, pending))
    # Only send_quote and request_rates are created by a tool (agent/tools/action_tools.py), and each is verified
    # above. Anything else (send_message, award_order, a hand-made or older record) has no verifier: never sent.
    log.warning("approval %s has an unsupported action; refused", pending.id)
    return "Not sent: this kind of approval cannot be verified before sending, so it is rejected."


# T3.4 run status once a run has no pending approvals left (AgentRun.status values only)
_SETTLE_LOCK = threading.Lock()  # one process: settlements of all runs are serialised (short, no network inside)
_SEVERITY = {"waiting_approval": 0, "done": 1, "blocked": 2, "error": 3}


_WAITING = "Waiting for your approval:"  # agent.loop.approval_summary's opening (the closing line of a waiting run)
_LEAD = {"done": "Approvals settled", "blocked": "Blocked at approval", "error": "Needs your attention"}


def _approval_outcome(a) -> str:
    """What happened to one resolved approval, from its stored decision and delivery record only. Never claims more
    than is known: WhatsApp acceptance is not delivery, and a dry run sent nothing."""
    from shared.models import DeliveryStatus as D
    if a.status == ApprovalStatus.rejected:
        if a.delivery_status == D.refused:
            return "refused by the approval-time check, not sent"
        return "rejected by you, not sent"
    return {
        D.dry_run: "approved; dry run, the message was not actually sent",
        D.accepted: "approved; WhatsApp accepted the message (delivery to the recipient is not confirmed)",
        D.failed: "approved but NOT sent: WhatsApp did not accept it; it will not be resent automatically",
        D.unknown: "approved, but delivery is uncertain: check with the recipient before sending it again",
        D.not_attempted: "approved but NOT sent: no recipient on file",
        D.awaiting_manual_send: "approved; the app sent nothing: send it yourself on WhatsApp",
        D.owner_confirmed_sent: "approved; you marked it as sent on WhatsApp (your confirmation, not verified "
                                "by the app)",
        D.refused: "approved, then refused by a safety re-check when its WhatsApp link was asked for: no new link "
                   "will be given (a link given earlier may already have been used); draft it again",
    }.get(a.delivery_status, "approved; delivery not recorded")


def _approval_label(s, a) -> str:
    """'quote to Pune Auto Components (appr_15)', the wording of the waiting line (agent.loop.describe_approval)."""
    party = s.get_party(a.to_party_id) if a.to_party_id else None
    what = {"send_quote": "quote", "request_rates": "rate request"}.get(a.action, a.action.replace("_", " "))
    return f"{what} to {party.name} ({a.id})" if party else f"{what} ({a.id})"


def settled_text(s, previous: str | None, status: str, mine: list) -> str:
    """Deterministic closing line of a settled run (no LLM): one outcome per approval, oldest first. Anything the run
    said before its waiting line (e.g. "Rate NOT saved: ...") is kept; the waiting line itself is replaced."""
    summary = f"{_LEAD[status]}: " + "; ".join(f"{_approval_label(s, a)} {_approval_outcome(a)}" for a in mine) + "."
    prev = previous or ""
    cuts = [i for i in (prev.find(m) for m in (_WAITING, *(f"{lead}:" for lead in _LEAD.values()))) if i >= 0]
    before = prev[:min(cuts)].strip() if cuts else ""  # no waiting or settled line found: nothing else is kept
    return f"{before} {summary}".strip()


def settle_run(s, run_id: str) -> str | None:
    """A run waiting for approvals ends once every approval of it is resolved: "error" if any approved message was
    not confirmed sent (failed, unknown, no recipient), else "blocked" if a check refused one, else "done" (sent, dry
    run, or rejected by the owner). Its final_text becomes settled_text (what happened to each approval); its trace
    (steps) is unchanged. Returns the status saved, or None (nothing changed: repeating a settlement is a no-op).
    Not resolved yet = no change: a pending approval, an approved one being sent (`sending`), or an approved one with
    no delivery record yet (the moment between the decision and the send claim). Every decision calls this AFTER
    recording its own outcome, so the last one to finish settles the run. A refusal is written in two steps (rejected,
    then `refused`): a settlement in between reads it as an owner rejection, so a later settlement may only raise
    the status (done -> blocked -> error), never lower it. One lock per process makes each read-and-save atomic."""
    from shared.models import DeliveryStatus
    with _SETTLE_LOCK:
        mine = [a for a in s.list_approvals() if a.run_id == run_id]
        run = next((r for r in s.list_runs() if r.id == run_id), None)
        if run is None or run.status not in _SEVERITY or not mine:
            return None
        if any(a.status == ApprovalStatus.pending or (a.status == ApprovalStatus.approved and a.delivery_status in
                                                      (None, DeliveryStatus.sending)) for a in mine):
            return None
        # An approved message not sent for a known bad reason is an error. Manual mode: awaiting_manual_send and
        # owner_confirmed_sent are a finished approval workflow (the app never sends), not a failed send.
        bad = (DeliveryStatus.failed, DeliveryStatus.unknown, DeliveryStatus.not_attempted)
        if any(a.status == ApprovalStatus.approved and a.delivery_status in bad for a in mine):
            status = "error"
        elif any(a.delivery_status == DeliveryStatus.refused for a in mine):
            status = "blocked"
        else:
            status = "done"
        if _SEVERITY[status] < _SEVERITY[run.status]:
            return None  # never lower a more severe outcome, nor replace its summary with a milder one
        text = settled_text(s, run.final_text, status, mine)
        if status == run.status and text == run.final_text:
            return None
        # Same status, new text: a later record of the same severity (e.g. a refusal written after an owner-rejection
        # reading, while another approval already made the run "error") corrects one approval's line.
        s.save_run(run.model_copy(update={"status": status, "final_text": text}))
        return status


def _settle_quietly(s, run_id: str) -> None:
    try:
        settle_run(s, run_id)
    except Exception as e:  # noqa: BLE001 - the decision and any send stand; the run status is bookkeeping
        log.error("run %s status could not be updated (%s)", run_id, type(e).__name__)


def decide(approval_id: str, approved: bool, by: str, note: str | None = None):
    from api import workspace_context as wc
    if wc.is_hosted():
        raise HTTPException(403, "hosted approval requires the durable owner decision route")
    from api.deps import AgentUnavailable, get_store, process_event
    from api.whatsapp import OutboundError, send_text
    from shared.models import DeliveryStatus
    from api import manual
    from api.whatsapp import outbound_mode
    s = get_store()
    pending = s.get_approval(approval_id)
    if pending is None or pending.status != ApprovalStatus.pending:
        raise HTTPException(409, "not pending")  # also stops a second approval from sending again
    mode = outbound_mode()
    contact = None
    if approved and mode == "invalid":
        raise HTTPException(503, "Not approved: WHATSAPP_OUTBOUND_MODE is not valid (cloud or manual), so nothing "
                                 "can be sent. The approval is still pending.")
    if approved and mode == "manual":
        # A setup problem, not an unsafe message: the approval stays pending (nothing recorded) so the owner can
        # register the recipient and approve again. Never Party.phone, never a seed number.
        contact = manual.contact_for(s, pending.to_party_id)  # 503 misconfigured contacts, 422 none registered
    if approved:
        # Last lines of defence, on the exact stored record, before the approval is claimed: a refused message is
        # stored as rejected and never approved, and nothing is sent. No store lock or transaction is held here.
        refusal = _refusal(s, pending)
        if refusal:
            if s.decide_approval(approval_id, ApprovalStatus.rejected, by, note) is None:
                raise HTTPException(409, "not pending")  # another decision won meanwhile: it stands, untouched
            s.record_delivery(approval_id, DeliveryStatus.refused, error=refusal[:300])
            _settle_quietly(s, pending.run_id)
            raise HTTPException(422, refusal)
    a = s.decide_approval(approval_id, ApprovalStatus.approved if approved else ApprovalStatus.rejected, by, note)
    if a is None:
        raise HTTPException(409, "not pending")  # another request decided first; only its decision can send
    # From here `a` is the stored record this request moved; the decision is already committed. Approvals are
    # insert-only, so its message is the one G7 checked; the send uses that checked copy (`pending`) explicitly.
    sent = failure = None
    outcome = None  # dry_run | sent | failed | unknown | manual | None (no recipient); only when approved
    if approved:
        party = s.get_party(pending.to_party_id) if pending.to_party_id else None
        if party is None:
            s.record_delivery(a.id, DeliveryStatus.not_attempted, error="no recipient on file")
        elif mode == "manual":
            # The app sends nothing. The recipient's registered contact is bound to this approval for this server
            # session, so a later contact change never redirects it (api/manual.py).
            manual.bind(a.id, pending.to_party_id, contact)
            if not s.record_delivery(a.id, DeliveryStatus.awaiting_manual_send):
                log.error("approval %s: delivery record already exists; nothing recorded again", a.id)
                raise HTTPException(409, "this approval already has a delivery record; nothing was changed")
            outcome = "manual"
            sent = {"manual": True, "delivery_status": DeliveryStatus.awaiting_manual_send.value}
        elif not s.record_delivery(a.id, DeliveryStatus.sending):
            # The one send claim is taken (cannot happen to the decision's winner unless records were changed by
            # hand): never send twice. The approval stands; nothing is sent by this request.
            log.error("approval %s: send already claimed; not sent again", a.id)
            raise HTTPException(409, "this approval's message was already claimed for sending; not sent again")
        else:
            # The claim is committed before the network call: after a crash here the record says "sending"
            # (may have been sent), never "nothing sent". No transaction is open during the send.
            try:
                sent = send_text(party.phone, pending.preview_text)  # one attempt; send_text never retries
                outcome = "dry_run" if sent.get("dry_run") else "sent"
                s.record_delivery(a.id, DeliveryStatus.dry_run if outcome == "dry_run" else DeliveryStatus.accepted,
                                  message_id=None if outcome == "dry_run" else sent.get("message_id"))
            except OutboundError as e:  # the approval stands; the owner decides what to do next
                outcome, failure = e.status, str(e)
                s.record_delivery(a.id, DeliveryStatus(outcome), error=failure[:300])  # no body, phone or token
                log.warning("approval %s approved but the message was %s (not resent)", a.id, outcome)
    _settle_quietly(s, a.run_id)
    text = f"owner {'approved' if approved else 'rejected'} {a.action}" + (f" with note: {note}" if note else "")
    if approved:
        text += f"; {_DELIVERY_NOTE[outcome]}"
    event = AgentEvent(id=s.new_id("ev"), kind=EventKind.approval_decided, approval_id=a.id, text=text,
                       created_at=datetime.now())
    if outcome in (None, "manual"):
        try:
            process_event(event)  # nothing was sent: other errors surface as before
        except AgentUnavailable:  # the decision is stored and stands; only the agent's acknowledgement is missing
            log.error("approval %s decided; follow-up agent run not started (agent unavailable)", a.id)
    else:
        try:
            process_event(event)
        except Exception as e:  # noqa: BLE001 - a send was attempted: its outcome must reach the caller, not a 500
            log.error("approval %s: follow-up agent run failed (%s); the %s send outcome stands",
                      a.id, type(e).__name__, outcome)
    if failure is not None:
        raise HTTPException(502, _send_failure_detail(outcome, failure.split(": ", 1)[-1]))
    return {"ok": True, "status": a.status.value, "sent": sent}  # delivery record: GET /approvals?status=...

"""Assisted WhatsApp, manual outbound (batch 2). OWNER: Tarang.

WHATSAPP_OUTBOUND_MODE=manual: the app never sends to a supplier, transporter or buyer (whatsapp._send refuses every
send). After the owner approves a message (approvals.decide, every existing check unchanged), its delivery record is
`awaiting_manual_send`; the owner asks for an official Click-to-Chat link, opens their own WhatsApp with the exact
approved text pre-filled, and presses Send there. Nothing here proves that WhatsApp opened or that anything was sent.

POST /approvals/{id}/whatsapp-link  -> {approval_id, url, recipient: {party_id, name, phone_masked}, delivery_status}
POST /approvals/{id}/manual-sent    -> {ok, approval_id, delivery_status: "owner_confirmed_sent"}
Both 404 unless manual mode is on.

Recipients: MANUAL_WHATSAPP_CONTACTS (server configuration, .env only, never committed), "party_id=digits,..."
(8-15 digits, international, no "+"). A register of CONSENTING demo/test recipients for existing parties, not
production contact management. Party.phone and the seed's made-up numbers are never used for a link, and a seed
number registered explicitly (for any party) is refused. Read once per server process and fixed for it; any invalid
entry (malformed, duplicate party or number, unknown party, a party that cannot receive messages, the owner's own
number, a seed number) disables every link: fail closed. Errors name parties, never numbers. Passing these checks
does not prove who owns a number or that they agreed to be messaged: that is the person configuring it.

Session boundary: at approval the recipient's registered number is bound to that approval in this process. A link is
given only while the binding still equals the register; an approval from an earlier server session has no binding
and gets no link (draft and approve it again), so a changed register never silently redirects an approved message.

Local only: the link holds the recipient's real number and the quote. The API has no login; the mode flag and the
127.0.0.1 binding are not authentication, and manual mode must never be exposed (no public tunnel).
"""
from __future__ import annotations

import logging
import os
import re
import threading
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Response

from api.workspace_context import refuse_in_hosted
from shared.models import ApprovalStatus, DeliveryStatus, PartyType

# Hosted mode (Batch 5.3b): one process-wide contact register and approval bindings cannot be shared by workspaces,
# so contact lookup, binding, link generation and both routes refuse first (refuse_in_hosted; no-op locally).

log = logging.getLogger(__name__)
router = APIRouter()

CONTACTS_ENV = "MANUAL_WHATSAPP_CONTACTS"
CLICK_TO_CHAT = "https://wa.me/"
RECIPIENT_TYPES = (PartyType.supplier, PartyType.transporter, PartyType.buyer)
_PARTY_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_NUMBER_RE = re.compile(r"[0-9]{8,15}")


class ContactsError(ValueError):
    """The contact register cannot be used. The message names entries by position or party id, never a number."""


def parse_contacts(raw: str | None) -> dict[str, str]:
    """{party_id: digits} from "party_id=digits,party_id=digits". Empty or unset = {} (no links). Raises
    ContactsError for any malformed entry or a duplicate party or number."""
    raw = (raw or "").strip()
    if not raw:
        return {}
    out: dict[str, str] = {}
    for i, entry in enumerate(raw.split(","), start=1):
        party_id, sep, number = (x.strip() for x in entry.partition("="))
        if not sep or not _PARTY_ID_RE.fullmatch(party_id) or not _NUMBER_RE.fullmatch(number):
            raise ContactsError(f"entry {i} is not party_id=digits (8-15 digits, international, no '+')")
        if party_id in out:
            raise ContactsError(f"party {party_id} is listed more than once")
        if number in out.values():
            raise ContactsError(f"party {party_id} has the same number as another party")
        out[party_id] = number
    return out


def seed_numbers() -> frozenset[str]:
    """The made-up phone numbers of the demo seed's parties (engine/seed, the one source of the demo party book).
    They belong to nobody who agreed to receive messages, so none may be registered as a manual contact."""
    import json
    from api.deps import SEED
    return frozenset(str(p["phone"]) for p in json.loads(SEED.read_text(encoding="utf-8"))["parties"]
                     if p.get("phone"))


def check_contacts(contacts: dict[str, str], parties, owner_phone: str | None,
                   fictional: frozenset[str] = frozenset()) -> None:
    """Every entry must be an existing supplier, transporter or buyer, never the owner's own number and never one of
    `fictional` (manual mode passes seed_numbers(); other callers decide for themselves, so a real party book is not
    restricted). Passing proves only the format and these rules, not who owns a number or that they agreed."""
    book = {p.id: p for p in parties}
    for party_id, number in contacts.items():
        if number in fictional:
            raise ContactsError(f"party {party_id} has a made-up demo number from the seed, not a real contact")
        p = book.get(party_id)
        if p is None:
            raise ContactsError(f"party {party_id} is not in the party book")
        if p.type not in RECIPIENT_TYPES:
            raise ContactsError(f"party {party_id} is a {p.type.value}, not a supplier, transporter or buyer")
        if owner_phone and number == owner_phone:
            raise ContactsError(f"party {party_id} has the owner's own number")


_lock = threading.Lock()  # the register, the bindings, and every link / confirmation in this process
_loaded: dict[str, str] | ContactsError | None = None
_bindings: dict[str, tuple[str, str]] = {}  # approval id -> (party id, number) bound at approval, this process only


def _register() -> dict[str, str]:
    """The process's register, read from the environment once and then fixed. Caller holds _lock."""
    global _loaded
    if _loaded is None:
        try:
            _loaded = parse_contacts(os.getenv(CONTACTS_ENV))
        except ContactsError as e:
            _loaded = e
    if isinstance(_loaded, ContactsError):
        raise _loaded
    return _loaded


def _reset() -> None:
    """Tests only: forget the register and the bindings, as a new server process would."""
    global _loaded
    with _lock:
        _loaded = None
        _bindings.clear()


def _contact(store, party_id: str | None) -> str:
    """The registered number of this party, or an HTTPException. Caller holds _lock."""
    try:
        contacts = _register()
        check_contacts(contacts, store.list_parties(), store.settings().owner_phone, seed_numbers())
    except ContactsError as e:
        raise HTTPException(503, f"Manual WhatsApp contacts are misconfigured ({e}); no WhatsApp link can be "
                                 f"made. Fix {CONTACTS_ENV} and restart the server.") from None
    number = contacts.get(party_id) if party_id else None
    if number is None:
        raise HTTPException(422, f"No WhatsApp contact is registered for {party_id or 'this recipient'} in manual "
                                 f"mode, so this message cannot be sent by hand. Nothing was changed. Register a "
                                 f"consenting contact in {CONTACTS_ENV} and restart the server.")
    return number


def contact_for(store, party_id: str | None) -> str:
    refuse_in_hosted("manual WhatsApp contacts")
    with _lock:
        return _contact(store, party_id)


def bind(approval_id: str, party_id: str, number: str) -> None:
    refuse_in_hosted("manual WhatsApp contacts")
    with _lock:
        _bindings[approval_id] = (party_id, number)


def click_to_chat_url(number: str, text: str) -> str:
    """https://wa.me/<digits>?text=<the exact text, UTF-8 percent-encoded; nothing left unencoded>."""
    refuse_in_hosted("WhatsApp links")
    return f"{CLICK_TO_CHAT}{number}?text={quote(text, safe='')}"


def _require_manual() -> None:
    refuse_in_hosted("manual WhatsApp sending")  # first: before the store, the register or any lock
    from api.whatsapp import outbound_mode
    if outbound_mode() != "manual":
        raise HTTPException(404)


_NOT_ELIGIBLE = {
    DeliveryStatus.refused: "It was refused by a safety re-check, so no new WhatsApp link is given (a link given "
                            "earlier may already have been used). Draft and approve it again.",
    DeliveryStatus.owner_confirmed_sent: "You already marked it as sent on WhatsApp; no new link is given.",
}


def _ineligible(a) -> str | None:
    """Why this approval may not release a link, or None."""
    if a.status == ApprovalStatus.pending:
        return "It is not approved yet: approve it first. No link was made."
    if a.status != ApprovalStatus.approved:
        return "It was rejected, so nothing may be sent. No link was made."
    if a.delivery_status == DeliveryStatus.awaiting_manual_send:
        return None
    return _NOT_ELIGIBLE.get(a.delivery_status, "It was not approved for manual sending (approved in another "
                                                "mode, or its outcome is not known). No link was made.")


def _get(store, approval_id: str):
    a = store.get_approval(approval_id)
    if a is None:
        raise HTTPException(404, f"unknown approval {approval_id}")
    return a


@router.post("/approvals/{approval_id}/whatsapp-link")
def whatsapp_link(approval_id: str, response: Response):
    """The Click-to-Chat link for an approved message awaiting manual sending; may be asked for again (WhatsApp did
    not open). Every time: the recipient's bound contact is checked against the register and the message is checked
    again exactly as at approval (quote expiry, costing now, G5, G7, G8; the rate-request template). A failed
    re-check records `refused` (no link ever again) and answers 422. Asking for a link never marks anything sent."""
    from api import approvals
    from api.deps import get_store
    from api.whatsapp import mask_phone
    _require_manual()
    s = get_store()
    with _lock:  # one link / refusal / confirmation at a time in this process
        a = _get(s, approval_id)
        why = _ineligible(a)
        if why:
            raise HTTPException(409, why)
        number = _contact(s, a.to_party_id)
        if _bindings.get(a.id) != (a.to_party_id, number):
            raise HTTPException(409, "This approval's recipient cannot be confirmed for this server session (it was "
                                     "approved before a restart or with another contact). No link was made: draft "
                                     "and approve it again.")
        refusal = approvals._refusal(s, a)  # the same checks as at approval, on the stored record
        if refusal:
            if not s.record_delivery(a.id, DeliveryStatus.refused, error=refusal[:300]):
                raise HTTPException(409, _ineligible(_get(s, a.id)) or "Its state changed; no link was made.")
            approvals._settle_quietly(s, a.run_id)
            log.warning("approval %s: link refused by the re-check", a.id)
            raise HTTPException(422, f"{refusal} No WhatsApp link was made, and none will be for this approval.")
        current = _get(s, a.id)  # a conflicting change already made it ineligible: no link
        why = _ineligible(current)
        if why or current.preview_text != a.preview_text or current.to_party_id != a.to_party_id:
            raise HTTPException(409, why or "Its state changed; no link was made.")
        party = s.get_party(a.to_party_id)
        url = click_to_chat_url(number, a.preview_text)  # the stored approved text, exactly; never logged
    response.headers["Cache-Control"] = "no-store"
    log.info("approval %s: WhatsApp link given to the owner", a.id)  # never the URL or the number
    return {"approval_id": a.id, "url": url,
            "recipient": {"party_id": a.to_party_id, "name": party.name if party else None,
                          "phone_masked": mask_phone(number)},
            "delivery_status": DeliveryStatus.awaiting_manual_send.value}


@router.post("/approvals/{approval_id}/manual-sent")
def manual_sent(approval_id: str):
    """The owner says they sent this approved message on WhatsApp themselves. Recorded as their statement
    (`owner_confirmed_sent`), not verified delivery. Only from awaiting_manual_send; 409 otherwise."""
    from api import approvals
    from api.deps import get_store
    _require_manual()
    s = get_store()
    with _lock:
        a = _get(s, approval_id)
        if not s.record_delivery(a.id, DeliveryStatus.owner_confirmed_sent):
            raise HTTPException(409, _ineligible(_get(s, a.id)) or "It cannot be marked as sent now.")
    approvals._settle_quietly(s, a.run_id)
    return {"ok": True, "approval_id": a.id, "delivery_status": DeliveryStatus.owner_confirmed_sent.value}

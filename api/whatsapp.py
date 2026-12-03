"""WhatsApp Cloud API gateway. OWNER: Tarang.

GET  /webhook/whatsapp  verification handshake (hub.challenge)
POST /webhook/whatsapp  inbound text / audio / image / button replies
send_text(to, body)     outbound (only called by approvals.py and notify_owner delivery)
Docs: developers.facebook.com/docs/whatsapp/cloud-api (check the current Graph API version on Day 1).
"""
from __future__ import annotations

import os
from datetime import datetime

import httpx
from fastapi import APIRouter, Request, Response

from shared.models import AgentEvent, Channel, EventKind, RawInput

router = APIRouter()
GRAPH = os.getenv("WHATSAPP_GRAPH_URL", "https://graph.facebook.com/v21.0")  # confirm version on Day 1


@router.get("/webhook/whatsapp")
def verify(request: Request):
    q = request.query_params
    if q.get("hub.mode") == "subscribe" and q.get("hub.verify_token") == os.getenv("WHATSAPP_VERIFY_TOKEN"):
        return Response(q.get("hub.challenge", ""), media_type="text/plain")
    return Response(status_code=403)


@router.post("/webhook/whatsapp")
async def inbound(request: Request):
    """TODO(Tarang, T1.5/T2.1): verify X-Hub-Signature-256 with WHATSAPP_APP_SECRET; dedupe by message id;
    return 200 fast (Meta retries slow webhooks) and run the agent in a background task."""
    body = await request.json()
    for entry in body.get("entry", []):
        for change in entry.get("changes", []):
            for m in change.get("value", {}).get("messages", []):
                if m.get("type") == "text":
                    handle_inbound(m["from"], m["text"]["body"], None, "text")
                elif m.get("type") == "audio":
                    handle_inbound(m["from"], None, m["audio"]["id"], "voice")
                elif m.get("type") == "interactive":  # button reply, e.g. "confirm_rate:rate_12"
                    handle_button(m["from"], m["interactive"]["button_reply"]["id"])
    return {"ok": True}


def handle_inbound(from_phone: str, text: str | None, media_id: str | None, channel: str):
    from api.deps import get_store, process_event
    s = get_store()
    party = s.get_party_by_phone(from_phone)
    is_owner = from_phone == s.settings().owner_phone
    raw = RawInput(id=s.new_id("raw"), party_id=party.id if party else None,
                   channel=Channel.voice if media_id else Channel(channel if channel != "voice" else "voice"),
                   text=text, media_id=media_id, received_at=datetime.now())
    s.raw[raw.id] = raw  # TODO(Tarang): store.add_raw_input in SqlStore
    if media_id and not text:
        from agent.evals.fixtures import FAKE_TRANSCRIPTS  # STT_PROVIDER=fake path for the demo
        if os.getenv("STT_PROVIDER", "fake") == "fake":
            raw.text = FAKE_TRANSCRIPTS.get(media_id)
    kind = EventKind.owner_message if is_owner else EventKind.inbound_message
    run = process_event(AgentEvent(id=s.new_id("ev"), kind=kind, party_id=None if is_owner else raw.party_id,
                                   raw_input_id=raw.id, text=raw.text, created_at=raw.received_at))
    return {"raw_input_id": raw.id, "run_id": run.id, "status": run.status}


def handle_button(from_phone: str, button_id: str):
    """Deterministic, no LLM: confirm_rate:<id>, approve:<approval_id>, reject:<approval_id>."""
    from api.approvals import decide
    from api.deps import get_store
    s = get_store()
    if from_phone != s.settings().owner_phone:
        return  # only the owner can confirm or approve
    action, _, ident = button_id.partition(":")
    if action == "confirm_rate":
        for r in s.rates + s.freight:
            if r.id == ident:
                r.confirmed_by_owner = True
    elif action in ("approve", "reject"):
        decide(ident, approved=action == "approve", by="owner_whatsapp")


def send_text(to_phone: str, body: str) -> dict:
    """Plain text (inside the 24-hour window). TODO(Tarang, T2.2): buttons via type=interactive."""
    if os.getenv("WHATSAPP_DRY_RUN", "1") == "1":
        print(f"[DRY RUN to {to_phone}] {body}")
        return {"dry_run": True}
    r = httpx.post(f"{GRAPH}/{os.environ['WHATSAPP_PHONE_NUMBER_ID']}/messages",
                   headers={"Authorization": f"Bearer {os.environ['WHATSAPP_TOKEN']}"},
                   json={"messaging_product": "whatsapp", "to": to_phone, "type": "text", "text": {"body": body}},
                   timeout=15)
    r.raise_for_status()
    return r.json()

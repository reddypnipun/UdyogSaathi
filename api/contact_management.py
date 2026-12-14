"""Hosted workspace contact records. Party IDs remain the business IDs used by rates, enquiries and approvals.

Nipun's phone parser (shared.phone, source commit 5def778) supplies syntax and canonicalisation only. A valid
number never implies identity, consent, WhatsApp availability or permission to send. No delivery occurs here.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Optional

from sqlalchemy import insert, select, update

from api import workspace_context as wc
from api.store_sql import SqlStore, parties
from shared.models import Party, PartyType
from shared.phone import PhoneError, parse_phone, parse_whatsapp_id

CONTACT_TYPES = frozenset({PartyType.buyer, PartyType.supplier, PartyType.transporter})
PARTY_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
REVISION_RE = re.compile(r"[0-9a-f]{64}\Z")


class ContactError(Exception):
    """Fixed, input-free error text only."""


class InvalidContact(ContactError):
    pass


class ContactConflict(ContactError):
    pass


class ContactMissing(ContactError):
    pass


def _text(value: object, field: str, *, max_len: int, required: bool) -> Optional[str]:
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise InvalidContact(f"{field} must be text")
    result = value.strip()
    if not result and not required:
        return None
    if not result or len(result) > max_len or any(ord(c) < 32 or ord(c) == 127 for c in result):
        raise InvalidContact(f"{field} is invalid")
    return result


def canonical_phone(value: object, region: object = None) -> str:
    """Empty means unknown in the existing Party table. API responses show that as null."""
    if value is None:
        if region is not None:
            raise InvalidContact("region requires a phone number")
        return ""
    try:
        return parse_phone(value, region=region).whatsapp_id
    except PhoneError as exc:
        raise InvalidContact(f"phone: {exc.code}") from None


def parse_create(data: object) -> Party:
    if not isinstance(data, dict) or set(data) - {"name", "type", "phone", "region", "city"} or \
            not {"name", "type"} <= set(data):
        raise InvalidContact("contact fields are invalid")
    try:
        kind = PartyType(data["type"])
    except (ValueError, TypeError):
        raise InvalidContact("contact type is invalid") from None
    if kind not in CONTACT_TYPES:
        raise InvalidContact("contact type is invalid")
    return Party(id="pending", name=_text(data["name"], "name", max_len=120, required=True), type=kind,
                 phone=canonical_phone(data.get("phone"), data.get("region")),
                 city=_text(data.get("city"), "city", max_len=120, required=False))


def parse_patch(data: object) -> tuple[str, dict]:
    if not isinstance(data, dict) or set(data) - {"expected_revision", "name", "phone", "region", "city"} \
            or not REVISION_RE.fullmatch(str(data.get("expected_revision", ""))):
        raise InvalidContact("contact update fields are invalid")
    changes = {}
    if "name" in data:
        changes["name"] = _text(data["name"], "name", max_len=120, required=True)
    if "city" in data:
        changes["city"] = _text(data["city"], "city", max_len=120, required=False)
    if "phone" in data:
        changes["phone"] = canonical_phone(data["phone"], data.get("region"))
    elif "region" in data:
        raise InvalidContact("region requires a phone number")
    if not changes:
        raise InvalidContact("a contact update needs a changed field")
    return data["expected_revision"], changes


def revision(party: Party) -> str:
    payload = party.model_dump(mode="json")
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def view(party: Party, *, trial: bool) -> dict:
    return {"id": party.id, "name": party.name, "type": party.type.value,
            "phone": party.phone or None, "city": party.city, "fictional_trial": trial,
            "identity_verified": False, "consent_recorded": False, "revision": revision(party)}


def _hosted_store(store) -> SqlStore:
    if not isinstance(store, SqlStore) or store.workspace is None:
        raise wc.WorkspaceUnavailable("workspace unavailable")
    return store


def create(store, party: Party) -> Party:
    s = _hosted_store(store)
    with s._write() as conn:  # noqa: SLF001 - workspace-mapped store transaction
        party = party.model_copy(update={"id": s._next_id(conn, "party")})  # noqa: SLF001
        conn.execute(insert(parties).values(**party.model_dump()))
    return party


def list_page(store, *, offset: int, limit: int) -> list[Party]:
    s = _hosted_store(store)
    with s._read() as conn:  # noqa: SLF001 - mapped, read-only, bounded query
        rows = conn.execute(select(parties).where(parties.c.type.in_(t.value for t in CONTACT_TYPES))
                            .order_by(parties.c.seq).offset(offset).limit(limit)).all()
    return [Party.model_validate({k: row._mapping[k] for k in Party.model_fields}) for row in rows]


def replace(store, party_id: str, expected_revision: str, changes: dict, *, actor: str = "contact_edit") -> Party:
    """Compare-and-swap edit. 5.7: in the SAME transaction, a real change ends the contact's recipient permission and
    every awaiting manual-delivery authorization to it (api.hosted_approvals.contact_changed)."""
    s = _hosted_store(store)
    if not isinstance(party_id, str) or not PARTY_ID_RE.fullmatch(party_id):
        raise ContactMissing("contact not found")
    with s._write() as conn:  # noqa: SLF001 - one mapped transaction; row lock serialises same-ID updates
        row = conn.execute(select(parties).where(parties.c.id == party_id).with_for_update()).first()
        if row is None or row.type not in {t.value for t in CONTACT_TYPES}:
            raise ContactMissing("contact not found")
        current = Party.model_validate({k: row._mapping[k] for k in Party.model_fields})
        if revision(current) != expected_revision:
            raise ContactConflict("contact changed; reload before updating")
        conn.execute(update(parties).where(parties.c.id == party_id).values(**changes))
        after = current.model_copy(update=changes)
        from api import hosted_approvals  # late: hosted_approvals imports this module
        hosted_approvals.contact_changed(conn, party_id, expected_revision, revision(after), actor)
    return after


@dataclass(frozen=True)
class ContactAddress:
    """A syntactically valid business address for a future 5.7 decision, never a send authorisation."""
    workspace_id: str
    party_id: str
    whatsapp_id: str
    identity_verified: bool = False
    consent_recorded: bool = False


def resolve_contact_address(scope: wc.WorkspaceScope, party_id: str) -> ContactAddress:
    """Fail closed for missing, malformed and fictional contacts; never inspect global owner or manual contacts."""
    if not isinstance(scope, wc.WorkspaceScope) or not scope.active or scope.kind != "business" \
            or scope.principal is None or not scope.principal.has(wc.CONFIGURE):
        raise ContactMissing("contact not available")
    if not isinstance(party_id, str) or not PARTY_ID_RE.fullmatch(party_id):
        raise ContactMissing("contact not available")
    party = scope.store.get_party(party_id)
    if party is None:
        raise ContactMissing("contact not available")
    return validated_address(scope.workspace_id, scope.kind, scope.config.owner_phone, party)


def validated_address(workspace_id: str, kind: str, owner_phone: str, party: Party) -> ContactAddress:
    """Shared 5.6 syntax and trial boundary; 5.7 additionally requires durable owner attestation."""
    if kind != "business" or party.type not in CONTACT_TYPES or not party.phone:
        raise ContactMissing("contact not available")
    try:
        number = parse_whatsapp_id(party.phone)
    except PhoneError:
        raise ContactMissing("contact not available") from None
    if party.phone == owner_phone:
        raise ContactMissing("contact not available")
    return ContactAddress(workspace_id, party.id, number.whatsapp_id)

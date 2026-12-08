"""Which enquiry does a message mean? Resolved in code, not by the model. OWNER: Pallavi.

Found live (Tarang): after a buyer enquiry was created, costed and its quote approved, the owner wrote "quote 110"
and the agent asked for an enquiry ID. Owner messages carry no party and no enquiry, so the model had nothing to
go on. resolve_enquiry() finds the enquiry from, in order:
  1. enquiries referenced in the recent conversation (the last RECENT_RUNS agent runs: the owner was told about
     each of them), narrowed by any buyer name, product or quantity the message mentions;
  2. open stored enquiries matched by the buyer name, product or quantity mentioned (a quantity only when
     agent/owner_price.py classifies the number as QUANTITY);
  3. with no mention and no recent enquiry: every open enquiry.
One candidate: use it. Several: ask the owner, naming them by buyer, product and quantity (never an internal id),
and never pick the newest. None: say so plainly.

Role isolation: only the owner sees every enquiry. A buyer sees only their own; any other role sees none.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Literal, Optional

from shared.models import Enquiry

RECENT_RUNS = 6  # agent runs, newest first, whose enquiries count as "the recent owner conversation"
MAX_LISTED = 5  # candidates named in an ambiguous clarification

# words that do not tell one buyer or product apart
_GENERIC = {"steel", "components", "component", "industries", "industry", "traders", "trading", "enterprises",
            "enterprise", "works", "company", "private", "limited", "corporation", "fabricators", "engineering",
            "group", "sons", "brothers"}
_WORD = re.compile(r"[a-z0-9]+")
_ID = re.compile(r"\benq_[A-Za-z0-9]+\b")


def _stem(w: str) -> str:
    return w[:-1] if len(w) > 4 and w.endswith("s") else w


def _words(text: Optional[str]) -> set[str]:
    return {_stem(w) for w in _WORD.findall((text or "").lower())}


def _key_words(text: Optional[str]) -> set[str]:
    """Distinctive words of a buyer name or product: 4+ letters, not generic, not a number."""
    return {w for w in _words(text) if len(w) >= 4 and not w.isdigit() and w not in _GENERIC}


@dataclass
class Resolution:
    status: Literal["single", "ambiguous", "none"]
    candidates: list[Enquiry] = field(default_factory=list)
    source: str = ""  # how the candidates were found, for the context line and the trace

    @property
    def enquiry(self) -> Optional[Enquiry]:
        return self.candidates[0] if self.status == "single" else None


def visible_enquiries(store, role: str, party_id: Optional[str] = None) -> list[Enquiry]:
    """Role isolation: owner -> all; buyer -> only their own; anyone else -> none."""
    if role == "owner":
        return list(store.list_enquiries())
    if role == "buyer" and party_id:
        return [e for e in store.list_enquiries() if e.buyer_id == party_id]
    return []


def is_open(e: Enquiry, today: Optional[date]) -> bool:
    """Open = its deadline has not passed (no deadline: open)."""
    return e.deadline is None or today is None or e.deadline >= today


def recent_enquiry_ids(store, limit: int = RECENT_RUNS) -> list[str]:
    """Enquiry ids the last `limit` runs worked on (tool inputs and results), most recent first."""
    out: list[str] = []
    for run in store.list_runs()[:limit]:
        for st in reversed(store.steps_for(run.id)):
            p = st.payload or {}
            for d in (p.get("input"), p.get("data")):
                eid = d.get("enquiry_id") if isinstance(d, dict) else None
                if isinstance(eid, str) and eid not in out:
                    out.append(eid)
    return out


def _mention_score(store, e: Enquiry, text: str, qtys: set[int]) -> int:
    """1 point each for the buyer's name, the product, and the quantity. The quantity counts only when the shared
    classifier (agent/owner_price.py, also used by G14) calls the number a QUANTITY: "quote 110" never matches an
    enquiry of 110 pieces."""
    words = _words(text)
    buyer = store.get_party(e.buyer_id) if e.buyer_id else None
    score = 0
    if buyer and _key_words(buyer.name) & words:
        score += 1
    if _key_words(e.product) & words:
        score += 1
    if e.qty in qtys:
        score += 1
    return score


def resolve_enquiry(store, text: Optional[str], role: str, party_id: Optional[str] = None,
                    today: Optional[date] = None) -> Resolution:
    pool = [e for e in visible_enquiries(store, role, party_id) if is_open(e, today)]
    named_buyers = {p.id for p in store.list_parties()
                    if p.type.value == "buyer" and _key_words(p.name) & _words(text)}
    if named_buyers:  # a buyer named outright: only their enquiries fit (none open -> none, not another buyer's)
        pool = [e for e in pool if e.buyer_id in named_buyers]
    if not pool:
        return Resolution("none", source="no open enquiry" + (" for the buyer named" if named_buyers else ""))
    by_id = {e.id: e for e in pool}
    recent = [by_id[i] for i in recent_enquiry_ids(store) if i in by_id]
    from agent.owner_price import quantities
    qtys = quantities(text, [e.product for e in pool])
    scores = {e.id: _mention_score(store, e, text or "", qtys) for e in pool}
    best = max(scores.values())
    if best > 0:
        named = [e for e in pool if scores[e.id] == best]
        in_recent = [e for e in recent if e in named]
        cands, source = (in_recent, "recent conversation, buyer/product named") if in_recent \
            else (named, "buyer/product named")
    elif recent:
        cands, source = recent, "recent conversation"
    else:
        cands, source = pool, "open enquiries"
    if len(cands) == 1:
        return Resolution("single", cands, source)
    return Resolution("ambiguous", cands, source)


def describe(store, e: Enquiry) -> str:
    """'Pune Auto Components: steel bracket x 500 (Pune)': how the owner knows an enquiry. No internal id."""
    buyer = store.get_party(e.buyer_id) if e.buyer_id else None
    where = f" ({e.place})" if e.place else ""
    return f"{buyer.name if buyer else 'unknown buyer'}: {e.product} x {e.qty}{where}"


def context_lines(store, res: Resolution) -> list[str]:
    """Lines for the owner's context block (memory.build_context)."""
    if res.status == "single":
        e = res.enquiry
        return [f"ENQUIRY THIS MESSAGE REFERS TO (matched in code from {res.source}): enquiry_id={e.id}, "
                f"{describe(store, e)}. If the owner's message is about a quote, price or enquiry, it means this "
                "one: use this enquiry_id and do not ask the owner for an ID."]
    if res.status == "ambiguous":
        listed = res.candidates[:MAX_LISTED]
        return ["SEVERAL OPEN ENQUIRIES FIT THIS MESSAGE (matched in code; do not pick one yourself):",
                *[f"- {describe(store, e)}" for e in listed],
                "If the owner's message is about a quote, price or enquiry, ask the owner which one they mean with "
                "notify_owner, naming each by buyer, product and quantity as listed. Never write an internal ID."]
    return ["NO OPEN ENQUIRY MATCHES THIS MESSAGE. If the owner's message is about a quote, price or enquiry, "
            "tell the owner plainly that no open enquiry was found; do not ask for an ID."]


def ids_in(text: Optional[str]) -> set[str]:
    return set(_ID.findall(text or ""))


def allowed_enquiry_ids(store, event, role: Optional[str], res: Optional[Resolution]) -> Optional[set[str]]:
    """G15: the enquiry ids a run may pass to an enquiry tool (before any it creates itself). None = not checked.
    owner_message: the single resolved enquiry, an id the event carries, or an id the owner typed; when several
    fit, none until the owner says which. Buyer message: only that buyer's own enquiries."""
    kind = event.kind.value
    if kind == "owner_message":
        ok = ids_in(event.text) | ({event.enquiry_id} if event.enquiry_id else set())
        if res is not None and res.status == "single":
            ok.add(res.enquiry.id)
        return ok
    if kind == "inbound_message" and role == "buyer":
        return {e.id for e in visible_enquiries(store, "buyer", event.party_id)}
    return None


def leaked_ids(text: Optional[str], res: Optional[Resolution]) -> set[str]:
    """Internal enquiry ids written in an owner message while the enquiry is still ambiguous."""
    if res is None or res.status != "ambiguous":
        return set()
    return ids_in(text)

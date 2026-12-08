"""Which selling price did the owner tell us to quote? Read in code, never by the model. OWNER: Pallavi.

G14 (agent/loop.py) lets draft_quote use a price other than the engine's suggested one only when the owner named
it in their own message. Tarang's review: taking every number in the message is wrong. "Nashik 300 wala" is a
quantity, "buyer ne 120 bola" is the buyer's price, "110 mat karo" says NOT 110.

owner_price_instruction(text) returns the explicit selling-price instructions only:
  - a price word before the number: quote / price / rate / Rs / ₹ / @ / at / daam / bhav / रेट / दाम / कीमत / भाव ...
    ("quote 110", "price 118 rakho", "rate 120 per piece", "quote at Rs 118")
  - or a price phrase after it: pe / par / पर (bhejo), per piece, /pc, rupaye, quote karo, rakho, bhejo, रखो, भेजो ...
    ("110 pe bhejo", "118 rakho", "120 per piece", "110 पर भेजो")
and never:
  - a quantity: a number followed by pieces / pcs / nos / wala / kg / din / पीस / वाला ... ("500 pieces")
  - a number in a clause that reports what the buyer said: buyer ne / buyer's / offered / bola / kaha / ने / बोला ...
  - a negated number: English negation before it ("don't quote 110", "not 110"), Hindi after it ("110 mat karo",
    "110 nahi", "110 मत करो")
Numbers joined by "ya" / "or" / "या" share a price word ("110 ya 118 pe bhejo": both are candidates).
One candidate: that is the owner's price. Several: ambiguous, the owner is asked; nothing is guessed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Optional

PRICE_BEFORE = {"quote", "quoted", "quoting", "price", "rate", "rs", "₹", "inr", "@", "at", "daam", "dam", "bhav",
                "bhaav", "kimat", "keemat", "rupees", "rupaye", "rupay", "rupiya", "रेट", "दाम", "कीमत", "भाव", "कोट",
                "रु", "रुपये", "रुपए", "प्राइस"}
# a price word may sit up to this many tokens before the number ("quote at Rs 110": quote .. 110)
BEFORE_WINDOW = 3
PRICE_AFTER = {"pe", "par", "pr", "पर", "rupaye", "rupay", "rupees", "rupee", "rs", "₹", "रुपये", "रुपए",
               "per", "प्रति", "quote", "rakho", "rakh", "rakhna", "rakhenge", "bhejo", "bhej", "bhejna", "bhejenge",
               "send", "karo", "kar", "करो", "रखो", "भेजो", "कोट", "/-", "/pc", "/piece", "/pcs", "/nos", "/nag"}
AFTER_WINDOW = 2
QTY_AFTER = {"pieces", "piece", "pcs", "pc", "nos", "no", "nag", "units", "unit", "wala", "wale", "wali", "waala",
             "वाला", "वाले", "वाली", "पीस", "नग", "kg", "kilo", "kgs", "ton", "tons", "tonne", "mt", "din", "days",
             "day", "दिन", "hafte", "weeks", "week", "%", "percent", "km", "mm", "x"}
QTY_BEFORE = {"qty", "quantity", "x", "nag"}
EN_NEG = {"don't", "dont", "do not", "not", "never", "no", "won't", "avoid"}
HI_NEG = {"mat", "nahi", "nahin", "nai", "मत", "नहीं", "नही"}  # not "na": "bhej do na" is a filler
NEG_WINDOW = 3
BUYER_WORDS = {"buyer", "buyers", "buyer's", "customer", "customer's", "client", "client's", "party", "party's",
               "unhone", "usne", "उन्होंने", "उसने", "खरीदार", "बायर", "ग्राहक", "they", "he", "she"}
REPORT_WORDS = {"ne", "ka", "ki", "ke", "'s", "bola", "boli", "bole", "kaha", "kahi", "maanga", "manga", "mangta",
                "offered", "offer", "said", "says", "asked", "asking", "wants", "want", "target", "price",
                "ने", "का", "की", "के", "बोला", "कहा", "मांगा", "माँगा"}
REPORT_VERBS = {"bola", "boli", "bole", "kaha", "kahi", "maanga", "manga", "offered", "said", "says", "बोला", "कहा",
                "मांगा", "माँगा"}
JOIN = {"ya", "or", "या", "/"}
CLAUSE_WORDS = {"but", "lekin", "par,", "aur", "and", "phir", "then", "magar", "लेकिन", "और", "फिर", "मगर"}
_NUMBER = re.compile(r"^\d+(?:\.\d+)?$")


@dataclass
class OwnerPrice:
    prices: list[Decimal] = field(default_factory=list)  # distinct candidates, in the order written

    @property
    def price(self) -> Optional[Decimal]:
        return self.prices[0] if len(self.prices) == 1 else None

    @property
    def ambiguous(self) -> bool:
        return len(self.prices) > 1


def _tokens(text: str) -> list[list[str]]:
    """Lower-cased tokens grouped into clauses (split at , . ; ! ? । newlines and words like 'but', 'aur')."""
    t = (text or "").lower()
    t = re.sub(r"(?<=\d),(?=\d)", "", t)  # 1,200 -> 1200
    t = re.sub(r"(₹|\brs\.?|\binr)(?=\d)", r"\1 ", t)  # ₹110 / Rs.110 -> ₹ 110
    t = re.sub(r"(?<=\d)(₹|rs\b|/-)", r" \1", t)  # 110rs, 110/- -> 110 rs
    t = re.sub(r"(?<=\d)\s*/\s*(pc|pcs|piece|nos|nag)\b", r" /\1", t)  # 120/pc -> 120 /pc
    t = re.sub(r"(?<=\d)\s*/\s*(?=\d)", " / ", t)  # 110/118 -> 110 / 118
    t = t.replace("do not", "do_not").replace("rs.", "rs")
    clauses, cur = [], []
    for raw in re.split(r"(\s+|[,;!?।\n]|\.(?!\d))", t):
        if raw is None or not raw.strip():
            continue
        if raw in {",", ";", "!", "?", "।", "\n", "."}:
            clauses.append(cur)
            cur = []
            continue
        tok = raw.strip(":\"'()[]")
        tok = "do not" if tok == "do_not" else tok
        if tok in CLAUSE_WORDS:
            clauses.append(cur)
            cur = []
            continue
        if tok:
            cur.append(tok)
    clauses.append(cur)
    return [c for c in clauses if c]


def _reports_buyer(clause: list[str]) -> bool:
    """The clause reports what the buyer said or asked ("buyer ne 120 bola", "buyer's price 120", "they offered 120")
    rather than telling us what to quote ("buyer ko 125 pe bhejo")."""
    for i, tok in enumerate(clause):
        if tok in BUYER_WORDS and i + 1 < len(clause) and clause[i + 1] in REPORT_WORDS:
            return True
        if tok.endswith("'s") and tok[:-2] in BUYER_WORDS:
            return True
    return any(t in REPORT_VERBS for t in clause)


def _is_number(tok: str) -> bool:
    return bool(_NUMBER.match(tok))


def owner_price_instruction(text: Optional[str]) -> OwnerPrice:
    out: list[Decimal] = []
    for clause in _tokens(text or ""):
        if _reports_buyer(clause):
            continue
        idx = [i for i, t in enumerate(clause) if _is_number(t)]
        qty, cue = set(), {}
        for i in idx:
            nxt = clause[i + 1] if i + 1 < len(clause) else ""
            prv = clause[i - 1] if i > 0 else ""
            per = (i + 2 < len(clause) and nxt in {"ka", "ki"} and clause[i + 2] in QTY_AFTER) or prv in {"per", "प्रति"}
            if (nxt in QTY_AFTER and not per) or prv in QTY_BEFORE:
                qty.add(i)  # "500 pieces", "Nashik 300 wala"; "120 ka piece" is a price
                continue
            cue[i] = bool(PRICE_BEFORE & set(clause[max(0, i - BEFORE_WINDOW):i])) \
                or bool(PRICE_AFTER & set(clause[i + 1:i + 1 + AFTER_WINDOW])) or per
        # numbers joined by ya / or share a price word: "110 ya 118 pe bhejo", "quote 110 or 118"
        for _ in idx:
            for a, b in zip(idx, idx[1:]):
                if b == a + 2 and clause[a + 1] in JOIN and a not in qty and b not in qty and (cue[a] or cue[b]):
                    cue[a] = cue[b] = True
        for i in idx:
            if not cue.get(i):
                continue
            upto_next = []
            for tok in clause[i + 1:i + 1 + NEG_WINDOW]:
                if _is_number(tok):
                    break
                upto_next.append(tok)
            if HI_NEG & set(upto_next):  # "110 mat karo", "110 nahi 118 karo" (only 110 is negated)
                continue
            if EN_NEG & set(clause[max(0, i - NEG_WINDOW):i]):  # "don't quote 110", "quote 110 not 118"
                continue
            try:
                n = Decimal(clause[i])  # as written: 110, not 1.1E+2 (== still compares amounts)
            except InvalidOperation:
                continue
            if n > 0 and n not in out:
                out.append(n)
    return OwnerPrice(out)

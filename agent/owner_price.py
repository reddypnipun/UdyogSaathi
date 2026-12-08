"""Numbers in an owner message: PRICE, QUANTITY or UNKNOWN. Read in code, never by the model. OWNER: Pallavi.

One classifier (classify_numbers) is shared by G14 (which price the owner told us to quote, agent/loop.py) and G15
(which enquiry a message means by its quantity, agent/enquiry_resolution.py), so the two can never disagree about
what a number is. Tarang's reviews: "Nashik 300 wala" is a quantity, "buyer ne 120 bola" is the buyer's price,
"110 mat karo" says NOT 110, "quote 500 brackets" names no price, and "quote 110" must not pick an enquiry of 110.

Each number, in order:
  PRICE     a price marker right before it (at, @, rs, ₹, rate, price, daam, रेट, दाम ...), or right after it
            (rupaye, rupees, rs, ₹, /-, per piece, /pc, each, "ka piece", pe/par + bhejo/quote/rakho, rakho, रुपये,
            प्रति, पर भेजो, रखो ...)
  QUANTITY  a unit or product word right after it (pieces, pcs, nos, nag, wala, kg, brackets, plates, पीस, वाला, or
            any word of a product in the stored enquiries; material words like "MS" may sit in between), or
            "qty N" / "x N"
  PRICE     a bare "quote N" / "N quote" / "N pe quote" with no unit or product word after it
  UNKNOWN   anything else ("10 din", "15 Dec", "118 bhejo"; "enq_10" is not a number at all)
Numbers joined by ya / or / या take a PRICE or QUANTITY class from each other when they have none ("110 ya 118 pe
bhejo": both are prices; "500 ya 600 pieces": both quantities).
Every number also carries `negated` (English negation before it: "don't quote 110", "not 110"; Hindi after it,
before the next number: "110 mat karo", "110 nahi") and `buyer_said` (its clause reports what the buyer said:
"buyer ne 120 bola", "buyer's price is 120", "खरीदार ने 120 बोला").

owner_price_instruction: the owner's price is the PRICE numbers that are neither negated nor buyer_said. One: that
price. Several: ambiguous, the owner is asked. None: the suggested price is used.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Iterable, Literal, Optional

Kind = Literal["PRICE", "QUANTITY", "UNKNOWN"]

PRICE_BEFORE = {"at", "@", "rs", "₹", "inr", "rate", "price", "daam", "dam", "bhav", "bhaav", "kimat", "keemat",
                "रेट", "दाम", "कीमत", "भाव", "रु", "प्राइस"}
PRICE_AFTER = {"rupaye", "rupay", "rupiya", "rupees", "rupee", "rs", "₹", "रुपये", "रुपए", "रुपया", "/-", "each",
               "rakho", "rakh", "rakhna", "रखो", "/pc", "/piece", "/pcs", "/nos", "/nag"}
PER = {"per", "प्रति"}  # "120 per piece"
PE = {"pe", "par", "pr", "पर"}  # "110 pe bhejo": a price only with a sending/quoting verb after it
PE_VERBS = {"bhejo", "bhej", "bhejna", "bhejenge", "bhejdo", "quote", "send", "rakho", "rakh", "de", "do", "kar",
            "karo", "भेजो", "भेज", "कोट", "रखो", "दो", "करो"}
KA = {"ka", "ki", "का", "की"}  # "120 ka piece" = per piece
QUOTE = {"quote", "quotation", "कोट", "कोटेशन"}
UNITS = {"piece", "pieces", "pcs", "pc", "nos", "no", "nag", "unit", "units", "wala", "wale", "wali", "waala",
         "kg", "kgs", "kilo", "ton", "tons", "tonne", "mt", "पीस", "नग", "वाला", "वाले", "वाली", "किलो", "टन"}
PRODUCTS = {"bracket", "brackets", "plate", "plates", "frame", "frames", "angle", "angles", "channel", "channels",
            "beam", "beams", "rod", "rods", "pipe", "pipes", "sheet", "sheets", "gate", "gates", "ब्रैकेट", "प्लेट"}
MATERIAL = {"ms", "gi", "hr", "cr", "ss", "steel", "base", "mild", "एमएस", "स्टील", "बेस"}  # may sit before a product
QTY_BEFORE = {"qty", "quantity", "x"}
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
JOIN = {"ya", "or", "या", "/", "-"}
CLAUSE_WORDS = {"but", "lekin", "aur", "and", "phir", "then", "magar", "लेकिन", "और", "फिर", "मगर"}
_NUMBER = re.compile(r"^\d+(?:\.\d+)?$")


@dataclass
class OwnerNumber:
    value: Decimal  # as written: 110, not 1.1E+2 (== compares amounts)
    kind: Kind
    negated: bool = False
    buyer_said: bool = False


@dataclass
class OwnerPrice:
    prices: list[Decimal] = field(default_factory=list)  # distinct candidates, in the order written
    needs_clarification: bool = False  # an explicit price needs clarification before quoting

    @property
    def price(self) -> Optional[Decimal]:
        return self.prices[0] if len(self.prices) == 1 else None

    @property
    def ambiguous(self) -> bool:
        return len(self.prices) > 1


def stem(w: str) -> str:
    return w[:-1] if len(w) > 4 and w.endswith("s") else w


def product_words(products: Iterable[str]) -> set[str]:
    """Words of stored product names that can follow a quantity ("steel bracket" -> bracket). Generic material words
    are left out: "steel" alone after a number says nothing."""
    out = set()
    for p in products:
        for w in re.findall(r"[^\W\d_]+", (p or "").lower()):
            if len(w) >= 3 and w not in MATERIAL:
                out.add(stem(w))
    return out


def _tokens(text: str) -> list[list[str]]:
    """Lower-cased tokens grouped into clauses (split at , . ; ! ? । newlines and words like 'but', 'aur')."""
    t = (text or "").lower()
    t = re.sub(r"(?<=\d),(?=\d)", "", t)  # 1,200 -> 1200
    t = re.sub(r"(₹|\brs\.?|\binr)(?=\d)", r"\1 ", t)  # ₹110 / Rs.110 -> ₹ 110
    t = re.sub(r"(?<=\d)(₹|rs\b|/-)", r" \1", t)  # 110rs, 110/- -> 110 rs
    t = re.sub(r"(?<=\d)\s*/\s*(pc|pcs|piece|nos|nag)\b", r" /\1", t)  # 120/pc -> 120 /pc
    t = re.sub(r"(?<=\d)\s*/\s*(?=\d)", " / ", t)  # 110/118 -> 110 / 118
    t = re.sub(r"(?<=\d)-(?=\d)", " - ", t)  # 130-140 -> two prices to clarify
    t = re.sub(r"@(?=\d)", "@ ", t)  # @125
    t = re.sub(r"(?<=\d)(?=(?:pcs|pieces|pc|piece|nos|nag|kg|kgs|units?)\b)", " ", t)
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


def _at(clause: list[str], i: int) -> str:
    return clause[i] if 0 <= i < len(clause) else ""


def _unit_after(clause: list[str], i: int, products: set[str]) -> bool:
    """A unit or product word right after the number, material words ("MS", "base") allowed in between."""
    j = i + 1
    while _at(clause, j) in MATERIAL:
        j += 1
    w = _at(clause, j)
    return bool(w) and (w in UNITS or w in PRODUCTS or stem(w) in products)


def _kind(clause: list[str], i: int, products: set[str]) -> Kind:
    prv, nxt, nxt2 = _at(clause, i - 1), _at(clause, i + 1), _at(clause, i + 2)
    if prv in PRICE_BEFORE or prv in PER:
        return "PRICE"  # "at 125", "rate 120", "Rs 110"
    if nxt in PER and nxt2 in {"kg", "kgs", "kilo", "ton", "tons", "tonne", "mt"}:
        return "UNKNOWN"  # unsupported price unit needs clarification
    if nxt in PRICE_AFTER or (nxt in PER and nxt2) or (nxt in KA and nxt2 in UNITS) or nxt in {"rs/pc", "rs/pcs", "rs/piece"}:
        return "PRICE"  # "125 rupaye", "120 per piece", "120/pc", "120 ka piece"
    if nxt in PE and nxt2 in PE_VERBS:
        return "PRICE"  # "110 pe bhejo", "110 pe quote karo", "110 पर भेजो"
    if _unit_after(clause, i, products) or prv in QTY_BEFORE:
        return "QUANTITY"  # "500 pieces", "500 MS brackets", "300 wala", "x 500"
    if prv in QUOTE or nxt in QUOTE:
        return "PRICE"  # bare "quote 110", "110 quote karo" (a product word after it made it a QUANTITY above)
    return "UNKNOWN"


def classify_numbers(text: Optional[str], products: Iterable[str] = ()) -> list[OwnerNumber]:
    """Every number in the message with its class. `products`: product names of stored enquiries (their words count
    as product words after a quantity)."""
    words = product_words(products)
    out: list[OwnerNumber] = []
    for clause in _tokens(text or ""):
        reports_buyer = _reports_buyer(clause)
        idx = [i for i, t in enumerate(clause) if _is_number(t)]
        later_quote = min((j for j, t in enumerate(clause) if t in QUOTE and idx and j > idx[0]),
                          default=len(clause))
        negated_quote = any(t in EN_NEG for t in clause[:next((j for j, t in enumerate(clause)
                                                              if t in QUOTE), len(clause))])
        kinds = {i: _kind(clause, i, words) for i in idx}
        for _ in idx:  # "110 ya 118 pe bhejo", "500 ya 600 pieces": a joined number takes its partner's class
            for a, b in zip(idx, idx[1:]):
                if b == a + 2 and clause[a + 1] in JOIN and "UNKNOWN" in (kinds[a], kinds[b]):
                    kinds[a] = kinds[b] = kinds[a] if kinds[a] != "UNKNOWN" else kinds[b]
        for i in idx:
            upto_next = []
            for tok in clause[i + 1:i + 1 + NEG_WINDOW]:
                if _is_number(tok):
                    break
                upto_next.append(tok)
            negated = (bool(HI_NEG & set(upto_next)) or bool(EN_NEG & set(clause[max(0, i - NEG_WINDOW):i]))
                       or negated_quote)
            buyer_said = reports_buyer and i < later_quote
            try:
                value = Decimal(clause[i])
            except InvalidOperation:
                continue
            out.append(OwnerNumber(value, kinds[i], negated, buyer_said))
    return out


def owner_price_instruction(text: Optional[str], products: Iterable[str] = ()) -> OwnerPrice:
    """G14: the PRICE numbers the owner told us to quote (not negated, not the buyer's)."""
    out: list[Decimal] = []
    unsupported = bool(re.search(
        r"\b\d+(?:\.\d+)?\s*(?:(?:rs|rupees|rupaye)\s*)?(?:per\s*|/\s*)"
        r"(?:kg|kgs|kilo|ton|tons|tonne|mt)\b", (text or "").lower()))
    numbers = classify_numbers(text, products)
    for n in numbers:
        if n.kind == "PRICE" and not n.negated and not n.buyer_said and n.value > 0 and n.value not in out:
            out.append(n.value)
    negated_quote = any(
        any(tok in EN_NEG for tok in clause[:j])
        for clause in _tokens(text or "") for j, tok in enumerate(clause) if tok in QUOTE
    ) or any(
        bool(HI_NEG & set(clause)) and bool((QUOTE | PE_VERBS) & set(clause))
        for clause in _tokens(text or "")
    )
    return OwnerPrice(out, needs_clarification=unsupported or (negated_quote and not out))


def quantities(text: Optional[str], products: Iterable[str] = ()) -> set[int]:
    """G15: the QUANTITY numbers in the message (not negated), as whole numbers. Never a PRICE or UNKNOWN number."""
    return {int(n.value) for n in classify_numbers(text, products)
            if n.kind == "QUANTITY" and not n.negated and n.value == n.value.to_integral_value()}

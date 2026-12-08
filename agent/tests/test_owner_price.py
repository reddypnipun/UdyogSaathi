"""agent/owner_price.py: only explicit selling-price instructions are the owner's price (G14). Hindi, Hinglish and
English for every case from Tarang's review. Pure code, no LLM. OWNER: Pallavi."""
from decimal import Decimal as D

import pytest

from agent.owner_price import classify_numbers, owner_price_instruction, quantities


def prices(text):
    return [str(p) for p in owner_price_instruction(text).prices]


@pytest.mark.parametrize("text, want", [
    # explicit selling-price instructions
    ("quote 110", "110"),
    ("Quote at Rs 118 per piece", "118"),
    ("send the quote at ₹118/-", "118"),
    ("rate 120 per piece", "120"),
    ("make it 120/pc", "120"),
    ("110 pe bhejo", "110"),
    ("Pune Auto ko 118 pe quote karo", "118"),
    ("price 118 rakho", "118"),
    ("120 ka piece rakho", "120"),
    ("buyer ko 125 pe bhejo", "125"),  # the buyer is who it goes to, not who said it
    ("110 पर भेजो", "110"),
    ("दाम 118 रखो", "118"),
    ("रेट 120 प्रति पीस", "120"),
    ("कोट 1,200 पर भेजो", "1200"),
])
def test_explicit_price_instruction(text, want):
    assert prices(text) == [want]


@pytest.mark.parametrize("text", [
    # quantities
    "Nashik 300 wala dekh lo", "500 pieces ka enquiry", "500 pcs ready hai?",
    "Nashik 300 वाला", "500 पीस का ऑर्डर", "the 300 pieces order for Nashik",
    # the buyer's price, reported
    "buyer ne 120 bola", "buyer ka price 120 hai", "unhone 120 maanga",
    "खरीदार ने 120 बोला", "बायर का रेट 120 है",
    "the buyer offered 120", "buyer's price is 120", "they said 120 per piece",
    # negations
    "110 mat karo", "110 nahi", "110 pe mat bhejo",
    "110 मत करो", "110 पर नहीं भेजना",
    "don't quote 110", "do not quote at 110", "never quote 110",
    # no price at all
    "Pune Auto ka quote bana do", "enq_10 dekho", "15 Dec tak", "",
    # "karo" / "bhejo" alone are not price markers: UNKNOWN, so the suggested price is used (never a guess)
    "110 nahi 118 karo", "Pune Auto ko 118 bhejo",
])
def test_not_an_owner_price(text):
    assert prices(text) == []


@pytest.mark.parametrize("text, want", [
    ("Nashik 300 wala ko 110 pe bhejo", "110"),           # quantity + price
    ("500 pieces at 118 each, quote it", "118"),
    ("नासिक 300 वाला, 110 पर भेजो", "110"),
    ("buyer ne 120 bola, 125 pe bhejo", "125"),            # buyer's price + owner's price
    ("the buyer offered 120 but quote 125", "125"),
    ("खरीदार ने 120 बोला, 125 पर भेजो", "125"),
    ("110 mat karo, 118 pe bhejo", "118"),                 # negation + price
    ("110 nahi, 118 pe bhejo", "118"),
    ("don't quote 110, quote 118", "118"),
    ("quote 118, not 110", "118"),
    ("110 मत करो, 118 पर भेजो", "118"),
])
def test_mixed_messages_keep_only_the_instruction(text, want):
    assert prices(text) == [want]


@pytest.mark.parametrize("text", [
    "110 ya 118 pe bhejo", "quote 110 or 118", "110 या 118 पर भेजो",
    "quote 110. actually price 118 rakho",
])
def test_several_candidate_prices_are_ambiguous(text):
    p = owner_price_instruction(text)
    assert p.ambiguous and p.price is None and [str(x) for x in p.prices] == ["110", "118"]


def test_one_price_said_twice_is_one_price():
    p = owner_price_instruction("quote 110, haan 110 pe hi bhejo")
    assert p.price == D("110") and not p.ambiguous



# ---------------------------------------------------------------- second review: PRICE / QUANTITY / UNKNOWN
def kinds(text, products=()):
    return [(str(n.value), n.kind) for n in classify_numbers(text, products)]


@pytest.mark.parametrize("text, want_prices, want_kinds", [
    # Tarang's exact inputs
    ("quote 500 brackets", [], [("500", "QUANTITY")]),
    ("quote 500 brackets at 125", ["125"], [("500", "QUANTITY"), ("125", "PRICE")]),
    ("quote 110 for 500 brackets", ["110"], [("110", "PRICE"), ("500", "QUANTITY")]),
    ("quote 110", ["110"], [("110", "PRICE")]),
    # Hindi / Hinglish forms
    ("500 piece ka 125 rupaye", ["125"], [("500", "QUANTITY"), ("125", "PRICE")]),
    ("Pune Auto ko 110 rupaye piece ka quote bhej do", ["110"], [("110", "PRICE")]),
    ("500 MS brackets ka 125 pe quote karo", ["125"], [("500", "QUANTITY"), ("125", "PRICE")]),
    ("Nashik 300 wala 118 pe bhejo", ["118"], [("300", "QUANTITY"), ("118", "PRICE")]),
    ("500 पीस का 125 रुपये", ["125"], [("500", "QUANTITY"), ("125", "PRICE")]),
    ("500 ब्रैकेट का कोट 125 पर भेजो", ["125"], [("500", "QUANTITY"), ("125", "PRICE")]),
    ("for 500 base plates quote 95 per piece", ["95"], [("500", "QUANTITY"), ("95", "PRICE")]),
    # markers
    ("quote @ 118", ["118"], [("118", "PRICE")]),
    ("send it at Rs 118", ["118"], [("118", "PRICE")]),
    ("118 each", ["118"], [("118", "PRICE")]),
    ("118 rakho", ["118"], [("118", "PRICE")]),
    ("110 pe quote", ["110"], [("110", "PRICE")]),
    ("10 din mein bhejna hai", [], [("10", "UNKNOWN")]),
    ("qty 500", [], [("500", "QUANTITY")]),
])
def test_price_quantity_unknown(text, want_prices, want_kinds):
    assert kinds(text) == want_kinds
    assert [str(p) for p in owner_price_instruction(text).prices] == want_prices


def test_stored_product_names_are_product_words():
    # "hinge" is no built-in product word: after "quote 40" it is a QUANTITY only when an enquiry is for hinges
    assert kinds("quote 40 hinges") == [("40", "PRICE")]
    assert kinds("quote 40 hinges", ["door hinge"]) == [("40", "QUANTITY")]
    assert owner_price_instruction("quote 40 hinges", ["door hinge"]).prices == []


def test_several_price_numbers_are_ambiguous():
    for text in ("quote 110 at 118", "500 brackets ka 110 ya 118 rupaye"):
        p = owner_price_instruction(text)
        assert p.ambiguous and [str(x) for x in p.prices] == ["110", "118"]


def test_joined_quantities_stay_quantities():
    assert kinds("500 ya 600 pieces") == [("500", "QUANTITY"), ("600", "QUANTITY")]
    assert owner_price_instruction("500 ya 600 pieces").prices == []


def test_quantities_for_G15_exclude_prices_unknowns_and_negations():
    assert quantities("quote 110") == set()  # a PRICE never counts as a quantity
    assert quantities("10 din mein") == set()  # UNKNOWN never counts
    assert quantities("quote 110 for 500 brackets") == {500}
    assert quantities("300 wala nahi, 500 wala") == {500}
    assert quantities("Nashik 300 वाला") == {300}


@pytest.mark.parametrize("text, kinds_expected, prices, quantities_expected, clarify", [
    ("quote 500 brackets @125", ["QUANTITY", "PRICE"], ["125"], {500}, False),
    ("Pune Auto ko 110 rs/pc quote bhejo", ["PRICE"], ["110"], set(), False),
    ("500pcs quote 125", ["QUANTITY", "PRICE"], ["125"], {500}, False),
    ("quote 130-140 per piece", ["PRICE", "PRICE"], ["130", "140"], set(), False),
    ("don't quote 500 brackets at 125", ["QUANTITY", "PRICE"], [], set(), True),
    ("buyer said 120 quote 130", ["PRICE", "PRICE"], ["130"], set(), False),
    ("quote 130 per kg", ["UNKNOWN"], [], set(), True),
    ("quote 130/kg", [], [], set(), True),
    ("quote 130 rs/kg", ["PRICE"], ["130"], set(), True),
    ("quote 130 rupees per kg", ["PRICE"], ["130"], set(), True),
    ("quote 110 mat karo", ["PRICE"], [], set(), True),
    ("110 pe mat bhejo", ["UNKNOWN"], [], set(), True),
    ("quote mat bhejo", [], [], set(), True),
    ("quote 110 mat karo, quote 130", ["PRICE", "PRICE"], ["130"], set(), False),
    ("500 kg steel quote 130", ["QUANTITY", "PRICE"], ["130"], {500}, False),
])
def test_final_owner_price_edges(text, kinds_expected, prices, quantities_expected, clarify):
    numbers = classify_numbers(text)
    owner = owner_price_instruction(text)
    assert [n.kind for n in numbers] == kinds_expected
    assert [str(p) for p in owner.prices] == prices
    assert quantities(text) == quantities_expected
    assert owner.needs_clarification is clarify


def test_reported_buyer_and_negated_price_flags():
    reported = classify_numbers("buyer said 120 quote 130")
    assert [n.buyer_said for n in reported] == [True, False]
    negated = classify_numbers("don't quote 500 brackets at 125")
    assert [n.negated for n in negated] == [True, True]

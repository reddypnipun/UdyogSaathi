"""agent/owner_price.py: only explicit selling-price instructions are the owner's price (G14). Hindi, Hinglish and
English for every case from Tarang's review. Pure code, no LLM. OWNER: Pallavi."""
from decimal import Decimal as D

import pytest

from agent.owner_price import owner_price_instruction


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
    ("110 nahi 118 karo", "118"),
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

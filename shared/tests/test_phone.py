"""shared.phone: parsing, normalisation, errors and masking. Synthetic numbers only: libphonenumber's own example
numbers for each country (phonenumbers.example_number_for_type) and the long-standing sample 98123 45678. No number
is contacted or looked up."""
from __future__ import annotations

import phonenumbers
import pytest

from shared.phone import (MAX_INPUT_LENGTH, PhoneError, PhoneNumber, mask_phone, normalize_phone, parse_phone,
                          parse_whatsapp_id, same_number, to_whatsapp_id)

IN_MOBILE = "+919812345678"  # synthetic
IN_EXAMPLE = phonenumbers.format_number(
    phonenumbers.example_number_for_type("IN", phonenumbers.PhoneNumberType.MOBILE), phonenumbers.PhoneNumberFormat.E164)


def code(raw, region=None, **kw) -> str:
    with pytest.raises(PhoneError) as e:
        parse_phone(raw, region, **kw)
    return e.value.code


# ---------------- valid Indian numbers, every common way of writing them
@pytest.mark.parametrize("raw,region", [
    ("+919812345678", None),
    ("+91 98123 45678", None),
    ("+91-98123-45678", None),
    ("+91 (98123) 45678", None),
    ("  +91 98123 45678  ", None),
    ("0091 98123 45678", None),  # international dialling prefix, no region needed
    ("00919812345678", "IN"),
    ("9812345678", "IN"),  # national, region given
    ("098123 45678", "IN"),  # trunk prefix 0
    ("919812345678", "IN"),  # country code without '+', region IN
    ("98123.45678", "IN"),
    ("98123/45678", "IN"),
    ("+91 98123 45678", None),  # no-break spaces from a pasted contact card
    ("+91 98123‑45678", None),  # non-breaking hyphen
    ("98123 45678", "in"),  # region is case-insensitive
])
def test_indian_mobile_written_any_common_way_normalises_to_one_e164(raw, region):
    n = parse_phone(raw, region)
    assert n.e164 == IN_MOBILE
    assert n.whatsapp_id == "919812345678"
    assert (n.region, n.country_code, n.national_number, n.is_mobile) == ("IN", 91, "9812345678", True)


def test_library_example_mobile_and_landline():
    assert parse_phone(IN_EXAMPLE).is_mobile
    # India's metadata types many landline ranges FIXED_LINE_OR_MOBILE (counted as mobile); a UK landline is not.
    landline = phonenumbers.example_number_for_type("GB", phonenumbers.PhoneNumberType.FIXED_LINE)
    n = parse_phone("+" + str(landline.country_code) + str(landline.national_number))
    assert n.region == "GB" and n.is_mobile is False
    assert code(n.e164, mobile_only=True) == "not_mobile"
    assert parse_phone(IN_EXAMPLE, mobile_only=True).e164 == IN_EXAMPLE


# ---------------- international examples
@pytest.mark.parametrize("region", ["GB", "US", "AE", "SG", "DE", "AU", "NP", "BD"])
def test_international_example_mobiles(region):
    ex = phonenumbers.example_number_for_type(region, phonenumbers.PhoneNumberType.MOBILE)
    e164 = phonenumbers.format_number(ex, phonenumbers.PhoneNumberFormat.E164)
    intl = phonenumbers.format_number(ex, phonenumbers.PhoneNumberFormat.INTERNATIONAL)
    national = phonenumbers.format_number(ex, phonenumbers.PhoneNumberFormat.NATIONAL)
    for written, hint in ((e164, None), (intl, None), ("00" + e164[1:], None), (national, region)):
        n = parse_phone(written, hint)
        assert n.e164 == e164 and n.region == region and n.whatsapp_id == e164[1:]


def test_foreign_number_with_indian_region_hint_keeps_its_own_country():
    assert parse_phone("+44 7400 123456", "IN").region == "GB"
    assert parse_phone("0044 7400 123456", "IN").e164 == "+447400123456"


def test_strict_region_refuses_a_number_from_another_country():
    assert code("+44 7400 123456", "IN", strict_region=True) == "region_mismatch"
    assert parse_phone("+91 98123 45678", "IN", strict_region=True).region == "IN"


# ---------------- explicit and missing country context
def test_national_number_without_country_is_refused_not_guessed():
    assert code("98123 45678") == "no_country"
    assert code("098123 45678") == "no_country"
    assert code("919812345678") == "no_country"  # could be read several ways: the caller must say


@pytest.mark.parametrize("region", ["XX", "IND", "", "  ", "91", "zz"])
def test_unknown_region_is_refused(region):
    assert code("9812345678", region) == "unknown_region"


def test_non_text_region_is_refused():
    with pytest.raises(PhoneError) as e:
        parse_phone("9812345678", 91)  # type: ignore[arg-type]
    assert e.value.code == "unknown_region"


# ---------------- invalid and impossible numbers
@pytest.mark.parametrize("raw,region,expected", [
    ("+91 50000 00000", None, "invalid"),  # no Indian number starts with 5
    ("+91 98123 4567", None, "invalid"),  # one digit short
    ("+91 98123 456789", None, "invalid"),  # one digit long
    ("+999 1234 5678", None, "invalid"),  # unassigned country code
    ("+0 1234 5678", None, "invalid"),
    ("123", "IN", "too_short"),
    ("+1", None, "not_a_number"),
    ("+12345678901234567890", None, "too_many_digits"),
    ("+", None, "not_a_number"),
    ("+-- ()", None, "not_a_number"),
    ("0000000000", "IN", "invalid"),
])
def test_invalid_and_impossible_numbers(raw, region, expected):
    assert code(raw, region) == expected


def test_toll_free_and_premium_are_not_contact_phones():
    T = phonenumbers.PhoneNumberType
    for kind in (T.TOLL_FREE, T.PREMIUM_RATE, T.VOIP, T.PAGER, T.UAN):  # GB has no SHARED_COST example
        ex = phonenumbers.example_number_for_type("GB", kind)
        assert ex is not None, kind
        assert code(phonenumbers.format_number(ex, phonenumbers.PhoneNumberFormat.E164)) == "not_a_phone"


# ---------------- unicode digits and unexpected characters
@pytest.mark.parametrize("raw", [
    "+९१ ९८१२३ ४५६७८",  # Devanagari digits
    "+９１９８１２３４５６７８",  # full-width digits
    "+٩١٩٨١٢٣٤٥٦٧٨",  # Arabic-Indic digits
])
def test_unicode_decimal_digits_are_read_as_their_digits(raw):
    assert normalize_phone(raw) == IN_MOBILE


@pytest.mark.parametrize("raw", [
    "+91 98123 4567O",  # letter O, not zero
    "+1 800 FLOWERS",  # vanity letters
    "+91 98123 45678 ext 12",  # extensions are not phones WhatsApp can reach
    "+91 98123 45678;12",
    "+91 98123 45678#",
    "*+91 98123 45678",
    "+91 98123 45678​",  # zero-width space
    "+91 98123‮45678",  # right-to-left override
    "+91\t98123\n45678",  # control characters
    "++91 98123 45678",
    "91+98123 45678",  # '+' only first
    "²³",  # superscript digits are not decimal digits (category No)
    "tel:+919812345678",
    "<script>",
])
def test_unexpected_characters_are_refused(raw):
    assert code(raw, "IN") == "invalid_characters"


def test_non_text_input_is_refused():
    for value in (None, 919812345678, b"+919812345678", ["+919812345678"]):
        with pytest.raises(PhoneError) as e:
            parse_phone(value)  # type: ignore[arg-type]
        assert e.value.code == "not_text"


@pytest.mark.parametrize("raw", ["", "   ", " "])
def test_empty_input(raw):
    assert code(raw, "IN") == "empty"


# ---------------- excessive length (checked before any parsing)
def test_input_longer_than_the_limit_is_refused_before_parsing():
    assert code(" " * (MAX_INPUT_LENGTH + 1)) == "too_long"
    assert code("+" + "9" * 10_000) == "too_long"
    assert code("+91 98123 45678" + " " * (MAX_INPUT_LENGTH - 15 + 1)) == "too_long"
    padded = "+91 98123 45678".ljust(MAX_INPUT_LENGTH)
    assert normalize_phone(padded) == IN_MOBILE  # exactly at the limit is fine


# ---------------- masking and safe display
def test_masked_and_display_forms():
    n = parse_phone("+91 98123 45678")
    assert n.masked == "+91 ******5678"
    assert n.display == "+91 98123 45678"
    assert str(n) == n.masked and "9812345678" not in repr(n)
    assert f"{n}" == "+91 ******5678"  # f-strings and logs show the masked form


@pytest.mark.parametrize("value,expected", [
    ("919812345678", "******5678"),
    ("+91 98123 45678", "******5678"),
    ("1234", "****"),
    ("", "****"),
    (None, "****"),
    (919812345678, "******5678"),
])
def test_mask_phone_matches_the_api_log_rule(value, expected):
    assert mask_phone(value) == expected


def test_mask_phone_agrees_with_api_whatsapp_mask_phone_for_stored_numbers():
    from api.whatsapp import mask_phone as api_mask
    for stored in ("919812345678", "447400123456", "1234", ""):
        assert mask_phone(stored) == api_mask(stored)


def test_errors_never_contain_the_input():
    secretish = "+91 98123 4567X"
    with pytest.raises(PhoneError) as e:
        parse_phone(secretish)
    assert "98123" not in str(e.value) and "98123" not in repr(e.value) and "4567" not in str(e.value)


def test_phone_error_is_a_value_error_with_a_stable_code():
    with pytest.raises(ValueError):
        parse_phone("nope", "IN")
    assert PhoneError("invalid").code == "invalid"


# ---------------- canonical duplicates and repeatable normalisation
def test_same_number_detects_duplicates_across_formats():
    assert same_number("+91 98123 45678", "098123-45678", "IN")
    assert same_number("0091 9812345678", "+919812345678")
    assert not same_number("+91 98123 45678", "+91 98123 45679")
    assert not same_number("+91 98123 45678", "not a number")
    assert not same_number("98123 45678", "+919812345678")  # no region: the first cannot be read, so not "same"


def test_equal_numbers_compare_and_hash_equal():
    a, b = parse_phone("+91 98123 45678"), parse_phone("098123 45678", "IN")
    assert a == b and hash(a) == hash(b) and len({a, b}) == 1


@pytest.mark.parametrize("raw,region", [("098123 45678", "IN"), ("+44 7400 123456", None), (IN_EXAMPLE, None)])
def test_normalisation_is_idempotent(raw, region):
    once = normalize_phone(raw, region)
    assert normalize_phone(once) == once
    assert normalize_phone(once, "IN") == once
    assert to_whatsapp_id(once) == once[1:]
    assert parse_whatsapp_id(once[1:]).e164 == once
    assert parse_phone(parse_phone(once).display).e164 == once


def test_the_result_is_immutable():
    n = parse_phone(IN_MOBILE)
    with pytest.raises(AttributeError):
        n.e164 = "+910000000000"  # type: ignore[misc]


# ---------------- stored form (Party.phone, Settings.owner_phone)
def test_parse_whatsapp_id_accepts_only_canonical_digits():
    assert parse_whatsapp_id("919812345678").e164 == IN_MOBILE
    for bad, c in (("+919812345678", "invalid_characters"), ("91 9812345678", "invalid_characters"),
                   ("９１９８１２３４５６７８", "invalid_characters"),
                   ("", "empty"), ("9" * 40, "too_long"), ("919812345", "invalid")):
        with pytest.raises(PhoneError) as e:
            parse_whatsapp_id(bad)
        assert e.value.code == c, bad
    with pytest.raises(PhoneError) as e:
        parse_whatsapp_id(919812345678)  # type: ignore[arg-type]
    assert e.value.code == "not_text"


def test_whatsapp_id_fits_the_existing_send_rule():
    """The send path and action tools accept 8-15 ASCII digits (api.whatsapp, agent.tools.action_tools): every
    whatsapp_id this module produces satisfies that rule."""
    import re
    rule = re.compile(r"[0-9]{8,15}")
    for region in ("IN", "GB", "US", "AE", "SG", "DE", "AU"):
        ex = phonenumbers.example_number_for_type(region, phonenumbers.PhoneNumberType.MOBILE)
        assert rule.fullmatch(parse_phone("+%d%d" % (ex.country_code, ex.national_number)).whatsapp_id)


def test_returns_a_phone_number():
    assert isinstance(parse_phone(IN_MOBILE), PhoneNumber)

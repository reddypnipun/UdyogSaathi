"""Phone-number validation and normalisation for contacts (milestone 5.6 foundation). OWNER: Nipun.

One place that turns what a person typed ("098123 45678", "+91 98123-45678", "0091 9812345678") into the forms the
app stores and uses, or refuses it with a clear, stable error code:

    >>> n = parse_phone("098123 45678", region="IN")
    >>> n.e164, n.whatsapp_id, n.masked
    ('+919812345678', '919812345678', '+91 ******5678')

- ``e164``        "+919812345678": the international standard form.
- ``whatsapp_id`` "919812345678": E.164 digits without "+", the form ``shared.models.Party.phone`` and
                  ``Settings.owner_phone`` already use and WhatsApp Cloud API / Click-to-Chat links expect.
- ``display``     "+91 98123 45678": for a screen the owner looks at.
- ``masked``      "+91 ******5678": for logs and shared screens; same rule as ``api.whatsapp.mask_phone``
                  (only the last 4 digits shown), with the country code kept so numbers can be told apart.

Numbering rules come from ``phonenumbers`` (the maintained Python port of Google's libphonenumber), never from
hand-written patterns. Pure: no I/O, no network, no logging, no global state.

What passing means: the number is well-formed and allocated for its country in libphonenumber's metadata. It does
NOT prove the number exists, belongs to a particular person, agreed to be contacted, or has WhatsApp. Never use a
valid number as consent; that stays with the owner-approval and contact rules of the app.

Errors (``PhoneError.code``) never contain the input, so they are safe to log or return to a client.
"""
from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Optional

import phonenumbers
from phonenumbers import NumberParseException, PhoneNumberFormat, PhoneNumberType

__all__ = [
    "MAX_INPUT_LENGTH", "PhoneError", "PhoneNumber", "parse_phone", "parse_whatsapp_id", "normalize_phone",
    "to_whatsapp_id", "same_number", "mask_phone",
]

# Longest input looked at, before any parsing: an E.164 number is at most 15 digits, plus "+", the "00" prefix and
# generous spacing/punctuation. Longer input is refused outright (no regex or parser work on unbounded text).
MAX_INPUT_LENGTH = 32
# Characters a person or a pasted contact card commonly puts between digits.
_SEPARATORS = frozenset("    -‐‑‒–—.()/")
# Number types a WhatsApp account can sit on. FIXED_LINE is included: WhatsApp Business accepts landlines.
_PHONE_TYPES = frozenset({PhoneNumberType.MOBILE, PhoneNumberType.FIXED_LINE_OR_MOBILE, PhoneNumberType.FIXED_LINE})
_MOBILE_TYPES = frozenset({PhoneNumberType.MOBILE, PhoneNumberType.FIXED_LINE_OR_MOBILE})

_MESSAGES = {
    "not_text": "The phone number must be text.",
    "empty": "The phone number is empty.",
    "too_long": f"The phone number is too long (more than {MAX_INPUT_LENGTH} characters).",
    "invalid_characters": "The phone number may contain only digits, one leading '+', spaces, '-', '.', '/' and "
                          "brackets.",
    "unknown_region": "The country must be a two-letter ISO code such as IN.",
    "no_country": "The number has no country code: start it with '+' (e.g. +91) or pass the country (e.g. IN).",
    "not_a_number": "This is not a phone number.",
    "too_short": "The phone number is too short.",
    "too_many_digits": "The phone number has too many digits.",
    "invalid": "This is not a valid phone number for its country.",
    "region_mismatch": "The number belongs to a different country than the one given.",
    "not_a_phone": "This number cannot be a personal or business phone (e.g. toll-free, premium or shared-cost).",
    "not_mobile": "This is not a mobile number.",
}


class PhoneError(ValueError):
    """A number that cannot be used. ``code`` is stable (for programs and tests); ``str(e)`` is a sentence for a
    person. Neither contains the input."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(_MESSAGES[code])


@dataclass(frozen=True)
class PhoneNumber:
    """A validated number. Two values are equal exactly when they are the same number (same E.164)."""

    e164: str  # "+919812345678"
    region: str  # ISO 3166-1 alpha-2 of the number itself, e.g. "IN" (from the number, not from the caller's hint)
    country_code: int  # 91
    national_number: str  # "9812345678"
    is_mobile: bool  # MOBILE or FIXED_LINE_OR_MOBILE in libphonenumber's metadata

    @property
    def whatsapp_id(self) -> str:
        """E.164 digits without '+': the repository's stored form (Party.phone) and WhatsApp's recipient form."""
        return self.e164[1:]

    @property
    def display(self) -> str:
        """International format for people, e.g. '+91 98123 45678'."""
        return phonenumbers.format_number(phonenumbers.parse(self.e164, None), PhoneNumberFormat.INTERNATIONAL)

    @property
    def masked(self) -> str:
        """Country code and last 4 digits only, e.g. '+91 ******5678'. Safe for logs."""
        return f"+{self.country_code} ******{self.national_number[-4:]}"

    def __str__(self) -> str:  # never print the full number by accident
        return self.masked

    def __repr__(self) -> str:
        return f"PhoneNumber({self.masked}, region={self.region})"


def _clean(raw: object) -> str:
    """Length and character checks, then every Unicode decimal digit (e.g. Devanagari or full-width) becomes its
    ASCII digit. Separators are dropped; '+' is allowed once, first. Anything else (letters, extensions, '*', '#',
    control or invisible characters) is refused rather than guessed at."""
    if not isinstance(raw, str):
        raise PhoneError("not_text")
    if len(raw) > MAX_INPUT_LENGTH:
        raise PhoneError("too_long")
    text = raw.strip()
    if not text:
        raise PhoneError("empty")
    out = []
    for i, ch in enumerate(text):
        if ch == "+" and not out and "+" not in text[:i]:
            out.append("+")
        elif ch in _SEPARATORS:
            continue
        elif unicodedata.category(ch) == "Nd":
            out.append(str(unicodedata.decimal(ch)))
        else:
            raise PhoneError("invalid_characters")
    digits = "".join(out)
    if not digits.strip("+"):
        raise PhoneError("not_a_number")
    return digits


def _region(region: Optional[str]) -> Optional[str]:
    if region is None:
        return None
    if not isinstance(region, str):
        raise PhoneError("unknown_region")
    r = region.strip().upper()
    if r not in phonenumbers.SUPPORTED_REGIONS:
        raise PhoneError("unknown_region")
    return r


def parse_phone(raw: str, region: Optional[str] = None, *, mobile_only: bool = False,
                strict_region: bool = False) -> PhoneNumber:
    """Validate and normalise a phone number someone typed or pasted.

    raw:           the text, at most MAX_INPUT_LENGTH characters.
    region:        ISO country for numbers written without a country code ("098123 45678" with "IN"). Without it,
                   the number must start with "+" or "00"; there is no hidden default country.
    mobile_only:   refuse numbers that are not mobile (or mobile-or-fixed) in the metadata.
    strict_region: refuse a number of another country than `region` (e.g. a +44 number when region="IN").

    Raises PhoneError. Returns the same PhoneNumber for every way of writing the same number."""
    hint = _region(region)
    digits = _clean(raw)
    if digits.startswith("00"):  # international dialling prefix used across India, Europe, the Gulf
        digits = "+" + digits[2:]
    if not digits.startswith("+") and hint is None:
        raise PhoneError("no_country")
    try:
        num = phonenumbers.parse(digits, hint)
    except NumberParseException as e:
        raise PhoneError({
            NumberParseException.INVALID_COUNTRY_CODE: "invalid",
            NumberParseException.NOT_A_NUMBER: "not_a_number",
            NumberParseException.TOO_SHORT_AFTER_IDD: "too_short",
            NumberParseException.TOO_SHORT_NSN: "too_short",
            NumberParseException.TOO_LONG: "too_many_digits",
        }.get(e.error_type, "invalid")) from None
    if num.extension:  # unreachable today (letters are refused), kept so a future parser change cannot slip one in
        raise PhoneError("invalid_characters")
    if not phonenumbers.is_valid_number(num):
        possible = phonenumbers.is_possible_number_with_reason(num)
        if possible in (phonenumbers.ValidationResult.TOO_SHORT, phonenumbers.ValidationResult.INVALID_LENGTH):
            raise PhoneError("too_short" if possible == phonenumbers.ValidationResult.TOO_SHORT else "invalid")
        if possible == phonenumbers.ValidationResult.TOO_LONG:
            raise PhoneError("too_many_digits")
        raise PhoneError("invalid")
    number_region = phonenumbers.region_code_for_number(num) or ""
    if strict_region and hint is not None and number_region != hint:
        raise PhoneError("region_mismatch")
    kind = phonenumbers.number_type(num)
    if kind not in _PHONE_TYPES:
        raise PhoneError("not_a_phone")
    is_mobile = kind in _MOBILE_TYPES
    if mobile_only and not is_mobile:
        raise PhoneError("not_mobile")
    return PhoneNumber(
        e164=phonenumbers.format_number(num, PhoneNumberFormat.E164),
        region=number_region,
        country_code=num.country_code,
        national_number=str(num.national_number),
        is_mobile=is_mobile,
    )


def parse_whatsapp_id(value: str, **kwargs) -> PhoneNumber:
    """Validate a number already in the stored form (E.164 digits without '+', e.g. Party.phone '919812345678').
    Only ASCII digits are accepted here: stored data is canonical, not typed by a person."""
    if not isinstance(value, str):
        raise PhoneError("not_text")
    if len(value) > MAX_INPUT_LENGTH:
        raise PhoneError("too_long")
    if not value:
        raise PhoneError("empty")
    if not (value.isascii() and value.isdigit()):
        raise PhoneError("invalid_characters")
    return parse_phone("+" + value, None, **kwargs)


def normalize_phone(raw: str, region: Optional[str] = None, **kwargs) -> str:
    """The E.164 form ('+919812345678') of a typed number, or PhoneError."""
    return parse_phone(raw, region, **kwargs).e164


def to_whatsapp_id(raw: str, region: Optional[str] = None, **kwargs) -> str:
    """The stored / WhatsApp form ('919812345678') of a typed number, or PhoneError."""
    return parse_phone(raw, region, **kwargs).whatsapp_id


def same_number(a: str, b: str, region: Optional[str] = None) -> bool:
    """True when both parse to the same number (duplicate detection). False if either one is not a valid number."""
    try:
        return parse_phone(a, region).e164 == parse_phone(b, region).e164
    except PhoneError:
        return False


def mask_phone(value: object) -> str:
    """Mask anything for a log line without parsing it: all but the last 4 digits hidden, 4 or fewer hidden
    completely. Same output as api.whatsapp.mask_phone for digit strings, so logs stay consistent."""
    digits = "".join(ch for ch in str(value or "") if ch.isascii() and ch.isdigit())
    return "******" + digits[-4:] if len(digits) > 4 else "****"

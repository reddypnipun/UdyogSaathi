# Phone-number validation (`shared/phone.py`)

Foundation for milestone 5.6 (party and WhatsApp contact management). A pure, standalone utility: no database,
no I/O, no WhatsApp calls. Persistent contacts, workspace permissions and delivery safeguards integrate it
separately. Owner: Nipun (N4).

## What existed before

| Where | What it does | Kept as is |
|---|---|---|
| `shared/models.py` `Party.phone` | Stored form: E.164 digits without "+", e.g. `919812345678` | yes: `whatsapp_id` produces exactly this |
| `api/whatsapp.py` `_RECIPIENT_RE`, `agent/tools/action_tools.py` `_USABLE_PHONE` | Send-time format gate: 8-15 ASCII digits | yes: every `whatsapp_id` passes it (tested) |
| `api/manual.py` `parse_contacts` | `MANUAL_WHATSAPP_CONTACTS` format check (8-15 digits, no "+") | yes |
| `api/whatsapp.py` `mask_phone`, `web/src/lib/phone.ts` `maskPhone` | Log masking: last 4 digits | yes: `shared.phone.mask_phone` gives the same output (tested against the API's) |

Nothing turned what a person types ("098123 45678", "+91 98123-45678") into that stored form, or checked that a
number is real for its country. That is what this module adds, without replacing any of the above.

## Interface

```python
from shared.phone import PhoneError, parse_phone, normalize_phone, to_whatsapp_id, parse_whatsapp_id, same_number, mask_phone

n = parse_phone("098123 45678", region="IN")
n.e164          # '+919812345678'
n.whatsapp_id   # '919812345678'  (Party.phone / owner_phone / WhatsApp recipient form)
n.display       # '+91 98123 45678'
n.masked        # '+91 ******5678'  (also what str(n) and f"{n}" print)
n.region        # 'IN'  (the number's own country)
n.is_mobile     # True

normalize_phone("+44 7400 123456")          # '+447400123456'
to_whatsapp_id("0091 98123 45678")          # '919812345678'
parse_whatsapp_id("919812345678")           # PhoneNumber, for values already stored
same_number("+91 98123 45678", "098123-45678", "IN")   # True (duplicate detection)
mask_phone("919812345678")                  # '******5678' (no parsing; for any log value)
```

`parse_phone(raw, region=None, *, mobile_only=False, strict_region=False)`:

- **Country is explicit.** A number without "+" or "00" needs `region` (ISO code such as "IN"); there is no hidden
  default. `strict_region=True` also refuses numbers of another country than `region`.
- **Accepted characters:** digits (any Unicode decimal digit, e.g. Devanagari or full-width, is read as its digit),
  one leading "+", spaces (incl. no-break), "-", ".", "/", brackets. Anything else is refused, not guessed: letters,
  extensions, "*", "#", zero-width or direction-control characters, control characters.
- **Length:** input over 32 characters is refused before any parsing.
- **Validity:** the number must be valid for its country in libphonenumber's metadata (not merely the right length).
  Toll-free, premium-rate, shared-cost, VoIP, pager and similar types are refused as `not_a_phone`; landlines are
  allowed (WhatsApp Business can use them) unless `mobile_only=True`.

`PhoneError` is a `ValueError` with a stable `code`, and a sentence for people as its message. Neither ever
contains the input, so both are safe to log or return in an API response.

| code | meaning |
|---|---|
| `not_text`, `empty`, `too_long` | wrong type, nothing typed, over 32 characters |
| `invalid_characters` | anything other than digits, a leading "+" and the separators above |
| `unknown_region` | `region` is not a supported ISO country code |
| `no_country` | national number and no `region` |
| `not_a_number`, `too_short`, `too_many_digits`, `invalid` | not a valid number for its country |
| `region_mismatch` | `strict_region=True` and the number is from another country |
| `not_a_phone`, `not_mobile` | a service number (toll-free etc.), or not mobile with `mobile_only=True` |

## Limits (read before using it for anything important)

A valid number is only well-formed and allocated. It does **not** prove that the number exists, who holds it, that
they agreed to be contacted, or that it has WhatsApp. Never treat validation as consent: sending still goes only
through owner approval and the contact rules of the app. Metadata changes as countries renumber; upgrading
`phonenumbers` can turn a previously invalid number valid or the reverse, so validate at input time and keep the
stored `whatsapp_id`, rather than re-deciding stored data silently.

## Dependency

`phonenumbers==9.0.45` (Apache-2.0, pure Python, the maintained port of Google's libphonenumber): one line in
`requirements.txt` and its pin in `docker/constraints.txt`. This is the only shared-manifest change of N4.

## Integration notes for the contacts work (5.6)

- Validate at the edge where a person enters or imports a number (party form, CSV import, owner settings), with
  the workspace's country as `region`, then store `n.whatsapp_id` in `Party.phone`. Return `e.code` / `str(e)` to the
  client on failure.
- Detect duplicates on the stored `whatsapp_id` (unique per workspace), or with `same_number` before storing.
- Log `n.masked` or `mask_phone(value)`, never the number.
- For data already stored, `parse_whatsapp_id` re-checks it without guessing a country.
- Nothing here changes `shared/models.py`, the stores, approvals, sending or owner identity.

Tests: `python -m pytest -q shared/tests/test_phone.py` (synthetic numbers only, mostly libphonenumber's own
example numbers; nothing is contacted).

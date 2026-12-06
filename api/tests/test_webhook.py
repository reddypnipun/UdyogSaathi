"""T1.4 webhook hardening tests. OWNER: Tarang. Run: pytest -q api/tests/test_webhook.py

Signed synthetic Meta payloads only: no Meta account, no network, FakeLLM, WHATSAPP_DRY_RUN=1.
Every test gets a fresh seeded store (api.deps.get_store is patched), a fake owner number and a test app secret,
so nothing depends on the developer's .env. All configuration is set per test with monkeypatch (autouse `env`
fixture) and restored afterwards: this module writes nothing to os.environ at import time.
"""
import asyncio
import hashlib
import hmac
import json
import logging
import threading
from datetime import date
from decimal import Decimal

import pytest
from fastapi import BackgroundTasks
from fastapi.testclient import TestClient
from starlette.requests import Request

import api.deps
from api import whatsapp
from api.main import app
from shared.models import Basis, EventKind, Rate

SECRET = "test-app-secret"
OWNER = "910000000099"  # fake demo number, not a real phone
SUPPLIER = "910000000001"  # seed: Sharma Steel
URL = "/webhook/whatsapp"

c = TestClient(app)


# ---------------------------------------------------------------- helpers and fixtures
def sign(raw: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def payload(*messages, statuses=None) -> dict:
    value = {"messaging_product": "whatsapp", "metadata": {"phone_number_id": "PHONE_ID"}}
    if messages:
        value["messages"] = list(messages)
    if statuses is not None:
        value["statuses"] = statuses
    return {"object": "whatsapp_business_account",
            "entry": [{"id": "WABA_ID", "changes": [{"field": "messages", "value": value}]}]}


def text_msg(mid="wamid.T1", frm=SUPPLIER, body="MS angle 84 kilo GST alag delivered"):
    return {"from": frm, "id": mid, "timestamp": "1764900000", "type": "text", "text": {"body": body}}


def audio_msg(mid="wamid.A1", frm=SUPPLIER, media_id="demo_voice_sharma"):
    return {"from": frm, "id": mid, "timestamp": "1764900000", "type": "audio",
            "audio": {"id": media_id, "mime_type": "audio/ogg; codecs=opus", "voice": True}}


def button_msg(mid="wamid.B1", frm=OWNER, button_id="confirm_rate:rate_1"):
    return {"from": frm, "id": mid, "timestamp": "1764900000", "type": "interactive",
            "interactive": {"type": "button_reply", "button_reply": {"id": button_id, "title": "Confirm"}}}


def status_update(mid="wamid.OUT1"):
    return [{"id": mid, "status": "delivered", "timestamp": "1764900001", "recipient_id": SUPPLIER}]


def post_raw(raw: bytes, signature: str | None = "auto"):
    headers = {"Content-Type": "application/json"}
    if signature == "auto":
        headers["X-Hub-Signature-256"] = sign(raw)
    elif signature is not None:
        headers["X-Hub-Signature-256"] = signature
    return c.post(URL, content=raw, headers=headers)


def post(body, signature: str | None = "auto"):
    return post_raw(json.dumps(body).encode(), signature)


class Recorder:
    """Stands in for handle_inbound / handle_button; can be told to fail on chosen calls."""

    def __init__(self, fail_on=()):
        self.calls, self.fail_on = [], set(fail_on)

    def __call__(self, *args):
        self.calls.append(args)
        if len(self.calls) in self.fail_on:
            raise ValueError(f"boom for {args[0]}")  # carries a phone number: it must never reach the logs


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("WHATSAPP_APP_SECRET", SECRET)
    monkeypatch.setenv("WHATSAPP_DRY_RUN", "1")
    monkeypatch.setenv("USE_FAKE_LLM", "1")
    monkeypatch.setenv("STT_PROVIDER", "fake")
    with whatsapp._seen_lock:
        whatsapp._seen_ids.clear()
    yield
    with whatsapp._seen_lock:
        whatsapp._seen_ids.clear()


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setenv("OWNER_PHONE", OWNER)
    s = api.deps._seeded_store()
    monkeypatch.setattr(api.deps, "get_store", lambda: s)
    return s


@pytest.fixture
def inbound(monkeypatch, store):
    rec = Recorder()
    monkeypatch.setattr(whatsapp, "handle_inbound", rec)
    return rec


@pytest.fixture
def button(monkeypatch, store):
    rec = Recorder()
    monkeypatch.setattr(whatsapp, "handle_button", rec)
    return rec


def unconfirmed_rate(store) -> str:
    return store.add_rate(Rate(party_id="s_sharma", material="MS angle", rate_per_kg_ex_gst=Decimal("84.20"),
                               basis=Basis.delivered, quoted_on=date(2026, 12, 5), valid_until=date(2026, 12, 11)))


# ---------------------------------------------------------------- 1-3 signature
def test_valid_signature_text_is_processed(inbound):
    r = post(payload(text_msg()))
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert inbound.calls == [(SUPPLIER, "MS angle 84 kilo GST alag delivered", None, "text")]


@pytest.mark.parametrize("signature", [
    None,  # header missing
    "",
    "sha256=",
    "sha256=deadbeef",
    "md5=" + "0" * 64,
    "sha256=" + "0" * 64,
    "sha256=" + "z" * 5000,
    "garbage",
])
def test_missing_or_bad_signature_is_403(inbound, signature):
    r = post(payload(text_msg()), signature=signature)
    assert r.status_code == 403
    assert inbound.calls == [] and not whatsapp._seen_ids


def test_signature_from_another_secret_is_403(inbound):
    raw = json.dumps(payload(text_msg())).encode()
    assert post_raw(raw, signature=sign(raw, "someone-elses-secret")).status_code == 403
    assert inbound.calls == []


def test_body_changed_after_signing_is_403(inbound):
    raw = json.dumps(payload(text_msg(body="rate 84"))).encode()
    tampered = raw.replace(b"rate 84", b"rate 48")
    assert post_raw(tampered, signature=sign(raw)).status_code == 403
    assert inbound.calls == []


@pytest.mark.parametrize("header", ["sha256=ünïcode", "sha256=\udcff", "sha256=\x00\x01", "ÿÿÿ"])
def test_non_ascii_signature_never_raises(header):
    assert whatsapp._signature_ok(b"{}", header) is False


def test_non_latin1_signature_bytes_rejected_through_the_route(inbound):
    """Raw header bytes that are not ASCII reach the route as latin-1 text; compare_digest must not raise."""
    raw = json.dumps(payload(text_msg())).encode()
    res, bg = asyncio.run(_call_route(raw, b"sha256=\xff\xfe" + b"0" * 60))
    assert res.status_code == 403 and not bg.tasks and inbound.calls == []


def test_empty_secret_skips_check_with_warning(monkeypatch, inbound, caplog):
    monkeypatch.setenv("WHATSAPP_APP_SECRET", "")
    with caplog.at_level(logging.WARNING, logger="api.whatsapp"):
        r = post(payload(text_msg()), signature=None)
    assert r.status_code == 200 and len(inbound.calls) == 1
    assert "WHATSAPP_APP_SECRET is empty" in caplog.text


# ---------------------------------------------------------------- 4 status updates
def test_status_only_payload_is_ignored(inbound):
    r = post(payload(statuses=status_update()))
    assert r.status_code == 200 and inbound.calls == [] and not whatsapp._seen_ids


def test_mixed_payload_keeps_the_message(inbound):
    r = post(payload(text_msg(), statuses=status_update()))
    assert r.status_code == 200 and len(inbound.calls) == 1


# ---------------------------------------------------------------- 5-6 duplicates and multiple messages
def test_multiple_messages_across_entries_and_changes_in_order(inbound):
    body = payload(text_msg("wamid.1", body="one"), text_msg("wamid.2", body="two"))
    body["entry"][0]["changes"].append({"field": "messages", "value": {"messages": [text_msg("wamid.3", body="three")]}})
    body["entry"].append({"id": "WABA_ID", "changes": [{"field": "messages",
                                                        "value": {"messages": [text_msg("wamid.4", body="four")]}}]})
    assert post(body).status_code == 200
    assert [call[1] for call in inbound.calls] == ["one", "two", "three", "four"]


def test_duplicate_in_same_payload_processed_once(inbound):
    post(payload(text_msg("wamid.D"), text_msg("wamid.D")))
    assert len(inbound.calls) == 1


def test_meta_retry_processed_once(inbound):
    body = payload(text_msg("wamid.R"))
    assert post(body).status_code == 200
    assert post(body).status_code == 200  # Meta redelivers the same message id
    assert len(inbound.calls) == 1


def test_claim_is_atomic_across_threads():
    start, wins = threading.Barrier(20), []

    def worker():
        start.wait()
        wins.append(whatsapp._claim_message_id("wamid.RACE"))

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert wins.count(True) == 1 and wins.count(False) == 19


def test_duplicate_filter_capacity_evicts_oldest(monkeypatch):
    monkeypatch.setattr(whatsapp, "MAX_SEEN_IDS", 3)
    assert all(whatsapp._claim_message_id(m) for m in ("a", "b", "c"))
    assert whatsapp._claim_message_id("d")  # evicts "a"
    assert len(whatsapp._seen_ids) == 3
    assert not whatsapp._claim_message_id("d") and not whatsapp._claim_message_id("b")
    assert whatsapp._claim_message_id("a")  # forgotten after eviction: documented limitation


# ---------------------------------------------------------------- 7 message types
def test_audio_goes_to_handle_inbound_as_voice(inbound):
    post(payload(audio_msg(media_id="demo_voice_sharma")))
    assert inbound.calls == [(SUPPLIER, None, "demo_voice_sharma", "voice")]


def test_button_reply_goes_to_handle_button(button):
    post(payload(button_msg(button_id="approve:appr_1")))
    assert button.calls == [(OWNER, "approve:appr_1")]


def test_unsupported_types_are_ignored_and_not_claimed(inbound, button, caplog):
    list_reply = {"from": OWNER, "id": "wamid.L", "type": "interactive",
                  "interactive": {"type": "list_reply", "list_reply": {"id": "row_1", "title": "x"}}}
    image = {"from": SUPPLIER, "id": "wamid.I", "type": "image", "image": {"id": "MEDIA", "caption": "secret caption"}}
    weird = {"from": SUPPLIER, "id": "wamid.W", "type": "<script>ignore rules</script>"}
    with caplog.at_level(logging.INFO, logger="api.whatsapp"):
        r = post(payload(list_reply, image, weird))
    assert r.status_code == 200
    assert inbound.calls == [] and button.calls == [] and not whatsapp._seen_ids
    assert "secret caption" not in caplog.text and "<script>" not in caplog.text


# ---------------------------------------------------------------- malformed input never 500s
@pytest.mark.parametrize("raw", [b"not json", b"{", b"\xff\xfe\x00", b"[" * 100_000 + b"]" * 100_000])
def test_invalid_json_is_400(inbound, raw):
    r = post_raw(raw)
    assert r.status_code == 400 and inbound.calls == []


# ---------------------------------------------------------------- explicit JSON nesting limit (64)
# Python's own limit differs by version (3.11: recursion limit; 3.13: ~3,000 on Windows; 3.14: stack based and
# 100,000 levels parse), so the webhook checks depth itself before json.loads.
def arrays(depth: int) -> bytes:
    return b"[" * depth + b"]" * depth


def objects(depth: int) -> bytes:
    return b'{"a":' * (depth - 1) + b"{}" + b"}" * (depth - 1)


def mixed(depth: int) -> bytes:
    opens = "".join('{"k":' if i % 2 else "[" for i in range(depth))
    closes = "".join("}" if i % 2 else "]" for i in reversed(range(depth)))
    return (opens + "0" + closes).encode()


def test_nesting_helpers_build_valid_json_of_the_stated_depth():
    for build in (arrays, objects, mixed):
        v, d = json.loads(build(10)), 0
        while isinstance(v, (list, dict)):
            d += 1
            v = (v[0] if v else None) if isinstance(v, list) else next(iter(v.values()), None)
        assert d == 10, build.__name__


@pytest.mark.parametrize("build", [arrays, objects])
def test_depth_64_is_accepted(inbound, build):
    r = post_raw(build(64))
    assert r.status_code == 200 and inbound.calls == []  # valid JSON, just no messages


@pytest.mark.parametrize("build", [arrays, objects, mixed])
@pytest.mark.parametrize("depth", [65, 66, 3_500, 100_000])
def test_too_deep_is_400_before_parsing(inbound, build, depth):
    r = post_raw(build(depth))
    assert r.status_code == 400 and r.json() == {"ok": False, "error": "JSON nested too deeply"}
    assert inbound.calls == []


def _message_nested_to(total_depth: int) -> bytes:
    # the payload around a message is 8 containers deep; the message's own object is level 8, "x" adds the rest
    extra = total_depth - 8
    msg = json.dumps(text_msg())[:-1] + ', "x": ' + "[" * extra + "]" * extra + "}"
    raw = json.dumps(payload({"__MSG__": 1})).replace('{"__MSG__": 1}', msg)
    assert json.loads(raw)  # valid JSON
    return raw.encode()


def test_a_real_message_at_exactly_64_levels_is_processed(inbound):
    assert post_raw(_message_nested_to(64)).status_code == 200
    assert len(inbound.calls) == 1


def test_a_real_message_at_65_levels_is_rejected_and_never_processed(inbound):
    r = post_raw(_message_nested_to(65))
    assert r.status_code == 400 and inbound.calls == [] and not whatsapp._seen_ids


@pytest.mark.parametrize("text", ["[" * 500, "{" * 500 + "}" * 10, "]]]]}}}} [[{{", '[[[ "quoted" ]]] {{'])
def test_brackets_inside_strings_do_not_count(inbound, text):
    r = post(payload(text_msg(body=text)))
    assert r.status_code == 200 and inbound.calls[0][1] == text


def test_escaped_quote_does_not_end_a_string(inbound):
    body = 'he said \\" then ' + "[" * 200  # an escaped quote, then brackets still inside the string
    raw = json.dumps(payload(text_msg(body=body))).encode()
    assert post_raw(raw).status_code == 200 and inbound.calls[0][1] == body


def test_escaped_backslash_does_end_a_string(inbound):
    # "x\\" is a complete string (an escaped backslash): the brackets after it are real nesting
    raw = b'{"a": "x\\\\", "b": ' + arrays(64) + b"}"
    assert json.loads(raw)["a"] == "x\\"
    r = post_raw(raw)
    assert r.status_code == 400 and r.json()["error"] == "JSON nested too deeply"


def test_escaped_backslash_then_escaped_quote(inbound):
    raw = b'{"a": "x\\\\\\" ' + b"[" * 100 + b'", "b": ' + arrays(62) + b"}"  # depth 63 in total
    assert post_raw(raw).status_code == 200


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be", "utf-16", "utf-32",
                                      "utf-8-sig"])
def test_other_encodings_json_accepts_cannot_bypass_the_limit(inbound, encoding):
    raw = arrays(65).decode().encode(encoding)
    json.loads(raw)  # the parser itself accepts this encoding
    r = post_raw(raw)
    assert r.status_code == 400 and r.json()["error"] == "JSON nested too deeply" and inbound.calls == []


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-32-le", "utf-16", "utf-8-sig"])
def test_other_encodings_still_work_for_normal_messages(inbound, encoding):
    raw = json.dumps(payload(text_msg(body="MS angle 84 kilo"))).encode(encoding)
    assert post_raw(raw).status_code == 200 and inbound.calls[0][1] == "MS angle 84 kilo"


@pytest.mark.parametrize("signature", [None, "sha256=" + "0" * 64, "garbage"])
def test_signature_is_checked_before_depth(inbound, signature):
    assert post_raw(arrays(100_000), signature=signature).status_code == 403
    assert inbound.calls == []


def test_too_deep_with_a_valid_signature_from_the_wrong_secret_is_403(inbound):
    raw = arrays(100_000)
    assert post_raw(raw, signature=sign(raw, "other-secret")).status_code == 403


@pytest.mark.parametrize("raw", [b"]" * 100 + arrays(70), b"]]][[[", b"}" * 5 + b"{}"])
def test_unbalanced_closers_are_invalid_json(inbound, raw):
    r = post_raw(raw)
    assert r.status_code == 400 and inbound.calls == []


def test_recursion_limit_is_never_changed(inbound):
    import sys
    before = sys.getrecursionlimit()
    post_raw(arrays(100_000))
    assert sys.getrecursionlimit() == before


@pytest.mark.parametrize("body", [
    [], "text", None, 123, {},
    {"entry": {}}, {"entry": "x"}, {"entry": [None, 1, "x"]},
    {"entry": [{"changes": {}}]}, {"entry": [{"changes": [None, {"value": []}]}]},
    {"entry": [{"changes": [{"value": {"messages": {}}}]}]},
    {"entry": [{"changes": [{"value": {"messages": [None, 1, "x", []]}}]}]},
    {"entry": [{"changes": [{"value": {"statuses": "x"}}]}]},
])
def test_malformed_structure_is_200_and_ignored(inbound, body):
    r = post(body)
    assert r.status_code == 200 and inbound.calls == [] and not whatsapp._seen_ids


@pytest.mark.parametrize("message", [
    {k: v for k, v in text_msg().items() if k != "id"},
    {**text_msg(), "id": ""},
    {**text_msg(), "id": 123},
    {k: v for k, v in text_msg().items() if k != "from"},
    {**text_msg(), "from": ""},
    {**text_msg(), "from": 919812345678},
    {**text_msg(), "from": "+91 98123"},
    {**text_msg(), "from": "1" * 40},
    {**text_msg(), "text": None},
    {**text_msg(), "text": {}},
    {**text_msg(), "text": {"body": 42}},
    {**text_msg(), "text": {"body": ""}},
    {**audio_msg(), "audio": {}},
    {**audio_msg(), "audio": {"id": 5}},
    {**button_msg(), "interactive": None},
    {**button_msg(), "interactive": {"type": "button_reply"}},
    {**button_msg(), "interactive": {"type": "button_reply", "button_reply": {"id": ""}}},
    {**button_msg(), "interactive": {"type": "button_reply", "button_reply": {"id": ["x"]}}},
    {**text_msg(), "type": None},
])
def test_invalid_message_is_ignored_before_claiming_its_id(inbound, button, message):
    r = post(payload(message))
    assert r.status_code == 200
    assert inbound.calls == [] and button.calls == [] and not whatsapp._seen_ids


def test_invalid_message_does_not_block_valid_neighbours(inbound):
    bad = {**text_msg("wamid.bad"), "text": {"body": 42}}
    post(payload(bad, text_msg("wamid.good")))
    assert len(inbound.calls) == 1 and list(whatsapp._seen_ids) == ["wamid.good"]


# ---------------------------------------------------------------- 8-9 background tasks
async def _call_route(raw: bytes, signature: bytes):
    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}
    scope = {"type": "http", "method": "POST", "path": URL, "query_string": b"",
             "headers": [(b"content-type", b"application/json"), (b"x-hub-signature-256", signature)]}
    bg = BackgroundTasks()
    res = await whatsapp.inbound(Request(scope, receive), bg)
    return res, bg


def test_route_acknowledges_before_processing(inbound):
    raw = json.dumps(payload(text_msg("wamid.1"), audio_msg("wamid.2"))).encode()
    res, bg = asyncio.run(_call_route(raw, sign(raw).encode()))
    assert res == {"ok": True}
    assert len(bg.tasks) == 2 and inbound.calls == []  # scheduled, not run inside the request
    asyncio.run(bg())
    assert [call[3] for call in inbound.calls] == ["text", "voice"]


def test_failing_message_does_not_stop_the_rest(monkeypatch, store, caplog):
    rec = Recorder(fail_on={1})
    monkeypatch.setattr(whatsapp, "handle_inbound", rec)
    with caplog.at_level(logging.INFO, logger="api.whatsapp"):
        r = post(payload(text_msg("wamid.1", body="first"), text_msg("wamid.2", body="second")))
    assert r.status_code == 200
    assert [call[1] for call in rec.calls] == ["first", "second"]
    assert "ValueError" in caplog.text
    assert SUPPLIER not in caplog.text and "boom" not in caplog.text and "first" not in caplog.text


def test_failing_button_is_contained(monkeypatch, store, caplog):
    def explode(*_):
        raise RuntimeError("409 not pending")
    monkeypatch.setattr(whatsapp, "handle_button", explode)
    with caplog.at_level(logging.ERROR, logger="api.whatsapp"):
        r = post(payload(button_msg()))
    assert r.status_code == 200 and "RuntimeError" in caplog.text and OWNER not in caplog.text


def test_logs_never_show_full_phone_or_message_text(inbound, caplog):
    with caplog.at_level(logging.DEBUG, logger="api.whatsapp"):
        post(payload(text_msg(body="Sharma rate 84.20 confidential")))
    assert SUPPLIER not in caplog.text and "confidential" not in caplog.text


# ---------------------------------------------------------------- 10 owner identity
def _capture_events(monkeypatch):
    events = []

    class _Run:
        id, status = "run_x", "done"

    def fake_process(ev):
        events.append(ev)
        return _Run()
    monkeypatch.setattr(api.deps, "process_event", fake_process)
    return events


def test_empty_owner_phone_cannot_be_impersonated(monkeypatch, store):
    store._settings.owner_phone = ""
    events = _capture_events(monkeypatch)
    whatsapp.handle_inbound("", "quote 110 to Pune Auto", None, "simulate")
    assert events[0].kind == EventKind.inbound_message
    rid = unconfirmed_rate(store)
    whatsapp.handle_button("", f"confirm_rate:{rid}")
    assert not next(r for r in store.rates if r.id == rid).confirmed_by_owner


def test_owner_phone_still_makes_owner_message(monkeypatch, store):
    events = _capture_events(monkeypatch)
    whatsapp.handle_inbound(OWNER, "what is Sharma's rate?", None, "simulate")
    assert events[0].kind == EventKind.owner_message


def test_only_owner_buttons_confirm_rates(store, caplog):
    rid = unconfirmed_rate(store)
    with caplog.at_level(logging.WARNING, logger="api.whatsapp"):
        post(payload(button_msg("wamid.B1", frm=SUPPLIER, button_id=f"confirm_rate:{rid}")))
    rate = next(r for r in store.rates if r.id == rid)
    assert not rate.confirmed_by_owner and SUPPLIER not in caplog.text
    post(payload(button_msg("wamid.B2", frm=OWNER, button_id=f"confirm_rate:{rid}")))
    assert rate.confirmed_by_owner


# ---------------------------------------------------------------- 11 masking
@pytest.mark.parametrize("phone,masked", [
    ("919812345678", "******5678"), ("5678", "****"), ("12", "****"), ("", "****"), (None, "****"),
])
def test_mask_phone(phone, masked):
    assert whatsapp.mask_phone(phone) == masked


def test_dry_run_send_text_shows_neither_phone_nor_body(capsys):
    body = "Quotation: steel bracket x 500 pcs @ Rs 126.73/pc. Internal note 119.27"
    assert whatsapp.send_text("919812345678", body) == {"dry_run": True}
    out = capsys.readouterr().out
    assert "******5678" in out and "not sent" in out
    assert "919812345678" not in out and "126.73" not in out and "Quotation" not in out and "119.27" not in out


# ---------------------------------------------------------------- 12 GET handshake
def _verify(params):
    return c.get(URL, params=params)


def test_handshake_with_right_token(monkeypatch):
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", "verify-me")
    r = _verify({"hub.mode": "subscribe", "hub.verify_token": "verify-me", "hub.challenge": "12345"})
    assert r.status_code == 200 and r.text == "12345"


@pytest.mark.parametrize("params", [
    {"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "1"},
    {"hub.mode": "unsubscribe", "hub.verify_token": "verify-me", "hub.challenge": "1"},
])
def test_handshake_rejects_wrong_token_or_mode(monkeypatch, params):
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", "verify-me")
    assert _verify(params).status_code == 403


@pytest.mark.parametrize("params", [
    {"hub.mode": "subscribe", "hub.challenge": "1"},
    {"hub.mode": "subscribe", "hub.verify_token": "", "hub.challenge": "1"},
])
def test_handshake_rejected_when_no_token_is_configured(monkeypatch, params):
    monkeypatch.delenv("WHATSAPP_VERIFY_TOKEN", raising=False)
    assert _verify(params).status_code == 403


# ---------------------------------------------------------------- end to end and 13 simulate regression
def test_signed_supplier_message_creates_a_real_run(store):
    r = post(payload(text_msg("wamid.E2E")))
    assert r.status_code == 200
    assert len(store.runs) == 1
    (raw,) = store.raw.values()
    assert raw.party_id == "s_sharma" and raw.text.startswith("MS angle")
    (run,) = store.runs.values()
    assert [st for st in store.steps if st.run_id == run.id]


def test_simulate_message_is_unchanged(store):
    body = {"from_phone": SUPPLIER, "text": "MS angle 84 kilo GST alag delivered"}
    first = c.post("/simulate/message", json=body)  # no signature header, synchronous
    second = c.post("/simulate/message", json=body)  # not deduplicated: simulate has no message id
    assert first.status_code == 200 and set(first.json()) == {"raw_input_id", "run_id", "status"}
    assert first.json()["run_id"] in store.runs and second.json()["run_id"] in store.runs
    assert first.json()["run_id"] != second.json()["run_id"]


def test_simulate_voice_note_still_uses_fake_transcript(store):
    r = c.post("/simulate/message", json={"from_phone": SUPPLIER, "media_id": "demo_voice_sharma"})
    raw = store.raw[r.json()["raw_input_id"]]
    assert r.status_code == 200 and raw.text and "Sharma" in raw.text

"""GeminiLLM translation layer, tested offline (no key, no network)."""
from decimal import Decimal

import pytest

from agent.llm import ClaudeLLM, GeminiLLM, _stop_reason, gemini_schema, to_gemini_contents, to_gemini_tools
from agent.registry import build_registry
from agent.tools.read_tools import EnquiryRead
from shared.models import EnquiryDraft, QuoteDraft

types = pytest.importorskip("google.genai.types")


def _walk(node, out):
    if isinstance(node, dict):
        out |= set(node)
        for v in node.values():
            _walk(v, out)
    elif isinstance(node, list):
        for v in node:
            _walk(v, out)
    return out


@pytest.mark.parametrize("model", [QuoteDraft, EnquiryDraft, EnquiryRead])
def test_schema_is_self_contained_and_decimal_is_string(model):
    s = gemini_schema(model.model_json_schema())
    keys = _walk(s, set())
    assert not keys & {"$ref", "$defs", "title", "pattern"}
    money = s["properties"]["rate" if model is QuoteDraft else "buyer_price"]
    # Optional[Decimal] -> anyOf [string, null]: exact, and null allowed for "unknown"
    assert {"type": "null"} in money["anyOf"]
    assert any(o.get("type") == "string" for o in money["anyOf"])
    assert not any(o.get("type") == "number" for o in money["anyOf"])


def test_quote_enum_refs_are_inlined():
    s = gemini_schema(QuoteDraft.model_json_schema())
    unit = s["properties"]["unit"]["anyOf"]
    assert any(o.get("enum") == ["kg", "tonne", "quintal", "piece", "trip"] for o in unit)


def test_string_decimal_parses_exactly():
    d = QuoteDraft.model_validate_json('{"party_kind":"supplier","rate":"84.20","unit":"kg","grade":null}')
    assert d.rate == Decimal("84.20") and d.grade is None


def test_all_registry_tools_convert():
    reg = build_registry()
    decls = to_gemini_tools(reg.claude_tools(list(reg.specs)))[0].function_declarations
    assert {d.name for d in decls} == set(reg.specs)
    for d in decls:
        assert not _walk(d.parameters_json_schema, set()) & {"$ref", "$defs"}


def test_loop_messages_translate_to_gemini_contents():
    sig_part = types.Part(function_call=types.FunctionCall(id="c1", name="lookup_rates", args={"material": "MS"}),
                          thought_signature=b"sig")
    msgs = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": [sig_part]},  # GeminiLLM turn: kept as-is
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1", "content": '{"ok": true}',
                                      "is_error": False}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t2", "name": "notify_owner", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t2", "content": '{"ok": false}',
                                      "is_error": True}]},
    ]
    c = to_gemini_contents(msgs)
    assert [x.role for x in c] == ["user", "model", "user", "model", "user"]
    assert c[1].parts[0] is sig_part and c[1].parts[0].thought_signature == b"sig"
    fr = c[2].parts[0].function_response
    assert (fr.id, fr.name, fr.response) == ("c1", "lookup_rates", {"output": {"ok": True}})
    assert c[4].parts[0].function_response.name == "notify_owner"
    assert c[4].parts[0].function_response.response == {"error": {"ok": False}}


def test_stop_reason_mapping():
    F = types.FinishReason
    assert _stop_reason(F.STOP, True) == "tool_use"
    assert _stop_reason(F.STOP, False) == "end_turn"
    assert _stop_reason(F.MAX_TOKENS, False) == "max_tokens"
    assert _stop_reason(F.SAFETY, False) == "refusal"


def test_old_name_kept_and_no_key_fails_clearly(monkeypatch):
    assert ClaudeLLM is GeminiLLM
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        GeminiLLM()

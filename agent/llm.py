"""Thin wrapper around the Gemini API (google-genai SDK). OWNER: Pallavi.

Two calls only:
  chat(...)    -> one turn of the agent loop (function calling)
  extract(...) -> strict structured extraction into a Pydantic model (QuoteDraft, EnquiryDraft)

FakeLLM lets every test and the offline demo run with no API key.

The loop (loop.py) speaks one message format: Anthropic-style blocks
  assistant: [{"type": "text"|"tool_use", ...}]   user: str | [{"type": "tool_result", "tool_use_id", "content", "is_error"}]
GeminiLLM translates that format to Gemini contents at the boundary, so loop.py, tools and guardrails
do not know which provider is behind them. Assistant turns carry Gemini's own `types.Part` objects
(appended back unchanged by the loop) so thought signatures survive, as Gemini 3 function calling requires.
"""
from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass, field
from typing import Any, Protocol, Type, TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)

# Model ids come from env. Default gemini-3.5-flash-lite: fast, cheap, and up when the bigger Flash models are overloaded.
CHAT_MODEL = os.getenv("GEMINI_MODEL_CHAT", "gemini-3.5-flash-lite")
EXTRACT_MODEL = os.getenv("GEMINI_MODEL_EXTRACT", "gemini-3.5-flash-lite")
# Thinking level: minimal | low | medium | high
CHAT_THINKING = os.getenv("GEMINI_THINKING_CHAT", "medium")
EXTRACT_THINKING = os.getenv("GEMINI_THINKING_EXTRACT", "low")


@dataclass
class LLMTurn:
    stop_reason: str  # "end_turn" | "tool_use" | "max_tokens" | "refusal" | ...
    content: list[Any]  # provider content blocks, appended back to messages unchanged
    text: str = ""
    tool_uses: list[dict] = field(default_factory=list)  # [{"id","name","input"}]
    input_tokens: int = 0
    output_tokens: int = 0


class LLM(Protocol):
    def chat(self, system: str, messages: list[dict], tools: list[dict]) -> LLMTurn: ...
    def extract(self, model: Type[T], system: str, text: str) -> T: ...


# ---------------------------------------------------------------- schema conversion
_DROP_KEYS = {"title", "default", "$defs", "definitions", "pattern"}


_DECIMAL_DESC = "exact decimal number as written, e.g. 84 or 78500.50"


def _is_decimal(node: dict) -> bool:
    """Pydantic renders Decimal as anyOf [number, string(pattern)], plus {"type": "null"} when Optional."""
    kinds = {o.get("type") for o in node.get("anyOf", []) if isinstance(o, dict)}
    return {"number", "string"} <= kinds <= {"number", "string", "null"}


def gemini_schema(schema: dict) -> dict:
    """Pydantic JSON schema -> a schema Gemini accepts and that keeps money exact.

    - $ref is inlined and $defs removed (one self-contained schema).
    - Decimal becomes a string ("84.20"), so no rupee passes through a float. Pydantic parses it to Decimal.
    - Optional stays anyOf [X, null]: Gemini returns null for fields it could not read (law 3).
    - title/default/pattern are dropped: they only add noise or are rejected.
    """
    defs = schema.get("$defs", {})

    def conv(node: Any) -> Any:
        if isinstance(node, list):
            return [conv(n) for n in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            target = defs[node["$ref"].split("/")[-1]]
            merged = {**target, **{k: v for k, v in node.items() if k != "$ref"}}
            return conv(merged)
        if _is_decimal(node):
            desc = f"{node['description']} ({_DECIMAL_DESC})" if "description" in node else _DECIMAL_DESC
            nullable = any(isinstance(o, dict) and o.get("type") == "null" for o in node["anyOf"])
            if nullable:
                return {"anyOf": [{"type": "string"}, {"type": "null"}], "description": desc}
            return {"type": "string", "description": desc}
        return {k: conv(v) for k, v in node.items() if k not in _DROP_KEYS}

    return conv(copy.deepcopy(schema))


# ---------------------------------------------------------------- message translation
def _block(b: Any, key: str, default: Any = None) -> Any:
    return b.get(key, default) if isinstance(b, dict) else getattr(b, key, default)


def to_gemini_contents(messages: list[dict]) -> list:
    """Loop messages (Anthropic-style blocks) -> Gemini Content list."""
    from google.genai import types

    names: dict[str, str] = {}  # tool_use id -> function name (Gemini responses are matched by name)
    contents = []
    for m in messages:
        role = "model" if m["role"] == "assistant" else "user"
        body = m["content"]
        parts: list = []
        if isinstance(body, str):
            parts.append(types.Part(text=body))
        else:
            for b in body:
                if isinstance(b, types.Part):  # Gemini's own part: send back unchanged (thought signature)
                    if b.function_call is not None:
                        names[b.function_call.id or ""] = b.function_call.name
                    parts.append(b)
                    continue
                kind = _block(b, "type")
                if kind == "text":
                    parts.append(types.Part(text=_block(b, "text", "")))
                elif kind == "tool_use":
                    names[_block(b, "id")] = _block(b, "name")
                    parts.append(types.Part(function_call=types.FunctionCall(
                        id=_block(b, "id"), name=_block(b, "name"), args=_block(b, "input") or {})))
                elif kind == "tool_result":
                    tid = _block(b, "tool_use_id")
                    raw = _block(b, "content")
                    try:
                        payload = json.loads(raw) if isinstance(raw, str) else raw
                    except json.JSONDecodeError:
                        payload = {"output": raw}
                    if not isinstance(payload, dict):
                        payload = {"output": payload}
                    key = "error" if _block(b, "is_error") else "output"
                    parts.append(types.Part(function_response=types.FunctionResponse(
                        id=tid, name=names.get(tid, "unknown_tool"), response={key: payload})))
                else:
                    raise ValueError(f"unsupported message block: {kind!r}")
        contents.append(types.Content(role=role, parts=parts))
    return contents


def to_gemini_tools(tools: list[dict]) -> list:
    """registry.claude_tools(...) output -> one Gemini Tool with function declarations."""
    from google.genai import types

    if not tools:
        return []
    decls = [types.FunctionDeclaration(name=t["name"], description=t["description"],
                                       parameters_json_schema=gemini_schema(t["input_schema"]))
             for t in tools]
    return [types.Tool(function_declarations=decls)]


_REFUSALS = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION", "MODEL_ARMOR"}


def _stop_reason(finish: Any, has_calls: bool) -> str:
    """Gemini finish_reason -> the loop's stop_reason vocabulary."""
    name = getattr(finish, "name", None) or str(finish or "")
    if has_calls:
        return "tool_use"
    if name == "MAX_TOKENS":
        return "max_tokens"
    if name in _REFUSALS:
        return "refusal"
    if name in ("", "STOP", "FINISH_REASON_UNSPECIFIED"):
        return "end_turn"
    return name.lower()  # e.g. malformed_function_call: loop treats it as a final turn


class GeminiLLM:
    def __init__(self, retries: bool = True) -> None:
        """retries=False: no HTTP retries, so the first 429 raises (evals and live checks on the free tier)."""
        from google import genai  # imported lazily so tests run without the package configured
        from google.genai import types

        key = os.getenv("GEMINI_API_KEY")
        if not key:
            raise RuntimeError("GEMINI_API_KEY is not set (put it in .env, or use USE_FAKE_LLM=1)")
        # Flash returns 503 "high demand" at peaks: retry with backoff instead of failing the run.
        retry = types.HttpRetryOptions(attempts=4, initial_delay=1.0, max_delay=8.0,
                                       http_status_codes=[429, 500, 502, 503, 504])
        self.client = genai.Client(api_key=key, http_options=types.HttpOptions(
            retry_options=retry if retries else types.HttpRetryOptions(attempts=1), timeout=60_000))

    def chat(self, system: str, messages: list[dict], tools: list[dict]) -> LLMTurn:
        from google.genai import types

        config = types.GenerateContentConfig(
            system_instruction=system,
            max_output_tokens=16000,
            tools=to_gemini_tools(tools),
            # Mode stays AUTO (the default): never force a call; steer with the prompt.
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            thinking_config=types.ThinkingConfig(thinking_level=CHAT_THINKING.upper()),
        )
        resp = self.client.models.generate_content(
            model=CHAT_MODEL, contents=to_gemini_contents(messages), config=config)

        cand = resp.candidates[0] if resp.candidates else None
        if cand is None:  # prompt itself was blocked
            return LLMTurn("refusal", [], "", [], *_usage(resp))
        parts = list(cand.content.parts or []) if cand.content else []
        tool_uses, text = [], ""
        for i, p in enumerate(parts):
            if p.function_call is not None:
                if not p.function_call.id:  # Gemini API may omit ids; the loop needs one per call
                    p.function_call.id = f"call_{len(messages)}_{i}"
                tool_uses.append({"id": p.function_call.id, "name": p.function_call.name,
                                  "input": dict(p.function_call.args or {})})
            elif p.text and not p.thought:
                text += p.text
        return LLMTurn(_stop_reason(cand.finish_reason, bool(tool_uses)), parts, text, tool_uses,
                       *_usage(resp))

    def extract(self, model: Type[T], system: str, text: str) -> T:
        from google.genai import types

        config = types.GenerateContentConfig(
            system_instruction=system,
            max_output_tokens=4000,
            response_mime_type="application/json",
            response_json_schema=gemini_schema(model.model_json_schema()),
            thinking_config=types.ThinkingConfig(thinking_level=EXTRACT_THINKING.upper()),
        )
        resp = self.client.models.generate_content(model=EXTRACT_MODEL, contents=text, config=config)
        cand = resp.candidates[0] if resp.candidates else None
        reason = getattr(cand.finish_reason, "name", None) if cand else "PROMPT_BLOCKED"
        if cand is None or reason in _REFUSALS or not resp.text:
            raise ValueError(f"extraction failed: finish_reason={reason}")
        # Pydantic does the strict parse: Decimal from string, enums, dates, Optional -> None.
        return model.model_validate_json(resp.text)


def _usage(resp: Any) -> tuple[int, int]:
    u = getattr(resp, "usage_metadata", None)
    if u is None:
        return 0, 0
    out = (u.candidates_token_count or 0) + (u.thoughts_token_count or 0)
    return u.prompt_token_count or 0, out


# Old name kept so api/deps.py, agent/evals and scripts need no change.
ClaudeLLM = GeminiLLM


class FakeLLM:
    """Scripted LLM for tests and the offline demo.

    script: list of turns; each turn is {"text": str} or {"tool": name, "input": {...}}
    (a list of tool dicts in one turn = parallel tool calls).
    extractions: {ModelName: [instances to return in order]}
    """

    def __init__(self, script: list, extractions: dict[str, list] | None = None):
        self.script = list(script)
        self.extractions = {k: list(v) for k, v in (extractions or {}).items()}
        self.calls: list[dict] = []

    def chat(self, system, messages, tools):
        self.calls.append({"messages": messages, "tools": [t["name"] for t in tools]})
        if not self.script:
            return LLMTurn("end_turn", [{"type": "text", "text": "done"}], "done")
        turn = self.script.pop(0)
        turns = turn if isinstance(turn, list) else [turn]
        if "text" in turns[0]:
            return LLMTurn("end_turn", [{"type": "text", "text": turns[0]["text"]}], turns[0]["text"])
        content, uses = [], []
        for i, t in enumerate(turns):
            tid = f"toolu_fake_{len(self.calls)}_{i}"
            content.append({"type": "tool_use", "id": tid, "name": t["tool"], "input": t["input"]})
            uses.append({"id": tid, "name": t["tool"], "input": t["input"]})
        return LLMTurn("tool_use", content, "", uses)

    def extract(self, model, system, text):
        return self.extractions[model.__name__].pop(0)

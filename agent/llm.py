"""Thin wrapper around the Claude API. OWNER: Pallavi.

Two calls only:
  chat(...)    -> one turn of the agent loop (tool use)
  extract(...) -> strict structured extraction into a Pydantic model (QuoteDraft, EnquiryDraft)

FakeLLM lets every test and the offline demo run with no API key.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Protocol, Type, TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)

AGENT_MODEL = os.getenv("AGENT_MODEL", "claude-opus-5-5")
EXTRACT_MODEL = os.getenv("EXTRACT_MODEL", "claude-opus-5-5")
AGENT_EFFORT = os.getenv("AGENT_EFFORT", "medium")
EXTRACT_EFFORT = os.getenv("EXTRACT_EFFORT", "low")


@dataclass
class LLMTurn:
    stop_reason: str  # "end_turn" | "tool_use" | "max_tokens" | "refusal" | ...
    content: list[Any]  # SDK content blocks, appended back to messages unchanged
    text: str = ""
    tool_uses: list[dict] = field(default_factory=list)  # [{"id","name","input"}]
    input_tokens: int = 0
    output_tokens: int = 0


class LLM(Protocol):
    def chat(self, system: str, messages: list[dict], tools: list[dict]) -> LLMTurn: ...
    def extract(self, model: Type[T], system: str, text: str) -> T: ...


class ClaudeLLM:
    def __init__(self) -> None:
        import anthropic  # imported lazily so tests run without the package configured
        # Auth: `ant auth login` on your machine, or ANTHROPIC_API_KEY in .env
        self.client = anthropic.Anthropic()

    def chat(self, system: str, messages: list[dict], tools: list[dict]) -> LLMTurn:
        resp = self.client.messages.create(
            model=AGENT_MODEL,
            max_tokens=16000,
            system=system,
            messages=messages,
            tools=tools,  # tool_choice stays "auto": forced tool_choice is a 400 on current models
            output_config={"effort": AGENT_EFFORT},
        )
        tool_uses = [{"id": b.id, "name": b.name, "input": b.input}
                     for b in resp.content if b.type == "tool_use"]
        text = "".join(b.text for b in resp.content if b.type == "text")
        return LLMTurn(resp.stop_reason, resp.content, text, tool_uses,
                       resp.usage.input_tokens, resp.usage.output_tokens)

    def extract(self, model: Type[T], system: str, text: str) -> T:
        resp = self.client.messages.parse(
            model=EXTRACT_MODEL,
            max_tokens=4000,
            system=system,
            messages=[{"role": "user", "content": text}],
            output_format=model,
            output_config={"effort": EXTRACT_EFFORT},
        )
        if resp.stop_reason == "refusal" or resp.parsed_output is None:
            raise ValueError(f"extraction failed: stop_reason={resp.stop_reason}")
        return resp.parsed_output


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

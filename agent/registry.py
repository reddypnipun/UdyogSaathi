"""Tool registry: one place that knows every tool the agent can call. OWNER: Pallavi.

Every tool is a ToolSpec. The registry:
  - turns specs into Claude tool definitions (strict JSON schema from the Pydantic input model)
  - validates the LLM's input against that model (guardrail G2)
  - runs the handler and always returns a ToolResult (never raises into the loop)
Tool owners add tools by calling registry.register(...) in their module's register(reg).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Literal, Optional, Type

from pydantic import BaseModel, ValidationError

from shared.models import ToolResult

SideEffect = Literal["none", "internal", "owner_message", "external"]


@dataclass
class ToolContext:
    run_id: str
    event: "object"  # shared.models.AgentEvent
    store: "object"  # agent.store.AgentStore
    llm: "object"  # agent.llm.LLM
    settings: "object"  # shared.models.Settings
    seen_numbers: set  # every number that appeared in tool results this run (for G6)


@dataclass
class ToolSpec:
    name: str
    description: str  # written FOR the model: when to use it, what it returns, what it never does
    input_model: Type[BaseModel]
    handler: Callable[[BaseModel, ToolContext], ToolResult]
    side_effect: SideEffect = "none"
    needs_approval: bool = False  # True => handler must create an ApprovalRequest, never send
    owner: str = ""  # who maintains it, for the trace viewer


def _strict_schema(model: Type[BaseModel]) -> dict:
    schema = model.model_json_schema()
    schema["additionalProperties"] = False
    return schema


class ToolRegistry:
    def __init__(self) -> None:
        self.specs: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        assert spec.name not in self.specs, f"duplicate tool {spec.name}"
        self.specs[spec.name] = spec

    def claude_tools(self, names: list[str]) -> list[dict]:
        return [{"name": s.name, "description": s.description, "input_schema": _strict_schema(s.input_model)}
                for n in names if (s := self.specs.get(n))]

    def run(self, name: str, raw_input: dict, ctx: ToolContext,
            prepare: Optional[Callable[[str, BaseModel, ToolContext], BaseModel | ToolResult]] = None) -> ToolResult:
        """prepare: an optional per-run step (G14 in agent/loop.py) that sees the VALIDATED input, after G2, inside the
        same exception boundary as the handler. It returns the input to run with, or a ToolResult that refuses."""
        spec = self.specs.get(name)
        if spec is None:
            return ToolResult(ok=False, error=f"unknown tool {name}")
        try:
            args = spec.input_model.model_validate(raw_input)
        except ValidationError as e:  # G2: bad input never reaches a handler
            return ToolResult(ok=False, error=f"invalid input: {e.errors()[:3]}")
        try:
            if prepare is not None:
                prepared = prepare(name, args, ctx)
                if isinstance(prepared, ToolResult):
                    return prepared
                args = prepared
            return spec.handler(args, ctx)
        except NotImplementedError as e:
            return ToolResult(ok=False, error=f"tool not built yet ({e})")
        except Exception as e:  # noqa: BLE001 - a tool error is data for the model, not a crash
            return ToolResult(ok=False, error=f"{type(e).__name__}: {e}")


def build_registry() -> ToolRegistry:
    from agent.tools import action_tools, book_tools, market_tools, math_tools, read_tools
    reg = ToolRegistry()
    for mod in (read_tools, book_tools, math_tools, market_tools, action_tools):
        mod.register(reg)
    return reg

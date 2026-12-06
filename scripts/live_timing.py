"""Where a live run spent its time, from the step timestamps. OWNER: Pallavi. Pure: no env, no network.

Each step's time is the gap since the previous step (the first one: since the run started), so:
- an `llm` step's time is the Gemini chat call that produced it,
- a `tool_result` step's time is the tool (extract_* includes a Gemini extract call, transcribe_voice the
  download and speech-to-text),
- `tool_call`, `final` and the others are bookkeeping (near 0).
"""
from __future__ import annotations

from datetime import datetime


def step_seconds(started_at: datetime, steps) -> list[float]:
    """Seconds spent before each step, in step order."""
    out, prev = [], started_at
    for st in steps:
        out.append(max((st.at - prev).total_seconds(), 0.0))
        prev = st.at
    return out


def slowest(started_at: datetime, steps):
    """(step, seconds) of the slowest step, or None if there are no steps."""
    secs = step_seconds(started_at, steps)
    if not secs:
        return None
    i = max(range(len(secs)), key=secs.__getitem__)
    return steps[i], secs[i]


def label(step) -> str:
    """What the time of this step was spent on."""
    t = step.type.value
    if t == "llm":
        return "Gemini chat turn"
    if t == "tool_result":
        return f"tool {step.name}"
    return f"{t} {step.name or ''}".strip()

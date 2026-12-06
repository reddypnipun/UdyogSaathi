"""scripts/live_timing: seconds per step and the slowest step of a live run. Offline. OWNER: Pallavi."""
from datetime import datetime, timedelta

from scripts.live_timing import label, slowest, step_seconds
from shared.models import AgentStep, StepType

T0 = datetime(2026, 12, 8, 10, 0)


def st(idx, t, secs, name=None):
    return AgentStep(run_id="run_1", idx=idx, type=t, name=name, summary="", at=T0 + timedelta(seconds=secs))


def test_step_seconds_and_slowest():
    steps = [st(0, StepType.llm, 2.0), st(1, StepType.tool_call, 2.0, "extract_enquiry"),
             st(2, StepType.tool_result, 9.5, "extract_enquiry"), st(3, StepType.llm, 11.0),
             st(4, StepType.final, 11.0)]
    assert step_seconds(T0, steps) == [2.0, 0.0, 7.5, 1.5, 0.0]
    step, secs = slowest(T0, steps)
    assert step.idx == 2 and secs == 7.5 and label(step) == "tool extract_enquiry"
    assert label(steps[0]) == "Gemini chat turn"


def test_no_steps_and_clock_going_backwards():
    assert slowest(T0, []) is None
    assert step_seconds(T0, [st(0, StepType.llm, -1.0)]) == [0.0]

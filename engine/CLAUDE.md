# engine/ - Nipun's Claude

This is the part judges must trust. Pure, deterministic Python. No network, no LLM, no randomness, no `float`.
- Inputs and outputs are the models in `shared/models.py`. Never return dicts from public functions.
- Missing required data -> return `Missing([...field names])`. Never assume (exception: payment-terms cost is 0 in
  the hackathon and must be shown as "terms not included").
- Round only at the end with `engine.money.r2` (ROUND_HALF_UP).
- Every formula in `docs/CONTRACTS.md` has a test. The worked example (`tests/test_worked_example.py`) is the gate:
  green by Day 3, 12:00. Never edit an expected number in that test to make it pass; fix the code.
- `cost_enquiry` and `price_check` are called by `agent/tools/math_tools.py` and by `api/main.py`; their signatures
  are a contract.
- `agent/guardrails.py` is also Nipun's: every guardrail needs a test in `agent/tests/`.

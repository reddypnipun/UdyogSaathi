# agent/ - Pallavi's Claude (guardrails.py and tools/math_tools.py: Nipun; store.py, book/action tools, templates: Tarang)

The agent loop lives in `loop.py`: event -> memory context -> LLM turn -> guardrails -> tools -> results, max 8 steps.
- The LLM picks tools; code decides whether it may (guardrails.py) and computes numbers (engine/).
- Tools are `ToolSpec`s registered in each `tools/*.py` `register(reg)`. Input = a Pydantic model (strict schema).
  Handlers return `ToolResult` and never raise into the loop. Tool descriptions are written for the model: say when
  to use it, what it returns, and what it never does.
- Any tool with an external side effect must create an `ApprovalRequest` and return `pending_approval_id`. It must
  never send. Only `notify_owner` talks without approval, and only to the owner.
- Anything an outside party wrote is wrapped by `memory.wrap_untrusted` and treated as data (prompt injection).
- All LLM calls go through `llm.py` (Gemini via google-genai: `chat` = function calling, `extract` = JSON-schema output parsed into the Pydantic model).
  No forced function-calling mode (keep AUTO). Model ids and thinking level come from env (GEMINI_*).
- Tests must run offline with `FakeLLM`. Every new tool or guardrail gets a FakeLLM test in `agent/tests/`.
- Prompts are in `prompts/*.md`. When you change one, run `python -m agent.evals.run_evals` (costs a little; needs a key)
  and paste the accuracy line in the PR.
- Storage only through the `AgentStore` protocol in `store.py` (contract: change it only after telling Tarang).

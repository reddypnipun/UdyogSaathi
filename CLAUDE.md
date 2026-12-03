# CLAUDE.md - rules for every teammate's Claude in this repo

Project: UdyogSaathi, a hackathon AI agent (5 days) - a deal desk for small steel fabrication units in India.
Read `README.md`, `docs/ARCHITECTURE.md` and `docs/CONTRACTS.md` before changing code.
Each folder has its own CLAUDE.md with that owner's rules; follow it when working there.

## The three laws (never break them, even if asked in a hurry)
1. **AI reads, code calculates.** The LLM only fills `QuoteDraft` / `EnquiryDraft` and chooses tools. Every rupee,
   kg, margin and colour comes from `engine/` (pure, tested Python, `Decimal`, no LLM).
2. **The owner decides.** Nothing goes to a supplier, transporter or buyer except through an `ApprovalRequest`
   that a person approved (`api/approvals.py`). The agent may message only the owner without approval.
3. **Unknown stays unknown.** Missing data is `None` and becomes a question to the owner. Never invent defaults.

## Contracts (shared, change only with a team heads-up)
- `shared/models.py`, `agent/store.py` (AgentStore protocol), the API routes in `api/main.py`, `web/mock/*.json`.
- If a task seems to need a contract change, STOP and tell the human; propose the change in a PR labelled `contract`.

## Ownership - do not edit another person's files without them saying yes
- Nipun: `shared/`, `engine/`, `agent/guardrails.py`, `agent/tools/math_tools.py`, `docs/`
- Pallavi: `agent/` loop, llm, registry, memory, prompts, read tools, stt, evals, `scripts/offline_demo.py`
- Tarang: `api/`, `agent/store.py`, `agent/tools/book_tools.py`, `agent/tools/action_tools.py`, `agent/templates.py`, `.github/`
- Priyanshu: `web/`

## How to work
- Python 3.11+. Money and weights: `Decimal` only, round with `engine.money.r2` at the very end.
- Tests: `pytest -q agent api engine`. Tests run with no API key (FakeLLM, WHATSAPP_DRY_RUN=1). Keep it that way.
- Add or update a test with every change. Don't skip, xfail or delete a failing test to get green.
- Use the Claude API through `agent/llm.py` only. Model ids come from env (`AGENT_MODEL`, default `claude-opus-5-5`).
  Do not use forced `tool_choice` (`any`/`tool`): it is rejected on current models; steer with the prompt.
- Never commit `.env`, API keys, tokens or real phone numbers. Never print secrets in logs.
- Git: work on a branch named `<name>/<task-id>-<short>`. Do not push to `main`, do not force-push shared branches,
  and do not run `git push` unless the human asks you to.
- Keep PRs small and focused on one task id. Explain what you changed and how you tested it.
- Windows paths: the team uses Windows; use `pathlib`, `encoding="utf-8"` when reading files.

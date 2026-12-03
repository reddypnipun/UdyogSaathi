# Nipun: progress

Plan: `docs/plan/Nipun.md`. Last updated: Day 1, by Claude (Day 1 session 2).
Status words: DONE (verified), PARTIAL, BLOCKED (needs a person, data or an account), TODO.

## Done
- **Setup (plan section 2, steps 1-2) DONE.** `.env` created from `.env.example` (gitignored, left with defaults:
  no keys, `USE_FAKE_LLM=0`, `WHATSAPP_DRY_RUN=1`). Verified with Python 3.13 + requirements: `pytest -q agent api`
  -> 11 passed; `python -m scripts.offline_demo` runs (supplier rate staged, G1 block, owner told).
  NOTE: the Windows `.venv` is NOT created yet. Claude's shell on this machine is a Linux VM with no PyPI access,
  so it cannot build a Windows venv. Nipun runs: `python -m venv .venv`, `.venv\Scripts\activate`,
  `pip install -r requirements.txt` once.
- **N1.2 local part DONE:** `docs/setup/ci.yml` copied to `.github/workflows/ci.yml` (identical; checked with cmp).
  Nothing pushed; nothing on GitHub touched.
- **Contracts drafted** in `shared/models.py` and `docs/CONTRACTS.md` (incl. agent models: AgentEvent, AgentRun,
  AgentStep, ApprovalRequest, MemoryNote, ToolResult). Verified: all modules import them; `pytest -q agent api` green.
- **Guardrails G1-G12** written in `agent/guardrails.py` with 7 tests in `agent/tests/test_loop_guardrails.py`.
- **N1.4 Normaliser DONE** (`engine/normalise.py`): units kg/tonne/quintal/piece, GST included/excluded/unknown,
  ex-works/delivered, validity default (+7 days material, +30 freight), transporter quotes -> FreightRate,
  Missing for anything not said. Verified again this session: 18 tests in `engine/tests/test_normalise.py` pass.
  Decisions: GST "included" without a % -> Missing(["gst_pct"]) (we never assume 18%); is_firm = written AND
  explicit validity; confirmed_by_owner always False.
- **N1.3 prep DONE: contract guard test** `engine/tests/test_contracts.py` (9 tests, all pass). Checks: every model
  named in CONTRACTS.md section 1 exists in `shared/models.py` and vice versa; no float money fields; the seed JSON
  validates against Party/Rate/FreightRate/Recipe/Settings/Delivery and loads into InMemoryStore; engine public API
  signatures (`normalise`, `cost_enquiry`, `price_check`, `is_price_allowed`) match CONTRACTS.md section 2.
  Result: docs, models, seed and engine API are consistent today, so they are ready to freeze as-is.
  If a teammate's field request is approved, this test tells you which doc line to update.
- Seed data in `engine/seed/steel_brackets.json` (5 suppliers, 3 transporters, 1 buyer, recipe, history, deliveries).

## In progress
- Nothing. Day 1 work that needs no teammate is finished; everything left is BLOCKED below.

## Blocked (needs a person, data or an account)
- **N1.1 Kickoff** - needs the whole team.
- **N1.2 rest** - push to `main`, add teammates, branch protection, Projects board: needs Nipun on GitHub
  (Claude was told never to touch GitHub). Local git repo exists on `main` with NO commits yet: Nipun makes the
  first commit and pushes.
- **N1.3 Contract freeze** - needs teammates' field requests. Until then, treat the current models as frozen.
- **N1.5 Day 1 gate** - WhatsApp run at `/runs` (Tarang) and dashboard shell (Priyanshu).
- Adding Pallavi's 5 real QuoteDrafts as extra normaliser tests - needs her live Claude run (P1.2).

## Known gaps (decide later)
- Supplier `loading_charge` is ignored (unit ambiguous). Transporter extras not said are taken as 0.

## Next step (for me or my Claude)
1. Nipun (human): create the Windows `.venv`, make the first local commit, push, branch protection, board (N1.2).
2. Collect teammates' contract requests, decide them with the N1.3 prompt in the plan, run
   `pytest -q agent api engine/tests/test_contracts.py`, post "contracts frozen".
3. When Pallavi sends her 5 real QuoteDrafts: add them as tests in `engine/tests/test_normalise.py`.
4. Day 2: N2.1 edge cases, N2.2 `engine/freight.py`, N2.3 `engine/landed.py` (prompts in the plan). The two
   failing tests in `engine/tests/test_worked_example.py` turn green with those.

## How to check it works
- `pytest -q agent api` (11 pass)
- `pytest -q engine/tests/test_normalise.py` (18 pass)
- `pytest -q engine/tests/test_contracts.py` (9 pass)
- Full run this session: `pytest -q agent api engine` -> 43 passed, 2 failed (the 2 expected Day 2 tests below).
- `pytest -q engine` -> only `test_transporters_rank_a_first` and `test_delivered_supplier_beats_cheaper_ex_works`
  fail (expected until Day 2).

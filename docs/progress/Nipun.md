# Nipun: progress

Plan: `docs/plan/Nipun.md`. Last updated: Day 1, by Claude (Day 1 session 3, on Nipun's Windows PC).
Status words: DONE (verified), PARTIAL, BLOCKED (needs a person, data or an account), TODO.

## Done
- **Setup (plan section 2, steps 1-2) DONE.** `.env` created from `.env.example` (gitignored, left with defaults:
  no keys, `USE_FAKE_LLM=0`, `WHATSAPP_DRY_RUN=1`). Verified with Python 3.13 + requirements: `pytest -q agent api`
  -> 11 passed; `python -m scripts.offline_demo` runs (supplier rate staged, G1 block, owner told).
  Windows `.venv` created (Python 3.13) and requirements installed on Nipun's PC (session 3).
- **N1.2 mostly DONE (session 3, Nipun approved each GitHub step):** first commit `fbc54c4` pushed to `main` on
  github.com/reddypnipun/UdyogSaathi (no `.env`/`.venv`); CI ran green. Remote URL carries the `reddypnipun@` username
  so this repo uses that login only. Branch protection on `main`: PR required, 1 approval, `agent-and-api` check
  required (admins can bypass). `gh` CLI installed and logged in as reddypnipun. Board created:
  https://github.com/users/reddypnipun/projects/1 (To do, Doing, Review, Done; 68 cards, one per task id).
- **N2.2 Freight DONE (early):** `engine/freight.py` all_in_trip, per_kg (actual load; zero, negative or over-capacity
  load raises ValueError), rank_transporters (optional `reliability` dict as tie-break, unknown last).
  9 tests in `engine/tests/test_freight.py`.
- **N2.3 Landed cost DONE (early):** `engine/landed.py` landed_per_kg (ex-works freight from the rate or the argument,
  loading, "terms not included" = 0, GST only if not claimable; Missing for unknown freight or GST %),
  rank_suppliers (leaves out rates that come back Missing). 11 tests in `engine/tests/test_landed.py`.
  Both worked-example tests now pass, so the CI `engine` job is green.
- **N1.1 prep DONE:** agenda and checklist in `docs/KICKOFF.md`.
- **N1.3 freeze prep DONE:** `docs/contracts/CHANGELOG.md` (freeze steps, request log, the `contracts-v1` tag commands)
  and `docs/contracts/REQUEST_TEMPLATE.md`.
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
- **N1.1 Kickoff** - the meeting needs the whole team; run it from `docs/KICKOFF.md`.
- **N1.2 rest** - Teammates added: Tarang (Tarang-Nanwatkar) accepted; Pallavi (pallaviGitt053) and Priyanshu
  (priyanshu-1010101) invites pending. Each teammate clones and runs `pytest -q agent api`.
- **N1.3 Contract freeze** - needs teammates' field requests (template ready). Then merge the `contract` PR if any,
  tag `contracts-v1` (commands in `docs/contracts/CHANGELOG.md`) and post "contracts frozen".
- **N1.5 Day 1 gate** - WhatsApp run at `/runs` (Tarang) and dashboard shell (Priyanshu).
- Adding Pallavi's 5 real QuoteDrafts as extra normaliser tests - needs her live Claude run (P1.2).

## Known gaps (decide later)
- Supplier `loading_charge` is ignored (unit ambiguous). Transporter extras not said are taken as 0.

## Next step (for me or my Claude)
1. Pallavi and Priyanshu accept their repo invites; a teammate reviews PR #1.
2. Collect teammates' contract requests, decide them with the N1.3 prompt in the plan, run
   `pytest -q agent api engine/tests/test_contracts.py`, post "contracts frozen".
3. When Pallavi sends her 5 real QuoteDrafts: add them as tests in `engine/tests/test_normalise.py`.
4. Day 2: N2.1 normaliser edge cases and N2.4 guardrail tests (N2.2 and N2.3 are already done).

## How to check it works
- `pytest -q agent api` (11 pass)
- `pytest -q engine/tests/test_normalise.py` (18 pass)
- `pytest -q engine/tests/test_contracts.py` (9 pass)
- Full run (session 3 on Windows): `pytest -q agent api engine` -> 65 passed, 0 failed.

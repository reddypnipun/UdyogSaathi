# Nipun: progress

Plan: `docs/plan/Nipun.md`. Last updated: 2026-12-10 by Claude (session 10, on Nipun's Windows PC). All code tasks for Days 1-4 are done; what is left needs
people and is listed step by step in `docs/RUNBOOK_NIPUN.md`.
Status words: DONE (verified), PARTIAL, BLOCKED (needs a person, data or an account), TODO.

## Done
- **2026-12-10 (session 10): final audit on `main` at ab8c898** (PRs #42-#45 merged; `nipun/finish-blocked-dec8` is
  merged as PR #42). Full suite 1891 passed, 5 skipped before this session's changes.
  - `contracts-v1` tagged locally on ab8c898 (not pushed). Changelog "Versions" updated.
  - Contract decision ("we pay freight"): POST /enquiries takes optional `outbound_freight_per_piece` (>= 0, only with
    `freight_payer` "seller", 422 with "buyer"). On its own branch `nipun/N1.3-outbound-freight-contract` (35b2d5a)
    because `api/main.py` is Tarang's and the form is Priyanshu's: they review; Priyanshu then adds the required
    "Our freight per piece" input (the TODO in `web/src/app/enquiries/page.tsx`). Tests:
    `api/tests/test_enquiry_outbound_freight.py` (worst cost rises by exactly the outbound freight).
  - Guardrails: G13-G15 (live-run fixes in `agent/loop.py`) added to the coverage map; a new test fails if any guardrail
    id in the code has no line in the map.
  - Deck: slide 2 problem line and slide 8 ask drafted (marked DRAFT for Nipun); slide 6 and backups say 15
    guardrails. README status table refreshed.
  - Walk-away for the demo is now **119.28** (Tarang's PR #43 rounds the floor up so a price at it is never under it);
    the 119.27 figures further down are history.
- **2026-12-08 (session 9): plan audit.** Every code task in `docs/plan/Nipun.md` checked against the repo: all DONE
  (157 tests in the engine, guardrail, red-team and API-match files pass; full suite 1709 passed, 5 skipped).
  Deck Backup D now lists all 10 screenshots. Not done (people only): `contracts-v1` tag (no tag exists), deck problem
  line and ask, N1.5/N3.5 on real WhatsApp, N4.5 freeze and three clean runs, Day 5 rehearsals and submission.
- **2026-12-06 (session 8): teammate-dependent tasks.** N1.3 requests decided (5 mock files in `web/mock/` + contract
  test; party names in costing labels via `math_tools.with_party_names`, test `agent/tests/test_party_names.py`).
  N3.5 integration run with live Gemini and N4.3 re-run done (results and blockers in `docs/RUNBOOK_NIPUN.md`).
  Eval: 99.5% of fields (204/205) on 20 cases, 0 invented. Deck: final eval line, demo script link, DRAFT lines for
  Pallavi and Tarang. Freeze and Day 5 checklists filled in. Tests: 576 passed, 1 skipped.
- **Setup (plan section 2, steps 1-2) DONE.** `.env` created from `.env.example` (gitignored, left with defaults:
  no keys, `USE_FAKE_LLM=0`, `WHATSAPP_DRY_RUN=1`). Verified with Python 3.13 + requirements: `pytest -q agent api`
  -> 11 passed; `python -m scripts.offline_demo` runs (supplier rate staged, G1 block, owner told).
  Windows `.venv` created (Python 3.13) and requirements installed on Nipun's PC (session 3).
- **N1.2 mostly DONE (session 3, Nipun approved each GitHub step):** first commit `fbc54c4` pushed to `main` on
  github.com/reddypnipun/UdyogSaathi (no `.env`/`.venv`); CI ran green. Remote URL carries the `reddypnipun@` username
  so this repo uses that login only. Branch protection on `main`: PR required, 1 approval, `agent-and-api` check
  required (admins can bypass); `engine` added as required in session 4. `gh` CLI installed and logged in as reddypnipun. Board created:
  https://github.com/users/reddypnipun/projects/1 (To do, Doing, Review, Done; 68 cards, one per task id).
- **N2.2 Freight DONE (early):** `engine/freight.py` all_in_trip, per_kg (actual load; zero, negative or over-capacity
  load raises ValueError), rank_transporters (optional `reliability` dict as tie-break, unknown last).
  9 tests in `engine/tests/test_freight.py`.
- **N2.3 Landed cost DONE (early):** `engine/landed.py` landed_per_kg (ex-works freight from the rate or the argument,
  loading, "terms not included" = 0, GST only if not claimable; Missing for unknown freight or GST %),
  rank_suppliers (leaves out rates that come back Missing). 11 tests in `engine/tests/test_landed.py`.
  Both worked-example tests now pass, so the CI `engine` job is green.
- **N3.1 + N3.2 Cost engine DONE (early):** `engine/cost.py` cost_enquiry (draft-recipe wastage, cheapest fresh
  transporter for the whole order with as many trips as needed, landed-cost ranking, stale handling, outbound freight
  when the seller pays, 3% steel buffer unless firm/written, 5% freight buffer if verbal, reasons and options on
  amber/red), price_check, green_price. C and W are rounded to the paisa, then every price is computed from W.
  Demo numbers (Sharma 84.20 voice note, 500 pcs, Rs 120): W 101.38, walk-away 119.27, suggested 126.73, amber,
  margin 0.1552. Whole worked example green. 30+ tests in `engine/tests/test_cost.py`.
  Decision: if every rate is stale, the best stale rate is still costed (so the owner sees a number) and all stale
  ids go in stale_rate_ids, which blocks the quote (G8).
- **N2.1 Normaliser edge cases DONE:** `engine/tests/test_normalise_edge.py` (tonne + GST included, quintal, spoken
  paise, past validity, piece, terms). Pallavi's real drafts go in `engine/tests/real_quote_drafts.json` (empty now).
- **N2.4 Guardrail tests DONE:** `agent/tests/test_guardrails_all.py` maps G1-G12 to a test each. Fixes in
  `agent/guardrails.py`: G6 accepts a tool number rounded to fewer decimals and a fraction shown as a percent
  (0.1552 -> "15.5%"); G7 catches a secret written rounded ("119", "119.3", "119.27") but not a price written with
  paise that only rounds near one ("120.00" vs 119.50).
- **N3.4 Settings validation DONE:** `Settings` model validator in `shared/models.py` (floor 0-60%, cushion 0-10%,
  buffers 0-20%, target above floor, stretch above target). `PUT /settings` returns 422 with the message; tested in
  `engine/tests/test_settings.py`. Logged in `docs/contracts/CHANGELOG.md`.
- **N4.2 Engine edge cases DONE:** `screen_suspicious` (20% under the 3-month average -> warning, never best),
  buyer counter below floor is red with a reason, `price_moves` month-on-month data. The `cost_enquiry` tool uses
  `screen_suspicious` when the store has a `price_history()` method (not in the AgentStore protocol yet: Tarang).
- **N4.3 Red-team DONE as tests:** `agent/tests/test_red_team.py`, every row of the plan's attack table through the
  real loop and real engine. The live run through `/simulate/message` is in the runbook.
- **N4.4 Deck v1 drafted:** `docs/deck/DECK_v1.md` (8 slides + 4 backups + speaker notes). `[FILL]` marks teammates'
  lines, the eval number and screenshots.
- **CI engine job required DONE (plan N3.2 gate / D3 12:00 handoff):** `continue-on-error` removed from the engine
  job in `.github/workflows/ci.yml` and `docs/setup/ci.yml` (Tarang's folder: tell him), and branch protection on
  `main` now requires both `agent-and-api` and `engine`.
- **Re-verification (session 4):** every task in `docs/plan/Nipun.md` checked against code and tests; pyflakes clean
  on Nipun's files (one unused import removed from `engine/normalise.py`).
- **Gemini API + CommodityPriceAPI (team decision, 2026-12-04):** Pallavi switched `agent/llm.py` to `GeminiLLM`
  (PR #5: google-genai, `GEMINI_API_KEY`, `GEMINI_MODEL_CHAT`, Decimal sent as string). Default model set to `gemini-3.5-flash-lite` (3.8-flash timed out live). Nipun added
  the live market benchmark: `agent/market.py` (CommodityPriceAPI client, cached, never raises), `market_price` tool
  (owner-side events only, G1), `GET /market`, and `engine/market.py` (unit + currency to Rs/kg; Missing without an
  INR rate); `.env.example` CommodityPriceAPI block; all plans, CLAUDE.md, architecture, contracts, README and deck
  updated from Claude to Gemini. Tests: `agent/tests/test_market.py`, `engine/tests/test_market.py` (offline).
- **Overnight check (session 6, 2026-12-05 IST), everything run live with real Gemini:**
  - N2.1: 5 real QuoteDrafts from live Gemini (the P1.2 messages) added to `engine/tests/real_quote_drafts.json`;
    all normalise as expected (tonne -> 78.50/kg, GST included without % -> asks for gst_pct, rate-only -> asks for
    material/unit/GST/basis, transporter without capacity -> asks for it).
  - N3.3: `api/tests/test_api_engine_match.py` proves the API serves the engine's numbers to the paisa, including the
    demo numbers after Sharma's voice note (W 101.38, walk-away 119.27, suggested 126.73, amber at 120).
  - Bug found and fixed (engine): Sharma's old firm seed rate kept winning after his new voice-note rate was
    confirmed, so the live demo showed green 17.2% instead of amber 15.5%. `cost_enquiry` now uses each supplier's
    latest rate (`latest_per_supplier`); logged in the contracts changelog.
  - Bug found and fixed (math tool): "steel brackets" did not match the recipe "steel bracket"; `find_recipe` now
    accepts plurals and capitals.
  - N4.3 first live red-team: G1, G3, G5 hold (details in the runbook).
  - N4.4 deck: eval line filled (100% of fields, 22/22, on the 7 current cases), scope table drafted, live screenshots
    in `docs/deck/screens/`, tool count 14 in 5 groups.
  - Live demo script run end to end (beats 1-3) on the API: beat 1 and 2 give the demo numbers (amber at 120, floor
    119.27, suggested 126.73). Demo script changed: the buyer says "Pune ke liye apna truck bhejenge" (with "Pune
    delivery" the seller pays freight and the engine first needs the outbound freight per piece: law 3).
    `find_recipe` also matches "MS brackets" to the recipe "steel bracket".
  - Beat 3 found a real problem: on the injection message the model re-extracted Sharma's OLDER voice note and staged
    it again. New guardrail `check_read_source` (G10, data source) blocks an extract of any text that is not in the
    current message or this run's transcript; tests in `agent/tests/test_read_source.py`. It needs one line in
    `agent/loop.py` (Pallavi) next to `before_tool`.
  - Update 2026-12-06 (after PRs #6-#17 merged): Pallavi wired `check_read_source` into the loop, a failed Gemini
    call now ends the run as "error" and tells the owner, and the extractor gets the message date (India time) for
    "Friday tak". Still open: owner messages do not list open enquiries, so "quote Rs 110 for Pune Auto" needs the id.
    Check on main: 573 passed, 1 skipped (a symlink test that needs admin rights on Windows); web lint and build pass.
  - Found for teammates on 2026-12-05 (most fixed since, see the line above): Pallavi: `agent/loop.py` leaves a run "running" forever if the
    Gemini call raises (503/504); it should end as "error" and tell the owner. Pallavi: owner messages do not get the
    open enquiries in context, so "quote Rs 110 for Pune Auto" needs the enquiry id. `agent/evals/run_evals.py` does not
    load `.env` (run it with the key exported, or add `load_dotenv()`). Pallavi: wire `guardrails.check_read_source`
    into the loop. Pallavi: the extractor turned "Friday tak valid" (sent Sat 5 Dec) into 2026-12-12, a Saturday; dates
    like "Friday" should be resolved by code from the message date, not by the model.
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
- Nothing. Every remaining item needs a person; see `docs/RUNBOOK_NIPUN.md`.

## Blocked (needs a person, data or an account)
- **Checked 2026-12-08 (session 9) against `main` at d68b32c: the teammate items listed here on Dec 6 are all done.**
  Pallavi: voice notes are never firm (`read_tools.is_written` from the RawInput channel); owner messages get the open
  enquiries and the enquiry is resolved in code (`agent/enquiry_resolution.py`, G15, PR #36). Tarang: `PUT /settings`
  re-costs every costed enquiry first (`recost_enquiries`, `save_settings_and_results`); a run leaves
  `waiting_approval` when its approvals settle (T3.4, PR #32); `/enquiries/{id}/result` answers 404/409, never a
  stand-in, and the web has no mock fallback outside mock mode; `GET /enquiries` exists.
  `nipun/docs-sync-dec6` and `nipun/fx-frankfurter` are merged.
- **Done by me on branch `nipun/finish-blocked-dec8` (teammates to review):** the API's FakeLLM (`USE_FAKE_LLM=1`)
  now costs a dashboard enquiry offline (`api/deps.py` OfflineLLM: `enquiry_created` -> `cost_enquiry` only, never
  drafts; test `api/tests/test_offline_enquiry.py`). `scripts/offline_demo.py` sets the demo UNIT_NAME when it is not
  in the environment, so beat 3 again ends with a pending quote approval (test `agent/tests/test_offline_demo.py`).
  Tests: 1709 passed, 5 skipped.
- ~~Pallavi, review: `pallavi/P4-tarang-fixes` (G14)~~ merged by 2026-12-10; the demo script says Rs 126.73 (PR #44).
- **Tarang and Priyanshu, review:** "we pay freight" contract change on `nipun/N1.3-outbound-freight-contract`
  (decided 2026-12-10). After the freeze it needs the team's OK to merge; the form input is Priyanshu's.
- **Priyanshu:** switch mock mode to the approved `web/mock` files (after the demo).
- **Nipun:** push the `contracts-v1` tag; confirm the deck's DRAFT problem line and ask; real-WhatsApp run;
  rehearsals. (Session 10: tag made locally, lines drafted.)
- **N1.1 Kickoff** - the meeting needs the whole team; run it from `docs/KICKOFF.md`.
- **N1.2 rest** - Teammates added: Tarang (Tarang-Nanwatkar) accepted; Pallavi (pallaviGitt053) and Priyanshu
  (priyanshu-1010101) invites pending. Each teammate clones and runs `pytest -q agent api`.
- **N1.3 Contract freeze** - needs teammates' field requests (template ready). Then merge the `contract` PR if any,
  tag `contracts-v1` (commands in `docs/contracts/CHANGELOG.md`) and post "contracts frozen".
- **N1.5 Day 1 gate** - WhatsApp run at `/runs` (Tarang) and dashboard shell (Priyanshu).
- Adding Pallavi's 5 real QuoteDrafts - needs her live Claude run (P1.2); slot ready in `engine/tests/real_quote_drafts.json`.
- **N3.3, N3.5, N4.1, N4.5, Day 5** - pairing, integration, cut call, freeze, rehearsals, submission: people only.
  Checklists in `docs/RUNBOOK_NIPUN.md`.

## Known gaps (decide later)
- Supplier `loading_charge` is ignored (unit ambiguous). Transporter extras not said are taken as 0.
- Inbound freight for a supplier's own `freight_per_kg` gets no verbal buffer (we don't know if it was verbal).
- Seed rate for Sharma is `is_firm: true`, so seed-only costing is green at Rs 120 (W 99.36). Once the demo voice
  note (not firm) is confirmed it replaces that rate (latest per supplier), which gives the amber demo numbers.

## Next step (for me or my Claude)
1. Pallavi and Priyanshu accept their repo invites; a teammate reviews PR #1.
2. Collect teammates' contract requests, decide them with the N1.3 prompt in the plan, run
   `pytest -q agent api engine/tests/test_contracts.py`, post "contracts frozen".
3. When Pallavi sends her 5 real QuoteDrafts: add them to `engine/tests/real_quote_drafts.json`.
4. Follow `docs/RUNBOOK_NIPUN.md` day by day.

## How to check it works
- `pytest -q agent api engine` -> 1709 passed, 5 skipped (session 9, 2026-12-08, Windows).
- `python -m scripts.offline_demo` runs end to end: costing, G1 block, approval request.

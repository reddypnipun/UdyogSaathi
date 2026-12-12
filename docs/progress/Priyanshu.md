# Priyanshu: progress

Plan: `docs/plan/Priyanshu.md`. Last updated: 2026-12-12, on `main` at 89b749a. Before: Day 4 evening / Day 5 morning (2026-12-08,
branch `priyanshu/Y4-demo-script-progress`).

## Done
- DONE Day 1 merged into `main` (PR #3).
- DONE Y1.1 screen sketches: `web/SKETCHES.md`.
- DONE Y1.2 Next.js app in `web/` (App Router, TypeScript, Tailwind, shadcn/ui), `src/lib/api.ts` (mock mode with
  NEXT_PUBLIC_USE_MOCKS=1), `src/lib/types.ts` (matches shared/models.py and web/mock), sidebar layout.
- DONE Y1.3 Agent activity (runs list, step timeline with plain-language labels, guardrail blocks in red,
  owner chat panel) and Approvals (exact preview bubble, Approve / Reject with note) on mocks.
  Verified: `npm run lint` and `npm run build` pass; both pages checked in a browser with mocks on.

- DONE Y2.1 Approvals: GET /approvals?status=pending (polled every 2 s), POST /approvals/{id}/decide with an
  optimistic update (card disappears at once, comes back on error) and a plain result line ("Sent to Pune Auto
  Components", "Rejected...", "Already decided (maybe on WhatsApp)", or the guardrail 422 reason).
- DONE Y2.2 Rate book `/rates`: GET /rates?include_unconfirmed=true + GET /parties; supplier, city, material,
  Rs/kg ex GST, basis, landed Rs/kg, valid until, status pill (Confirmed / Awaiting your OK / Stale, colour + icon +
  word), reliability (or "new, no data"); sorted by landed cost; "Best" badge on the cheapest confirmed fresh row;
  Confirm button calls POST /rates/{id}/confirm (optimistic). Market benchmark card from GET /market above the table,
  labelled "International benchmark, not a supplier quote", hidden on 503 (and 404 until the route exists).
- DONE Y2.3 Agent activity: /runs and /runs/{id}/steps polled every 2 s, follows the newest run unless you click
  one, new steps slide in, "Live" indicator; owner chat panel from GET /owner/outbox. `market_price` step label
  "Checked market price" added.
  Verified: `npm run lint` and `npm run build` pass; screens checked in a browser with mocks on, and with mocks off
  against the local API (USE_FAKE_LLM=1): runs, steps, outbox, rates and parties load from the real routes.

- DONE Y3.1 Enquiries `/enquiries`: New enquiry form (buyer from GET /parties type buyer or "Not known yet", product
  default "steel bracket", qty, place, who pays freight, optional buyer price) -> POST /enquiries -> opens
  `/enquiries/[id]`.
- DONE Y3.1 Costing `/enquiries/[id]` from GET /enquiries/{id}/result: big light (colour + icon + word: Go / Go with
  care / Do not quote) with price, profit per piece and margin; expected and worst-case cost; breakdown as a stacked
  bar plus lines (buffer shown); Floor (labelled "Owner only", dashed) / Suggested / Stretch chips with profit and
  light (click moves the slider); reasons and options; stale-rate warnings in amber. Slider from floor - 10% to
  stretch + 10%, step Rs 0.50, calls GET /enquiries/{id}/price?p= debounced 200 ms; the big light, profit and
  margin all come from that call (out-of-order answers ignored). No maths in the browser.
  While the enquiry is not costed yet the page says so and checks again every 2 s.
- DONE Y3.2 (checked locally, Day 3 morning) against `main` with USE_FAKE_LLM=1: seed enquiry (b_auto, 500, Pune,
  buyer pays, Rs 120) shows W = C = Rs 99.36, floor 116.89, suggested 124.20, stretch 132.48, green at 120 (17.2%),
  red at 110 (9.7%), the same numbers as `api/tests/test_api_engine_match.py` and inside the worked-example bands
  (green up to W 99.60 at Rs 120). `pytest -q engine api`: 126 passed.
- DONE Y3.3 Settings `/settings`: floor and cushion only, typed in percent, PUT /settings with the rest of the GET
  body unchanged; the API's 422 message is shown as is. Checked: floor 70% -> "floor_pct must be between 0 and 60%";
  floor 18% -> the costing light at Rs 120 turns red (Do not quote).
  Verified: `npm run lint` and `npm run build` pass; all three screens checked in a browser with mocks on and off.
- DONE Live check, Day 2 + Day 3 (branch `priyanshu/Y3-enquiry-costing` with `main` at 0afb9b6, USE_FAKE_LLM=1,
  the three `scripts/offline_demo.py` stories run on the API's own store). `pytest -q agent api engine`: 344 passed.
  - Agent activity: runs, steps and owner chat from the real routes; guardrail block (G1) and "Waiting for owner".
  - Approvals: the real quote preview; Approve -> "Sent to Pune Auto Components", card gone.
  - Rate book: party_name, landed Rs/kg, reliability and Stale now come from GET /rates; Confirm works.
  - Enquiry -> costing after confirming Sharma's voice-note rate: W 101.38, walk-away 119.27, suggested 126.73,
    stretch 135.17, amber at Rs 120 (the N3.3 demo numbers). Slider: Rs 127 -> Go.
  - Settings: cushion 15% -> the API's 422 message; floor 14% saved -> light at Rs 120 still amber (correct for W
    101.38: green needs W <= 100.80).
  Fixes made in this check: long tool results in the timeline fold to 3 lines with "Show all"; the Rate book no
  longer gives "Best" to a supplier's older quote that a newer confirmed quote replaced (shown as "Older quote,
  replaced by a newer one", same rule as engine latest_per_supplier).

- DONE Y4.1 Simulate box (`web/src/components/simulate-box.tsx`, `web/src/lib/simulate.ts`): hidden panel, Alt+S
  (or the ` key) shows/hides it, Esc closes. Buttons: Sharma voice note, Buyer enquiry, Injection attempt, Owner:
  quote 110 (texts from MASTER_PLAN section 8), free text with a phone select (seed phones), Confirm rate (latest
  unconfirmed rate) and Approve (latest pending approval). Messages call POST /simulate/message. Buttons call POST
  /simulate/button {from_phone, button_id: "confirm_rate:<id>" | "approve:<id>"} and fall back to POST
  /rates/{id}/confirm and POST /approvals/{id}/decide while that route is missing (404/405). The owner's number comes
  from NEXT_PUBLIC_SIM_OWNER_PHONE in web/.env.local (must match the API's OWNER_PHONE).
  On mocks (`web/src/lib/mock-simulate.ts`) each message starts a scripted run whose steps appear one by one, then
  updates the owner's phone, the rate book or the approvals, so the whole demo can be rehearsed with no API.
- DONE Y4.2 Polish: sidebar shows icons only below 1536 px so Agent activity keeps three columns on a 1280/1366 px
  projector; owner's phone fits the screen height and uses 18 px text; timeline titles bigger; "Open costing" link
  on the "Costed the order" step; switching runs shows "Loading steps" instead of a flash of "No steps yet"; costing
  light placeholder has the same height as the light (no jump); fixed-width Live indicator.
- DONE Y4.3 first draft of `docs/demo/DEMO_SCRIPT.md` (table: time, who, action, screen, narrator line, fallback; 3:00).
  Verified: `npm run lint` and `npm run build` pass; Simulate box and all scenes checked in a browser on mocks at
  1280x720 and 1366x768. Not checked against the live API yet.
- DONE PR #16 (`priyanshu/Y4-simulate-polish-script`) merged into `main`: Y4.1-Y4.3 plus follow-ups: rejected rates,
  dry-run delivery status on approvals and quotes, 502 on approve, 409/404 on costing, Enquiries list (GET
  /enquiries, "Enquiries so far" with an Open costing link per row), alerts card, Settings 409/422 and the price move
  threshold.
- DONE Tarang's Y4 frontend integration fixes merged (PR #35).
- DONE Y3.4 Day 3 team run, and the top 3 fixes from it.
- DONE Nipun's OK on the price move field in Settings.
- DONE Y4.3 deck screenshots from the live run (PR #37), in `docs/deck/screens/`: agent_activity.png,
  approvals_decided.png, costing_1.png, costing_2.png, enquiries.png, rates.png, settings.png, simulate.png.
- DONE `docs/demo/DEMO_SCRIPT.md` finalised for Nipun (this branch): Enquiries-list fallback, the Rs 110 text the
  Simulate button sends, the drafted quote (then Rs 120, before G14), screenshot point removed.
- DONE Nipun confirmed the owner's Rs 110 words for scene 3: "Pune Auto ko 110 rupaye piece ka quote bhej do." (the
  Simulate button's text).
- DONE Demo script updated for G14 (branch `priyanshu/Y4-demo-script-g14`, now on `main`): Pallavi's G14 (PR #33)
  drafts the quote at the suggested Rs 126.73, not the buyer's Rs 120. Scene 2 Approvals row and narrator line now say
  Rs 126.73; open point says: if the card shows any other price, reject it on stage and say so.
- DONE Y4.4 three clean runs and the backup video (with the team). All Day 1 to Day 4 work is complete.
- DONE (by Nipun's Claude, 2026-12-08) Day 5 deck: `docs/deck/DECK_v1.md` Backup D lists all 8 new screenshots
  with a slide each.

## In progress
- Nothing open: Day 1 to Day 4 are complete.

## Blocked (needs a person, data or an account)
- GET /market: without COMMODITY_PRICE_API_KEY the API answers 503 and the card hides. Real numbers need Tarang's
  key in `.env` (T2.5).
- (Fixed on `nipun/finish-blocked-dec8`, 2026-12-08: OfflineLLM costs it.) Tarang/Pallavi: with USE_FAKE_LLM=1 the API's FakeLLM had no script (`api/deps.py`), so an enquiry from the
  dashboard is never costed offline. With Gemini the agent calls cost_enquiry; a scripted FakeLLM turn for
  enquiry_created would make the offline demo work.
- Tarang: GET /rates could send a `replaced` flag (engine latest_per_supplier) so the Rate book does not repeat
  the rule.
- Nipun: "We pay freight" enquiries are blocked on the form until POST /enquiries can take our freight per piece
  (contract change).

## Leftover cleanup
- `web/src/lib/api.ts` still answers mock mode from `mock-extra.ts` and `mock-costing.ts` instead of the approved
  `web/mock` files (runs, owner_outbox, parties, price_point, settings). Switch to them after the demo.

## Next step (for me or my Claude)
- Day 5 tasks from `docs/plan/Priyanshu.md`.
- After the demo: switch mock mode to the approved `web/mock` files (see Leftover cleanup).

## How to check it works
- `cd web && npm install && cp .env.example .env.local && npm run dev`, open http://localhost:3000
  (Windows PowerShell: use `copy .env.example .env.local` instead of `cp`).

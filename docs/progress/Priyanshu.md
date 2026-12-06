# Priyanshu: progress

Plan: `docs/plan/Priyanshu.md`. Last updated: Day 4 (branch `priyanshu/Y4-simulate-polish-script`, from `priyanshu/Y3-enquiry-costing`). Before: Day 3 evening (Day 2 merged into `main`; Day 2 + Day 3 screens checked live against
`main` after Tarang's T2.4 live routes, PR #15).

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

## In progress
- Y4.4 three clean runs and the backup video (with the team).

## Blocked (needs a person, data or an account)
- No mock file exists for /runs, /owner/outbox, /parties. Temporary mocks are in `web/src/lib/mock-extra.ts`
  (shapes from shared/models.py). Nipun: OK to add them to web/mock as a `contract` PR?
- GET /market: route and card shapes match (`agent/tools/market_tools.py`). Without COMMODITY_PRICE_API_KEY the API
  answers 503 and the card hides, which is what I saw. Real numbers need Tarang's key in `.env` (T2.5).
- Temporary mocks in mock-extra.ts (no web/mock file yet): one unconfirmed rate (rate_9, Bharat Steel Udyog) so the Confirm
  button can be shown, and the /rates/{id}/confirm mock.
- Temporary Day 3 mocks in `web/src/lib/mock-costing.ts` (no web/mock file yet): POST /enquiries, GET
  /enquiries/{id}/price (a table generated once by engine.price_check on web/mock/enquiry_result.json, saved as
  `web/src/lib/mock-price-table.json`) and GET/PUT /settings. Nipun: OK to add price_point.json and settings.json
  to web/mock as a `contract` PR?
- Tarang: GET /enquiries/{id}/result still answers with web/mock/enquiry_result.json (enquiry_id "enq_demo") when
  an enquiry has no result yet. The page copes (it waits until enquiry_id matches), but a 404 or 202 "not costed
  yet" would be clearer and could never show mock numbers as real.
- Tarang/Pallavi: with USE_FAKE_LLM=1, POST /enquiries starts a run but the fake LLM has no script, so it never
  calls cost_enquiry and the page waits forever. Locally I costed it the way the test does (cost_enquiry_tool).
  With Gemini the agent should call it; a scripted FakeLLM turn for enquiry_created would make the offline demo work.
- Nipun/Tarang: changing Settings changes the light from /price at once, but the stored result's floor /
  suggested / stretch chips keep the old prices until the enquiry is costed again. Re-cost on PUT /settings?
- No GET /enquiries list route, so the Enquiries page shows only the New enquiry form.
- Tarang: POST /simulate/button {from_phone, button_id} (same ids as the WhatsApp buttons) is not on the API yet.
  The Simulate box works without it (dashboard routes), but the plan wants the owner-button path.
- Tarang: after Approve, the run on Agent activity still says "Waiting for approval" (the approval is approved and
  sent, but AgentRun.status is not updated).
- Tarang: GET /rates could send a `replaced` flag (engine latest_per_supplier) so the Rate book does not repeat
  the rule.
- Nipun: engine labels use ids, e.g. "steel (s_sharma, Rs 84.20/kg delivered)" and "ask s_sharma for a firm
  written rate". The screen shows them as given; party names would read better on the costing page.

## Next step (for me or my Claude)
- Y3.4 integration run: drive the screen in the full run, note confusing labels and slow updates, fix the top 3.
- When the agent costs enquiries live (Gemini or a scripted FakeLLM), recheck the demo numbers after Sharma's voice
  note: W 101.38, walk-away 119.27, suggested 126.73, amber at Rs 120.

## How to check it works
- `cd web && npm install && cp .env.example .env.local && npm run dev`, open http://localhost:3000
  (Windows PowerShell: use `copy .env.example .env.local` instead of `cp`).

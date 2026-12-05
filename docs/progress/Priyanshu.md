# Priyanshu: progress

Plan: `docs/plan/Priyanshu.md`. Last updated: Day 2 (Y2.1-Y2.3 on mocks, wired to the real routes).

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

## In progress

## Blocked (needs a person, data or an account)
- No mock file exists for /runs, /owner/outbox, /parties. Temporary mocks are in `web/src/lib/mock-extra.ts`
  (shapes from shared/models.py). Nipun: OK to add them to web/mock as a `contract` PR?
- Tarang: live GET /rates is still the plain Rate (no party_name, landed_per_kg, reliability, stale). The Rate book
  falls back to /parties for name/city/reliability, shows "not given" for landed cost, and cannot show Stale or the
  Best badge until these come from the API. (No maths in the browser, so it does not compute them.)
- GET /market: the card now uses the real shape from Nipun's `nipun/market-prices-gemini-docs` branch
  (`{symbol, rate, unit, currency, as_of, source, rs_per_kg | null, note, not_converted?}`). That branch is not on
  `main` yet, so until it merges the live API answers 404 and the card stays hidden (same as 503). It needs Tarang's
  COMMODITY_PRICE_API_KEY (T2.5) to show real numbers. Its mock is in `web/src/lib/mock-extra.ts`.
- Temporary mocks in mock-extra.ts (no web/mock file yet): one unconfirmed rate (rate_9, Bharat Steel Udyog) so the Confirm
  button can be shown, and the /rates/{id}/confirm mock.

## Next step (for me or my Claude)
- When Tarang says routes are live (D2 17:00): set NEXT_PUBLIC_USE_MOCKS=0 in web/.env.local, restart `npm run dev`,
  and test Approve with a FakeLLM run or one Pallavi triggers. Then Y3.1 (enquiry form and costing card).

## How to check it works
- `cd web && npm install && cp .env.example .env.local && npm run dev`, open http://localhost:3000
  (Windows PowerShell: use `copy .env.example .env.local` instead of `cp`).

# Priyanshu: progress

Plan: `docs/plan/Priyanshu.md`. Last updated: Day 1 (Y1.1-Y1.3).

## Done
- DONE Day 1 merged into `main` (PR #3).
- DONE Y1.1 screen sketches: `web/SKETCHES.md`.
- DONE Y1.2 Next.js app in `web/` (App Router, TypeScript, Tailwind, shadcn/ui), `src/lib/api.ts` (mock mode with
  NEXT_PUBLIC_USE_MOCKS=1), `src/lib/types.ts` (matches shared/models.py and web/mock), sidebar layout.
- DONE Y1.3 Agent activity (runs list, step timeline with plain-language labels, guardrail blocks in red,
  owner chat panel) and Approvals (exact preview bubble, Approve / Reject with note) on mocks.
  Verified: `npm run lint` and `npm run build` pass; both pages checked in a browser with mocks on.

## In progress

## Blocked (needs a person, data or an account)
- No mock file exists for /runs, /owner/outbox, /parties. Temporary mocks are in `web/src/lib/mock-extra.ts`
  (shapes from shared/models.py). Nipun: OK to add them to web/mock as a `contract` PR?
- Tarang: live GET /rates is missing party_name, landed_per_kg, reliability and stale, which the Rate book needs.

## Next step (for me or my Claude)
- Y2.1: set NEXT_PUBLIC_USE_MOCKS=0 and wire Approvals to the live API once Tarang's routes are up (D2 17:00).

## How to check it works
- `cd web && npm install && cp .env.example .env.local && npm run dev`, open http://localhost:3000
  (Windows PowerShell: use `copy .env.example .env.local` instead of `cp`).

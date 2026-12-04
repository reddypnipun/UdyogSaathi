# web/ - owner dashboard (OWNER: Priyanshu)

Next.js (App Router) + TypeScript + Tailwind + shadcn/ui. Screens in demo order:
Agent activity (trace + owner chat panel), Approvals inbox, Rate book, Enquiry costing, Settings.

## Run it

    cd web
    npm install
    copy .env.example .env.local      (macOS/Linux: cp .env.example .env.local)
    npm run dev                        -> http://localhost:3000

- `NEXT_PUBLIC_USE_MOCKS=1` reads `web/mock/*.json` (plus `src/lib/mock-extra.ts` for /runs, /owner/outbox, /parties).
- `NEXT_PUBLIC_USE_MOCKS=0` reads the API at `NEXT_PUBLIC_API_URL` (default http://localhost:8000).
  Start it from the repo root: `uvicorn api.main:app --reload --port 8000`.
- Restart `npm run dev` after changing `.env.local`.

Keep `web/mock/*.json`: they are the contract shapes. Types live in `src/lib/types.ts`.

## Where things are

| Path | What |
|---|---|
| `src/lib/api.ts` | typed fetch helper + mock mode |
| `src/lib/types.ts` | types copied from `shared/models.py` and `web/mock/*.json` (money as string) |
| `src/lib/use-poll.ts` | 2-second polling hook |
| `src/app/activity/` | runs list + step timeline + owner chat panel |
| `src/app/approvals/` | approval cards, exact preview, Approve / Reject with note |
| `src/components/ui/` | shadcn/ui components (Button, Card, Badge, Textarea) |
| `SKETCHES.md` | low-fi screen sketches (Y1.1) |

Add more shadcn components with `npx shadcn@latest add <name>` (config in `components.json`).

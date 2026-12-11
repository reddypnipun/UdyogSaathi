# web/ - owner dashboard (OWNER: Priyanshu)

Next.js (App Router) + TypeScript + Tailwind + shadcn/ui. Screens: Agent activity (trace + owner panel), Approvals,
Rate book, Enquiries (costing), Settings, and, in Assisted WhatsApp mode only, **Import & instruct**.
No business maths in the browser: every rupee shown comes from the API (engine).

## Run it

    cd web
    npm install
    copy .env.example .env.local      (macOS/Linux: cp .env.example .env.local)
    npm run dev                        -> http://localhost:3000

- `NEXT_PUBLIC_USE_MOCKS=0` reads the API at `NEXT_PUBLIC_API_URL`. Start the API with the launcher from the repo
  root (`python -m scripts.demo_server --manual | --live | --offline`); it prints the exact `.env.local` values
  (`NEXT_PUBLIC_API_URL=http://127.0.0.1:8000`, `NEXT_PUBLIC_SIM_OWNER_PHONE=910000000099`). In `--manual` the API
  only accepts the dashboard from `http://localhost:3000` or `http://127.0.0.1:3000`.
- `NEXT_PUBLIC_USE_MOCKS=1` reads `web/mock/*.json` (plus `src/lib/mock-*.ts`). Mock mode never imports, transcribes
  or opens WhatsApp.
- Restart `npm run dev` after changing `.env.local`.

Operator guide: `docs/demo/DEMO_OPS.md`. Keep `web/mock/*.json`: they are the contract shapes; types live in
`src/lib/types.ts` (copied from `shared/models.py` and `docs/CONTRACTS.md`).

## Capability-driven UI
`GET /capabilities` (read through `src/lib/capabilities.tsx`) is the only source of the mode:
`outbound_mode`, `assisted_import`, `owner_instructions`, `simulation`, `dry_run`, `audio_import`. A failed read
means "mode unknown" and mode-dependent actions stay off.
- `outbound_mode: manual` -> "Assisted WhatsApp" label, Import & instruct in the sidebar, manual sending on
  Approvals, the owner panel shown as "Agent notes", Simulate box hidden.
- `simulation: true` (`--live`, `--offline`) -> the Simulate box (Alt+S), the dry-run outbox as the owner's phone.
- `audio_import: true` -> the Voice note tab on Import (Groq configured on the server; configured, not verified).

## Import & instruct (`src/app/assisted/`, `src/components/assisted/`)
- **Import a message:** paste a same-day written WhatsApp message and pick its sender (supplier, transporter or
  buyer). `POST /assisted/import`.
- **Voice note:** pick the sender and the saved WhatsApp file (`.opus`, `.ogg`, `.m4a`, `.mp3`, `.wav`, `.webm`, up
  to 16 MB). `POST /assisted/import-audio` sends the raw file. The page says the audio goes to Groq and the
  transcript to the AI agent, that the source is owner-imported and not verified by WhatsApp, and that transcription
  can be wrong (prices, quantities, steel terms). It shows "What was heard"; check rates before confirming them.
- **Instruct the agent:** the owner's own instruction, `POST /owner/instruction`.
- **Retries:** each submission has a UUID. After "outcome unknown", "still being processed/transcribed" or "not
  processed", the page keeps the exact text or File, sender and id, and a retry reuses them (the server replays).
  After a failure that may have had effects, it asks for confirmation before a new submission. The pending retry
  lives in page memory only: a refresh loses it, so while one is pending the Agent activity links open in a new tab.

## Approvals and manual sending (`src/app/approvals/`, `src/components/approvals/`)
- Approval cards show the exact text. In manual mode: **Approve & open WhatsApp** (approve once, then ask the API
  for the link; a blocked popup never repeats the approval), a "Waiting for you to send on WhatsApp" list with
  **Open WhatsApp** (asks the API again each time, so the server re-checks) and a confirmed **I've sent it**.
- Labels: "Approved — awaiting manual send", "Sent — owner confirmed, not independently verified", "Link blocked by
  a safety check". Only a `https://wa.me/<digits>?text=...` URL from the API is opened; it is never stored.

## Where things are

| Path | What |
|---|---|
| `src/lib/api.ts` | typed fetch helper, timeouts (agent calls 3 minutes), mock mode |
| `src/lib/capabilities.tsx` | capabilities provider (the mode) |
| `src/lib/assisted.ts` | submission ids, retry and outcome classification, audio file checks (pure, tested) |
| `src/lib/delivery.ts` | delivery-status labels and approval state words (pure, tested) |
| `src/lib/types.ts` | API types (money as string) |
| `src/lib/use-poll.ts` | 2-second polling hook |
| `src/app/activity/` | runs list + step timeline + owner panel |
| `src/app/approvals/` | approval cards, exact preview, approve / reject, manual send |
| `src/app/rates/` | rate book (confirm or reject a rate), alerts, market benchmark card |
| `src/app/enquiries/` | enquiry list and costing (traffic light, price slider asks the API) |
| `src/app/assisted/` | Import & instruct (text, voice note, owner instruction) |
| `src/components/ui/` | shadcn/ui components (Button, Card, Badge, Textarea) |
| `SKETCHES.md` | low-fi screen sketches (Y1.1) |

## Checks

    npm test             # node --test src/**/*.test.ts (73 tests on 2026-12-12)
    npm run lint
    npx tsc --noEmit
    npm run build

The tests cover the pure logic in `src/lib/` only; the pages and the upload itself are checked by hand in the
browser. Add more shadcn components with `npx shadcn@latest add <name>` (config in `components.json`).

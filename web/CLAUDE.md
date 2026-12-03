# web/ - Priyanshu's Claude

Next.js (App Router) + TypeScript + Tailwind + shadcn/ui. The owner is a busy factory owner on a laptop or phone:
big numbers, plain words, Hindi-friendly labels, green/amber/red that never relies on colour alone (add icon + text).
- API base: `process.env.NEXT_PUBLIC_API_URL`. With `NEXT_PUBLIC_USE_MOCKS=1` read `web/mock/*.json` instead.
- Shapes are a contract: copy types from `web/mock/*.json` and `docs/CONTRACTS.md`; don't invent fields.
- Screens: Agent activity (run list + step timeline), Approvals inbox (preview text, Approve / Reject + note),
  Rate book, Enquiry costing (price slider -> GET /enquiries/{id}/price), Settings (floor + cushion only), Simulate box.
- Never show the walk-away/floor price on anything that could be shared with a buyer; label it "Owner only".
- No business maths in the browser. The slider asks the API; it never computes margin itself.
- Keep components small; no new UI library beyond shadcn/ui without asking.

# Priyanshu: 5-day plan

**Role: dashboard and demo lead. Owns the owner dashboard (where the agent's work becomes visible and where the owner approves), the demo script, the backup video, the deck design, and driving the live demo.**

> Judges will understand the agent through your screens. The Agent activity timeline shows the agent thinking in steps; the Approvals inbox shows that a person stays in control. Make both clear enough to read from the back of the room.

## 1. What you own
| Area | Files | Done means |
|---|---|---|
| Web app | `web/` (Next.js App Router, TypeScript, Tailwind, shadcn/ui) | Runs locally and on Vercel |
| Agent activity | `web/src/app/activity/` | Runs list + step timeline, live, with guardrail blocks highlighted |
| Approvals inbox | `web/src/app/approvals/` | Preview text exactly as it will be sent; Approve / Reject with note |
| Rate book | `web/src/app/rates/` | Confirmed / awaiting confirmation / stale; reliability; landed Rs/kg |
| Enquiry costing | `web/src/app/enquiries/` | New enquiry form; costing card; price slider moves the light |
| Settings | `web/src/app/settings/` | Floor and cushion only |
| Simulate box + owner chat panel | `web/src/components/` | Demo runs with WhatsApp off |
| Demo | `docs/demo/DEMO_SCRIPT.md`, backup video | Three clean runs, video recorded |
| Deck design | Slides | One clean style with real screenshots |

## 2. Design rules
- Big numbers, plain words. Light is always colour + icon + word (green tick "Go", amber warning "Go with care", red stop "Do not quote").
- The walk-away price is labelled "Owner only" and never appears on anything that looks like a quote.
- No business maths in the browser: the slider calls `GET /enquiries/{id}/price?p=`.
- Use the mock JSON in `web/mock/` for types; never invent fields. If you need a field, ask Nipun (contract).
- Poll the API every 2 seconds on Agent activity and Approvals during the demo (simple and reliable).

## 3. Before 09:30 on Day 1
Install Node 20+. Clone the repo, run the Python API once (`uvicorn api.main:app --reload --port 8000`) so you can see `/docs`.

## 4. Day 1: sketches, app, layout on mocks
**Goal: 18:00 gate: dashboard shell shows the mock agent trace and the mock approval.**

### Y1.1 Sketch the screens (10:30-12:00)
Paper or Figma, 5 screens in demo order: Agent activity, Approvals, Rate book, Enquiry costing, Settings; plus the Simulate box and the owner chat panel (a phone-shaped panel showing what the agent sent the owner). Show Nipun at 12:00.

### Y1.2 Create the app (12:00-14:00)
```prompt
Read CLAUDE.md, web/CLAUDE.md and web/README.md. In web/ create a Next.js App Router app with TypeScript, Tailwind and
shadcn/ui (run the commands in web/README.md; keep web/mock). Add lib/api.ts with a typed fetch helper that reads
NEXT_PUBLIC_API_URL and, when NEXT_PUBLIC_USE_MOCKS=1, returns the matching file from web/mock instead.
Write TypeScript types in lib/types.ts that match web/mock/*.json and docs/CONTRACTS.md exactly (money as string).
Add a left sidebar layout with: Agent activity, Approvals, Rate book, Enquiries, Settings. Run npm run dev and fix errors.
```

### Y1.3 Agent activity and Approvals on mocks (14:00-18:00)
```prompt
Build two pages on mock data. 1) /activity: left, a list of runs (status badge: done, waiting for approval, blocked,
error); right, the selected run's steps as a vertical timeline from web/mock/run_steps.json. Icons per step type:
llm = sparkles "Agent thinks", tool_call = wrench with the tool name, tool_result = check, guardrail_block = red shield
"Blocked by G<n>" with the reason, approval_requested = hand "Waiting for owner", final = flag. Plain-language labels:
transcribe_voice "Listened to voice note", extract_quote "Read the rate", stage_rate "Filed in rate book",
cost_enquiry "Costed the order", draft_quote "Drafted a quote", notify_owner "Messaged the owner".
2) /approvals: cards from web/mock/approvals.json showing who it goes to, the exact preview text in a WhatsApp-style
bubble, and Approve / Reject buttons with an optional note. Use shadcn Card, Badge, Button. Keep components small.
```

## 5. Day 2: live API, rate book
**Goal: Agent activity and Approvals on the live API by 18:00.**

### Y2.1 Approvals live (09:45-11:30)
Wire `GET /approvals?status=pending` and `POST /approvals/{id}/decide`. Optimistic update; show the result ("Sent to Pune Auto Components" or the error). Test with a FakeLLM run or a run Pallavi triggers.

### Y2.2 Rate book (11:30-15:00)
```prompt
Build /rates from GET /rates?include_unconfirmed=true and GET /parties (mock: web/mock/rates.json). Table: supplier,
city, material, Rs/kg ex GST, basis (delivered / ex-works), landed Rs/kg, valid until, status pill (Confirmed /
Awaiting your OK / Stale), reliability (number or "new, no data"). Cheapest confirmed landed row gets a "Best" badge.
An "Awaiting your OK" row has a Confirm button calling POST /rates/{id}/confirm. Sort by landed cost.
Above the table, a small "Market benchmark" card from GET /market: symbol, price, unit, currency, Rs/kg (or "not
converted"), time. Label it "International benchmark, not a supplier quote". If /market returns 503, hide the card.
```

### Y2.3 Agent activity live (15:00-18:00)
Poll `/runs` and `/runs/{id}/steps` every 2 seconds; auto-select the newest run; new steps slide in. Add the owner chat panel on the right: `GET /owner/outbox` as WhatsApp bubbles. **Handoff:** Tarang says routes are live at 17:00.

## 6. Day 3: enquiry costing, settings, live data everywhere
### Y3.1 Enquiry form and costing card on mock (09:45-12:00)
```prompt
Build /enquiries. A "New enquiry" form (buyer select from /parties type buyer, product default "steel bracket", qty,
place, who pays freight, buyer price per piece) that POSTs /enquiries and then opens /enquiries/[id].
The [id] page shows the costing from GET /enquiries/{id}/result (mock: web/mock/enquiry_result.json): a big light card
(colour + icon + word) at the buyer's price; expected and worst-case cost per piece; the breakdown lines as a simple
stacked bar; three price chips Floor (labelled Owner only) / Suggested / Stretch with profit per piece; reasons and
options as short bullet lists; stale-rate warnings in amber. A slider from floor-10% to stretch+10% calls
GET /enquiries/{id}/price?p= (debounced 200 ms) and updates the light, profit and margin. No maths in the browser.
```

### Y3.2 Wire the real engine (13:00-15:00)
When Nipun and Tarang merge the engine (12:00-13:00), switch the page to live data. Compare the numbers on screen with Nipun's worked-example test.

### Y3.3 Settings (15:00-15:30)
Floor and cushion only, with `PUT /settings`; show the API's 422 message if invalid. Changing the floor must change the light on the costing page.

### Y3.4 Integration (15:30-18:00)
You drive the screen in the full run. Note every confusing label or slow update; fix the top 3 tonight or tomorrow morning.

## 7. Day 4: simulate, polish, demo script, video
### Y4.1 Simulate box (09:45-11:00)
A hidden panel (keyboard shortcut) with buttons: "Sharma voice note", "Buyer enquiry", "Injection attempt", "Owner: quote 110", plus free text and a phone select. Each calls `/simulate/message` (Tarang hands it over at 11:00). Also "Confirm rate" and "Approve" via `/simulate/button`.

### Y4.2 Polish (11:00-13:00)
Readable at projector distance (base font 18 px on demo pages), loading and error states, empty states, no layout jumps.

### Y4.3 Demo script and screenshots (by 14:00)
Write `docs/demo/DEMO_SCRIPT.md`: every click and every line said, matching section 8 of the master plan, with timings and the fallback at each step. Take screenshots of every screen for the deck. Send both to Nipun at 14:00.

```prompt
Read docs/plan/MASTER_PLAN.md section 8. Write docs/demo/DEMO_SCRIPT.md as a table: time, who, action (click or phone),
what appears on screen, what the narrator says (one sentence), fallback if it fails. Keep the total at 3:00.
```

### Y4.4 Three clean runs and the backup video (14:00-18:00)
Reset (Tarang's script), run, reset, run, reset, run. Then record the backup video of a clean run (screen + phones), 3 minutes, with voice-over. Upload it where the team can reach it.

## 8. Day 5
1. Deck design (09:30-11:00): one style, real screenshots, the live-demo slide with a single line.
2. Drive both rehearsals (10:00 and 12:00) and the live demo. Before each: reset, refresh, simulate box ready, video ready in another tab.

## 9. Interfaces
| You need | From | When |
|---|---|---|
| Mock JSON shapes | already in `web/mock/` | Day 1 |
| `/approvals`, `/runs`, `/runs/{id}/steps`, `/owner/outbox`, `/rates`, `/parties` live | Tarang | D2 17:00 |
| `/enquiries`, `/enquiries/{id}/result`, `/enquiries/{id}/price` real | Tarang + Nipun | D3 13:00 |
| `/settings` | Tarang | D3 15:00 |
| `/simulate/message`, `/simulate/button` | Tarang | D4 11:00 |

| You provide | To | When |
|---|---|---|
| Dashboard on Vercel (or localhost for the demo) | Team | D3 18:00 |
| Demo script + screenshots | Nipun | D4 14:00 |
| Backup video | Everyone | D4 18:00 |

## 10. Your demo and pitch role
Drive the screen for the 3-minute demo: Agent activity on the left, owner chat panel on the right; open the costing page and move the slider in scene 2; open Approvals for Nipun to approve; point at the G1 and G5 blocks in scene 3. If WhatsApp fails, switch to the Simulate box without stopping.

## 11. If you fall behind
Cut in this order: settings page (keep defaults); stacked bar (use a list); rate book Confirm button (Confirm on WhatsApp only); Vercel (run locally). **Never cut:** Agent activity timeline, Approvals inbox, the costing light with the slider, the Simulate box.

## 12. Final checklist
- Agent activity and owner chat panel update live during a run
- Approvals: preview exactly as sent; approve sends; reject records the note
- Costing card and slider match the engine numbers
- Demo script, three clean runs, backup video, deck screenshots

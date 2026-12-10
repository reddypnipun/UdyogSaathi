# UdyogSaathi deck v1 (N4.4)

Draft by Nipun. 8 slides + 4 backup. 5 minutes total (timings from MASTER_PLAN section 9).
`[FILL: ...]` marks what a teammate or a real run must supply. Priyanshu does the design pass.

---

## Slide 1: Title (0:00-0:10, Nipun)
**UdyogSaathi**
AI deal desk for small factories, on WhatsApp.
*AI reads. Code calculates. The owner decides.*
Team: Nipun, Pallavi, Tarang, Priyanshu.

> Speaker notes: "We built an AI agent that lives on a factory owner's WhatsApp and turns messy supplier rates into safe, profitable quotes."

---

## Slide 2: The problem (0:10-0:30, Nipun)
- A small steel fabrication unit gets rates as Hinglish voice notes and texts: per tonne, per kg, with or without GST, ex-works or delivered.
- Every buyer enquiry means redoing the maths by hand: freight, wastage, GST, margin.
- Quotes take days. Steel moves every week, so a quote can lose money before it is accepted.
- Over 7.3 crore enterprises are registered as MSMEs on the Udyam portal (Ministry of MSME, year-end review, Dec 2025); fabrication units like ours are a big share of them, and almost none have a costing tool.
  _DRAFT (Claude, 2026-12-10): source is the government figure, not the idea PDF. Nipun: swap in the PDF's number if it has one, and drop the second half if you can't back it._

> Speaker notes: tell it as one owner's day. "Sharma sends a voice note, a buyer in Pune asks for 500 brackets, and the owner does it all in his head."

---

## Slide 3: The idea (0:30-0:50, Nipun)
An agent on the owner's WhatsApp that:
1. **Reads** supplier and transporter rates from text and voice notes, and reads them back to the owner to confirm.
2. **Keeps** a live rate book: every rate on one basis (Rs/kg, ex GST, landed), next to a live steel market benchmark.
3. **Costs** every enquiry with tested code: expected and worst case, floor, suggested and stretch price, green / amber / red.
4. **Drafts** the quote. The owner approves before anything leaves.

---

## Slide 4: Live demo (0:50-3:50, Priyanshu drives, Nipun narrates)
Three beats, from MASTER_PLAN section 8:
1. **Rates in:** Sharma's Hinglish voice note -> read-back -> owner taps Confirm.
2. **Enquiry to quote:** buyer asks 500 brackets at Rs 120 -> "amber, 15.5% margin; suggested Rs 126.73 is green" -> owner approves -> buyer phone gets the quote.
3. **Safe by design:** injection attempt blocked (G1); "quote Rs 110" refused (G5, below walk-away).

Backup: Simulate box (same code path, Alt+S), then the backup video.
Minute-by-minute script, who clicks what and the fallbacks: `docs/demo/DEMO_SCRIPT.md` (Priyanshu, PR #16).

> Numbers above are what the engine returns for the demo data (tested in `agent/tests/test_red_team.py` and `engine/tests/test_cost.py`): W = Rs 101.38, walk-away Rs 119.28 (never shown outside), suggested Rs 126.73.

---

## Slide 5: AI reads, code calculates (3:50-4:10, Pallavi)
- Gemini does two things only: **read** messy input into fixed JSON (QuoteDraft, EnquiryDraft) and **choose** the next tool.
- Agent loop: event -> context -> Gemini picks a tool -> guardrails check -> tool runs -> result back. Max 8 steps.
- 14 tools in 5 groups: read, book, math, market (live steel benchmark, CommodityPriceAPI), action.
- Extraction accuracy on our Hinglish test set: **99.5% of fields (204/205) on 20 cases, 0 invented values**, 19 of 20 cases perfect (`python -m scripts.eval_extract`, gemini-3.5-flash-lite, run 2026-12-06). The one miss: "MS angal" kept as written.
- DRAFT for Pallavi to confirm or rewrite:
  - "Suppliers write Hinglish, send voice notes, skip the GST. Gemini turns that into one fixed form, and anything it can't find stays empty and becomes a question to the owner."
  - "Gemini also chooses the next tool, but it never sees a tool it isn't allowed to use on that message."
  - "Every rate is read back to the owner before it is used. A voice note is never treated as a firm rate."

---

## Slide 6: Architecture and safety (4:10-4:30, Tarang)
- WhatsApp Cloud API -> FastAPI webhook -> agent loop (Gemini API) -> engine -> approvals -> WhatsApp. Live steel prices from CommodityPriceAPI.
- 15 guardrails in code, each with a test: allowlist per event (G1), schema (G2), approval gate (G3), owner-only messages (G4), never below walk-away (G5), every number from a tool (G6), leak check (G7), stale rates (G8), budgets (G9), untrusted input wrapped (G10), unknown stays unknown (G11), read-back before use (G12), owner told before a quote (G13), quote price read in code, not by the model (G14), an enquiry only where it belongs (G15).
- Every step is stored and shown in the Agent activity screen.
- DRAFT for Tarang to confirm or rewrite (diagram screenshot still to add):
  - "Real WhatsApp in, real WhatsApp out: the webhook checks Meta's signature, drops repeat messages and answers in under a second."
  - "Only one function can send to a buyer or supplier, the approval step, and it checks for leaks again right before sending."
  - "If WhatsApp fails on stage, the Simulate box sends the same message down the same code path."

---

## Slide 7: Business and roadmap (4:30-4:50, Nipun)
- **Customer:** small fabrication units in industrial clusters (Ludhiana, Mandi Gobindgarh, Pune...).
- **Model:** monthly subscription per unit, sold through cluster associations. Later: a small fee on pooled buying, charged to units.
- **Roadmap:** photo of a rate list; scheduled rate requests; payment-terms cost; group buying across units; more materials.

---

## Slide 8: Team and ask (4:50-5:00, Nipun)
- Nipun: engine and guardrails. Pallavi: agent and extraction. Tarang: API and WhatsApp. Priyanshu: dashboard and demo.
- **Ask:** 3 to 5 pilot units in one cluster (an introduction to an industry association), and mentorship on taking WhatsApp Business live with real suppliers.
  _DRAFT (Claude, 2026-12-10): Nipun to confirm or rewrite; add the prize category if the hackathon asks for one._

---

## Backup A: The worked example
| Step | Value |
|---|---|
| Buyer price | Rs 120 / piece |
| Floor 15% -> max cost | 120 x 0.85 = Rs 102.00 |
| Conversion | Rs 32 -> max material Rs 70.00 |
| 0.8 kg / piece -> max landed steel | Rs 87.50 / kg |
| Light bands at Rs 120 | green up to W = 99.60, amber to 102.00, red above |
| Transporter A vs B on 800 kg | A: 2000/800 = Rs 2.50/kg; B: 2200/800 = Rs 2.75/kg -> A |
| Delivered vs ex-works | 84.20 delivered beats 80 ex-works + 5 freight = 85.00 |

All of these are tests in `engine/tests/test_worked_example.py` (green).

## Backup B: Built vs mocked (scope table, honest)
| Built for real | Mocked or faked | Cut |
|---|---|---|
| WhatsApp text in; owner read-back; live Gemini agent loop (`gemini-3.5-flash-lite`) with 14 tools; engine costing (normalise, freight, landed, W, floor/suggested/stretch, light); approvals; agent trace screen; 15 guardrails with tests; live steel benchmark (CommodityPriceAPI) | `/simulate/message` instead of Meta if WhatsApp fails; speech-to-text fake mode; seed data for price history and reliability; market price in USD unless an INR rate is set | Calls, group buying, supplier discovery, payment-term cost ("terms not included"), photo reading (stretch) |

_Draft from the 2026-12-05 live run. Confirm each cell at the Day 4 freeze (N4.5): voice notes, the WhatsApp phone flow and the Rate book/Enquiries screens were not built yet on that date._

## Backup C: Guardrail table
G1-G15 with the test that proves each: see the coverage map at the top of `agent/tests/test_guardrails_all.py` (a test fails if a guardrail in the code has no line there).

## Backup D: Agent trace screenshot
Live screenshots from 2026-12-05 (real Gemini, seed data): `docs/deck/screens/live_activity.png` (agent trace: the owner
asks for Rs 110, the engine says red, the agent refuses below walk-away; the injection attempt from Sharma Steel in run_9 is
reported, not obeyed) and `docs/deck/screens/live_approvals.png` (the quote to Pune Auto waits for Approve and send).
Retake on demo day with the final data and the WhatsApp phone.

Dashboard screenshots from the Day 4 live run (Priyanshu, PR #37), all in `docs/deck/screens/`. Suggested use:
| File | Screen | Slide |
|---|---|---|
| `rates.png` | Rate book | 3 (Keeps a live rate book) |
| `enquiries.png` | Enquiries list | 3 / 4 |
| `costing_1.png`, `costing_2.png` | Costing of one enquiry (light, price points, breakdown) | 3 (Costs) and Backup A |
| `agent_activity.png` | Agent activity: run steps and guardrail blocks | 5 and Backup C |
| `approvals_decided.png` | Approvals after the owner's decision | 6 (approval gate) |
| `simulate.png` | Simulate box | 4 (backup path) |
| `settings.png` | Settings (floor and cushion) | Backup |

---

## Q&A cheat sheet
From MASTER_PLAN section 10: AI questions to Pallavi, system questions to Tarang, maths and business to Nipun.

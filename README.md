# UdyogSaathi: AI Deal Desk for Factory Owners

**Tech4Bharat 2026 · Prototype · Team Bootstrapper**

🌐 **Live app (staging):** https://udyogsaathi-staging.malaysiawest.cloudapp.azure.com/

Small manufacturers lose margin because supplier rates change every day and arrive through scattered calls, WhatsApp texts and voice notes. That leaves owners costing by guesswork. UdyogSaathi turns those messages into a live landed-cost rate book. It costs each enquiry with tested, deterministic Python and prepares quotations that the owner approves before anything is sent.

> **AI understands. Code calculates. The owner decides.**

## The problem

1. **Rates are scattered.** Supplier quotes come by phone, WhatsApp text and voice note, with no standard units and no record of how long they stay valid.
2. **Comparing them by hand is slow.** Owners check notebooks and chats to compare ex-works against delivered prices, which delays replies to buyers.
3. **Prices are volatile.** Raw material prices move daily, so yesterday's mental math goes out of date.
4. **Margins leak.** Rule-of-thumb quotes miss wastage, conversion cost and worst-case buffers. The factory either takes loss-making orders or prices itself out.

**Who it's for:** owners and deal desks of small and medium fabrication, plastics, garment and component units who handle buying and quoting while also running the shop floor.

## The solution

**Workflow:** supplier info → AI processing → live rate book → cost engine → quotation draft → owner approval

| Capability | What it does |
|---|---|
| Message understanding | Turns unstructured supplier and buyer messages (text and Hinglish voice notes) into structured records |
| Supplier rate management | Tracks quoted price, delivery basis, freight and validity |
| Live rate book | Compares confirmed rates on true landed cost per unit and flags stale entries |
| Buyer enquiry management | Logs product, quantity, destination and freight terms |
| Costing and quote help | Works out expected and worst-case cost and drafts a quote ready to send |
| Margin protection | Enforces floor margins and gives traffic-light pricing guidance |
| Human approval | Every outbound quote or supplier message needs the owner's explicit sign-off |

### Three principles
1. **AI understands, code calculates.** The LLM reads language and chooses tools. All financial math runs in deterministic Python (Decimal, tested). The LLM does no arithmetic.
2. **The owner controls decisions.** Nothing goes to a buyer or supplier without owner approval. Automation drafts and the owner commits.
3. **Ask, never guess.** When specs, recipes or fresh rates are missing, the system asks the owner instead of inventing numbers.

## The dashboard

- **AI agent workspace:** a natural-language command box, WhatsApp message and voice import, and owner notes
- **Supplier rate book:** ex-works and delivered quotes compared on engine-calculated landed ₹/kg
- **Enquiries and profitability:** buyer enquiries with deterministic costing and margin lights
- **Contacts:** buyers, suppliers, transporters and the owner's notification contact
- **Approvals desk:** shows the exact recipient, message text and guardrail status
- **Pricing settings and recipes:** floor margin %, amber cushion %, price alerts and product recipes (BOM)

## Costing and pricing engine

**Six deterministic steps:**
1. Receive the enquiry (product, quantity, city, freight terms).
2. Match the recipe (kg per piece, wastage, conversion cost).
3. Pull only owner-confirmed, non-stale landed rates.
4. Work out the expected and worst-case cost, adding a buffer for unconfirmed or verbal rates.
5. Set the pricing bands: walk-away floor, suggested price and stretch price.
6. Prepare the quote draft for owner sign-off.

**Worked example: 500 MS brackets**

| Expected cost | Worst-case cost | Walk-away (owner only) | Suggested | Stretch |
|---|---|---|---|---|
| ₹99.36 | ₹101.38 (3% steel buffer) | ₹119.27 | ₹126.73 (20% margin) | ₹135.17 |

| Light | Meaning |
|---|---|
| 🔴 RED: don't quote | Below the walk-away floor (< ₹119.27) |
| 🟡 AMBER: go with care | Inside the 2% cushion (₹119.27 to ₹122.14) |
| 🟢 GREEN: go | Safe margin (≥ ₹126.73) |

Margins are always measured against the worst-case cost. The walk-away floor is for the owner only, and code stops it from ever appearing in an outbound message.

## Architecture

**Agent pipeline:** incoming event → gather context → LLM picks a tool → guardrail validation → tool runs → verified result → owner note or draft quote

| Layer | Tech | Folder | Owner |
|---|---|---|---|
| Contracts | Pydantic models | `shared/` | Nipun |
| Costing engine | Pure Python, Decimal | `engine/` | Nipun |
| Guardrails and math tools | G1 to G15 in code | `agent/guardrails.py`, `agent/tools/math_tools.py` | Nipun |
| Agent runtime | Gemini, tool registry, memory, STT (Groq Whisper), evals | `agent/` | Pallavi |
| Storage and action tools | Rate book, templates | `agent/store.py`, `agent/tools/book_tools.py`, `agent/tools/action_tools.py`, `agent/templates.py` | Tarang |
| Backend API | FastAPI, SQLite / PostgreSQL, WhatsApp, approvals | `api/`, `scripts/demo_server.py` | Tarang |
| Frontend | Next.js, TypeScript, Tailwind, shadcn/ui | `web/` | Priyanshu |
| Docs | Architecture, contracts, plans | `docs/` | Nipun |

### Trust and safety guardrails
- ✅ **Owner approval required:** nothing leaves the app without owner review.
- ✅ **Price floor protection:** quotes below the walk-away floor are blocked, and floor figures are removed from outbound text.
- ✅ **No invented numbers:** every rupee figure comes from the engine or a confirmed record.
- ✅ **Stale rates blocked:** expired rates are left out until they are refreshed and confirmed.
- ✅ **Untrusted input kept separate:** supplier messages are treated as data, never as instructions, which protects against prompt injection.

## Try it

**Online:** open the live staging app at https://udyogsaathi-staging.malaysiawest.cloudapp.azure.com/

**Locally:**

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate     macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env          # macOS/Linux: cp .env.example .env  (never commit .env)
python -m pytest -q agent api engine    # no API key needed
python -m scripts.offline_demo          # demo story in the terminal
```

Start the API in **one** mode at a time. Each start uses a freshly seeded SQLite database and listens on `127.0.0.1` only:

| Command | Needs in `.env` | What you get |
|---|---|---|
| `python -m scripts.demo_server --manual` | `GEMINI_API_KEY`, `MANUAL_WHATSAPP_CONTACTS`; optional `STT_PROVIDER=groq` + `STT_API_KEY` | Assisted WhatsApp: text and voice imports, owner instructions, Click-to-Chat sending by the owner |
| `python -m scripts.demo_server --live` | `GEMINI_API_KEY` | Live Gemini, simulated WhatsApp, canned voice transcripts |
| `python -m scripts.demo_server --offline` | nothing | Scripted agent, dashboard screens only |

Dashboard: `cd web && npm install && npm run dev` → http://localhost:3000. The launcher prints the values for `web/.env.local`. Operator guide: `docs/demo/DEMO_OPS.md`. Stage script: `docs/demo/DEMO_SCRIPT.md`.

**Keys:** Gemini (`GEMINI_API_KEY`) from https://aistudio.google.com/apikey. Groq (`STT_API_KEY`) for voice notes. CommodityPriceAPI (`COMMODITY_PRICE_API_KEY`) is optional and only powers a market benchmark card, never costing. The local API has no login, so never expose a local run publicly. Use the hosted staging app instead.

## Status

**Prototype complete and deployed.** All planned tasks are done and merged into `main`.

- **Deployed:** the staging build is live on Azure at https://udyogsaathi-staging.malaysiawest.cloudapp.azure.com/
- **Automated tests:** backend 2409 passed and 5 skipped; web 73 passed; lint, type check and build are clean. No test calls an external API.
- **Checked live by hand:** text and Hinglish voice imports, extraction and costing, owner instructions, an unsafe ₹110 quote refused, a ₹125 quote held for approval, Click-to-Chat sending, and guardrail refusals with the agent recovering.
- **Checked earlier:** PostgreSQL on Supabase (32/32 concurrency and persistence checks), and the live HRC-steel benchmark converted to INR.
- **Not checked live:** the Meta WhatsApp Cloud API (webhook and automatic sending).

**Limits:** imports are same-day only. The owner picks the sender. Transcripts can be wrong, so check prices and quantities. The owner does the sending and marks messages "sent" themselves.

## Roadmap

- **Now:** harden the workspace, engine, approval queue and WhatsApp flows.
- **Next:** pilot with small units in one industrial cluster, using real enquiries.
- **Future:** rate-sheet photos, payment-term financing costs and supplier reliability analytics.
- **Long term:** group buying across a cluster for better raw material rates.

**Business model:** a monthly SaaS subscription per unit, distributed through industrial clusters and associations, with group buying as a later upside.

## Team Bootstrapper

| Name | Role |
|---|---|
| Nipun | Team lead: contracts, engine, guardrails |
| Pallavi | AI development |
| Tarang | Backend development |
| Priyanshu | Dashboard and demo |

## Contributing

`main` is protected: changes need a PR, 1 approval, and both the `agent-and-api` and `engine` CI checks green. Use one branch per task, named `<name>/<task-id>-<short>`. Never commit `.env`, keys or real phone numbers. More detail is in `docs/ARCHITECTURE.md` and `docs/CONTRACTS.md`.

*"Making intelligent business decisions accessible to every Indian manufacturer."*
# UdyogSaathi - AI deal desk for small factories

An AI deal desk for a small steel fabrication unit. It reads supplier and transporter rates (written messages and
Hinglish voice notes) and buyer enquiries, keeps a rate book, costs enquiries with tested code, and drafts quotes and
rate requests that the owner approves and sends.

**AI reads. Code calculates. The owner decides.**

## What it does (as built)
- **Assisted WhatsApp (the main demo, `--manual`).** The owner copies a same-day WhatsApp message into the dashboard
  (or uploads a saved voice note) and **chooses who sent it** from the party book. Voice notes are transcribed by
  **Groq Whisper** when a Groq key is configured; the transcript is shown and stored as the message text.
- **Live Gemini agent.** Each message or owner instruction starts one agent run: Gemini reads the text and chooses
  tools; code checks every tool call against the guardrails (G1-G15) and every step appears in Agent activity.
- **Two kinds of numbers.** *Extracted source values* (a supplier's rate, unit, quantity, validity, a buyer's asked
  price) are read by Gemini from the message or transcript and are only a reading: a rate stays unconfirmed until
  the owner confirms it, and a spoken rate stays "verbal" (with its uncertainty buffer) even then. *Calculated
  values* (landed cost, worst case, walk-away, suggested price, margin, traffic light) come only from the
  deterministic `engine/` (Decimal, tested), never from the LLM.
- **Owner instructions.** The owner can type an instruction in the dashboard ("ask Sharma for today's rate", "quote
  Pune Auto at 125"); it runs with the owner's tools and the same guardrails. It approves nothing by itself.
- **Human approval, manual sending.** Anything for a supplier, transporter or buyer is an approval card with the
  exact text. In `--manual` the app sends nothing: after approval it re-checks the message and opens WhatsApp
  Click-to-Chat to a registered, consenting demo contact; the owner presses Send and then marks it "I've sent it".
  That mark is the owner's own statement, not verified delivery.
- **Fallback modes.** `--live`: the same agent with simulated WhatsApp (Simulate box, dry-run outbox) and canned
  voice transcripts. `--offline`: no API key, scripted agent, for screens only.

What it is not: there is no automatic WhatsApp sending and no webhook-verified sender identity in the demo (the Meta
Cloud API path exists in code and tests but was not run live: no working credentials). It is a local, trusted
hackathon demo with no login, not a production system and not autonomous.

| Folder | What | Owner |
|---|---|---|
| `shared/` | Pydantic contracts every module imports | Nipun |
| `engine/` | Deterministic maths: normalise, freight, landed cost, pricing, traffic light | Nipun |
| `agent/` | Agent loop, LLM client, prompts, tool registry, memory, read tools, STT, evals | Pallavi |
| `agent/guardrails.py`, `agent/tools/math_tools.py` | Safety rules in code; math tools | Nipun |
| `agent/store.py`, `agent/tools/book_tools.py`, `agent/tools/action_tools.py`, `agent/templates.py` | Storage interface, rate-book and action tools, outbound templates | Tarang |
| `api/` | FastAPI, WhatsApp webhook, approvals, assisted imports and manual sending, DB | Tarang |
| `scripts/demo_server.py` | Demo launcher: `--manual`, `--live`, `--offline` | Tarang |
| `web/` | Next.js owner dashboard: agent activity, approvals, rate book, costing, settings, Import & instruct | Priyanshu |
| `docs/` | Architecture, contracts, 5-day plan (markdown copies of the Word docs) | Nipun |

## Run it

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate     macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env          # macOS/Linux: cp .env.example .env   (fill in keys; never commit .env)
python -m pytest -q agent api engine    # no API key needed: FakeLLM, dry run, no network
python -m scripts.offline_demo          # the demo story in the terminal, no API key
```

Start the API with the demo launcher, choosing **exactly one** mode (new seeded SQLite database each start,
`127.0.0.1` only; to switch, stop it with Ctrl+C and start another mode):

| Command | Needs in `.env` | What you get |
|---|---|---|
| `python -m scripts.demo_server --manual` | `GEMINI_API_KEY`, `MANUAL_WHATSAPP_CONTACTS` (consenting test numbers); optional `STT_PROVIDER=groq` + `STT_API_KEY` | Assisted WhatsApp: text (and voice, if Groq is set) imports, owner instructions, Click-to-Chat sending by the owner |
| `python -m scripts.demo_server --live` | `GEMINI_API_KEY` | Live Gemini, simulated WhatsApp (Simulate box), canned voice transcripts |
| `python -m scripts.demo_server --offline` | nothing | Scripted FakeLLM; dashboard screens only |

Then the dashboard: `cd web && npm install && npm run dev` (http://localhost:3000; `web/.env.local` values are
printed by the launcher). Operator guide, troubleshooting and fallbacks: `docs/demo/DEMO_OPS.md`. Stage script:
`docs/demo/DEMO_SCRIPT.md`.

Keys: Gemini at https://aistudio.google.com/apikey (`GEMINI_API_KEY`); Groq for voice notes (`STT_API_KEY`);
optional CommodityPriceAPI (`COMMODITY_PRICE_API_KEY`) for a market benchmark card (without it `GET /market` says
"not configured" and the card is hidden; costing never uses it). Text goes to Gemini and audio to Groq: both are cloud services.
The API has no login: never expose it publicly or through a tunnel.

## Status and limitations
- **Automated tests (2026-12-12):** backend 2409 passed, 5 skipped; web 73 passed; lint, type check and build clean.
  They never call Gemini, Groq, WhatsApp or a market API.
- **Checked live by hand (`--manual`, live Gemini):** text and voice imports (real Groq transcription of a WhatsApp
  voice note, kept as a spoken rate), extraction and costing, owner instructions, an unsafe Rs 110 quote declined, a
  Rs 125 quote held for approval, Click-to-Chat sending by the owner, a G12 refusal with the agent recovering.
- **Verified live earlier (team acceptance records, not re-run on 2026-12-12):** PostgreSQL on Supabase after PR #41,
  32/32 checks (concurrent delivery claims and approval decisions, persistence after reopening, atomic settings and
  costing-result updates, stale compare-and-set rejection, row locking, rollback); CommodityPriceAPI live HRC-STEEL
  benchmark, converted to INR via Frankfurter and shown on the dashboard (provider availability needs rechecking;
  the benchmark is information only, never a supplier quote or costing input).
- **Not verified live:** the Meta WhatsApp Cloud API (webhook and automatic sending), the new Assisted WhatsApp
  channels and delivery states on PostgreSQL (tested on SQLite only), any deployment.
- **Limits of the demo:** imports are same-day only (time = import time); the owner picks the sender; messages and
  voice notes are copied or saved from WhatsApp by hand; transcription can be wrong (check prices and quantities);
  duplicate protection lives in the API process (lost on restart); Groq plus Gemini can take one to three minutes,
  and the dashboard reports "outcome unknown" after three (a retry is safe); sending and "sent" are the owner's own.

## CI

`.github/workflows/ci.yml` runs on every push and PR. Both `agent-and-api` and `engine` must pass to merge into `main`.

## Branch workflow (everyone)

1. `main` is always demo-able. Nobody pushes to `main` directly: branch protection is on (PR, 1 approval, `agent-and-api` and `engine` green).
2. One branch per task: `<name>/<task-id>-<short>` e.g. `pallavi/P2.3-extract-quote`, `tarang/T2.1-webhook-audio`.
3. Start of every session: `git checkout main && git pull && git checkout -b <branch>` (or `git rebase main` on your branch).
4. Small PRs (under ~300 lines). Title starts with the task id. `pytest -q agent api engine` must pass.
5. One reviewer: engine/guardrails -> Pallavi reviews; agent -> Nipun; api -> Nipun; web -> Tarang.
6. Merge windows: 13:00 and 17:30 every day. Pull `main` right after each window.
7. Changing anything in `shared/models.py`, `agent/store.py`, an API route shape or `web/mock/*.json` is a **contract change**: say it in the group chat first, label the PR `contract`, Nipun approves.
8. Never commit `.env`, keys, real phone numbers or customer data.
9. Feature freeze: Day 4, 18:00. After that only bug-fix PRs, each reviewed.

See `docs/ARCHITECTURE.md` and `docs/CONTRACTS.md`, and your own plan in `docs/plan/`.

## Where Nipun's work stands (read this before continuing)

Full detail and the exact next steps: [`docs/progress/Nipun.md`](docs/progress/Nipun.md).

| Task | Status | Notes |
|---|---|---|
| Setup: `.env`, `.venv`, tests, offline demo | DONE | Windows `.venv` built; offline demo runs end to end. |
| N1.1 Kickoff | PEOPLE | Agenda and checklist in `docs/KICKOFF.md` (a team meeting; not recorded in the repo). |
| N1.2 Repo and board | DONE | `main` protected (PR, 1 approval, `agent-and-api` + `engine` checks); all four teammates merge PRs; [board](https://github.com/users/reddypnipun/projects/1). |
| N1.3 Contract freeze | DONE | Requests decided in `docs/contracts/CHANGELOG.md`; `contracts-v1` tag made locally on 2026-12-10 (Nipun pushes it). "We pay freight" field: branch `nipun/N1.3-outbound-freight-contract`, for review. |
| N1.4, N2.1 Normaliser | DONE | `engine/tests/test_normalise.py`, `test_normalise_edge.py`, 5 real Gemini drafts in `real_quote_drafts.json`. |
| N2.2 Freight, N2.3 Landed cost | DONE | `engine/freight.py`, `engine/landed.py`; worked-example ranking tests green. |
| N2.4 Guardrail tests | DONE | G1-G15 each tested; coverage map in `agent/tests/test_guardrails_all.py` is itself tested. |
| N3.1, N3.2 Cost engine | DONE | `engine/cost.py`; worked example green; demo numbers W 101.38, walk-away 119.28, suggested 126.73. |
| N3.3 API matches engine | DONE | `api/tests/test_api_engine_match.py` (to the paisa). |
| N3.4 Settings validation | DONE | `PUT /settings` returns 422 with a readable message. |
| N3.5 Integration run | DONE (API, live Gemini) | Real-WhatsApp phone run still needs the team and Meta credentials. |
| N4.2 Engine edge cases | DONE | Suspicious rate, counter below floor, price moves. |
| N4.3 Red-team | DONE | `agent/tests/test_red_team.py`; live run results in `docs/RUNBOOK_NIPUN.md`. |
| N4.4 Deck v1 | DONE (drafts to confirm) | `docs/deck/DECK_v1.md`; Pallavi's and Tarang's lines, the problem number and the ask are marked DRAFT. |
| N4.1, N4.5, Day 5 | PEOPLE | Cut call, freeze, three clean runs, rehearsals, submission: `docs/RUNBOOK_NIPUN.md`. |
| CI engine job required | DONE | `engine` is a required check on `main`. |

Test state: see `docs/progress/Nipun.md` ("How to check it works").

# UdyogSaathi - AI deal desk for small factories

An AI agent that sits on the owner's WhatsApp, reads supplier and transporter rates (text and Hinglish
voice notes), keeps a live rate book, costs buyer enquiries with tested code, and prepares quotes that
the owner approves before anything is sent.

**AI reads. Code calculates. The owner decides.**

| Folder | What | Owner |
|---|---|---|
| `shared/` | Pydantic contracts every module imports | Nipun |
| `engine/` | Deterministic maths: normalise, freight, landed cost, pricing, traffic light | Nipun |
| `agent/` | Agent loop, LLM client, prompts, tool registry, memory, read tools, STT, evals | Pallavi |
| `agent/guardrails.py`, `agent/tools/math_tools.py` | Safety rules in code; math tools | Nipun |
| `agent/store.py`, `agent/tools/book_tools.py`, `agent/tools/action_tools.py`, `agent/templates.py` | Storage interface, rate-book and action tools, outbound templates | Tarang |
| `api/` | FastAPI, WhatsApp webhook, approvals, DB, deploy | Tarang |
| `web/` | Next.js owner dashboard: agent activity, approvals, rate book, costing, settings | Priyanshu |
| `docs/` | Architecture, contracts, 5-day plan (markdown copies of the Word docs) | Nipun |

## Run it (5 minutes)

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate     macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env        # macOS/Linux: cp .env.example .env
pytest -q agent api engine    # all green
python -m scripts.offline_demo  # the demo story with no API key
uvicorn api.main:app --reload --port 8000   # http://localhost:8000/docs
```

Gemini API: get a key at https://aistudio.google.com/apikey and put it in `.env` as `GEMINI_API_KEY`.
Live steel prices (optional): put a CommodityPriceAPI key in `.env` as `COMMODITY_PRICE_API_KEY`
(https://commoditypriceapi.com, trial or paid plan). Without it the `market_price` tool and `GET /market` say "not configured".
Set `USE_FAKE_LLM=1` to work with no API calls at all.
Demo without WhatsApp: set `SIMULATE_ENABLED=1` and keep `WHATSAPP_DRY_RUN=1` in `.env`; then `/simulate/message`,
`/simulate/button` and `/simulate/outbox` work (otherwise they answer 404). The flag is not authentication: the API
has no login, so never expose it publicly.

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
| Setup: `.env`, `.venv`, tests, offline demo | DONE | Windows `.venv` built; `pytest -q agent api` 11 pass; offline demo runs. |
| N1.1 Kickoff | READY | Agenda and checklist in `docs/KICKOFF.md`. The meeting needs the whole team. |
| N1.2 Repo and board | PARTIAL | Pushed to `main`, CI green, branch protection on, [board](https://github.com/users/reddypnipun/projects/1) with 68 cards. Pallavi and Priyanshu still to accept their invites. |
| N1.3 Contract freeze | READY | Changelog, request template and `contracts-v1` tag steps in `docs/contracts/`. Freeze waits for teammates' requests. |
| N1.4 Normaliser part 1 | DONE | 18 tests in `engine/tests/test_normalise.py` (re-verified on Windows). Pallavi's 5 real QuoteDrafts still to add (P1.2). |
| N2.2 Freight, N2.3 Landed cost | DONE (early) | `engine/freight.py`, `engine/landed.py`; 20 new tests; worked-example ranking tests green. |
| N2.1 Normaliser edge cases | DONE | `engine/tests/test_normalise_edge.py`; real drafts go in `engine/tests/real_quote_drafts.json`. |
| N2.4 Guardrail tests | DONE | G1-G12 each tested (`agent/tests/test_guardrails_all.py`); G6/G7 rounding fixed. |
| N3.1, N3.2 Cost engine | DONE (early) | `engine/cost.py`; worked example fully green; demo numbers tested. |
| N3.4 Settings validation | DONE | `PUT /settings` returns 422 with a readable message. |
| N4.2 Engine edge cases | DONE | Suspicious rate, counter below floor, price moves. |
| N4.3 Red-team | DONE (tests) | `agent/tests/test_red_team.py`; live run with Pallavi on Day 4. |
| N4.4 Deck v1 | DRAFT | `docs/deck/DECK_v1.md`; `[FILL]` items from teammates. |
| N3.3, N3.5, N4.1, N4.5, Day 5 | READY | People-only steps: `docs/RUNBOOK_NIPUN.md`. |
| CI engine job required | DONE | `continue-on-error` removed from the engine job; `engine` is a required check on `main`. |
| N1.5 Day 1 gate | BLOCKED | Nipun's part (tests green) passes; WhatsApp run needs Tarang, dashboard shell needs Priyanshu. |

Test state: `pytest -q agent api engine` -> 144 passed, 0 failed.

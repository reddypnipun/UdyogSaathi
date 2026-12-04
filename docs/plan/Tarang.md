# Tarang: 5-day plan

**Role: backend and integration lead. Owns the API, WhatsApp, the database behind the agent's memory, the action tools and outbound templates, the human-approval path, deployment, and the demo fallback.**

> You own the only door to the outside world. Nothing reaches a supplier or buyer unless it passed through your approvals code after the owner said yes. Make that door reliable on demo day.

## 1. What you own
| Area | Files | Done means |
|---|---|---|
| API | `api/main.py`, `api/deps.py` | Every route in `docs/CONTRACTS.md` section 5 live |
| WhatsApp | `api/whatsapp.py` | Text, voice notes and button replies in; text and buttons out; signature checked; duplicates ignored |
| Approvals | `api/approvals.py` | Only path that sends to non-owners; leak check before send |
| Storage | `agent/store.py` (protocol), new `api/store_sql.py` | SqlStore passes the same tests as InMemoryStore |
| Book + action tools | `agent/tools/book_tools.py`, `agent/tools/action_tools.py`, `agent/templates.py` | Tools behave as described to the model |
| Owner messages | outbox to WhatsApp | Agent's `notify_owner` reaches the owner phone |
| Infra | `.env`, CI, deploy, tunnel | Demo server up; everyone can run locally |
| Fallback | `/simulate/message` | Demo can run with Meta down |
| Market prices | `agent/market.py`, `agent/tools/market_tools.py`, `GET /market` | Live steel benchmark from CommodityPriceAPI reaches the owner and the Rate book screen |

## 2. Before 09:30 on Day 1
1. Clone, venv, `pip install -r requirements.txt`, `.env` from `.env.example`.
2. `pytest -q agent api`, then `uvicorn api.main:app --reload --port 8000`, open `http://localhost:8000/docs`.
3. Create a Meta developer account if you don't have one (this can take time; start before the kickoff).
4. Sign up for a CommodityPriceAPI trial (https://commoditypriceapi.com; no free plan, trial only) and put the key in `.env` as `COMMODITY_PRICE_API_KEY`.

## 3. Day 1: environments, WhatsApp, first inbound run
**Goal: 18:00 gate: a real WhatsApp message to the test number creates an AgentRun visible at `/runs`.**

### T1.1 Help everyone run the skeleton (10:30-11:15)
Walk each teammate through venv, `.env`, tests and the API. Fix Windows path issues on the spot. Note any setup fix in the README by PR.

### T1.2 WhatsApp Cloud API app (11:15-13:00, start early, Meta can be slow)
1. In Meta for Developers create an app with the WhatsApp product. Use the free test phone number.
2. Add the 4 teammates' numbers as test recipients (each confirms a code).
3. Generate a token. Put `WHATSAPP_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_APP_SECRET` and a random `WHATSAPP_VERIFY_TOKEN` in your `.env` only. Share them with the team privately (not in git, not in the chat history if you can avoid it).
4. Check the current Graph API version in Meta's docs and set `WHATSAPP_GRAPH_URL` to it.
5. Set `OWNER_PHONE` to Nipun's number.

### T1.3 Public webhook URL (14:00-15:00)
Run a tunnel to your local API (ngrok or cloudflared) or deploy to Render; register `https://<url>/webhook/whatsapp` in Meta with the verify token; subscribe to `messages`.

**Handoff 15:00:** API URL to Pallavi and Priyanshu.

### T1.4 First inbound message (15:00-18:00)
```prompt
Read CLAUDE.md, api/CLAUDE.md, api/whatsapp.py and docs/CONTRACTS.md. Harden the inbound webhook:
1) verify X-Hub-Signature-256 (HMAC-SHA256 of the raw body with WHATSAPP_APP_SECRET; reject with 403 if wrong,
   skip the check only when WHATSAPP_APP_SECRET is empty, and log a warning);
2) ignore status updates (value.statuses) and any message id seen before (keep a set or a DB table);
3) answer 200 immediately and run handle_inbound in a FastAPI BackgroundTask;
4) mask phone numbers in logs (last 4 digits only).
Add tests in api/tests/test_webhook.py with a sample Meta payload for text, audio, a button reply and a status update.
Run pytest -q api.
```
Then send a WhatsApp message from your phone to the test number and open `/runs` and `/runs/{id}/steps`.

**Day 1 gate:** that run is visible.

## 4. Day 2: media, sending, buttons, SqlStore, live routes
**Goal: 18:00 gate: the live loop stages a rate and the owner gets the read-back.**

### T2.1 Download voice notes (09:45-11:00)
```prompt
In api/whatsapp.py add download_media(media_id) -> (bytes, mime_type): GET {GRAPH}/{media_id} with the bearer token to
get the media URL, then GET that URL with the same token. Timeouts 15 s, one retry. Never log the token or URL query.
Add a test with httpx mocked. Tell me the function signature when done so Pallavi can call it.
```
**Handoff 11:00:** `download_media` to Pallavi.

### T2.2 Send text and buttons, owner messages (11:00-13:00)
1. `send_text(to, body)` already exists. Add `send_buttons(to, body, buttons=[(id, title)])` using an interactive message (max 3 buttons, title max 20 characters).
2. Deliver the agent's owner messages: when `store.outbox_owner(text, run_id)` is called, also send it to `OWNER_PHONE`. If the text is a read-back (the run staged a rate), add buttons `confirm_rate:<rate_id>` "Confirm" and `reject_rate:<rate_id>` "Wrong".
3. When an ApprovalRequest is created, send the owner a message with the preview and buttons `approve:<id>` and `reject:<id>`.

```prompt
Read api/whatsapp.py, api/approvals.py, agent/store.py and agent/tools/action_tools.py. Implement send_buttons with the
WhatsApp interactive button format. Then make owner notifications reach the owner's WhatsApp: after an agent run
finishes, send each new owner_outbox message to OWNER_PHONE; if the run staged a rate add Confirm/Wrong buttons with ids
confirm_rate:<rate_id> / reject_rate:<rate_id>; for each new pending ApprovalRequest send the preview text with
Approve/Reject buttons (approve:<id> / reject:<id>). Respect WHATSAPP_DRY_RUN=1 (print instead of sending).
Handle reject_rate in handle_button (mark the rate rejected and tell the agent via an owner_message event).
Add tests with dry run on.
```

### T2.3 SqlStore (14:00-17:00)
```prompt
Read agent/store.py (AgentStore protocol and InMemoryStore) and shared/models.py. Create api/store_sql.py with SqlStore
implementing every AgentStore method using SQLAlchemy 2.0 on DATABASE_URL (sqlite locally, Postgres on Supabase).
Use one table per model; store Decimal as NUMERIC and lists/dicts as JSON. Add a seed() that loads
engine/seed/steel_brackets.json. Then make the tests in agent/tests and api/tests run against BOTH stores
(a pytest fixture parametrised over InMemoryStore and SqlStore on a temporary sqlite file). Do not change the protocol;
if you need a new method, stop and tell me first.
```

### T2.4 Live routes for the dashboard (17:00-18:00)
Check `/approvals`, `/approvals/{id}/decide`, `/runs`, `/runs/{id}/steps`, `/owner/outbox`, `/rates`, `/parties` against `web/mock/*.json` shapes. **Handoff 17:00:** tell Priyanshu they are live.

### T2.5 Live market prices (already coded; 30 minutes to switch on)
The client (`agent/market.py`), the `market_price` tool and `GET /market` are written and tested offline.
1. Put `COMMODITY_PRICE_API_KEY` in `.env`. Check `GET https://api.commoditypriceapi.com/v3/usage` with header `x-api-key`.
2. Call `GET /market` locally. Default symbol `HRC-STEEL` (USD per short ton). Check `/v3/symbols` for a better
   India-relevant symbol and set `MARKET_STEEL_SYMBOL` if one exists.
3. Rs/kg: `quote=INR` needs the Standard plan. On Basic, agree an exchange rate with Nipun and set
   `MARKET_FX_INR_PER_USD`, or leave it empty and the tool shows USD with "not converted".
4. Tell Priyanshu `GET /market` is live (Rate book benchmark card). Every successful call costs quota; results are
   cached for `MARKET_CACHE_SECONDS` (600).

## 5. Day 3: integration
**Gate 18:00: voice note to approved quote on the buyer's phone, no hand edits.**

### T3.1 Switch to SqlStore (09:45-11:00)
`api/deps.get_store()` returns SqlStore when `DATABASE_URL` is set. Run the seed. Point it at Supabase Postgres for the deployed server.

### T3.2 Make the action tools solid (11:00-12:00)
Review `draft_quote` and `request_rates`: valid_until from the enquiry date, the unit name from settings, and the leak check uses all secret values from the result. Add tests: approval created, nothing sent, preview correct.

### T3.3 Wire the engine with Nipun (12:00-13:00, pair)
`/enquiries` creates the enquiry and runs the agent; `/enquiries/{id}/result` returns the real result (not the mock); `/enquiries/{id}/price?p=` calls `price_check`. Numbers match Nipun's tests.

### T3.4 Approval sends to the buyer (14:00-15:00)
```prompt
Read api/approvals.py. Make decide() robust: idempotent (a second approve returns 409 with the current status), records
who decided and when, re-runs check_outbound on the exact preview text with all secret values from the saved
EnquiryResult, sends with send_text to the party's phone, stores the WhatsApp message id on the approval, marks the Quote
as sent, and then raises an approval_decided event for the agent. If sending fails, keep status approved, store the
error, and tell the owner. Add tests for approve, reject, double approve, leak blocked, send failure.
```

### T3.5 Settings and alerts routes (15:00-15:30)
`GET/PUT /settings` with Nipun's validation (422 with a readable message). `GET /alerts` for price-move and stale-rate alerts (Nipun gives the numbers).

### T3.6 Integration (15:30-18:00)
You hold the supplier phone. Run the full flow. Fix any break in the path between WhatsApp, the agent and approvals first; everything else goes on the board.

## 6. Day 4: fallback, deploy, slide, stretch, lock
### T4.1 Simulate fallback (09:45-11:00)
`/simulate/message` must run exactly the same code as the webhook, including a voice note by `media_id` (fake transcript). Add `/simulate/button` for Confirm and Approve. **Handoff 11:00:** to Priyanshu for the Simulate box.

### T4.2 Deploy and uptime (11:00-13:00)
Deploy the API (Render or Railway) with env vars in the dashboard, not in git. Database on Supabase. Health check on `/health`. Re-register the webhook URL. Test from a phone. Keep the tunnel setup as plan B.

### T4.3 Architecture slide lines (by 14:00)
Three lines for Nipun: events in, the loop, tools; the 12 guardrails in code; every outside message goes through owner approval. Give him a clean screenshot of a trace with a guardrail block.

### T4.4 Stretch, only if Nipun allows: scheduled rate requests (14:00-16:00)
A `schedule_tick` event every morning (or a "Ask for fresh rates" button): the agent looks up stale rates and calls `request_rates`, which creates approvals with the fixed template.

### T4.5 Lock the demo environment (16:00-18:00)
Reset script that re-seeds the database to the demo start state. Three clean runs with Priyanshu. Freeze at 18:00.

## 7. Day 5
Run the backend during rehearsals and the pitch: reset the database before each run, watch logs, keep the simulate fallback ready. You present slide 6 (20 seconds) and hold the supplier phone in the demo (voice note, then the injection message). Answer system and safety questions.

## 8. Interfaces
| You provide | To | Contract |
|---|---|---|
| REST routes | Priyanshu | `docs/CONTRACTS.md` section 5 and `web/mock/*.json` |
| `download_media(media_id) -> (bytes, mime)` | Pallavi | D2 11:00 |
| `SqlStore` (AgentStore) | Agent | Same behaviour as InMemoryStore |
| `send_text`, `send_buttons` | approvals, owner notifications | Respect `WHATSAPP_DRY_RUN` |
| Button ids `confirm_rate:`, `reject_rate:`, `approve:`, `reject:` | Owner phone | Owner-only, no LLM |

| You need | From | When |
|---|---|---|
| Frozen models | Nipun | D1 13:00 |
| `normalise()` | Nipun | D2 13:00 |
| `transcribe_voice` working | Pallavi | D2 12:00 |
| `cost_enquiry`, `price_check` | Nipun | D3 12:00 |
| Settings validation | Nipun | D3 15:00 |

## 9. If you fall behind
Cut in this order: scheduled rate requests; Supabase (keep sqlite on the demo server); WhatsApp buttons (owner replies "1" or "2" as text and you parse it deterministically); real WhatsApp for the buyer (use simulate). **Never cut:** approval before any outside message, the leak check before send, `/simulate/message`.

## 10. Final checklist
- Webhook verified, signature checked, duplicates ignored, fast 200
- Voice notes download and transcribe; owner gets read-backs with Confirm buttons
- Approvals: only path out; leak check before sending; idempotent
- SqlStore passes all agent and api tests
- Deployed server up; reset script; simulate fallback for messages and buttons

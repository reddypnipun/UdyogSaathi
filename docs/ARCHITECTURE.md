# Architecture

```
 Inbound, three ways in (all end in the same whatsapp.run_inbound -> AgentEvent path):
   Meta webhook (cloud mode; code + tests, not run live)   channel text / voice / photo, sender = verified number
   /simulate/message (--live, --offline; dry run)          channel simulate (voice + fake STT for a voice note),
                                                           sender = the phone in the request (a seed party)
   Assisted WhatsApp (--manual, api/assisted.py):
     POST /assisted/import        written message   -> channel manual_text   (written)
     POST /assisted/import-audio  voice-note bytes  -> Groq -> transcript -> channel manual_voice (spoken)
                                  sender = the party the OWNER chose (supplier, transporter or buyer; never the owner)
     POST /owner/instruction      owner's typed instruction -> channel dashboard, owner_message
        |
        v
  RawInput (kept for audit, with its channel)  ---------->  AgentEvent  <---------  api/main.py REST (dashboard)
                                     |
                                     |
                                     v
                           agent/loop.py  run_agent(event)
                 +-------------------+-------------------------+
                 | memory.build_context (party, notes, history)|
                 | LLM turn (Gemini, tools offered = G1 list)  |
                 | guardrails.before_tool  -> block / allow    |
                 | registry.run(tool)  (G2 schema validation)  |
                 | results back to LLM ... max 8 steps (G9)    |
                 +-------------------+-------------------------+
         tools:  read (LLM extraction) | book (rate book, memory) | math (engine/) | market | action
                                                                         |
                                     notify_owner -> owner only (G4, G6)  |
                         draft_quote / request_rates -> ApprovalRequest (G3, G5, G7, G8)
                                                                         |
                                  owner approves (dashboard, or WhatsApp button in cloud mode)
                                                                         v
                                  api/approvals.decide -> checks again (expiry, re-cost, G5, G7, G8)
                                      cloud mode:  WhatsApp Cloud API send (dry run in every demo mode)
                                      manual mode: nothing sent; awaiting_manual_send -> Click-to-Chat link
                                                   (checks again per link) -> owner presses Send ->
                                                   "I've sent it" = owner_confirmed_sent (not verified)
```

## The agent, in one paragraph
Every input becomes an `AgentEvent`. `run_agent` builds context from memory, offers Gemini only the tools allowed for
that event kind, and loops: Gemini asks for a tool (function call), code checks it against the guardrails, runs it, and
returns a `ToolResult` (function response). Gemini never computes numbers (the engine does) and never sends anything outside (it can only create an
approval request). Every step is stored as an `AgentStep`, which the dashboard shows as the agent's activity trace.

**Extracted versus calculated.** `extract_quote` / `extract_enquiry` (Gemini structured output) only fill a
`QuoteDraft` / `EnquiryDraft` with *source values* read from the message or transcript: rate, unit, quantity,
validity, the buyer's asked price. Missing stays `None`. `stage_rate` files a draft as an unconfirmed rate (G12).
Everything derived — normalised Rs/kg, freight, landed cost, worst case, walk-away, suggested and stretch price,
margin, the traffic light — is computed by `engine/` (pure Python, `Decimal`, tested) through the math tools and
the REST costing routes. Gemini words the owner's message; G6 checks its numbers came from a tool or the input.

## Assisted WhatsApp (`--manual`; `api/assisted.py`, `api/manual.py`)
Used because the Meta Cloud API could not be run live. The owner is the bridge to their own WhatsApp.
- **Provenance.** `RawInput.channel` records how a message arrived: `manual_text` (pasted written message) and
  `manual_voice` (uploaded voice note) are owner-imported, not webhook-verified; `dashboard` is the owner's own
  typed instruction. `read_tools.is_written` is an allowlist (text, photo, dashboard, simulate, manual_text): every
  other channel, `manual_voice` included, is spoken, so `engine/normalise.py` marks its rate verbal and never firm,
  and the cost engine keeps the uncertainty buffer after the owner confirms it.
- **Two paths, two privilege levels.** An import is always an `inbound_message` from the supplier, transporter or
  buyer the owner chose (that party's G1 tools: it can never draft a quote); the owner and the owner's phone are
  refused as senders. `POST /owner/instruction` is an `owner_message` whose identity comes from the server
  (`OWNER_PHONE`), never from the request; it has the owner's tools and every guardrail, and approves nothing.
- **Audio.** `POST /assisted/import-audio` takes the file's raw bytes (no multipart), at most 16 MiB counted while
  streaming; the format comes from the first bytes (Ogg/Opus, M4A, MP3, WAV, WebM). `agent.stt.transcribe_groq`
  (Groq Whisper, Hindi with a Hinglish prompt) is called directly, never the fake STT, off the event loop. A failed,
  empty or over-long transcript stores nothing and starts no run. Audio is held in memory for the request only;
  the transcript is stored as the message text. Gated by `audio_import_enabled()` (assisted mode + `STT_PROVIDER=groq`
  + a key), the same predicate `GET /capabilities` reports.
- **Duplicate protection.** Each submission carries a UUID `request_id`; a replay returns the first answer without
  a second run (audio: bound to sender + SHA-256 of the bytes; a transcription-only failure releases the id).
  Process-local: lost when the API restarts.
- **Approval and delivery lifecycle.** Approve re-runs the checks on the stored record (expiry, re-cost, G5, G7,
  G8), then records `awaiting_manual_send` and binds the recipient's registered consenting number
  (`MANUAL_WHATSAPP_CONTACTS`; party phones are never used). Each `POST /approvals/{id}/whatsapp-link` repeats those
  checks and returns `https://wa.me/<digits>?text=<exact approved text>`; a failure records `refused` (no link
  again). `POST /approvals/{id}/manual-sent` records `owner_confirmed_sent`: the owner's statement, not delivery
  proof. The binding is process-local: after a restart, draft and approve again.
- **Trust boundary.** The API binds `127.0.0.1`; in manual mode every route refuses a foreign `Host` or `Origin`
  (403) and CORS allows only the local dashboard. This is defence in depth, not authentication: a local, trusted
  demo, never exposed or tunnelled. `GET /capabilities` drives the dashboard; mock mode never imports or opens links.

## Agent parts and owners
| Part | File | Owner |
|---|---|---|
| Loop | `agent/loop.py` | Pallavi |
| LLM client (chat + structured extraction) | `agent/llm.py` | Pallavi |
| Tool registry | `agent/registry.py` | Pallavi |
| Memory (4 layers) | `agent/memory.py` + `AgentStore` | Pallavi + Tarang |
| Guardrails G1-G12 (G13-G15 in `agent/loop.py`) | `agent/guardrails.py` (+ tests) | Nipun |
| Read tools (STT, extract) | `agent/tools/read_tools.py`, `agent/stt.py` | Pallavi |
| Book tools | `agent/tools/book_tools.py` | Tarang |
| Math tools | `agent/tools/math_tools.py` -> `engine/` | Nipun |
| Action tools + templates | `agent/tools/action_tools.py`, `agent/templates.py` | Tarang |
| Human approval | `api/approvals.py` + dashboard Approvals screen | Tarang + Priyanshu |
| Trace viewer | `GET /runs`, `GET /runs/{id}/steps` + dashboard Agent activity | Tarang + Priyanshu |

## Memory
1. Working memory: the message list inside one run.
2. Conversation: last 5-10 messages with the same party (`store.recent_messages`).
3. Structured facts: rate book, freight rates, recipes, price history, deliveries -> reliability (`store`).
4. Notes: `MemoryNote` per party written by `remember_note`; shown and deletable on the dashboard.

## Guardrails (all in code)
| Id | Rule | Where |
|---|---|---|
| G1 | Tool allowlist per event kind (a supplier message can never reach `draft_quote`) | guardrails.ALLOWLIST, loop |
| G2 | Every tool input validated against a strict Pydantic schema | registry.run |
| G3 | External side effects only via `ApprovalRequest` | action_tools, approvals |
| G4 | Only the owner is messaged without approval | notify_owner |
| G5 | No quote below the walk-away price | guardrails.check_quote |
| G6 | Every number in an owner message came from a tool result or the input | guardrails.check_provenance |
| G7 | Outbound text never contains floor / walk-away / cost / margin | guardrails.check_outbound (twice) |
| G8 | Stale rates block a quote | guardrails.check_quote |
| G9 | Max 8 steps and 120k tokens per run, then hand to owner | loop |
| G10 | Outside text wrapped in `<untrusted_input>`; system prompt says it is data | memory, prompts/system.md |
| G11 | Missing -> question, never a default | engine, read_tools |
| G12 | Extracted rates unconfirmed until the owner confirms the read-back; `stage_rate` may file only a draft that `extract_quote` returned in the same run, unchanged | stage_rate, loop (stage check), `POST /rates/{id}/confirm`, webhook button |
| G13 | `draft_quote` only after `notify_owner` ran in the same run (the owner hears the light and suggested price first) | loop.check_owner_told |
| G14 | `draft_quote` price: runs inside `registry.run` after G1 and G2, on the validated input. A price that is not positive is refused (never replaced). If the owner's message names several prices, the draft is refused and the owner is asked. If the owner explicitly told us to quote exactly one price in their own message, that price is drafted: any different model price (the suggested one included) is replaced by the owner's price. With no owner price, the engine's suggested price is drafted: any other price is replaced by it. A replacement is noted on the tool result as `price_set`. The owner's price is read in code by the classifier shared with G15 (`agent/owner_price.classify_numbers`), which calls each number in the owner's message PRICE, QUANTITY or UNKNOWN. QUANTITY: a unit or product word right after it (pieces, pcs, nos, wala, brackets, or a word of any stored enquiry's product), or "qty N". PRICE: a price marker (at, @, rs, ₹, rupaye, rupees, rate, price, per piece, /pc, each, pe bhejo, rakho, and the Hindi forms), or a bare "quote N" / "N pe quote" with no product word after it. UNKNOWN otherwise. Only PRICE numbers that are not negated ("110 mat karo", "don't quote 110") and not the buyer's ("buyer ne 120 bola") count: "quote 500 brackets" names no price, "quote 500 brackets at 125" means 125, "quote 110 for 500 brackets" means 110. G5 still checks the drafted price, the owner's included ("quote 110" below the floor is refused, not swapped for a higher price) | loop.set_quote_price, owner_price |
| G15 | Enquiry scope: an owner message uses only the enquiry resolved in code (or one the owner named by id); when several fit, the owner is asked. A quantity in the message matches an enquiry only when the shared classifier calls it QUANTITY ("quote 110" never picks an enquiry of 110 pieces). A buyer message uses only that buyer's own enquiries | enquiry_resolution, loop.check_enquiry_scope |

## External services
| Service | Used for | Where | Key in `.env` | Live status (2026-12-12) |
|---|---|---|---|---|
| Gemini API (`google-genai` SDK) | Agent loop (function calling) and structured extraction | `agent/llm.py` | `GEMINI_API_KEY` | used live (`--live`, `--manual`) |
| Groq Whisper (`whisper-large-v3`) | Voice notes to text (`STT_PROVIDER=groq`); `fake` = canned transcripts | `agent/stt.py` | `STT_API_KEY` | used live for a WhatsApp voice note (`--manual`) |
| WhatsApp Cloud API | Webhook in, messages out (cloud mode) | `api/whatsapp.py` | `WHATSAPP_*` | code and tests only; not run live (no working credentials); every demo mode is dry run |
| WhatsApp Click-to-Chat (`wa.me`) | Manual mode: the owner's own WhatsApp opens with the approved text | `api/manual.py` | none | used live; the owner sends |
| CommodityPriceAPI (`https://api.commoditypriceapi.com/v3`) | Market benchmark for the owner (`market_price` tool, `GET /market`); never used in costing | `agent/market.py` | `COMMODITY_PRICE_API_KEY` | verified live earlier (HRC-STEEL benchmark retrieved and shown on the dashboard); availability to recheck |
| Frankfurter (`https://api.frankfurter.dev/v1`) | USD to INR for the market benchmark only | `agent/fx.py` | none (free, no key) | verified live earlier with the benchmark; off in tests |

Market prices: `GET /rates/latest?symbols=HRC-STEEL` (header `x-api-key`), cached 10 minutes because every successful
call counts against the monthly quota (Basic plan 8,000). On Basic, prices come in the symbol's own currency
(HRC-STEEL: USD per short ton; STEEL: CNY per tonne). `engine/market.py` converts to Rs/kg only with `quote=INR`
(Standard plan), an exchange rate the team sets (`MARKET_FX_INR_PER_USD`, wins if set), or the live ECB reference
rate from Frankfurter (`agent/fx.py`, https://api.frankfurter.dev/v1/latest, free, no key, cached 6 hours);
otherwise it says "not converted". Tests turn Frankfurter off (root `conftest.py`).

## Storage
`AgentStore` protocol (`agent/store.py`) with two implementations that pass the same contract tests:
`InMemoryStore` and `SqlStore` (`api/store_sql.py`, SQLAlchemy). The demo launcher always uses a new SQLite file
in `.demo-db/`. PostgreSQL (Supabase) record: the T3.1 store and the T3.5 price-history migration passed live
checks; after PR #41 (atomic delivery claim on PostgreSQL) a live Supabase run passed 32/32 checks: concurrent
delivery claims and approval decisions, persistence after reopening, atomic settings and costing-result updates,
stale compare-and-set rejection, row locking and rollback. Not verified on PostgreSQL: the Assisted WhatsApp
channels and delivery states (`manual_text`, `manual_voice`, `awaiting_manual_send`, `owner_confirmed_sent`;
stored as text with no schema change), tested on SQLite only.

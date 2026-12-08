# Architecture

```
 WhatsApp (supplier / transporter / buyer / owner)          Owner dashboard (web/)
        |  text, voice note, button                                |  enquiry, approve, settings
        v                                                          v
  api/whatsapp.py  --->  RawInput (kept for audit)  <---------  api/main.py  REST
        |                                                          |
        +-----------------------> AgentEvent <---------------------+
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
                                  owner approves (dashboard or WhatsApp button)
                                                                         v
                                  api/approvals.decide -> leak check again -> WhatsApp send
```

## The agent, in one paragraph
Every input becomes an `AgentEvent`. `run_agent` builds context from memory, offers Gemini only the tools allowed for
that event kind, and loops: Gemini asks for a tool (function call), code checks it against the guardrails, runs it, and
returns a `ToolResult` (function response). Gemini never computes numbers (the engine does) and never sends anything outside (it can only create an
approval request). Every step is stored as an `AgentStep`, which the dashboard shows as the agent's activity trace.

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
| G12 | Extracted rates unconfirmed until owner confirms the read-back | stage_rate, webhook button |
| G13 | `draft_quote` only after `notify_owner` ran in the same run (the owner hears the light and suggested price first) | loop.check_owner_told |
| G14 | `draft_quote` price: runs inside `registry.run` after G1 and G2, on the validated input. A price that is not positive is refused (never replaced). If the owner's message names several prices, the draft is refused and the owner is asked. If the owner explicitly told us to quote exactly one price in their own message, that price is drafted: any different model price (the suggested one included) is replaced by the owner's price. With no owner price, the engine's suggested price is drafted: any other price is replaced by it. A replacement is noted on the tool result as `price_set`. The owner's price is read in code by the classifier shared with G15 (`agent/owner_price.classify_numbers`), which calls each number in the owner's message PRICE, QUANTITY or UNKNOWN. QUANTITY: a unit or product word right after it (pieces, pcs, nos, wala, brackets, or a word of any stored enquiry's product), or "qty N". PRICE: a price marker (at, @, rs, ₹, rupaye, rupees, rate, price, per piece, /pc, each, pe bhejo, rakho, and the Hindi forms), or a bare "quote N" / "N pe quote" with no product word after it. UNKNOWN otherwise. Only PRICE numbers that are not negated ("110 mat karo", "don't quote 110") and not the buyer's ("buyer ne 120 bola") count: "quote 500 brackets" names no price, "quote 500 brackets at 125" means 125, "quote 110 for 500 brackets" means 110. G5 still checks the drafted price, the owner's included ("quote 110" below the floor is refused, not swapped for a higher price) | loop.set_quote_price, owner_price |
| G15 | Enquiry scope: an owner message uses only the enquiry resolved in code (or one the owner named by id); when several fit, the owner is asked. A quantity in the message matches an enquiry only when the shared classifier calls it QUANTITY ("quote 110" never picks an enquiry of 110 pieces). A buyer message uses only that buyer's own enquiries | enquiry_resolution, loop.check_enquiry_scope |

## External services
| Service | Used for | Where | Key in `.env` |
|---|---|---|---|
| Gemini API (`google-genai` SDK) | Agent loop (function calling) and structured extraction | `agent/llm.py` | `GEMINI_API_KEY` |
| CommodityPriceAPI (`https://api.commoditypriceapi.com/v3`) | Live steel benchmark (`market_price` tool, `GET /market`) | `agent/market.py` | `COMMODITY_PRICE_API_KEY` |
| WhatsApp Cloud API | Messages in and out | `api/whatsapp.py` | `WHATSAPP_*` |
| Frankfurter (`https://api.frankfurter.dev/v1`) | USD to INR for the market benchmark only | `agent/fx.py` | none (free, no key) |
| Speech-to-text provider | Voice notes to text | `agent/stt.py` | `STT_API_KEY` |

Market prices: `GET /rates/latest?symbols=HRC-STEEL` (header `x-api-key`), cached 10 minutes because every successful
call counts against the monthly quota (Basic plan 8,000). On Basic, prices come in the symbol's own currency
(HRC-STEEL: USD per short ton; STEEL: CNY per tonne). `engine/market.py` converts to Rs/kg only with `quote=INR`
(Standard plan), an exchange rate the team sets (`MARKET_FX_INR_PER_USD`, wins if set), or the live ECB reference
rate from Frankfurter (`agent/fx.py`, https://api.frankfurter.dev/v1/latest, free, no key, cached 6 hours);
otherwise it says "not converted". Tests turn Frankfurter off (root `conftest.py`).

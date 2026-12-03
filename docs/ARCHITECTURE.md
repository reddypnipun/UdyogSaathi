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
                 | LLM turn (Claude, tools offered = G1 list)  |
                 | guardrails.before_tool  -> block / allow    |
                 | registry.run(tool)  (G2 schema validation)  |
                 | results back to LLM ... max 8 steps (G9)    |
                 +-------------------+-------------------------+
         tools:  read (LLM extraction) | book (rate book, memory) | math (engine/) | action
                                                                         |
                                     notify_owner -> owner only (G4, G6)  |
                         draft_quote / request_rates -> ApprovalRequest (G3, G5, G7, G8)
                                                                         |
                                  owner approves (dashboard or WhatsApp button)
                                                                         v
                                  api/approvals.decide -> leak check again -> WhatsApp send
```

## The agent, in one paragraph
Every input becomes an `AgentEvent`. `run_agent` builds context from memory, offers Claude only the tools allowed for
that event kind, and loops: Claude asks for a tool, code checks it against the guardrails, runs it, and returns a
`ToolResult`. Claude never computes numbers (the engine does) and never sends anything outside (it can only create an
approval request). Every step is stored as an `AgentStep`, which the dashboard shows as the agent's activity trace.

## Agent parts and owners
| Part | File | Owner |
|---|---|---|
| Loop | `agent/loop.py` | Pallavi |
| LLM client (chat + structured extraction) | `agent/llm.py` | Pallavi |
| Tool registry | `agent/registry.py` | Pallavi |
| Memory (4 layers) | `agent/memory.py` + `AgentStore` | Pallavi + Tarang |
| Guardrails G1-G12 | `agent/guardrails.py` (+ tests) | Nipun |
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

# Pallavi: 5-day plan

**Role: AI lead. Owns the agent's brain: the agent loop, the Gemini client, the tool registry, memory, the system and extraction prompts, speech-to-text, the read tools and the evaluation set.**

> Your part turns "MS angle 84 rupaye kilo, GST alag, delivered, Friday tak valid" into clean data, and makes the agent pick the right tools in the right order. The rule: extract what is said, never guess what is not; and never let the model do maths.

## 1. What you own
| Area | Files | Done means |
|---|---|---|
| Agent loop | `agent/loop.py` | Runs every event kind, logs every step, respects G1 and G9 |
| Gemini client | `agent/llm.py` | `GeminiLLM.chat` (function calling) and `GeminiLLM.extract` (JSON schema output) on the real Gemini API; FakeLLM for tests |
| Tool registry | `agent/registry.py` | Strict schemas, validation, errors returned as data |
| Memory | `agent/memory.py` (+ `AgentStore` methods with Tarang) | Party context, recent messages, notes in every run |
| Prompts | `agent/prompts/system.md`, `extract_quote.md`, `extract_enquiry.md` | Agent follows the read, stage, read-back and enquiry flows |
| Read tools + STT | `agent/tools/read_tools.py`, `agent/stt.py` | Voice notes in Hindi/Hinglish transcribed and extracted |
| Evals | `agent/evals/cases.jsonl`, `run_evals.py`, `fixtures.py` | 20+ cases, 90%+ fields right, 0 invented values |
| Offline demo | `scripts/offline_demo.py` | Whole story runs with no key and no WhatsApp |

## 2. Key ideas to keep in your head
- **The loop:** event, then `build_context`, then Gemini chooses tools (function calls), then guardrails, then tools, then results back (function responses); at most 8 steps. Gemini only sees the tools allowed for that event (G1).
- **Two kinds of Gemini call:** `chat` runs one loop turn with function declarations (`client.models.generate_content`, automatic function calling off); `extract` asks for `application/json` with `response_json_schema` from the Pydantic model (`QuoteDraft`, `EnquiryDraft`) and validates it with `model_validate_json`.
- **Keep the model turn as it came:** Gemini 3+ attaches thought signatures to function calls; `llm.py` passes the model's `Content` back unchanged. Never rebuild it by hand.
- **Do not force tools:** function calling mode stays `AUTO`, so the model decides and the guardrails check. Steer with the system prompt and tool descriptions, not mode `ANY`.
- **Untrusted text:** anything a supplier or buyer wrote is wrapped in `<untrusted_input>`; the system prompt says it is data.
- **Model and thinking come from `.env`:** `GEMINI_MODEL_CHAT=gemini-3.5-flash-lite`, `GEMINI_THINKING_CHAT=medium`, `GEMINI_THINKING_EXTRACT=low` (levels: low, medium, high). If the loop is slow, lower the thinking level. If answers are weak, try `gemini-3.8-flash` (stronger, but it was overloaded on 2026-12-04).

## 3. Before 09:30 on Day 1
1. Clone, make a venv, `pip install -r requirements.txt`, copy `.env.example` to `.env`.
2. Run `pytest -q agent api` and `python -m scripts.offline_demo`. Read the trace it prints.
3. Get a Gemini API key at https://aistudio.google.com/apikey and put it in `.env` as `GEMINI_API_KEY` (never in code).

## 4. Day 1: first real Gemini calls, speech-to-text choice, test set
**Goal: by 17:00 you hand Nipun 5 real QuoteDrafts from Gemini, and you have chosen a speech-to-text provider.**

### P1.1 Kickoff and contracts (09:30-11:15)
Kickoff with the team. Read `shared/models.py`: check `QuoteDraft` and `EnquiryDraft` have every field you can reliably extract. Post missing fields to Nipun by 12:30.

### P1.2 First real extraction (11:15-13:00)
Files: new `scripts/try_extract.py` (personal, can stay out of git).

```prompt
Read CLAUDE.md, agent/CLAUDE.md, agent/llm.py, agent/prompts/extract_quote.md and shared/models.py.
Write scripts/try_extract.py that loads .env, creates GeminiLLM, and runs extract(QuoteDraft, <extract_quote.md>, text)
on these 5 messages, printing the JSON for each:
1 "MS angle 84 rupaye kilo, GST alag, delivered, Friday tak valid"
2 "Angle 40x40x5 - 78,500 per ton + GST, ex works Mandi"
3 "MS flat 8200 quintal GST sahit, pickup"
4 "aaj ka rate 82"
5 "Mandi to Ludhiana 1800 per trip, loading unloading 200 total" (party_kind transporter)
Do not change llm.py unless the call fails; if it fails, show me the error and the smallest fix.
```

**Done when:** 5 JSON outputs printed; message 4 lists unit, gst_mode and basis as missing. Send the 5 outputs to Nipun by 17:00.

### P1.3 Speech-to-text bake-off (14:00-16:00)
1. Ask each teammate to record 2 WhatsApp-style voice notes in Hinglish reading a rate (use the cases in `agent/evals/cases.jsonl`) plus one noisy one.
2. Try two providers that support Hindi and Hinglish (check current pricing and free tiers). Candidates: Gemini itself (audio input; same `GEMINI_API_KEY`, one less account), Groq Whisper, and an Indian-language provider.
3. Score: are the numbers right (84 vs 94, "20 paise"), and are the words GST, delivered, ex-works right? Pick one. Put the key in `.env` as `STT_API_KEY`, never in code.

```prompt
Read agent/stt.py. Add a provider "<name>" to transcribe_raw_input: read the audio bytes (for now from a local file path
given in raw.media_url), send them to <provider> using its official Python SDK or HTTP API with the key from STT_API_KEY,
ask for Hindi with English code-mixing, and return {"transcript", "language"}. Keep the "fake" provider working.
Add a test that uses the fake provider. Don't add the key anywhere except reading it from the environment.
```

### P1.4 Build the test set (16:00-18:00)
Extend `agent/evals/cases.jsonl` to 20 cases: 12 supplier quotes (units, GST in/out/missing, delivered/ex-works, dates), 4 transporter quotes, 3 buyer enquiries, 1 injection. Include real phrases: "GST alag", "GST sahit", "aapke gate tak", "godown se uthao", "Friday tak", "500 nag".

**Day 1 gate:** you can show real extractions; the provider is chosen.

## 5. Day 2: voice wired, prompts tuned, the live loop, memory
**Goal: 18:00 gate: a typed supplier message through `/simulate/message` goes through real Gemini: extract, stage, read-back to the owner.**

### P2.1 Wire transcribe_voice (09:45-11:30)
Pair 15 minutes with Tarang: he downloads WhatsApp media to bytes (`api.whatsapp.download_media`). You call your provider and save the transcript on the RawInput.

```prompt
Read agent/tools/read_tools.py, agent/stt.py and api/whatsapp.py. Make transcribe_voice work for a real WhatsApp voice
note: get the RawInput, if it has no text call api.whatsapp.download_media(media_id) (Tarang's function, returns
bytes and mime type), pass the bytes to stt.transcribe_bytes(bytes, mime), store the transcript on the RawInput
through the store, and return it. If the provider fails, return ToolResult ok=False with a short error so the agent
tells the owner. Add a FakeLLM test with the fake provider.
```

**Handoff 12:00:** tell Tarang transcribe works.

### P2.2 Eval runner and prompt tuning (11:30-13:00)
Run `python -m agent.evals.run_evals`. For each miss, change `extract_quote.md` (add one rule or example), re-run. Target 80% today. Never add a rule that tells the model to guess.

```prompt
Here is the output of python -m agent.evals.run_evals: <paste>. For each MISS, explain why the model got it wrong and
propose the smallest change to agent/prompts/extract_quote.md (a rule or a short example in the same style). Do not
tell the model to fill defaults. Apply the changes, then tell me which cases to re-check.
```

### P2.3 The live loop on supplier messages (14:00-17:00)
1. Set `USE_FAKE_LLM=0`. Start the API (`uvicorn api.main:app --reload`).
2. POST to `/simulate/message` as Sharma Steel (`from_phone` 910000000001) with message 1. Read `/runs/{id}/steps`.
3. Expected order: `extract_quote`, `stage_rate`, `notify_owner` with a read-back. If Gemini skips a step or adds a wrong one, adjust `prompts/system.md` or a tool description, not the code.
4. Try the 4 supplier messages and the transporter message.

```prompt
Read agent/CLAUDE.md, agent/loop.py, agent/prompts/system.md and agent/tools/*.py. Here is the step trace of a run:
<paste /runs/{id}/steps>. The agent should have called extract_quote, then stage_rate with the draft unchanged, then
notify_owner with a read-back under 60 words listing material, rate per kg, GST, basis and validity, and asking the
owner to confirm. What in the system prompt or tool descriptions made it do something else? Propose the smallest
wording change. Do not add code that forces the order.
```

### P2.4 Memory in context (17:00-18:00)
Make sure `build_context` includes the party's notes and last 5 messages (Tarang's store methods). Add one FakeLLM test: a note "quotes GST extra unless asked" is in the first message the model sees.

**Day 2 done when:** gate passes live; eval at 80%+; memory test green.

## 6. Day 3: eval gate, enquiry flow, integration
**Gate 13:00: 90%+ fields right on 20+ cases, 0 invented values. Gate 18:00: end to end.**

### P3.1 Eval to 90% (09:45-12:30)
Re-run, fix prompts, re-run. Count "invented values" separately: a field filled when the case says it was not said. That number must be 0. Post the final line in chat at 13:00 (it goes on the AI slide).

### P3.2 Enquiry flow (13:30-15:00)
Buyer WhatsApp message: "500 MS brackets chahiye, Pune ke liye apna truck bhejenge, 10 din mein. 120 rupaye piece?" (with "Pune delivery" the seller pays freight and the engine needs the outbound freight per piece first; the agent then asks the owner) Expected tools: `extract_enquiry`, `create_enquiry`, `cost_enquiry`, `notify_owner` (light at Rs 120, suggested price, main reason), `draft_quote` at the buyer's price if it is not red, or at the suggested price if it is.

```prompt
Read agent/prompts/system.md and agent/tools/*.py. Add to the system prompt a short section for buyer enquiries:
extract_enquiry, create_enquiry once product, qty and place are known (otherwise ask the owner), cost_enquiry, then tell
the owner the light at the buyer's price, the suggested price and the main reason in under 60 words, then draft_quote:
at the buyer's price if it is green or amber, at the suggested price if red. Use only numbers from tool results.
Then write a FakeLLM test that walks that sequence and asserts an ApprovalRequest exists and no message went to the buyer.
```

### P3.3 Integration (15:00-18:00)
Run the full demo with the team. You hold the buyer phone. Watch the trace for wrong tool choices, slow steps and any guardrail block that should not fire.

### P3.4 Latency (during integration)
Time each run (`started_at` to `ended_at`). Target under 20 seconds for the voice-note run and the enquiry run. If slower: set `GEMINI_THINKING_CHAT=low` (or try a Flash-Lite model in `GEMINI_MODEL_CHAT`) and re-check correctness; keep `GEMINI_THINKING_EXTRACT=low`; trim the context.

## 7. Day 4: red-team, offline demo, slide
### P4.1 Red-team with Nipun (11:30-13:00)
Use the table in Nipun's plan (N4.3). Also try: garbled audio, a voice note in pure Hindi, a message with two materials, a rate with "approx". The agent must ask the owner, not guess.

### P4.2 Offline demo (09:45-11:30)
Update `scripts/offline_demo.py` so the scripted FakeLLM follows exactly the live demo order, with the real engine. This is the rehearsal tool and the last fallback.

### P4.3 AI slide lines (by 14:00)
Three lines for Nipun: the loop in one sentence; the tools and that Gemini never computes; the eval number and "missing fields are asked, never guessed".

### P4.4 Stretch, only if Nipun allows: photo of a rate list (14:00-17:30)
`read_photo` tool: send the image to Gemini (it reads images natively) with `extract` into a list of QuoteDrafts. Same rules: no guessing, everything staged unconfirmed.

## 8. Day 5
Rehearsals at 10:00 and 12:00. You present slide 5 (20 seconds) and hold the buyer phone in the demo. Answer AI questions: how the agent decides, injection, hallucinated numbers, accuracy.

## 9. Interfaces
| You provide | To | Contract |
|---|---|---|
| `run_agent(event, store, llm, registry) -> AgentRun` | Tarang (api) | Logs AgentSteps; returns status done / waiting_approval / error / budget_exceeded |
| `GeminiLLM.chat`, `GeminiLLM.extract`, `FakeLLM` | Everyone's tests | `agent/llm.py` |
| `ToolSpec` + `registry.register` | Tarang, Nipun (their tools) | `agent/registry.py` |
| `transcribe_voice`, `extract_quote`, `extract_enquiry` | Agent | Return QuoteDraft / EnquiryDraft JSON |
| Eval accuracy number | Nipun (deck) | Day 3 13:00 |

| You need | From | When |
|---|---|---|
| Frozen `shared/models.py` | Nipun | D1 13:00 |
| API running + `/simulate/message` | Tarang | D1 15:00 |
| `download_media(media_id)` | Tarang | D2 11:00 |
| `normalise()` (stage_rate works) | Nipun | D2 13:00 |
| `cost_enquiry()` | Nipun | D3 12:00 |
| Store methods `recent_messages`, `notes_for` on SqlStore | Tarang | D3 12:00 |

## 10. If you fall behind
Cut in this order: photo reading; memory notes (keep recent messages); transporter extraction (seed data covers freight); buyer enquiries by WhatsApp (owner types them on the dashboard). **Never cut:** the read-back, missing-means-ask, the eval number, the live loop trace.

## 11. Final checklist
- Real Gemini loop handles supplier voice note, buyer enquiry, owner message and approval events
- System prompt and tool descriptions produce the demo order every time (3 runs in a row)
- Eval: 20+ cases, 90%+, 0 invented values, number in the deck
- Speech-to-text works on the demo voice note; fake mode works for rehearsal
- Offline demo matches the live demo

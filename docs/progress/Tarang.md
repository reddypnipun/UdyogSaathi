# Tarang: progress

Plan: `docs/plan/Tarang.md`. Last updated: 2026-12-12, branch `tarang/assisted-whatsapp` (feature freeze).

## Assisted WhatsApp (branch `tarang/assisted-whatsapp`; all four batches committed, not yet on `main`)
Why: Meta WhatsApp Cloud API credentials never worked, so real WhatsApp is used by hand: the owner imports what
arrived on their own WhatsApp and sends approved messages themselves. Launcher: `python -m scripts.demo_server
--manual`. Operator guide: `docs/demo/DEMO_OPS.md`. Contracts: `docs/CONTRACTS.md` section 4 and the route table.
- DONE Batch 1 (a89292a) text imports: `POST /assisted/import` (same-day written message, owner picks the sender from
  the party book; channel `manual_text`; always an `inbound_message`, never the owner; UUID request id, replay,
  409/500/503 rules). Approved by Nipun (`Channel.manual_text`).
- DONE Batch 2 (e873da0) manual outbound: `WHATSAPP_OUTBOUND_MODE=manual`; the app never sends. Approve records
  `awaiting_manual_send` and binds the registered consenting contact (`MANUAL_WHATSAPP_CONTACTS`); every
  `POST /approvals/{id}/whatsapp-link` re-runs the approval-time checks (expiry, re-cost, G5, G7, G8) and a failure
  records `refused`; `POST /approvals/{id}/manual-sent` records `owner_confirmed_sent` (the owner's word, not
  verified). Local request boundary (Host/Origin, 403). Approved by Nipun (`DeliveryStatus` values, store moves).
- DONE Batch 3 (20b36a7) dashboard and owner instructions: `GET /capabilities` (each flag = its route's gate);
  Import & instruct page; Approve & open WhatsApp; waiting-to-send list with "I've sent it"; `POST
  /owner/instruction` (one `owner_message` run, channel `dashboard`, owner identity from the server only). Done after
  Priyanshu's handover of the web files. Corrections R1/R2 and two reliability fixes (retry state, new-tab links,
  outcome-unknown wording) included.
- DONE Batch 4 (d089ed0) voice notes: `POST /assisted/import-audio` (raw body, 16 MiB
  cap while streaming, format from the first bytes: Ogg/Opus, M4A, MP3, WAV, WebM), real Groq only
  (`agent.stt.transcribe_groq`, no fake fallback), channel `manual_voice` counted as spoken (`is_written` now an
  allowlist of written channels), so a confirmed voice rate stays non-firm/verbal and keeps its buffer; audio kept in
  memory only; idempotency bound to sender + audio hash. Approved by Nipun (`Channel.manual_voice`) and Pallavi (read
  tools, STT use). Review corrections: 409 "still being transcribed" classified as in progress; no-speech guidance no
  longer suggests retyping a spoken quote as text.
- Confirmed by automated tests (2026-12-12, final regression): backend `python -m pytest -q agent api engine` 2409 passed, 5 skipped
  (four InMemoryStore persistence cases, one Windows symlink case), no warnings; frontend `npm test` 73 passed,
  `npm run lint`, `npx tsc --noEmit`, `npm run build` clean. Tests never call Gemini, Groq or WhatsApp.
- Checked live by hand (`--manual`, live Gemini; acceptance runs, not repeatable tests): text imports with
  extraction and costing; Click-to-Chat links opened and sent by the owner, then marked sent; dashboard
  integration; owner instructions; an unsafe Rs 110 quote declined and a valid Rs 125 quote held for approval; a
  real WhatsApp voice note transcribed by Groq, kept as a spoken (`manual_voice`) rate. Captured guardrail evidence:
  the agent called `stage_rate` with a draft that was not the unchanged `extract_quote` result of that run; G12's
  stage check in `agent/loop.py` refused it, and the agent then recovered and the run completed. A live agent is
  not deterministic, so the demo shows this capture and never promises to reproduce it.
- Still to verify live: the browser timeout and retry under a genuinely slow Groq + Gemini run; three clean
  `--manual` rehearsals on fresh databases.
- Limitations (documented, not defects): same-day imports only (`received_at` = import time); the owner picks the
  sender (not webhook-verified); messages copied or voice notes saved from WhatsApp by hand; Gemini and Groq are cloud
  services; transcripts can be wrong; duplicate protection and recipient binding are process-local (lost on
  restart); local, trusted demo only (no login, no tunnel); no automatic or verified delivery; Groq + Gemini can pass
  the dashboard's 3-minute timeout (then "outcome unknown", safe retry). `--live`/`--offline` do not force
  `ASSISTED_ENABLED=0` (keep it 0 in `.env`).
- Docs (2026-12-12, authorized by Nipun and Priyanshu): README, `docs/ARCHITECTURE.md`, `docs/demo/DEMO_SCRIPT.md`
  (Assisted main path, provider-failure fallback, simulated script kept), `docs/demo/DEMO_OPS.md` (all three
  modes), `web/README.md` updated for the Assisted flow.
- Next: PR review and merge of the branch; three clean `--manual` rehearsals.

## Earlier work: done on `main` (Day 4 snapshot: 1650 passed, 5 skipped at 31fd88d)
- T1.4 webhook hardening (signature check, dedupe, fast 200, masked phones); T2.1 media download; T2.2 text and
  button sends, owner notifications, read-back buttons; T2.3 SqlStore (same contract tests as InMemoryStore);
  T2.4 live routes; T3.1 SqlStore on `DATABASE_URL`; T3.2 action tools; T3.3/T3.5 engine wiring, settings, alerts.
- T3.4 approval lifecycle (idempotent decide, leak/expiry/re-cost checks, delivery records, run settlement) and
  T4.1 simulated transport (`/simulate/message`, `/simulate/button`, `/simulate/outbox`): PR #32.
- Fixes after integration: agent-unavailable 503 and settled run summaries (PR #34); dashboard integration
  hardening (PR #35). Simulated WhatsApp workflow passed manual acceptance with live Gemini and fake STT.
- PostgreSQL (Supabase), checked live: the T3.1 store (schema, seed, protocol methods) and the T3.5 price-history
  migration at 751fd51; then PR #41 fixed the atomic delivery claim on PostgreSQL, and a live Supabase run passed
  32/32 checks: concurrent delivery claims and approval decisions, persistence after reopening, atomic settings and
  costing-result updates, stale compare-and-set rejection, row locking and transaction rollback.
- T2.5 CommodityPriceAPI, checked live: the HRC-STEEL benchmark was retrieved from the live service, converted to
  INR through Frankfurter and shown on the dashboard. Information only, never a supplier quote or costing input.

## Earlier work: merged later (PR #40 demo readiness, PR #39 enquiry deadline, PR #43 final correctness fixes)
- T4.2/T4.5 demo launcher and non-destructive reset: `python -m scripts.demo_server --live | --offline`.
  New seeded SQLite file per launch in `.demo-db/`, safety flags forced, 127.0.0.1 only, one worker, no reload.
  Tests: `api/tests/test_demo_server.py` (20). Offline localhost smoke test passed (health and seeded routes).
- `docs/demo/DEMO_OPS.md`: start, reset, recovery and honesty notes for the backend.
- `create_enquiry` stores the buyer's deadline (PR #39); Pallavi added `deadline` to `ENQUIRY_FIELDS` (PR #33).

## Not done / not verified
- Real Meta WhatsApp Cloud API: blocked (no working app credentials). Replaced for the demo by Assisted WhatsApp
  (`--manual`, above); the simulated transport (`--live`) stays as the fallback.
- Cloud deployment and a public URL: not done, by decision (the API has no login; demo runs on localhost).
- CommodityPriceAPI and Frankfurter: current provider availability not rechecked since the earlier live check.
  Without a key `GET /market` answers 503 "not configured" and the Rate book hides the card.
- Live PostgreSQL: the new Assisted WhatsApp channels and delivery states (`manual_text`, `manual_voice`,
  `awaiting_manual_send`, `owner_confirmed_sent`; stored as text, no schema change) are tested on SQLite only.
- T4.3 architecture slide lines: not done. Guardrail evidence exists from the live `--manual` acceptance (Rs 110
  declined; the G12 stage refusal and recovery above), captured during testing.
- T4.5 three clean runs, freeze; Day 5 rehearsals: not done (feature freeze declared 2026-12-12).
- T4.4 scheduled rate requests (stretch): not started.

## How to check it works
- `python -m pytest -q agent api engine`; in `web/`: `npm test`, `npm run lint`, `npx tsc --noEmit`, `npm run build`
- `python -m scripts.demo_server --offline`, then `curl -s http://127.0.0.1:8000/health` and `/capabilities`

## Changed by Nipun's Claude (2026-12-08, branch `nipun/finish-blocked-dec8`, please review)
- `api/deps.py`: `_fake_llm()` now returns an OfflineLLM (a FakeLLM subclass, stateless). On `enquiry_created` it
  calls `cost_enquiry` once and ends; every other event ends at once, as before. It never drafts or sends. Unused
  `datetime.date` import removed. Test: `api/tests/test_offline_enquiry.py` (memory and SQLite).

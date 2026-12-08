# Tarang: progress

Plan: `docs/plan/Tarang.md`. Last updated: Day 4 (2026-12-08), branch `tarang/T4.2-T4.5-demo-readiness`.

## Done (on `main`, tests green: 1650 passed, 5 skipped at 31fd88d before this branch)
- T1.4 webhook hardening (signature check, dedupe, fast 200, masked phones); T2.1 media download; T2.2 text and
  button sends, owner notifications, read-back buttons; T2.3 SqlStore (same contract tests as InMemoryStore);
  T2.4 live routes; T3.1 SqlStore on `DATABASE_URL`; T3.2 action tools; T3.3/T3.5 engine wiring, settings, alerts.
- T3.4 approval lifecycle (idempotent decide, leak/expiry/re-cost checks, delivery records, run settlement) and
  T4.1 simulated transport (`/simulate/message`, `/simulate/button`, `/simulate/outbox`): PR #32.
- Fixes after integration: agent-unavailable 503 and settled run summaries (PR #34); dashboard integration
  hardening (PR #35). Simulated WhatsApp workflow passed manual acceptance with live Gemini and fake STT.
- PostgreSQL (Supabase): T3.1 store and the T3.5 price-history migration verified live (see CONTRACTS section 3).

## This branch (not merged yet)
- T4.2/T4.5 demo launcher and non-destructive reset: `python -m scripts.demo_server --live | --offline`.
  New seeded SQLite file per launch in `.demo-db/`, safety flags forced, 127.0.0.1 only, one worker, no reload.
  Tests: `api/tests/test_demo_server.py` (20). Offline localhost smoke test passed (health and seeded routes).
- `docs/demo/DEMO_OPS.md`: start, reset, recovery and honesty notes for the backend.

## Elsewhere, not on main
- `create_enquiry` stores the buyer's deadline: branch `tarang/P4-create-enquiry-deadline` (pushed, PR pending).
  Pallavi then adds `deadline` to `ENQUIRY_FIELDS` (PR #33).

## Not done / not verified
- Real Meta WhatsApp: blocked (no working app credentials); the demo uses the simulated transport.
- Cloud deployment and a public URL: not done, by decision (the API has no login; demo runs on localhost).
- T2.5 live CommodityPriceAPI: not verified (no key configured). `GET /market` answers 503 "not configured".
- Live PostgreSQL: `save_settings_and_results` (row lock, compare-and-set, rollback) and `approval_deliveries` /
  `record_delivery` are tested on SQLite only.
- T4.3 architecture slide lines and a real guardrail-block trace screenshot: not done.
- T4.5 three clean runs with Priyanshu, freeze; Day 5 rehearsals: not done.
- T4.4 scheduled rate requests (stretch): not started.

## Next step
1. Merge this branch; Priyanshu points `web/.env.local` at the launcher's values.
2. Live-Gemini run on a fresh database for the T4.3 trace (owner "quote 110" -> G5), then three clean runs.

## How to check it works
- `python -m pytest -q agent api engine`
- `python -m scripts.demo_server --offline`, then `curl -s http://127.0.0.1:8000/health`

## Changed by Nipun's Claude (2026-12-08, branch `nipun/finish-blocked-dec8`, please review)
- `api/deps.py`: `_fake_llm()` now returns an OfflineLLM (a FakeLLM subclass, stateless). On `enquiry_created` it
  calls `cost_enquiry` once and ends; every other event ends at once, as before. It never drafts or sends. Unused
  `datetime.date` import removed. Test: `api/tests/test_offline_enquiry.py` (memory and SQLite).

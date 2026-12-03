# api/ - Tarang's Claude

FastAPI app (`main.py`), WhatsApp gateway (`whatsapp.py`), approvals (`approvals.py`), wiring (`deps.py`).
- Route paths and response shapes are a contract with `web/` (see `docs/CONTRACTS.md` and `web/mock/*.json`).
- `approvals.decide` is the ONLY place that sends to a non-owner. It re-runs the G7 leak check right before sending.
- WhatsApp: verify the webhook signature (X-Hub-Signature-256 with WHATSAPP_APP_SECRET), dedupe message ids, answer
  200 fast and run the agent in a background task. Button replies are handled deterministically (no LLM):
  `confirm_rate:<id>`, `approve:<id>`, `reject:<id>`, and only from OWNER_PHONE.
- `WHATSAPP_DRY_RUN=1` must keep working: tests and CI never call Meta.
- Storage goes behind the `AgentStore` protocol (`agent/store.py`). SqlStore must pass the same tests as InMemoryStore.
- Secrets only from env. Never log tokens or full phone numbers (mask all but the last 4 digits).
- `/simulate/message` is the demo safety net: it must take exactly the same path as a real WhatsApp message.

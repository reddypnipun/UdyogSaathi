# Environment-variable inventory

Every variable the code on `main` (`d7d8f96`) actually reads, found with a search of `os.getenv` / `os.environ` /
`process.env` outside tests on 2026-12-14. Nothing here is invented: variables for functionality that is not merged
yet are listed separately as **pending** and have no names until the backend defines them.

Classes: **Required** (the feature refuses or the server will not start without it), **Optional** (has a safe
default), **Dev-only** (must stay off or unset on any hosted service), **Build** (compiled into the dashboard).
"Secret" = keep only in `.env` locally or the host's secret store (Render `sync: false`), never in git or logs.

## API (`api/`, `agent/`, `engine/`)

| Variable | Class | Secret | Default | Hosted staging value | Notes |
|---|---|---|---|---|---|
| `DATABASE_URL` | Required (hosted) | yes | empty = in-memory store | Supabase pooler URL | Empty = data lost on restart. A configured DB that fails to open stops the server (never falls back). `postgres://` accepted. |
| `USE_FAKE_LLM` | Optional | no | 0 | 1 for the first smoke, then 0 | 1 = scripted FakeLLM, no API calls |
| `GEMINI_API_KEY` | Required when `USE_FAKE_LLM=0` | yes | empty | dashboard | Agent refuses with 503 without it |
| `GEMINI_MODEL_CHAT`, `GEMINI_MODEL_EXTRACT` | Optional | no | `gemini-3.5-flash-lite` | default | |
| `GEMINI_THINKING_CHAT`, `GEMINI_THINKING_EXTRACT` | Optional | no | medium / low | default | |
| `WHATSAPP_DRY_RUN` | Optional | no | dry run unless exactly 0 | **1** | 0 sends real messages: only with a release decision |
| `WHATSAPP_OUTBOUND_MODE` | Optional | no | cloud | see RUNBOOK | `cloud` / `manual`; any other value blocks all sending |
| `WHATSAPP_TOKEN`, `WHATSAPP_APP_SECRET` | Required for Cloud API | yes | empty | unset | Not used in manual mode |
| `WHATSAPP_PHONE_NUMBER_ID` | Required for Cloud API | no (but private) | empty | unset | |
| `WHATSAPP_VERIFY_TOKEN` | Required for the webhook | yes | example placeholder | unset | |
| `WHATSAPP_GRAPH_URL` | Optional | no | Graph v21.0 | default | |
| `MANUAL_WHATSAPP_CONTACTS` | Optional (manual mode) | private (real numbers) | empty | unset | Replaced by per-workspace contacts in 5.6 |
| `OWNER_PHONE` | Required for owner messages | private | empty | dashboard | Becomes per-workspace in the hosted design |
| `UNIT_NAME` | Required for quotes / rate requests | no | demo name | per business | Becomes per-workspace in the hosted design |
| `SIMULATE_ENABLED` | **Dev-only** | no | 0 | **0** | `/simulate` has no login |
| `ASSISTED_ENABLED` | Dev-only (today) | no | 0 | 0 | Only with dry run; local tool |
| `LOCAL_MEDIA_ENABLED` | **Dev-only** | no | 0 | **0** | Reads `samples/voice` |
| `STT_PROVIDER` | Optional | no | fake | fake | `groq` needs `STT_API_KEY` |
| `STT_API_KEY` | Required for `groq` | yes | empty | unset | |
| `COMMODITY_PRICE_API_KEY` | Optional | yes | empty = "not configured" | unset | `/market` answers 503 without it |
| `COMMODITY_PRICE_API_URL`, `MARKET_STEEL_SYMBOL`, `COMMODITY_PRICE_QUOTE`, `MARKET_CACHE_SECONDS` | Optional | no | see `.env.example` | default | |
| `MARKET_FX_INR_PER_USD`, `MARKET_FX_SOURCE`, `FRANKFURTER_API_URL`, `MARKET_FX_CACHE_SECONDS` | Optional | no | frankfurter, 6 h cache | `off` until market prices are wanted | |
| `EVAL_PACE_S` | Dev-only | no | 13 | unset | Evals script only |
| `PORT` | Set by the host | no | 8000 in the image | Render sets 10000 | Read by the image's start command, not by Python |

## Dashboard (`web/`, build time)

| Variable | Class | Default | Hosted value | Notes |
|---|---|---|---|---|
| `NEXT_PUBLIC_API_URL` | Build | `http://localhost:8000` | see RUNBOOK "Same-origin routing" | Public by definition |
| `NEXT_PUBLIC_USE_MOCKS` | Build | unset (0) | **0** | 1 = answers from `web/mock` |
| `NEXT_PUBLIC_MOCK_MODE` | Build, dev-only | unset | unset | mocks only |
| `NEXT_PUBLIC_SIM_OWNER_PHONE` | Build, dev-only | unset | unset | simulate panel only; would publish a number in the bundle |
| `PORT`, `HOSTNAME` | Set by the host / image | 3000, 0.0.0.0 | Render sets `PORT` | |

## Local Compose only (`compose.yaml`, not read by the app)

`UDYOG_API_PORT`, `UDYOG_WEB_PORT`, `UDYOG_SIMULATE`, `UDYOG_PG_PASSWORD` (see `docs/DOCKER.md`).

## Pending: defined by backend milestones that are not merged (no names invented here)

| Need | From milestone | Why it matters for deployment |
|---|---|---|
| Hosted-execution switch (fail-closed boundary) | 5.3 | Must stay off until 5.12 acceptance |
| Session secret / cookie settings, CSRF | 5.4 | Secure cookies behind Render's TLS proxy; secret per environment |
| Control-plane (auth) database URL with a restricted role | 5.4 | Separate credentials from workspace storage |
| Administrative (migration) database URL | 5.3 / 5.10 | Direct connection, used only by a manual migration step |
| Restricted runtime role credentials, PgBouncer settings | 5.2 / 5.3 | Pooler-compatible runtime connections |
| Operator / registration settings | 5.4 / 5.5 | Public registration is out of scope until 5.13 |

## Development vs production separation

- Local: `.env` (gitignored) or `compose.yaml` (offline values, no keys). Staging and production: the host's secret
  store only, one set per environment, never copied between them.
- Dev-only switches (`SIMULATE_ENABLED`, `LOCAL_MEDIA_ENABLED`, `NEXT_PUBLIC_USE_MOCKS`, `NEXT_PUBLIC_SIM_OWNER_PHONE`)
  must be 0 / unset on every hosted service; the staging checklist verifies it through `/capabilities`.
- Separate Supabase projects (or at least separate databases and roles) for staging and production.

# Hosted environment variables

Owner: Nipun (infrastructure). Use with `docs/deploy/RUNBOOK.md`. `deploy/render.yaml` is a staging preparation
template, not an approved deployment. Normal `api.main:app` has a hard-coded closed hosted activation guard.

| Variable | Location | Required behavior |
|---|---|---|
| `STORAGE_MODE=hosted` | API runtime | Selects hosted behavior, but cannot override the code activation guard. Omit for local mode. |
| `UDYOG_PUBLIC_ORIGINS` | API runtime | Exact HTTPS public web origin, no wildcard; local disposable acceptance uses exact loopback HTTPS. |
| `CONTROL_ADMIN_DATABASE_URL` | API runtime, secret | Non-superuser control-schema owner on direct PostgreSQL; registration provisioning only. Operator superuser stays outside the app. |
| `CONTROL_RUNTIME_DATABASE_URL` | API runtime, secret | Restricted control role on transaction pooler. |
| `WORKSPACE_RUNTIME_DATABASE_URL` | API runtime, secret | Restricted workspace role on transaction pooler; no control-schema access. |
| `REGISTRATION_KINDS` | API runtime | Empty disables public registration. `business`, `trial` or `business,trial` enables exactly those kinds. |
| `REGISTRATION_MAX_ACCOUNTS`, `REGISTRATION_MAX_WORKSPACES`, `REGISTRATION_MAX_TRIAL_WORKSPACES` | API runtime | All must be explicit nonnegative integers when registration is enabled. |
| `AGENT_EXECUTION_ENABLED` | API runtime | `1` enables durable agent workers after startup verification; otherwise hosted job routes are unavailable. |
| `AGENT_PROVIDER_BUDGET_UNITS`, `AGENT_WORKSPACE_BUDGET_UNITS`, `AGENT_TRIAL_BUDGET_UNITS`, `AGENT_UNITS_PER_JOB` | API runtime | Explicit capacity values when execution is enabled. Provider/workspace units and units per job must be positive; trial units may be zero. |
| `AGENT_MAX_CONCURRENT`, `AGENT_MAX_CONCURRENT_PER_WORKSPACE`, `AGENT_MAX_QUEUED_PER_WORKSPACE` | API runtime | Explicit worker, per-workspace and queue limits when execution is enabled. |
| `AGENT_PROVIDER_RESERVE_PERCENT`, `AGENT_LEASE_SECONDS`, `AGENT_MAX_ATTEMPTS`, `AGENT_MAX_RUN_SECONDS` | API runtime | Optional policy bounds with validated defaults in `api/hosted_execution.py`; record chosen values in the release plan. |
| `USE_FAKE_LLM`, `GEMINI_API_KEY` | API runtime | Initial acceptance uses FakeLLM (`1`). A later approved real-provider release needs a secret API key and provider budget. |
| `WHATSAPP_DRY_RUN`, `WHATSAPP_OUTBOUND_MODE` | API runtime | Initial staging uses `1` and `manual`. Hosted manual links require an explicit owner action and never send a provider message. |
| `SIMULATE_ENABLED`, `ASSISTED_ENABLED`, `LOCAL_MEDIA_ENABLED`, `STT_PROVIDER`, `MARKET_FX_SOURCE` | API runtime | Initial staging uses `0`, `0`, `0`, `fake`, `off`; voice and live market lookup are unavailable in hosted mode. |
| `NEXT_PUBLIC_HOSTED_MODE`, `NEXT_PUBLIC_USE_MOCKS`, `NEXT_PUBLIC_API_URL` | Web **build** | Hosted image: `1`, `0`, `/api`. These values are public; never put internal addresses or secrets in them. Local/mock builds retain their existing values. |
| `UDYOG_API_INTERNAL_URL` | Web **runtime**, server only | Private API root ending in `/`. The Next route strips `/api` and forwards a fixed set of browser headers. Never prefix with `NEXT_PUBLIC_`. |
| `UDYOG_TRUST_EDGE_FORWARDED_FOR` | Web **runtime**, server only | Default `0`: the proxy sends no client address, so the API's login/registration address throttle sees one shared bucket (stricter, never weaker). `1` only after 5.11 verifies the edge **appends** the connecting address to `X-Forwarded-For`; the proxy then sends exactly one validated IP (the rightmost entry) and never the browser's own list. See RUNBOOK "Client address for throttling". |
| `FORWARDED_ALLOW_IPS` | API runtime (read by uvicorn, not the app) | Which peers uvicorn believes for `X-Forwarded-For`. The API must be reachable only from the web service. **[assumption, from the original inventory]** Render sets `*` for Python services; verify in 5.11. |
| `PORT`, `HOSTNAME` | Images / host | Images bind one API Uvicorn worker and one Next server; host supplies ports. |

Secrets are entered into the host's secret store and never committed, printed or baked into an image. The
operator-only superuser credential is used on a direct connection for role setup and backup/migration oversight,
never provided to the ordinary API process. `DATABASE_URL` remains the legacy local-mode setting and must not
replace any hosted role URL. No environment variable enables the production hosted activation constant.

## Local and legacy mode (unchanged; default images and Compose)

Nipun's original inventory (2026-12-14), retained because local mode, the default Docker images and the legacy
PostgreSQL rehearsal still read exactly these. Classes: **Required**, **Optional** (safe default), **Dev-only**
(must stay off or unset on any hosted service), **Build** (compiled into the dashboard). "Secret" = keep only in
`.env` locally or the host's secret store, never in git or logs. In hosted mode, `OWNER_PHONE`, `UNIT_NAME` and
`MANUAL_WHATSAPP_CONTACTS` are replaced by per-workspace settings and contacts, and `DATABASE_URL` by the three
role URLs above; the hosted column below is superseded by the hosted table.

### API (`api/`, `agent/`, `engine/`)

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

### Dashboard (`web/`, build time)

| Variable | Class | Default | Hosted value | Notes |
|---|---|---|---|---|
| `NEXT_PUBLIC_API_URL` | Build | `http://localhost:8000` | hosted: `/api` (see hosted table) | Public by definition |
| `NEXT_PUBLIC_USE_MOCKS` | Build | unset (0) | **0** | 1 = answers from `web/mock` |
| `NEXT_PUBLIC_MOCK_MODE` | Build, dev-only | unset | unset | mocks only |
| `NEXT_PUBLIC_SIM_OWNER_PHONE` | Build, dev-only | unset | unset | simulate panel only; would publish a number in the bundle |
| `PORT`, `HOSTNAME` | Set by the host / image | 3000, 0.0.0.0 | Render sets `PORT` | |

### Local Compose only (`compose.yaml`, not read by the app)

`UDYOG_API_PORT`, `UDYOG_WEB_PORT`, `UDYOG_SIMULATE`, `UDYOG_PG_PASSWORD` (see `docs/DOCKER.md`).

## Development vs production separation

- Local: `.env` (gitignored) or `compose.yaml` (offline values, no keys). Staging and production: the host's secret
  store only, one set per environment, never copied between them.
- Dev-only switches (`SIMULATE_ENABLED`, `LOCAL_MEDIA_ENABLED`, `NEXT_PUBLIC_USE_MOCKS`, `NEXT_PUBLIC_SIM_OWNER_PHONE`)
  must be 0 / unset on every hosted service. Local/legacy staging verifies it through `/capabilities`; in hosted mode
  `/capabilities` is refused (403), so verify the service's configured values and that the routes answer 403.
- Separate Supabase projects (or at least separate databases and roles) for staging and production.

# Continuous integration (GitHub Actions)

One workflow, `.github/workflows/ci.yml`, runs on every pull request, on pushes to `main`, and on demand
(Actions tab, "Run workflow"). Five jobs run in parallel; each fails the run on a real failure. Owner: Nipun (N2).

| Job | What it checks | Local equivalent (from the repository root) |
|---|---|---|
| `agent-and-api` | Python 3.13 with the API image's exact pins: byte-compile, then `pytest agent api shared` | see "Python" below |
| `engine` | Pricing engine tests on Python 3.11 (the oldest supported version) | `python -m pytest -q -rs engine` |
| `web` | `npm ci` from the lockfile, ESLint, `next typegen` + `tsc --noEmit`, `npm test`, default and hosted production builds | see "Dashboard" below |
| `docker` | Builds both default images, runs `docker/smoke_test.py`, then builds the hosted web image | `python docker/smoke_test.py` and the hosted build in `docs/DOCKER.md` |
| `secret-scan` | Scanner self-test, then no `.env` file, private key, provider token or real DB password in tracked files | `python .github/scripts/secret_scan.py` |

The job names `agent-and-api` and `engine` are unchanged on purpose: branch protection on `main` requires them.
To also require the new jobs, add `web`, `docker` and `secret-scan` as required checks in the repository's branch
protection settings (a repository admin does this; the workflow cannot).

## Safety properties

- **No credentials.** The workflow references no `secrets.*`. It sets `USE_FAKE_LLM=1`, `WHATSAPP_DRY_RUN=1`,
  `MARKET_FX_SOURCE=off`, `STT_PROVIDER=fake` and empty provider keys, so no test can reach Gemini, WhatsApp,
  CommodityPriceAPI, Groq or Frankfurter. `permissions: contents: read` only.
- **No deployment, no migrations.** CI builds and tests; it never pushes images, deploys or touches a database.
- **Database tests stay opt-in.** `DATABASE_URL` is empty in CI. Tests that need a real database skip when their
  setting is missing; pytest runs with `-rs`, and each Python job writes a summary (passed / failed / errors /
  skipped, skips grouped by reason) to the run's summary page, so an expected skip never looks like a failure or a
  pass. No disposable CI database is configured yet; add one only together with the backend owner.
- **Genuine browser acceptance is separate.** `auth_pg_provision run --pooled --suite browser` uses the guarded
  disposable PostgreSQL/PgBouncer environment, an installed Chrome, local HTTPS, the production hosted web build,
  actual API HTTP and FakeLLM. The exact command and cleanup sequence are in `docs/deploy/RUNBOOK.md`.
- **No fixed test counts.** Nothing in CI asserts how many tests exist; the suite can grow freely.
- **Caching.** pip (keyed on `requirements.txt` + `docker/constraints.txt`) and npm (keyed on
  `web/package-lock.json`). Docker layers are not cached between runs (kept simple; ~3-5 min).

## Running the same checks locally

### Python (matches `agent-and-api` and `engine`)

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -c docker/constraints.txt
$env:USE_FAKE_LLM = "1"; $env:WHATSAPP_DRY_RUN = "1"
.\.venv\Scripts\python.exe -m compileall -q agent api engine shared scripts
.\.venv\Scripts\python.exe -m pytest -q -rs agent api shared
.\.venv\Scripts\python.exe -m pytest -q -rs engine
```

The exact CI environment (Linux, Python 3.13, pinned versions, a copy without `node_modules`, `.venv` or
your `.env` files), without touching your `.venv`:

```powershell
docker run --rm -e USE_FAKE_LLM=1 -e WHATSAPP_DRY_RUN=1 -e MARKET_FX_SOURCE=off -e DATABASE_URL= -v "${PWD}:/src:ro" python:3.13-slim sh -c "mkdir /tmp/w && cd /src && tar --exclude=./web/node_modules --exclude=./web/.next --exclude=./.venv --exclude=./.git --exclude=./.env --exclude=./web/.env.local -cf - . | tar -xf - -C /tmp/w && cd /tmp/w && pip install -q -r requirements.txt -c docker/constraints.txt && python -m pytest -q -rs -p no:cacheprovider agent api shared engine"
```

### Dashboard (matches `web`)

Run these in a clean clone if you do not want `npm ci` to replace your `web/node_modules`:

```powershell
cd web
npm ci
npm run lint
npx next typegen
npx tsc --noEmit
npm test
$env:NEXT_PUBLIC_HOSTED_MODE='0'; npm run build
$env:NEXT_PUBLIC_HOSTED_MODE='1'; $env:NEXT_PUBLIC_API_URL='/api'; $env:NEXT_PUBLIC_USE_MOCKS='0'; npm run build
```

### Containers and secrets

```powershell
.\.venv\Scripts\python.exe docker/smoke_test.py
.\.venv\Scripts\python.exe .github/scripts/secret_scan.py --self-test
.\.venv\Scripts\python.exe .github/scripts/secret_scan.py
```

A deliberate fake value that trips the secret scan can end its line with `secret-scan: allow` plus a reason.
Reserved example hosts (`*.invalid`, `*.example`, `*.test`, `localhost`) are already accepted in database URLs.

## Date-regression note

The deterministic seed and mock date fixes are now in the merged history. The original CI gate still runs the
date-sensitive tests; no skip or weakening was added. The old pre-merge failure counts are historical evidence,
not the expected result for this integrated branch.

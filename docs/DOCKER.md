# Running UdyogSaathi in Docker (local / test)

Two images and one Compose stack. They run the app in its **offline local/test mode**: scripted FakeLLM, WhatsApp
dry run, fake speech-to-text, no FX lookups, in-memory store seeded from `engine/seed`. No provider key is needed or
read, nothing is sent, and hosted execution is never enabled. Owner: Nipun (N1, deployment readiness).

| File | What it is |
|---|---|
| `docker/api.Dockerfile` | API image (FastAPI + agent + engine), Python 3.13 slim, non-root uid 10001 |
| `docker/api.Dockerfile.dockerignore` | Allow-list build context for the API (only `agent/ api/ engine/ shared/`, requirements) |
| `docker/constraints.txt` | Exact versions the API image installs (reproducible builds) |
| `docker/web.Dockerfile` | Dashboard image (Next.js production build, `next start`), Node 26 Alpine, user `node` |
| `docker/web.Dockerfile.dockerignore` | Keeps `node_modules`, `.next`, `.env.local` and all `.env*` out of the web build |
| `compose.yaml` | Local stack: `api` + `web`, ports on 127.0.0.1 only, read-only filesystems, no capabilities |
| `docker/compose.postgres.yaml` | Optional overlay: the API on a disposable PostgreSQL container (no published port) |
| `docker/smoke_test.py` | Build, start, check, stop and clean up, with a PASS/FAIL report |

Needs Docker Desktop (or Engine) with BuildKit (the default since Docker 23) and Compose v2. The Dockerfile-specific
`.dockerignore` files only work with BuildKit; the legacy builder would send `.env` files into the build context.

## Quick start

```powershell
docker compose up --build -d
```

Then open http://localhost:3000 (dashboard) and http://localhost:8000/health (API). Stop and remove the stack's
containers and network (nothing else) with:

```powershell
docker compose down
```

`docker compose logs -f api` follows the API log. The stack's Compose project is `udyogsaathi-local`.

### Options (environment variables read by Compose)

Only these `UDYOG_*` knobs are interpolated, so nothing from your `.env` (keys, `DATABASE_URL`) leaks into the stack.

| Variable | Default | Effect |
|---|---|---|
| `UDYOG_API_PORT` | 8000 | Host port for the API (127.0.0.1). The dashboard is built against it: rebuild after changing it. |
| `UDYOG_WEB_PORT` | 3000 | Host port for the dashboard (127.0.0.1) |
| `UDYOG_SIMULATE` | 0 | 1 turns on `/simulate/*` (no login: loopback only, never public) |
| `UDYOG_PG_PASSWORD` | (required with the overlay) | Throwaway password for the local PostgreSQL overlay |

### With PostgreSQL instead of the in-memory store

```powershell
$env:UDYOG_PG_PASSWORD = "local-throwaway-value"
docker compose -f compose.yaml -f docker/compose.postgres.yaml up --build -d
docker compose -f compose.yaml -f docker/compose.postgres.yaml down -v
```

`down -v` also deletes this stack's own database volume (`udyogsaathi-local_pgdata`) and nothing else. The database
is reachable only from the API container. This rehearses `DATABASE_URL` on PostgreSQL with the existing `SqlStore`;
it is **not** the hosted schema-per-workspace / PgBouncer setup (see `docs/deploy/RUNBOOK.md`).

## Smoke test

```powershell
.\.venv\Scripts\python.exe docker/smoke_test.py              # in-memory store
.\.venv\Scripts\python.exe docker/smoke_test.py --postgres   # API on PostgreSQL
.\.venv\Scripts\python.exe docker/smoke_test.py --no-build   # reuse the images
```

It refuses to start if port 8000 or 3000 is taken (it never stops another program), runs under its own random
Compose project (`udyogsaathi-smoke-xxxxxx`) and removes exactly that project's containers, network and volume at
the end. It never runs `docker prune`. It checks:

- both images build; no `.env`, `.git`, virtualenv, tests, docs or samples inside; no credential variables in the
  image config; pytest not installed in the API image; both images and both running processes are non-root;
- every published port is bound to 127.0.0.1 (and the database has none);
- API `/health`, `/rates` (seeded rate book) and `/capabilities` (dry run, simulation off) answer;
- the dashboard serves `/activity`, `/` redirects to it, its compiled bundle targets the API URL, and the API's CORS
  allows the dashboard origin (preflight and simple request);
- with `--postgres`: the API created its tables in PostgreSQL, and the password never appears in logs;
- no traceback in the logs; SIGTERM stops both containers within the grace period (API exit 0 after uvicorn's
  "Application shutdown complete"; Next.js exits 143, which is its normal SIGTERM exit) and nothing is left behind.

`--keep` leaves the stack running and prints the exact `down` command.

### Hosted image and genuine local acceptance

Build the hosted dashboard with public path values only. The internal API URL is supplied to the web server at
runtime, never during the browser build:

```powershell
docker build --build-arg NEXT_PUBLIC_HOSTED_MODE=1 --build-arg NEXT_PUBLIC_USE_MOCKS=0 --build-arg NEXT_PUBLIC_API_URL=/api -f docker/web.Dockerfile -t udyogsaathi-web:hosted web
```

The guarded browser/PgBouncer suite and its exact startup and teardown commands are in
`docs/deploy/RUNBOOK.md`. Its test-only API server is outside the production image, and production hosted activation
remains off. Regenerate `docker/constraints.txt` from the built API image by the procedure below whenever a Python
dependency changes; it now includes both `argon2-cffi` and `phonenumbers`.

## Design notes

- **No secrets in images.** Every key is read at runtime from the environment. Image defaults are the safe offline
  values (`USE_FAKE_LLM=1`, `WHATSAPP_DRY_RUN=1`, `SIMULATE_ENABLED=0`, `ASSISTED_ENABLED=0`, `MARKET_FX_SOURCE=off`).
  `NEXT_PUBLIC_*` values are compiled into the browser bundle at build time, so they are public by definition.
- **Health checks.** API: `GET /health`, which only answers after the store opened (the lifespan raises otherwise).
  Dashboard: `GET /activity`.
- **Graceful shutdown.** Both processes run as PID 1 via `exec` (no npm or shell wrapper swallowing SIGTERM). Uvicorn
  gets `--timeout-graceful-shutdown 20` and closes the store in the lifespan; Compose gives 30 s / 15 s.
- **`$PORT`.** Both images listen on `$PORT` (default 8000 / 3000), which is what Render sets.
- **One worker.** The API keeps per-process state (in-memory store, dashboard polling); run one uvicorn worker per
  container until the backend says otherwise.
- **Image size.** API ~370 MB (Python slim + venv). Web ~790 MB as reported by Docker Desktop: `next start` needs the
  full `next` package (~215 MB) plus musl SWC binaries. The glibc copies of the native binaries are removed on
  Alpine. Next.js `output: "standalone"` in `web/next.config.ts` would cut this to roughly 150-200 MB, but that file
  is Priyanshu's, so it is left as a follow-up for them.
- **The browser calls the API directly** (`NEXT_PUBLIC_API_URL`, cross-origin with CORS). The hosted design is
  same-origin through a proxy; see `docs/deploy/RUNBOOK.md`.

## Updating pinned dependencies

`docker/constraints.txt` pins what `requirements.txt` resolves to. After changing `requirements.txt`:

```powershell
docker build -f docker/api.Dockerfile -t udyogsaathi-api:local .
docker run --rm --entrypoint sh udyogsaathi-api:local -c "pip freeze --all | grep -viE '^(pip|setuptools|wheel)=='"
```

Replace the package lines in `docker/constraints.txt` with that output (keep the header), rebuild, and rerun the
smoke test and the Python tests. A package missing from the constraints installs unpinned, so the build never fails
because of a new requirement; it is just not reproducible until regenerated. The web image uses `package-lock.json`
with `npm ci`.

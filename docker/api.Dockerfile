# syntax=docker/dockerfile:1
# UdyogSaathi API (FastAPI + agent + engine). Build from the REPOSITORY ROOT:
#   docker build -f docker/api.Dockerfile -t udyogsaathi-api:local .
# What goes into the build context is decided by docker/api.Dockerfile.dockerignore (an allow-list): only agent/,
# api/, engine/, shared/, requirements.txt and docker/constraints.txt. No .env, .venv, .git, docs or samples.
# No secret is baked in: every key comes from the runtime environment (see docs/DOCKER.md).

ARG PYTHON_IMAGE=python:3.13-slim

# ---------- build stage: install dependencies into an isolated virtualenv
FROM ${PYTHON_IMAGE} AS build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1 PYTHONDONTWRITEBYTECODE=1
RUN python -m venv /opt/venv
COPY requirements.txt docker/constraints.txt /tmp/deps/
# pytest is a test-only dependency: left out of the runtime image. constraints.txt pins every resolved version so
# two builds of the same commit install the same packages (regenerate it as described in docs/DOCKER.md).
RUN grep -viE '^\s*pytest([<>=!~ ]|$)' /tmp/deps/requirements.txt > /tmp/deps/runtime.txt \
 && /opt/venv/bin/pip install -r /tmp/deps/runtime.txt -c /tmp/deps/constraints.txt

# ---------- runtime stage: the venv plus the application code, run as a non-root user
FROM ${PYTHON_IMAGE} AS runtime
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    # Safe local/test defaults. A deployment overrides them explicitly; hosted execution is never turned on here.
    USE_FAKE_LLM=1 \
    WHATSAPP_DRY_RUN=1 \
    WHATSAPP_OUTBOUND_MODE=cloud \
    SIMULATE_ENABLED=0 \
    ASSISTED_ENABLED=0 \
    LOCAL_MEDIA_ENABLED=0 \
    STT_PROVIDER=fake \
    MARKET_FX_SOURCE=off \
    PORT=8000
RUN groupadd --system --gid 10001 app && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app
COPY --from=build /opt/venv /opt/venv
WORKDIR /app
COPY --chown=root:root shared/ shared/
COPY --chown=root:root engine/ engine/
COPY --chown=root:root agent/ agent/
COPY --chown=root:root api/ api/
# Fail the build if a runtime import is missing from the context (e.g. a folder wrongly ignored).
RUN python -c "import api.main, agent.evals.fixtures"
USER app
EXPOSE 8000
# /health answers only after the store opened (api.main lifespan), so healthy = ready to serve.
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import os,sys,urllib.request; r=urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT','8000'), timeout=4); sys.exit(0 if r.status == 200 else 1)"]
# Exec form through sh so $PORT (Render sets it) is honoured while uvicorn still becomes PID 1 and receives SIGTERM:
# it stops accepting connections, finishes in-flight requests (up to 20 s), runs the lifespan shutdown (store close).
STOPSIGNAL SIGTERM
CMD ["sh", "-c", "exec uvicorn api.main:app --host 0.0.0.0 --port \"${PORT}\" --workers 1 --timeout-graceful-shutdown 20 --no-server-header"]

# Explicit staging artifact. The normal (last) production target below contains no marker and retains
# api.main:app's closed hosted guard. Build this target only from a reviewed commit, with its full Git SHA.
FROM runtime AS staging
USER root
ARG STAGING_RELEASE
RUN printf '%s\n' "$STAGING_RELEASE" | grep -Eq '^[0-9a-f]{40}$' \
 && install -d -m 0755 -o root -g root /opt/udyog \
 && printf '%s\n' "$STAGING_RELEASE" > /opt/udyog/staging-release \
 && chmod 0444 /opt/udyog/staging-release
LABEL org.opencontainers.image.title="UdyogSaathi staging-only API" \
      org.opencontainers.image.revision="${STAGING_RELEASE}" \
      org.opencontainers.image.description="Hosted public demo with metered Gemini and manual outbound delivery"
USER app
CMD ["sh", "-c", "exec uvicorn api.staging_main:app --host 0.0.0.0 --port \"${PORT}\" --workers 1 --lifespan on --forwarded-allow-ips '*' --timeout-graceful-shutdown 20 --no-server-header"]

FROM runtime AS production

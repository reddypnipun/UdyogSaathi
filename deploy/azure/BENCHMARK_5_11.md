# 5.11 hosted Linux-container sizing evidence

2026-12-15 preparation only. Branch `tarang/cloud-deployment`, checkpoint `8ae2876`. No Azure resource,
production activation, real provider call or message. The accepted `api.tests.auth_pg_provision` disposable harness
created PostgreSQL 16, PgBouncer 1.26.1, distinct restricted roles and protected credentials. A separate local
test-only image added only `api.tests.hosted_test_server` to the accepted API image; the production image and
`HOSTED_ACTIVATION_ENABLED = False` were unchanged. The web image was rebuilt at this checkpoint with
`NEXT_PUBLIC_HOSTED_MODE=1`, `NEXT_PUBLIC_API_URL=/api`, resolving the previous cached local-port mismatch.

## Workload and measurement boundaries

Each budget had fresh API, web and Python HTTPS proxy containers. The proxy represents a same-origin TLS reverse
proxy; it is **not Caddy**, so its CPU and latency are not a Caddy forecast. All five services ran in Linux
containers. The accepted DB harness was on tmpfs, not an Azure managed disk. Argon2 hashing occurred on business
registration and login; registration provisioned a workspace schema. Sixteen concurrent authenticated contact
reads used eight clients. A job was admitted through `/api/hosted/agent/jobs` and completed with FakeLLM. The API
stopped gracefully, then a second job was admitted into the durable control repository while it was down; on
restart, the real worker claimed and completed that queued job. The first job's status remained readable. No
external recipients or provider calls were involved.

App container memory caps were API/web/proxy **256/256/64 MiB** (1 GiB scenario), **512/512/128 MiB** (2 GiB),
and **1024/1024/256 MiB** (4 GiB). CPU caps were **0.45/0.30/0.15**, **0.45/0.30/0.15**, and
**1.00/0.70/0.20** core respectively. The accepted PG/PgBouncer containers were not modified or capped.
Docker Desktop did not impose a shared parent cgroup on all five services, so these are **per-container budget
probes**, not a hard 1/2/4 GiB VM test. Ubuntu/Docker overhead is separately reserved at **512 MiB for planning**,
not measured on an Azure VM. Measured cgroup peaks below are summed from different instants, a conservative
upper bound rather than simultaneous aggregate `memory.peak`.

| Scenario | Idle sampled | Active sampled | Sum of individual cgroup peaks | OOM kills | Cold ready | API restart ready | Register / login | 16 reads p95 | API stop |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 GiB | 277.1 MiB | 305.0 MiB | 377.0 MiB | 0 | 9.84 s | 9.85 s | 0.546 / 0.148 s | 2.917 s | 1.608 s |
| 2 GiB | 293.2 MiB | 333.1 MiB | 404.3 MiB | 0 | 5.52 s | 11.62 s | 0.345 / 0.108 s | 2.590 s | 1.737 s |
| 4 GiB | 286.6 MiB | 320.2 MiB | 391.7 MiB | 0 | 2.18 s | 2.15 s | 0.162 / 0.088 s | 2.466 s | 1.200 s |

Every scenario completed both jobs, including the queued job recovered after API restart. API shutdown exited 0
in 1.25-1.79 seconds; the disposable TLS proxy exited 0 in 0.73-0.82 seconds after its signal handler was fixed;
Next.js exited 143 after SIGTERM in 0.45-0.50 seconds. The initial test-proxy stop timeout was a **benchmark
harness defect**, not an application defect. The prior smoke failure was a **cached-image API-port mismatch**;
the rebuilt hosted web image uses `/api` and these genuine proxy runs passed.

| Scenario | API pre-restart cgroup peak | Web peak | Proxy peak | PG16 peak | PgBouncer peak | API / web / proxy throttled time before restart |
|---|---:|---:|---:|---:|---:|---:|
| 1 GiB | 94.1 MiB | 84.2 MiB | 31.0 MiB | 152.8 MiB | 13.7 MiB | 9.4 / 17.9 / 14.2 s |
| 2 GiB | 108.4 MiB | 90.4 MiB | 35.0 MiB | 155.2 MiB | 14.4 MiB | 5.9 / 7.6 / 16.0 s |
| 4 GiB | 94.5 MiB | 87.2 MiB | 30.5 MiB | 160.5 MiB | 14.4 MiB | 0.4 / 0.8 / 7.3 s |

The proxy's low synthetic CPU cap contributes materially to the observed 2-3 second page/read latency, even
at 4 GiB. Do not extrapolate that latency to Caddy. PostgreSQL/PgBouncer had no CPU throttling counters because
the accepted harness was not capped. A longer, disk-backed, actual Azure VM test is still required for sustained
burst-credit behavior, backup I/O, concurrent registrations and disk growth.

## Decision

**Smallest defensible staging candidate: 2 vCPU / 4 GiB RAM**, such as Standard_B2s or Standard_B2als_v2, *only*
if the owner's Azure for Students quota, regional availability, spending limit and complete credit estimate pass.
The 1 GiB included shapes started, but the measured ~377 MiB service peaks plus a 512 MiB host reserve leave only
~135 MiB for unmeasured Caddy, disk cache, OS variation and workload spikes; that is not defensible. A 2 GiB
B1ms has ample measured memory headroom but only one burstable vCPU, while the 1-core scenarios showed significant
CPU throttling and slower cold/restart performance. The 4 GiB two-vCPU run had much less API/web throttling and
faster registration/startup. B-series CPU credits and actual Azure host behavior remain a staging validation gate.
No claim is made that either SKU exists in the owner's region or fits the remaining $100 credit.

## Reproduction and cleanup

Build `deploy/azure/benchmark-api.Dockerfile` from the cached production API image and the hosted web image from
`docker/web.Dockerfile` with `/api` build args. Add the Docker CLI to PATH, then use:

```text
python -m api.tests.auth_pg_provision preflight
python -m api.tests.auth_pg_provision up
python -m api.tests.auth_pg_provision run --pooled --suite azure-benchmark
python -m api.tests.auth_pg_provision status
python -m api.tests.auth_pg_provision teardown
```

The benchmark test refuses a non-disposable harness, labels its own containers/network/credential volume with the
accepted run ID, checks those labels before cleanup, and passes credentials only through protected files and a
stdin-fed volume. No password appears in a URL, Docker argument or image. Evidence runs
`6959f3fe57bd33f8` (initial) and `413e3a3259a36b93` (corrected) both exited 0; the final run was **3 passed in
147.68 s**. Its latest cleanup report was `clean`; gated teardown preserved 10 nonsecret evidence files at
`%LOCALAPPDATA%/udyog-auth-evidence/20261214T230109Z-a3cb8e196badb45e`, then removed the disposable PG,
PgBouncer, network and credential directory. All separately labelled benchmark containers, networks and volumes
were absent before teardown. The original 5.2 PoC PostgreSQL and PgBouncer containers remained running.

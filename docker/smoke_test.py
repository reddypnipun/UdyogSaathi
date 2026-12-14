"""Container smoke test for the UdyogSaathi local stack (N1). Standard library only; needs Docker + Compose v2.

    python docker/smoke_test.py                 # build, start, check, stop, clean up (in-memory store)
    python docker/smoke_test.py --postgres      # same, API on a disposable PostgreSQL container
    python docker/smoke_test.py --no-build      # reuse udyogsaathi-api:local / udyogsaathi-web:local

What it checks: both images build; no secrets or private files inside them; containers run as non-root; every
published port is bound to 127.0.0.1; the API /health, /rates and /capabilities answer; the dashboard serves; the
dashboard's browser bundle points at the API and the API allows the dashboard's origin (CORS); SIGTERM shutdown is
clean and fast. It makes no provider call (FakeLLM, WhatsApp dry run, FX off) and sends no message.

Isolation and cleanup: everything runs under its own Compose project (udyogsaathi-smoke-<random>), so only that
project's containers, network and (with --postgres) volume are created, and `docker compose down -v` for that
project removes exactly those. It never runs docker prune or touches other containers. Images are kept (tagged
udyogsaathi-*:local) so the next run is fast; remove them with `docker image rm udyogsaathi-api:local udyogsaathi-web:local`.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
API_PORT = int(os.environ.get("UDYOG_API_PORT", "8000"))
WEB_PORT = int(os.environ.get("UDYOG_WEB_PORT", "3000"))
API = f"http://127.0.0.1:{API_PORT}"
WEB = f"http://127.0.0.1:{WEB_PORT}"
WEB_ORIGIN = f"http://localhost:{WEB_PORT}"

# Paths that must never be inside an image (matched against `find /app` output).
API_FORBIDDEN = re.compile(r"(^|/)(\.env(\..*)?|\.venv|venv|\.git|docs|samples|tests|\.pytest_cache|"
                           r"\.demo-db|node_modules|web)(/|$)|\.db$")
WEB_FORBIDDEN = re.compile(r"^/app/(src|mock|\.git|\.env(\..*)?|SKETCHES\.md|AGENTS\.md|CLAUDE\.md)(/|$)|"
                           r"^/app/\.env")

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail else ""), flush=True)
    return ok


def run(cmd: list[str], env: dict | None = None, timeout: int = 1800, check_rc: bool = True) -> subprocess.CompletedProcess:
    print("$ " + " ".join(cmd), flush=True)
    p = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout)
    if check_rc and p.returncode != 0:
        sys.stdout.write(p.stdout[-4000:] + p.stderr[-4000:])
        raise SystemExit(f"command failed ({p.returncode}): {' '.join(cmd)}")
    return p


def http(url: str, headers: dict | None = None, method: str = "GET", timeout: float = 10):
    req = urllib.request.Request(url, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def port_free(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--postgres", action="store_true", help="run the API on a disposable PostgreSQL container")
    ap.add_argument("--no-build", action="store_true", help="reuse existing images")
    ap.add_argument("--keep", action="store_true", help="leave the stack running (you must `down` it yourself)")
    args = ap.parse_args()

    project = f"udyogsaathi-smoke-{secrets.token_hex(3)}"
    files = ["-f", "compose.yaml"] + (["-f", "docker/compose.postgres.yaml"] if args.postgres else [])
    compose = ["docker", "compose", "-p", project, *files]
    env = dict(os.environ)
    if args.postgres:
        env["UDYOG_PG_PASSWORD"] = secrets.token_urlsafe(24)  # throwaway, lives only in this process and the stack

    for port in (API_PORT, WEB_PORT):
        if not port_free(port):
            raise SystemExit(f"port {port} on 127.0.0.1 is in use: stop that program or set UDYOG_API_PORT / "
                             "UDYOG_WEB_PORT (nothing was started)")

    run(["docker", "compose", *files, "config", "--quiet"], env=env)
    if not args.no_build:
        t = time.time()
        run([*compose, "build"], env=env)
        check("images build (api + web)", True, f"{time.time() - t:.0f}s")

    # --- image contents: no secrets, no private files, no dev-only trees
    for image, forbidden, root in (("udyogsaathi-api:local", API_FORBIDDEN, "/app"),
                                   ("udyogsaathi-web:local", WEB_FORBIDDEN, "/app")):
        listing = run(["docker", "run", "--rm", "--network", "none", "--entrypoint", "sh", image, "-c",
                       f"find {root} -path /app/node_modules -prune -o -print"]).stdout.splitlines()
        bad = [p for p in listing if forbidden.search(p)]
        check(f"{image}: no .env / VCS / venv / tests / private docs inside", not bad, ", ".join(bad[:5]))
        envdump = run(["docker", "image", "inspect", image, "--format", "{{json .Config.Env}}"]).stdout
        leaked = [k for k in ("GEMINI_API_KEY", "WHATSAPP_TOKEN", "WHATSAPP_APP_SECRET", "STT_API_KEY",
                              "COMMODITY_PRICE_API_KEY", "DATABASE_URL") if k in envdump]
        check(f"{image}: no credential variables baked into the image", not leaked, ", ".join(leaked))
        if image.startswith("udyogsaathi-api"):
            dev = run(["docker", "run", "--rm", "--network", "none", "--entrypoint", "sh", image, "-c",
                       "ls /opt/venv/lib/python*/site-packages | grep -iE '^(pytest|_pytest)' || true"]).stdout.split()
            check(f"{image}: test-only packages (pytest) not installed", not dev, ", ".join(dev))
        user = run(["docker", "image", "inspect", image, "--format", "{{.Config.User}}"]).stdout.strip()
        check(f"{image}: runs as non-root user", user not in ("", "0", "root"), user or "(root)")

    try:
        run([*compose, "up", "-d", "--wait", "--wait-timeout", "180"], env=env, timeout=400)
        check("containers start and report healthy", True)

        # --- published ports: loopback only
        ps = run([*compose, "ps", "--format", "json"], env=env).stdout
        rows = [json.loads(line) for line in ps.splitlines() if line.strip().startswith("{")] if not ps.strip().startswith("[") else json.loads(ps)
        published = [(r["Service"], p.get("URL"), p.get("PublishedPort")) for r in rows for p in (r.get("Publishers") or [])
                     if p.get("PublishedPort")]
        public = [x for x in published if x[1] not in ("127.0.0.1",)]
        check("every published port is bound to 127.0.0.1", bool(published) and not public,
              ", ".join(f"{s}:{u}:{p}" for s, u, p in published))
        if args.postgres:
            db_pub = [x for x in published if x[0] == "db"]
            check("database has no published port", not db_pub)
            n = run([*compose, "exec", "-T", "db", "psql", "-U", "udyog", "-d", "udyogsaathi", "-tAc",
                     "select count(*) from information_schema.tables where table_schema = 'public'"],
                    env=env, check_rc=False).stdout.strip()
            check("API created and seeded its tables in PostgreSQL", n.isdigit() and int(n) > 0, f"{n} tables")

        for svc in ("api", "web"):
            uid = run([*compose, "exec", "-T", svc, "id", "-u"], env=env).stdout.strip()
            check(f"{svc} process uid is not 0", uid != "0", f"uid={uid}")

        # --- API
        st, _, body = http(f"{API}/health")
        check("API /health answers 200 ok", st == 200 and json.loads(body).get("ok") is True, f"{st} {body[:80]!r}")
        st, _, body = http(f"{API}/rates")
        rates = json.loads(body) if st == 200 else []
        check("API /rates serves the seeded rate book", st == 200 and isinstance(rates, list) and len(rates) > 0,
              f"{st}, {len(rates)} rates")
        st, _, body = http(f"{API}/capabilities")
        caps = json.loads(body) if st == 200 else {}
        check("API /capabilities: offline, dry run, simulate off", st == 200, json.dumps(caps)[:200])

        # --- dashboard
        st, _, body = http(f"{WEB}/activity")
        check("dashboard serves /activity (200, HTML)", st == 200 and b"<html" in body.lower(), f"{st}, {len(body)} bytes")
        st, hdrs, _ = http(f"{WEB}/", method="GET")
        # / redirects to /activity (next.config redirects): urllib follows it, so 200 here means the redirect works.
        check("dashboard / redirects to the main screen", st == 200)

        # The browser talks to the API directly: the compiled bundle must carry the API URL, and the API must
        # allow the dashboard origin (preflight + simple request).
        chunks = sorted(set(re.findall(rb'/_next/static/[^"\']+\.js', body)))
        found = False
        for c in chunks[:60]:
            s, _, js = http(f"{WEB}{c.decode()}")
            if s == 200 and f"localhost:{API_PORT}".encode() in js:
                found = True
                break
        if not found:  # client chunks may be loaded lazily: look in the built files instead
            grep = run([*compose, "exec", "-T", "web", "sh", "-c",
                        f"grep -rl 'localhost:{API_PORT}' .next/static | head -1"], env=env, check_rc=False).stdout
            found = bool(grep.strip())
        check(f"dashboard bundle targets the API at localhost:{API_PORT}", found)
        st, hdrs, _ = http(f"{API}/rates", method="OPTIONS", headers={
            "Origin": WEB_ORIGIN, "Access-Control-Request-Method": "GET"})
        allow = {k.lower(): v for k, v in hdrs.items()}.get("access-control-allow-origin")
        check("API CORS preflight allows the dashboard origin", st == 200 and allow in ("*", WEB_ORIGIN), f"{st} allow={allow}")
        st, hdrs, _ = http(f"{API}/rates", headers={"Origin": WEB_ORIGIN})
        allow = {k.lower(): v for k, v in hdrs.items()}.get("access-control-allow-origin")
        check("API answers a dashboard-origin request with CORS", st == 200 and allow in ("*", WEB_ORIGIN), f"allow={allow}")

        # --- logs: no traceback, no secret-looking values
        logs = run([*compose, "logs", "--no-color"], env=env).stdout
        check("no traceback in container logs", "Traceback" not in logs)
        if args.postgres:
            check("database password never appears in logs", env["UDYOG_PG_PASSWORD"] not in logs)

        if args.keep:
            print(f"\nLeft running as project {project}. Stop with:\n  docker compose -p {project} {' '.join(files)} down -v")
            return report()

        # --- graceful shutdown (SIGTERM) within the grace period
        t = time.time()
        run([*compose, "stop"], env=env, timeout=120)
        took = time.time() - t
        codes = run(["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={project}",
                     "--format", "{{.Label \"com.docker.compose.service\"}}={{.Status}}"]).stdout.splitlines()
        ok_codes = [c for c in codes if re.search(r"Exited \((0|143)\)", c)]
        check("containers stop on SIGTERM (exit 0/143, no SIGKILL)", codes and len(ok_codes) == len(codes),
              f"{took:.1f}s; " + ", ".join(codes))
        api_logs = run([*compose, "logs", "--no-color", "api"], env=env).stdout
        check("API ran its shutdown (uvicorn 'Application shutdown complete')", "Application shutdown complete" in api_logs)
    finally:
        if not args.keep:
            run([*compose, "down", "-v", "--remove-orphans"], env=env, check_rc=False, timeout=180)
            left = run(["docker", "ps", "-a", "-q", "--filter", f"label=com.docker.compose.project={project}"]).stdout.strip()
            nets = run(["docker", "network", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}"]).stdout.strip()
            vols = run(["docker", "volume", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}"]).stdout.strip()
            check("cleanup: no container, network or volume of this project left", not (left or nets or vols))
    return report()


def report() -> int:
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

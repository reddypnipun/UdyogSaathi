"""Opt-in Linux-container sizing through the accepted disposable hosted PG16/PgBouncer harness.

Only the test-only API image can start hosted mode. Original PoC resources are never touched.
"""
from __future__ import annotations

import concurrent.futures
from contextlib import contextmanager
from io import BytesIO
import json
import os
from pathlib import Path
import statistics
import subprocess
import tarfile
import tempfile
import time

import httpx
import pytest
from sqlalchemy.engine import URL

from api import hosted_execution as hx
from api.tests import auth_pg_env as ae
from api.tests.test_browser_pg import _certificate
from api.tests.test_lifecycle_pg import _guarded, _module_isolation, adopt_all, env, ready  # noqa: F401


pytestmark = pytest.mark.skipif(not ae.requested(), reason="opt-in guarded Azure sizing environment")
ROOT = Path(__file__).resolve().parents[2]
API_IMAGE = "udyogsaathi-api:azure-bench-8ae2876"
WEB_IMAGE = "udyogsaathi-web:azure-bench-8ae2876"
PROXY_IMAGE = "udyogsaathi-api:local"
PORT = 13445


def docker(*args: str, input_bytes: bytes | None = None) -> str:
    result = subprocess.run(["docker", *args], input=input_bytes, capture_output=True)
    if result.returncode:
        raise AssertionError(f"benchmark Docker operation failed: {args[0]}") from None
    return result.stdout.decode("utf-8", "replace").strip()


def passfile_bytes(cfg, purpose: str, host: str, port: int) -> bytes:
    filename = "owner.pgpass" if purpose == "owner" else f"{purpose}.pgpass"
    lines = (cfg.credential_dir / filename).read_text(encoding="ascii").splitlines()
    original_port = ae.DIRECT_PORT if purpose == "owner" else ae.POOLED_PORT
    matching = [line.split(":") for line in lines if line.split(":")[1] == str(original_port)
                and line.split(":")[2] == ae.DATABASE]
    assert len(matching) == 1 and len(matching[0]) == 5
    _old_host, _old_port, database, user, password = matching[0]
    return f"{host}:{port}:{database}:{user}:{password}\n".encode("ascii")


def url(cfg, purpose: str, host: str, port: int, filename: str) -> str:
    source = ae.url_for(cfg, "owner" if purpose == "owner" else f"{purpose}-pooled",
                        None if purpose == "owner" else ae.DATABASE)
    target: URL = source.set(host=host, port=port,
                             query={"passfile": f"/run/benchcreds/{filename}", "require_auth": "scram-sha-256"})
    return target.render_as_string(hide_password=False)


def wait_status(endpoint: str, expected: int, *, seconds: int = 50) -> float:
    start = time.perf_counter()
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        try:
            with httpx.Client(verify=False, timeout=3) as client:
                if client.get(endpoint).status_code == expected:
                    return round(time.perf_counter() - start, 3)
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    raise AssertionError("benchmark service did not become ready")


def stats(names: list[str]) -> dict:
    rows = [json.loads(line) for line in docker("stats", "--no-stream", "--format", "{{json .}}", *names).splitlines()]
    def mib(raw: str) -> float:
        value = raw.split(" / ", 1)[0]
        for unit, scale in (("GiB", 1024), ("MiB", 1), ("KiB", 1 / 1024)):
            if value.endswith(unit):
                return float(value[:-len(unit)]) * scale
        raise AssertionError("unexpected Docker memory unit")
    return {"aggregate_mib": round(sum(mib(row["MemUsage"]) for row in rows), 1),
            "cpu_percent_one_core": round(sum(float(row["CPUPerc"].rstrip("%")) for row in rows), 1),
            "services_mib": {row["Name"]: round(mib(row["MemUsage"]), 1) for row in rows}}


def cgroups(names: list[str]) -> dict:
    result = {}
    for name in names:
        raw = docker("exec", name, "sh", "-c",
                     "cat /sys/fs/cgroup/memory.peak /sys/fs/cgroup/memory.events /sys/fs/cgroup/cpu.stat")
        lines = raw.splitlines()
        result[name] = {"peak_mib": round(int(lines[0]) / 1048576, 1)}
        for line in lines[1:]:
            key, value = line.split()
            if key in {"oom", "oom_kill", "nr_throttled", "throttled_usec", "usage_usec"}:
                result[name][key] = int(value)
    return result


@contextmanager
def containers(cfg, budget: int):
    label = f"udyogsaathi.azure.benchmark={cfg.run_id}"
    network = f"udyog-azure-bench-{cfg.run_id[:8]}"
    volume = f"udyog-azure-bench-creds-{cfg.run_id[:8]}"
    api, web, proxy = "udyog-azure-bench-api", "udyog-azure-bench-web", "udyog-azure-bench-proxy"
    names = [api, web, proxy, "udyogsaathi-pg-auth", "udyogsaathi-pgbouncer-auth"]
    app_limits = {1: (256, 256, 64, "0.45", "0.30", "0.15"),
                  2: (512, 512, 128, "0.45", "0.30", "0.15"),
                  4: (1024, 1024, 256, "1.00", "0.70", "0.20")}
    api_mem, web_mem, proxy_mem, api_cpu, web_cpu, proxy_cpu = app_limits[budget]
    started = []
    net_created = vol_created = False
    with tempfile.TemporaryDirectory(prefix="azure-bench-", dir=cfg.credential_dir) as temporary:
        folder = Path(temporary)
        envfile = folder / "api.env"
        # No password in a URL or Docker command line; protected passfiles enter a labelled disposable volume by stdin.
        settings = {
            "STORAGE_MODE": "hosted", "UDYOG_DISPOSABLE_HOSTED_TEST": "I_UNDERSTAND_THIS_IS_TEST_ONLY",
            "UDYOG_PUBLIC_ORIGINS": f"https://localhost:{PORT}", "USE_FAKE_LLM": "1", "WHATSAPP_DRY_RUN": "1",
            "WHATSAPP_OUTBOUND_MODE": "manual", "REGISTRATION_KINDS": "business,trial",
            "REGISTRATION_MAX_ACCOUNTS": "20", "REGISTRATION_MAX_WORKSPACES": "20",
            "REGISTRATION_MAX_TRIAL_WORKSPACES": "10", "AGENT_EXECUTION_ENABLED": "1",
            "AGENT_PROVIDER_BUDGET_UNITS": "100", "AGENT_WORKSPACE_BUDGET_UNITS": "30",
            "AGENT_TRIAL_BUDGET_UNITS": "10", "AGENT_UNITS_PER_JOB": "3", "AGENT_MAX_CONCURRENT": "1",
            "AGENT_MAX_CONCURRENT_PER_WORKSPACE": "1", "AGENT_MAX_QUEUED_PER_WORKSPACE": "10",
            "CONTROL_ADMIN_DATABASE_URL": url(cfg, "owner", "udyogsaathi-pg-auth", 5432, "owner.pgpass"),
            "CONTROL_RUNTIME_DATABASE_URL": url(cfg, "control", "udyogsaathi-pgbouncer-auth", 6432, "control.pgpass"),
            "WORKSPACE_RUNTIME_DATABASE_URL": url(cfg, "runtime", "udyogsaathi-pgbouncer-auth", 6432, "runtime.pgpass"),
        }
        envfile.write_text("".join(f"{key}={value}\n" for key, value in settings.items()), encoding="ascii")
        key, cert = _certificate(folder)
        try:
            docker("network", "create", "--label", label, network)
            net_created = True
            docker("volume", "create", "--label", label, volume)
            vol_created = True
            content = BytesIO()
            with tarfile.open(fileobj=content, mode="w") as archive:
                for purpose, host, port in (("owner", "udyogsaathi-pg-auth", 5432),
                                            ("control", "udyogsaathi-pgbouncer-auth", 6432),
                                            ("runtime", "udyogsaathi-pgbouncer-auth", 6432)):
                    name = f"{purpose}.pgpass"
                    data = passfile_bytes(cfg, purpose, host, port)
                    info = tarfile.TarInfo(name)
                    info.size, info.mode, info.uid, info.gid = len(data), 0o600, 10001, 10001
                    archive.addfile(info, BytesIO(data))
            docker("run", "--rm", "--pull=never", "--network", "none", "-i", "-v", f"{volume}:/creds",
                   "--entrypoint", "sh", "postgres:16", "-c", "tar -x -C /creds && chown 10001:10001 /creds/* && chmod 600 /creds/*",
                   input_bytes=content.getvalue())
            docker("run", "-d", "--pull=never", "--name", api, "--label", label,
                   "--network", "udyog-auth-net", "-p", "127.0.0.1:18005:8000",
                   "--memory", f"{api_mem}m", "--cpus", api_cpu,
                   "--read-only", "--tmpfs", "/tmp", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                   "--env-file", str(envfile), "-v", f"{volume}:/run/benchcreds:ro", API_IMAGE)
            started.append(api)
            docker("network", "connect", network, api)
            docker("run", "-d", "--pull=never", "--name", web, "--label", label,
                   "--network", network, "--memory", f"{web_mem}m", "--cpus", web_cpu,
                   "--read-only", "--tmpfs", "/tmp", "--tmpfs", "/app/.next/cache:uid=1000,gid=1000",
                   "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                   "-e", f"UDYOG_API_INTERNAL_URL=http://{api}:8000/", WEB_IMAGE)
            started.append(web)
            docker("run", "-d", "--pull=never", "--name", proxy, "--label", label,
                   "--network", network, "-p", f"127.0.0.1:{PORT}:8443",
                   "--memory", f"{proxy_mem}m", "--cpus", proxy_cpu,
                   "--user", "10001:10001", "--read-only", "--tmpfs", "/tmp",
                   "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                   "-v", f"{ROOT / 'deploy/azure/benchmark_proxy.py'}:/bench/benchmark_proxy.py:ro",
                   "-v", f"{key}:/bench/local.key:ro", "-v", f"{cert}:/bench/local.crt:ro",
                   "--entrypoint", "python", PROXY_IMAGE, "/bench/benchmark_proxy.py")
            started.append(proxy)
            yield names, api
        finally:
            shutdown = {}
            for name in reversed(started):
                if docker("inspect", "-f", "{{index .Config.Labels \"udyogsaathi.azure.benchmark\"}}", name) != cfg.run_id:
                    raise AssertionError("benchmark container identity gate refused cleanup")
                before = time.perf_counter()
                docker("stop", "--time", "60", name)
                shutdown[name] = {"seconds": round(time.perf_counter() - before, 3),
                                  "exit_code": int(docker("inspect", "-f", "{{.State.ExitCode}}", name))}
                docker("rm", name)
            if net_created:
                assert docker("network", "inspect", "-f", "{{index .Labels \"udyogsaathi.azure.benchmark\"}}", network) == cfg.run_id
                docker("network", "rm", network)
            if vol_created:
                assert docker("volume", "inspect", "-f", "{{index .Labels \"udyogsaathi.azure.benchmark\"}}", volume) == cfg.run_id
                docker("volume", "rm", volume)
            print("\nAZURE_SHUTDOWN " + json.dumps({"gib": budget, "services": shutdown}, sort_keys=True))


@pytest.mark.parametrize("budget", [1, 2, 4])
def test_hosted_budget(env, budget):
    assert env.pooled
    ready(env)
    with containers(env.cfg, budget) as (names, api):
        startup = wait_status(f"https://localhost:{PORT}/api/health", 200)
        idle = stats(names)
        origin = f"https://localhost:{PORT}"
        latency = {}
        with httpx.Client(base_url=origin, verify=False, timeout=20, headers={"Origin": origin}) as client:
            def timed(label, method, path, **kwargs):
                start = time.perf_counter()
                response = client.request(method, path, **kwargs)
                latency[label] = round(time.perf_counter() - start, 3)
                assert response.status_code < 400, (label, response.status_code, response.text[:100])
                return response
            assert timed("page", "GET", "/activity").status_code == 200
            username = f"azurebench{budget}"
            password = "Fictional-Benchmark-8246"
            registered = timed("register", "POST", "/api/auth/register", json={
                "kind": "business", "username": username, "password": password,
                "business": {"unit_name": f"Fictional Azure Works {budget}"}}).json()
            session = timed("login", "POST", "/api/auth/login",
                            json={"username": username, "password": password}).json()
            workspace = session["selected_workspace_id"] or registered["workspace_id"]
            csrf = session["csrf_token"]
            headers = {"X-Udyog-Workspace": workspace, "X-CSRF-Token": csrf}
            timed("select", "POST", "/api/auth/workspace", json={"workspace_id": workspace}, headers=headers)
            def read(_):
                start = time.perf_counter()
                with httpx.Client(base_url=origin, verify=False, timeout=20,
                                  cookies=client.cookies, headers={"X-Udyog-Workspace": workspace}) as c:
                    response = c.get("/api/contacts")
                    return response.status_code, time.perf_counter() - start
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                reads = list(pool.map(read, range(16)))
            assert all(code == 200 for code, _ in reads), reads
            latency["concurrent_read_p95"] = round(sorted(t for _, t in reads)[-2], 3)
            job = timed("admit", "POST", "/api/hosted/agent/jobs", headers=headers,
                        json={"text": "Summarise the fictional rate request.",
                              "idempotency_key": f"azure-bench-{budget}-job-0001"}).json()
            job_id = job["job_id"]
            deadline = time.monotonic() + 30
            state = None
            while time.monotonic() < deadline:
                result = client.get(f"/api/hosted/agent/jobs/{job_id}", headers=headers)
                assert result.status_code == 200
                state = result.json()["state"]
                if state in {"succeeded", "failed", "cancelled", "interrupted"}:
                    break
                time.sleep(0.25)
            assert state == "succeeded", state
            active = stats(names)
            pre_restart_cgroups = cgroups(names)
            stop_start = time.perf_counter()
            docker("stop", "--time", "60", api)
            stop_seconds = round(time.perf_counter() - stop_start, 3)
            policy = hx.ExecutionPolicy(provider_budget_units=100, workspace_budget_units=30,
                                        trial_budget_units=10, units_per_job=3, max_concurrent=1,
                                        max_concurrent_per_workspace=1, max_queued_per_workspace=10)
            queued, _ = hx.JobRepository(env.engine("control", "pooled"), policy).admit(
                workspace_id=workspace, workspace_kind="business", user_id=session["user"]["user_id"],
                idempotency_key=f"azure-bench-{budget}-recover-0001", text_="Record a fictional recovery note.")
            docker("start", api)
            restart = wait_status(f"https://localhost:{PORT}/api/health", 200)
            resumed = client.get(f"/api/hosted/agent/jobs/{job_id}", headers=headers)
            assert resumed.status_code == 200 and resumed.json()["state"] == "succeeded"
            recovery_deadline = time.monotonic() + 30
            recovered = None
            while time.monotonic() < recovery_deadline:
                reply = client.get(f"/api/hosted/agent/jobs/{queued['job_id']}", headers=headers)
                assert reply.status_code == 200
                recovered = reply.json()["state"]
                if recovered == "succeeded":
                    break
                time.sleep(0.25)
            assert recovered == "succeeded", recovered
            post_restart_cgroups = cgroups(names)
            print("\nAZURE_BENCH " + json.dumps({"gib": budget, "startup_s": startup, "restart_s": restart,
                                                   "idle": idle, "active": active, "latency_s": latency,
                                                   "job_state": state, "recovered_queued_job": recovered,
                                                   "api_stop_s": stop_seconds,
                                                   "cgroups_before_restart": pre_restart_cgroups,
                                                   "cgroups_after_restart": post_restart_cgroups}, sort_keys=True))
            timed("logout", "POST", "/api/auth/logout", headers={"X-CSRF-Token": csrf})
    adopt_all(env)

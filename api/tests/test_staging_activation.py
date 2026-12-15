"""Staging-only activation boundary; no database, provider or Docker operations."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI

from api import staging_activation as stage, workspace_context as wc

SHA = "a" * 40
HOST = "udyog.malaysiawest.cloudapp.azure.com"


def good_env():
    return {
        "UDYOG_STAGING_ONLY": "1", "UDYOG_STAGING_RELEASE": SHA, "STORAGE_MODE": "hosted",
        "UDYOG_HOSTNAME": HOST, "UDYOG_PUBLIC_ORIGINS": "https://" + HOST,
        "UDYOG_OPERATOR_CIDR": "8.8.8.8/32",  # inert test address; no request is sent
        "UDYOG_TESTER_CIDRS": "",  # operator only by default; testers are added explicitly
        "CONTROL_ADMIN_DATABASE_URL": "postgresql+psycopg://owner:password@postgres:5432/udyog",
        "CONTROL_RUNTIME_DATABASE_URL": "postgresql+psycopg://control:password@pgbouncer:6432/udyog",
        "WORKSPACE_RUNTIME_DATABASE_URL": "postgresql+psycopg://workspace:password@pgbouncer:6432/udyog",
        "UDYOG_PUBLIC_DEMO": "1", "USE_FAKE_LLM": "0", "GEMINI_API_KEY": "inert-test-key",
        "WHATSAPP_DRY_RUN": "1", "WHATSAPP_OUTBOUND_MODE": "manual",
        "SIMULATE_ENABLED": "0", "ASSISTED_ENABLED": "0", "LOCAL_MEDIA_ENABLED": "0",
        "STT_PROVIDER": "off", "MARKET_FX_SOURCE": "off", "AGENT_EXECUTION_ENABLED": "1",
        "REGISTRATION_KINDS": "business,trial", "REGISTRATION_MAX_ACCOUNTS": "20",
        "REGISTRATION_MAX_WORKSPACES": "20", "REGISTRATION_MAX_TRIAL_WORKSPACES": "10",
        "AGENT_PROVIDER_BUDGET_UNITS": "100", "AGENT_WORKSPACE_BUDGET_UNITS": "30",
        "AGENT_TRIAL_BUDGET_UNITS": "10", "AGENT_UNITS_PER_JOB": "3",
        "AGENT_MAX_CONCURRENT": "1", "AGENT_MAX_CONCURRENT_PER_WORKSPACE": "1",
        "AGENT_MAX_QUEUED_PER_WORKSPACE": "10",
    }


def test_01_normal_image_and_environment_only_cannot_activate(monkeypatch):
    monkeypatch.setattr(stage, "MARKER_PATH", Path("/opt/udyog/absent-test-marker"))
    with pytest.raises(stage.StagingUnavailable):
        stage.image_release()
    assert wc.HOSTED_ACTIVATION_ENABLED is False
    dockerfile = (Path(__file__).resolve().parents[2] / "docker/api.Dockerfile").read_text()
    assert dockerfile.rstrip().endswith("FROM runtime AS production")
    assert "FROM runtime AS staging" in dockerfile and "api.staging_main:app" in dockerfile


@pytest.mark.parametrize("marker,flag", [("", "1"), ("b" * 40, "1"), (SHA, ""), (SHA, "0")])
def test_02_release_or_flag_mismatch_refused(marker, flag):
    env = good_env()
    env["UDYOG_STAGING_ONLY"] = flag
    with pytest.raises(stage.StagingUnavailable):
        stage.validate_staging(env, marker)


@pytest.mark.parametrize("origin", ["http://" + HOST, "https://*.cloudapp.azure.com",
                                      "https://" + HOST + "/x", "https://other.cloudapp.azure.com",
                                      "https://" + HOST + ",https://other.cloudapp.azure.com"])
def test_03_origin_must_be_one_exact_https_host(origin):
    env = good_env()
    env["UDYOG_PUBLIC_ORIGINS"] = origin
    with pytest.raises(stage.StagingUnavailable):
        stage.validate_staging(env, SHA)


@pytest.mark.parametrize("key,value", [
    ("CONTROL_ADMIN_DATABASE_URL", ""),
    ("CONTROL_ADMIN_DATABASE_URL", "postgresql+psycopg://owner:password@pgbouncer:6432/udyog"),
    ("CONTROL_RUNTIME_DATABASE_URL", "postgresql+psycopg://owner:password@pgbouncer:6432/udyog"),
    ("WORKSPACE_RUNTIME_DATABASE_URL", "postgresql+psycopg://workspace:password@postgres:5432/udyog"),
    ("CONTROL_ADMIN_DATABASE_URL", "postgresql+psycopg://udyog_operator:password@postgres:5432/udyog"),
])
def test_04_database_roles_and_routing_refused(key, value):
    env = good_env()
    env[key] = value
    with pytest.raises(stage.StagingUnavailable):
        stage.validate_staging(env, SHA)


def test_05_database_or_authorization_failure_closes_gate_before_ingress(monkeypatch):
    monkeypatch.setattr(stage, "image_release", lambda: SHA)
    monkeypatch.setattr(stage, "build_from_environment", lambda **kwargs: (_ for _ in ()).throw(ValueError("DB refused")))
    for key in stage.PROVIDER_SECRETS:
        monkeypatch.delenv(key, raising=False)
    for key, value in good_env().items():
        monkeypatch.setenv(key, value)
    async def go():
        async with stage.staging_lifespan(FastAPI()):
            pass
    with pytest.raises(ValueError, match="DB refused"):
        asyncio.run(go())
    assert wc.HOSTED_ACTIVATION_ENABLED is False


@pytest.mark.parametrize("key,value", [
    ("REGISTRATION_KINDS", ""), ("REGISTRATION_MAX_ACCOUNTS", "0"),
    ("REGISTRATION_MAX_TRIAL_WORKSPACES", "26"),
    ("AGENT_PROVIDER_BUDGET_UNITS", ""), ("AGENT_PROVIDER_BUDGET_UNITS", "1001"),
    ("AGENT_MAX_CONCURRENT", "2"), ("AGENT_MAX_QUEUED_PER_WORKSPACE", "11"),
])
def test_06_missing_or_oversized_capacity_refused(key, value):
    env = good_env()
    env[key] = value
    with pytest.raises(stage.StagingUnavailable):
        stage.validate_staging(env, SHA)


@pytest.mark.parametrize("key,value", [("USE_FAKE_LLM", "fake"), ("GEMINI_API_KEY", ""),
                                       ("STT_PROVIDER", "fake"), ("MARKET_FX_SOURCE", "live"),
                                       ("LOCAL_MEDIA_ENABLED", "1"), ("SIMULATE_ENABLED", "1")])
def test_07_live_provider_or_feature_refused(key, value):
    env = good_env()
    env[key] = value
    with pytest.raises(stage.StagingUnavailable):
        stage.validate_staging(env, SHA)


@pytest.mark.parametrize("key,value", [("WHATSAPP_DRY_RUN", "0"),
                                       ("WHATSAPP_OUTBOUND_MODE", "cloud")])
def test_08_live_delivery_refused(key, value):
    env = good_env()
    env[key] = value
    with pytest.raises(stage.StagingUnavailable):
        stage.validate_staging(env, SHA)


def test_09_disk_guard_is_required_before_docker_auto_restart():
    root = Path(__file__).resolve().parents[2]
    unit = (root / "deploy/azure/docker.service.d/udyog-managed-disk.conf").read_text()
    guard = (root / "deploy/azure/verify-managed-disk.sh").read_text()
    assert "RequiresMountsFor=/srv/udyog" in unit
    assert "ExecStartPre=/usr/local/libexec/udyog-verify-managed-disk" in unit
    assert "findmnt -n -o UUID" in guard and ".managed-disk-sentinel" in guard


def test_10_second_open_gate_is_refused(monkeypatch):
    monkeypatch.setattr(wc, "HOSTED_ACTIVATION_ENABLED", True)
    async def go():
        async with stage.staging_lifespan(FastAPI()):
            pass
    with pytest.raises(stage.StagingUnavailable):
        asyncio.run(go())
    compose = (Path(__file__).resolve().parents[2] / "deploy/azure/compose.yaml").read_text()
    assert "container_name: udyogsaathi-azure-api" in compose


@pytest.mark.parametrize("cidr", ["0.0.0.0/0", "10.0.0.1/32", "8.8.8.0/24", "", "::/0"])
def test_operator_access_must_be_one_public_ipv4(cidr):
    env = good_env()
    env.pop("UDYOG_PUBLIC_DEMO")  # legacy restricted ingress policy
    env["UDYOG_OPERATOR_CIDR"] = cidr
    with pytest.raises(stage.StagingUnavailable):
        stage.validate_staging(env, SHA)


# ---------------------------------------------------------------- team tester allowlist (5.12 ingress)
def test_tester_allowlist_is_operator_first_and_bounded():
    env = good_env()
    env["UDYOG_TESTER_CIDRS"] = "1.1.1.1/32 9.9.9.9/32"
    assert stage.ingress_allowlist(env) == ("8.8.8.8/32", "1.1.1.1/32", "9.9.9.9/32")
    env["UDYOG_TESTER_CIDRS"] = "1.1.1.1/32,9.9.9.9/32"  # comma and whitespace separators are equivalent
    assert stage.ingress_allowlist(env)[1:] == ("1.1.1.1/32", "9.9.9.9/32")
    env["UDYOG_TESTER_CIDRS"] = "   "
    assert stage.ingress_allowlist(env) == ("8.8.8.8/32",)
    env["UDYOG_TESTER_CIDRS"] = " ".join(f"9.9.9.{n}/32" for n in range(1, stage.MAX_TESTER_ADDRESSES + 1))
    assert len(stage.ingress_allowlist(env)) == stage.MAX_TESTER_ADDRESSES + 1
    env["UDYOG_TESTER_CIDRS"] += " 9.9.9.99/32"
    with pytest.raises(stage.StagingUnavailable):
        stage.ingress_allowlist(env)


@pytest.mark.parametrize("testers", [
    "0.0.0.0/0", "1.1.1.0/24", "1.1.1.1/33", "abc", "::/0", "2001:db8::1/128",
    "10.0.0.1/32", "127.0.0.1/32", "169.254.1.1/32", "100.64.0.1/32", "8.8.8.8/32",  # operator address repeated
    "1.1.1.1/32 1.1.1.1/32", "1.1.1.1/32\n0.0.0.0/0", "1.1.1.1/32 1.1.1.2/31",
])
def test_tester_allowlist_refuses_wildcards_ranges_and_duplicates(testers):
    env = good_env()
    env.pop("UDYOG_PUBLIC_DEMO")
    env["UDYOG_TESTER_CIDRS"] = testers
    with pytest.raises(stage.StagingUnavailable):
        stage.validate_staging(env, SHA)


def test_bare_host_is_normalized_to_its_host_prefix():
    env = good_env()
    env["UDYOG_TESTER_CIDRS"] = "1.1.1.1"  # `ipaddress` reads a bare host as /32; Caddy matches the same host
    assert stage.ingress_allowlist(env) == ("8.8.8.8/32", "1.1.1.1/32")


def test_tester_allowlist_must_be_configured_explicitly():
    env = good_env()
    env.pop("UDYOG_PUBLIC_DEMO")
    del env["UDYOG_TESTER_CIDRS"]
    with pytest.raises(stage.StagingUnavailable):
        stage.validate_staging(env, SHA)


def test_public_demo_compose_has_no_peer_allowlist():
    root = Path(__file__).resolve().parents[2]
    compose = (root / "deploy/azure/compose.yaml").read_text(encoding="utf-8")
    overlay = (root / "deploy/azure/staging.compose.yaml").read_text(encoding="utf-8")
    # The allowlist is runtime interpolation only: no image, build or marker reference may depend on it.
    assert "UDYOG_TESTER_CIDRS:" not in compose and "UDYOG_OPERATOR_CIDR:" not in compose
    assert "UDYOG_TESTER_CIDRS" not in overlay and "build:" not in compose
    assert "UDYOG_TESTER_CIDRS" not in (root / "docker/api.Dockerfile").read_text(encoding="utf-8")
    for forbidden in ("0.0.0.0/0", "/0 ", "/8 ", "/16 "):
        assert forbidden not in compose


def test_ingress_preflight_refuses_an_unsafe_allowlist(monkeypatch, capsys):
    for key, value in good_env().items():
        monkeypatch.setenv(key, value)
    assert stage._main(["--check-ingress"]) == 0
    assert "public demo ingress accepted" in capsys.readouterr().out
    monkeypatch.delenv("UDYOG_PUBLIC_DEMO")
    assert stage._main(["--check-ingress"]) == 0
    assert "operator plus 0 approved" in capsys.readouterr().out
    monkeypatch.setenv("UDYOG_TESTER_CIDRS", "0.0.0.0/0")
    assert stage._main(["--check-ingress"]) == 1
    captured = capsys.readouterr()
    assert "0.0.0.0/0" not in captured.out + captured.err  # the refusal never echoes a value
    assert stage._main([]) == 2


def test_valid_configuration_is_accepted_without_opening_the_gate():
    stage.validate_staging(good_env(), SHA)
    assert wc.HOSTED_ACTIVATION_ENABLED is False


def test_interim_public_fake_llm_needs_no_provider_key_and_allows_roughly_100_registrations():
    env = good_env()
    env.update({"USE_FAKE_LLM": "1", "GEMINI_API_KEY": "", "REGISTRATION_MAX_ACCOUNTS": "110",
                "REGISTRATION_MAX_WORKSPACES": "110", "REGISTRATION_MAX_TRIAL_WORKSPACES": "100"})
    stage.validate_staging(env, SHA)
    env["REGISTRATION_MAX_ACCOUNTS"] = "121"
    with pytest.raises(stage.StagingUnavailable, match="registration caps"):
        stage.validate_staging(env, SHA)


def test_public_demo_accepts_real_optional_providers_without_ip_allowlist():
    env = good_env()
    env.pop("UDYOG_OPERATOR_CIDR")
    env.pop("UDYOG_TESTER_CIDRS")
    env.update({"STT_PROVIDER": "groq", "STT_API_KEY": "inert-test-key",
                "MARKET_FX_SOURCE": "frankfurter", "UDYOG_REQUIRE_MARKET": "1",
                "COMMODITY_PRICE_API_KEY": "inert-test-key"})
    stage.validate_staging(env, SHA)
    env.pop("STT_API_KEY")
    with pytest.raises(stage.StagingUnavailable, match="voice credential"):
        stage.validate_staging(env, SHA)
    env["STT_API_KEY"] = "inert-test-key"
    env.pop("COMMODITY_PRICE_API_KEY")
    with pytest.raises(stage.StagingUnavailable, match="market credential"):
        stage.validate_staging(env, SHA)
    env["COMMODITY_PRICE_API_KEY"] = "inert-test-key"
    env["UDYOG_REQUIRE_MARKET"] = "0"
    with pytest.raises(stage.StagingUnavailable, match="forbidden"):
        stage.validate_staging(env, SHA)


# ---------------------------------------------------------------- artifact marker (rows 1-2)
@pytest.mark.parametrize("content,readonly", [("a" * 40 + "\n", False), ("A" * 40 + "\n", True),
                                              ("a" * 40, True), ("a" * 39 + "\n", True), ("", True)])
def test_marker_must_be_one_read_only_lowercase_sha_line(tmp_path, monkeypatch, content, readonly):
    marker = tmp_path / "staging-release"
    marker.write_text(content, encoding="ascii", newline="")
    marker.chmod(0o444 if readonly else 0o644)
    monkeypatch.setattr(stage, "MARKER_PATH", marker)
    try:
        with pytest.raises(stage.StagingUnavailable):
            stage.image_release()
    finally:
        marker.chmod(0o644)


def test_staging_entry_point_refuses_environment_only_activation(monkeypatch):
    """The real api.staging_main lifespan with a fully valid environment but no artifact marker: startup fails, the
    gate stays closed and nothing is built (row 1, normal image + staging flag)."""
    from fastapi.testclient import TestClient
    from api import main
    monkeypatch.setattr(main.app.router, "lifespan_context", main.app.router.lifespan_context)  # restored after
    monkeypatch.setattr(stage, "MARKER_PATH", Path("/opt/udyog/absent-test-marker"))
    built = []
    monkeypatch.setattr(stage, "build_from_environment", lambda **kw: built.append(kw))
    for key, value in good_env().items():
        monkeypatch.setenv(key, value)
    import importlib
    import api.staging_main as staging_main
    importlib.reload(staging_main)
    assert main.app.router.lifespan_context is stage.staging_lifespan
    with pytest.raises(stage.StagingUnavailable):
        with TestClient(main.app):
            pass
    assert built == [] and wc.HOSTED_ACTIVATION_ENABLED is False


def test_staging_image_runs_its_own_entry_point_with_strict_lifespan():
    dockerfile = (Path(__file__).resolve().parents[2] / "docker/api.Dockerfile").read_text(encoding="utf-8")
    staging = dockerfile.split("FROM runtime AS staging", 1)[1].split("FROM runtime AS production", 1)[0]
    assert "grep -Eq '^[0-9a-f]{40}$'" in staging and "chmod 0444 /opt/udyog/staging-release" in staging
    assert "api.staging_main:app" in staging and "--lifespan on" in staging and "--workers 1" in staging
    assert "USER app" in staging
    runtime = dockerfile.split("FROM ${PYTHON_IMAGE} AS runtime", 1)[1].split("FROM runtime AS staging", 1)[0]
    instructions = "\n".join(l for l in runtime.splitlines() if not l.lstrip().startswith("#"))
    assert "staging" not in instructions.lower() and "/opt/udyog" not in instructions
    assert "api.main:app" in instructions


# ---------------------------------------------------------------- startup ordering and DB/role checks (rows 4-5)
class _Exec:
    def __init__(self, log):
        self.log = log

    def start(self, n):
        self.log.append(("start", n))


class _Runtime:
    def __init__(self, log, execution=True):
        self.log = log
        self.execution = _Exec(log) if execution else None
        self._owner = type("Owner", (), {"runtime": object(), "control": object()})()

    def close(self):
        self.log.append("close")
        return True


def _report(problems=(), warnings=()):
    from api import workspace_storage as ws
    return ws.RuntimeRestrictionReport("udyog_workspace", tuple(problems), tuple(warnings))


def _patch_build(monkeypatch, log, **kw):
    rt = _Runtime(log, **kw)

    def build(**kwargs):
        log.append(("build", kwargs))
        return rt
    monkeypatch.setattr(stage, "build_from_environment", build)
    return rt


def test_worker_starts_only_after_every_check(monkeypatch):
    from api import workspace_storage as ws
    log = []
    _patch_build(monkeypatch, log)
    monkeypatch.setattr(ws, "verify_runtime_restrictions", lambda e: (log.append("role"), _report())[1])
    monkeypatch.setattr(stage, "_verify_all_workspaces", lambda rt: log.append("workspaces"))
    stage._build_verified_staging_runtime()
    assert log == [("build", {"start_workers": False}), "role", "workspaces", ("start", 1)]


@pytest.mark.parametrize("report", [_report(warnings=("TEMPORARY",)), None])
def test_workspace_role_with_temp_or_problems_refuses_before_any_worker(monkeypatch, report):
    from api import workspace_storage as ws
    log = []
    _patch_build(monkeypatch, log)

    def verify(engine):
        if report is None:
            raise ws.RuntimeNotRestricted("the runtime database role is not restricted: superuser")
        return report
    monkeypatch.setattr(ws, "verify_runtime_restrictions", verify)
    monkeypatch.setattr(stage, "_verify_all_workspaces", lambda rt: log.append("workspaces"))
    with pytest.raises(stage.StagingUnavailable) as e:
        stage._build_verified_staging_runtime()
    assert "superuser" not in str(e.value) and "workspaces" not in log
    assert log[-1] == "close" and not any(isinstance(x, tuple) and x[0] == "start" for x in log)


def test_workspace_version_failure_refuses_before_any_worker(monkeypatch):
    from api import workspace_storage as ws
    log = []
    _patch_build(monkeypatch, log)
    monkeypatch.setattr(ws, "verify_runtime_restrictions", lambda e: _report())

    def bad(rt):
        raise wc.WorkspaceUnavailable("workspace unavailable")
    monkeypatch.setattr(stage, "_verify_all_workspaces", bad)
    with pytest.raises(wc.WorkspaceUnavailable):
        stage._build_verified_staging_runtime()
    assert log[-1] == "close" and ("start", 1) not in log


def test_missing_execution_refuses(monkeypatch):
    log = []
    _patch_build(monkeypatch, log, execution=False)
    with pytest.raises(stage.StagingUnavailable):
        stage._build_verified_staging_runtime()
    assert log[-1] == "close"


def test_authorization_failure_inside_bootstrap_starts_no_worker(monkeypatch):
    """build_from_environment(start_workers=False) runs az.ensure_ready; its failure closes the runtime and the
    worker pool is never started (row 5)."""
    from api import hosted_bootstrap as hb
    log = []
    rt = _Runtime(log)
    monkeypatch.setattr(hb.auth, "build_hosted_runtime", lambda *a, **k: rt)

    def refuse(engine):
        raise hb.az.AuthorizationUnavailable("authorization functions are not as required")
    monkeypatch.setattr(hb.az, "ensure_ready", refuse)
    for key, value in good_env().items():
        monkeypatch.setenv(key, value)
    with pytest.raises(hb.az.AuthorizationUnavailable):
        hb.build_from_environment(start_workers=False)
    assert log == ["close"]


# ---------------------------------------------------------------- policy boundaries (rows 3, 6, 7)
def test_upper_boundaries_are_accepted():
    env = good_env()
    env.update({"REGISTRATION_MAX_ACCOUNTS": "50", "REGISTRATION_MAX_WORKSPACES": "50",
                "REGISTRATION_MAX_TRIAL_WORKSPACES": "25", "AGENT_PROVIDER_BUDGET_UNITS": "1000",
                "AGENT_WORKSPACE_BUDGET_UNITS": "500", "AGENT_TRIAL_BUDGET_UNITS": "100", "AGENT_UNITS_PER_JOB": "25",
                "AGENT_PROVIDER_RESERVE_PERCENT": "25", "AGENT_MAX_ATTEMPTS": "2", "AGENT_MAX_RUN_SECONDS": "300"})
    stage.validate_staging(env, SHA)


@pytest.mark.parametrize("key,value", [
    ("AGENT_WORKSPACE_BUDGET_UNITS", "0"), ("AGENT_TRIAL_BUDGET_UNITS", "0"),  # zero is never "unlimited"
    ("AGENT_WORKSPACE_BUDGET_UNITS", "501"), ("AGENT_TRIAL_BUDGET_UNITS", "101"), ("AGENT_UNITS_PER_JOB", "26"),
    ("AGENT_PROVIDER_RESERVE_PERCENT", "24"), ("AGENT_MAX_ATTEMPTS", "3"), ("AGENT_MAX_RUN_SECONDS", "301"),
    ("AGENT_MAX_CONCURRENT_PER_WORKSPACE", "2"), ("AGENT_EXECUTION_ENABLED", "0"),
        ("REGISTRATION_MAX_WORKSPACES", "121"), ("REGISTRATION_KINDS", "business"), ("AGENT_UNITS_PER_JOB", ""),
])
def test_capacity_boundaries_refused(key, value):
    env = good_env()
    env[key] = value
    with pytest.raises(stage.StagingUnavailable):
        stage.validate_staging(env, SHA)


@pytest.mark.parametrize("host", ["20.1.2.3", "udyog.example.com", "UDYOG.malaysiawest.cloudapp.azure.com",
                                  "-x.cloudapp.azure.com", ""])
def test_hostname_must_be_an_azure_dns_label(host):
    env = good_env()
    env["UDYOG_HOSTNAME"] = host
    env["UDYOG_PUBLIC_ORIGINS"] = "https://" + host
    with pytest.raises(stage.StagingUnavailable):
        stage.validate_staging(env, SHA)


@pytest.mark.parametrize("key", ["GROQ_API_KEY", "OPENAI_API_KEY", "WHATSAPP_TOKEN", "WHATSAPP_APP_SECRET"])
def test_any_provider_credential_refused(key):
    env = good_env()
    env[key] = "x"
    with pytest.raises(stage.StagingUnavailable) as e:
        stage.validate_staging(env, SHA)
    assert "x" not in str(e.value).split()


@pytest.mark.parametrize("key,value", [("ASSISTED_ENABLED", "1"), ("STORAGE_MODE", "local"),
                                       ("UDYOG_STAGING_RELEASE", "")])
def test_assisted_or_identity_drift_refused(key, value):
    env = good_env()
    env[key] = value
    with pytest.raises(stage.StagingUnavailable):
        stage.validate_staging(env, SHA)


# ---------------------------------------------------------------- deployment topology and ingress (row 10)
def _services(compose: str) -> dict:
    """Split the top-level services block by two-space service keys (no YAML dependency)."""
    body = compose.split("\nservices:\n", 1)[1].split("\nsecrets:\n", 1)[0]
    blocks, name = {}, None
    for line in body.splitlines():
        if line.startswith("  ") and not line.startswith("   ") and line.rstrip().endswith(":"):
            name = line.strip()[:-1]
            blocks[name] = []
        elif name:
            blocks[name].append(line)
    return {k: "\n".join(v) for k, v in blocks.items()}


def test_only_the_proxy_publishes_ports_and_internal_networks_stay_internal():
    root = Path(__file__).resolve().parents[2]
    compose = (root / "deploy/azure/compose.yaml").read_text(encoding="utf-8")
    services = _services(compose)
    assert set(services) == {"proxy", "web", "api", "pgbouncer", "postgres"}
    assert [n for n, b in services.items() if "ports:" in b or "expose:" in b] == ["proxy"]
    assert '"80:80"' in services["proxy"] and '"443:443"' in services["proxy"]
    assert "network_mode" not in compose and "privileged" not in compose
    for net in ("front", "app", "data"):
        assert f"  {net}: {{internal: true}}" in compose
    assert "networks: [app, data, provider_egress]" in services["api"] and "networks: [front, app]" in services["web"]
    assert "/opt/udyog" not in compose  # the marker can never be bind-mounted into a normal image
    overlay = (root / "deploy/azure/staging.compose.yaml").read_text(encoding="utf-8")
    assert set(_services(overlay + "\nsecrets:\n")) == {"api"}
    assert "ports" not in overlay and "/opt/udyog" not in overlay and "deploy:" not in overlay
    assert 'UDYOG_STAGING_ONLY: "1"' in overlay and "UDYOG_STAGING_RELEASE:" in overlay


def test_caddy_admits_public_demo_and_replaces_forwarded_ip():
    caddy = (Path(__file__).resolve().parents[2] / "deploy/azure/Caddyfile").read_text(encoding="utf-8")
    assert "{$UDYOG_HOSTNAME} {" in caddy  # a real DNS site address: Caddy obtains a public ACME certificate
    for forbidden in ("tls internal", "auto_https", "trusted_proxies", "client_ip", ":80 {",
                      "http://", "0.0.0.0/0", "0.0.0.0", "::/0"):
        assert forbidden not in caddy
    assert "reverse_proxy web:3000" in caddy and caddy.count("reverse_proxy") == 1
    assert "header_up X-Forwarded-For {remote_host}" in caddy
    assert "@approved" not in caddy


def test_valid_staging_lifespan_opens_only_for_its_duration(monkeypatch):
    monkeypatch.setattr(stage, "image_release", lambda: SHA)
    for key in stage.PROVIDER_SECRETS:
        monkeypatch.delenv(key, raising=False)
    for key, value in good_env().items():
        monkeypatch.setenv(key, value)
    seen = []

    @asynccontextmanager
    async def fake_hosted_lifespan(app, build):
        assert wc.HOSTED_ACTIVATION_ENABLED is True
        seen.append("entered")
        yield

    monkeypatch.setattr(wc, "hosted_lifespan", fake_hosted_lifespan)

    async def go():
        async with stage.staging_lifespan(FastAPI()):
            assert wc.HOSTED_ACTIVATION_ENABLED is True
    asyncio.run(go())
    assert seen == ["entered"] and wc.HOSTED_ACTIVATION_ENABLED is False

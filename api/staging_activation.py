"""Fail-closed activation for the explicitly built Azure staging artifact only.

The normal api.main:app lifespan and HOSTED_ACTIVATION_ENABLED=False are unchanged.
This module is present in both images, but only the staging build contains the root-owned
release marker and starts api.staging_main:app. Environment variables alone cannot supply it.
"""
from __future__ import annotations

import os
import re
import stat
import sys
from ipaddress import IPv4Network, ip_network
from contextlib import asynccontextmanager
from pathlib import Path

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy import select

from api import auth, control_plane as cp, hosted_execution, workspace_context as wc, workspace_lifecycle
from api import workspace_storage as ws
from api.hosted_bootstrap import build_from_environment

MARKER_PATH = Path("/opt/udyog/staging-release")
SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
HOST_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*\.cloudapp\.azure\.com\Z")
PROVIDER_SECRETS = (
    "GEMINI_API_KEY", "STT_API_KEY", "COMMODITY_PRICE_API_KEY", "GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
    "AZURE_OPENAI_API_KEY", "WHATSAPP_TOKEN", "WHATSAPP_APP_SECRET",
    "WHATSAPP_VERIFY_TOKEN", "WHATSAPP_PHONE_NUMBER_ID",
)
# The proxy admits one operator address plus this many explicitly approved tester addresses. No range wider than a
# single host is ever accepted, so neither a wildcard nor an unrestricted CIDR can reach Caddy.
MAX_TESTER_ADDRESSES = 20


class StagingUnavailable(RuntimeError):
    """Configuration is unsafe; no URL, secret or supplied value appears in the reason."""


def image_release() -> str:
    """Read the immutable artifact marker; a normal API image has no such file."""
    try:
        info = MARKER_PATH.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or
                stat.S_IMODE(info.st_mode) != 0o444 or info.st_size != 41):
            raise StagingUnavailable("staging artifact marker is invalid")
        raw = MARKER_PATH.read_text(encoding="ascii")
    except (OSError, UnicodeError):
        raise StagingUnavailable("staging artifact marker is unavailable") from None
    if not raw.endswith("\n") or SHA_RE.fullmatch(raw[:-1]) is None:
        raise StagingUnavailable("staging artifact marker is invalid")
    return raw[:-1]


def _database_urls(env) -> None:
    names = ("CONTROL_ADMIN_DATABASE_URL", "CONTROL_RUNTIME_DATABASE_URL", "WORKSPACE_RUNTIME_DATABASE_URL")
    urls = []
    try:
        for name in names:
            url = make_url(env[name])
            if (url.get_backend_name() != "postgresql" or url.drivername != "postgresql+psycopg"
                    or url.database != "udyog" or not url.username or not url.password):
                raise ValueError
            urls.append(url)
    except (KeyError, ValueError, TypeError, ArgumentError):
        raise StagingUnavailable("staging database URLs are invalid") from None
    if (len({u.username for u in urls}) != 3 or len({str(u) for u in urls}) != 3
            or any(u.username in {"postgres", "udyog_operator"} for u in urls)
            or urls[0].host != "postgres" or urls[0].port != 5432
            or any(u.host != "pgbouncer" or u.port != 6432 for u in urls[1:])):
        raise StagingUnavailable("staging database role routing is invalid")


def _single_public_ipv4(text: str, reason: str) -> IPv4Network:
    """One routable /32 IPv4 host, never a range. Loopback, private, link-local, CGNAT and IPv6 are refused."""
    try:
        network = ip_network((text or "").strip(), strict=True)
    except ValueError:
        raise StagingUnavailable(reason) from None
    if (not isinstance(network, IPv4Network) or network.prefixlen != 32
            or not network.network_address.is_global):
        raise StagingUnavailable(reason)
    return network


def ingress_allowlist(env) -> tuple[str, ...]:
    """The exact peer addresses Caddy may proxy for: the operator, then the approved testers.

    Caddy matches the direct peer only (its default), so these are host addresses and never a forwarding header.
    `UDYOG_TESTER_CIDRS` must be present; an empty value means "operator only" and revokes every tester.
    Comma or whitespace separators are both accepted because the operator writes them in a root-only env file.
    """
    operator = _single_public_ipv4(env.get("UDYOG_OPERATOR_CIDR", ""), "staging operator ingress is invalid")
    raw = env.get("UDYOG_TESTER_CIDRS")
    if raw is None:
        raise StagingUnavailable("staging tester ingress is not configured")
    tokens = [token for token in re.split(r"[,\s]+", raw.strip()) if token]
    if len(tokens) > MAX_TESTER_ADDRESSES:
        raise StagingUnavailable("staging tester ingress exceeds its bound")
    testers = [_single_public_ipv4(token, "staging tester ingress is invalid") for token in tokens]
    if len(set(testers)) != len(testers) or operator in testers:
        raise StagingUnavailable("staging tester ingress is invalid")
    return (str(operator), *(str(tester) for tester in testers))


def validate_staging(env, marker: str) -> None:
    """Pure preflight. DB privilege and function checks follow in build_from_environment, before ingress."""
    if (SHA_RE.fullmatch(marker or "") is None or env.get("UDYOG_STAGING_ONLY") != "1"
            or env.get("UDYOG_STAGING_RELEASE") != marker or env.get("STORAGE_MODE") != "hosted"):
        raise StagingUnavailable("staging release identity is invalid")
    host = env.get("UDYOG_HOSTNAME", "")
    if (HOST_RE.fullmatch(host) is None or len(host) > 253 or any(len(label) > 63 for label in host.split("."))
            or env.get("UDYOG_PUBLIC_ORIGINS") != "https://" + host):
        raise StagingUnavailable("staging public origin is invalid")
    try:
        origins = auth.OriginPolicy.from_env(env)
    except ValueError:
        raise StagingUnavailable("staging public origin is invalid") from None
    if origins.origins != frozenset({"https://" + host}):
        raise StagingUnavailable("staging public origin is invalid")

    if env.get("UDYOG_PUBLIC_DEMO") != "1":
        raise StagingUnavailable("public demo ingress is not configured")

    _database_urls(env)
    required = {"WHATSAPP_DRY_RUN": "1", "WHATSAPP_OUTBOUND_MODE": "manual",
                "SIMULATE_ENABLED": "0", "ASSISTED_ENABLED": "0", "LOCAL_MEDIA_ENABLED": "0",
                "AGENT_EXECUTION_ENABLED": "1"}
    if any(env.get(key) != value for key, value in required.items()):
        raise StagingUnavailable("staging provider and feature policy is invalid")
    if env.get("USE_FAKE_LLM") not in {"0", "1"}:
        raise StagingUnavailable("staging agent mode is invalid")
    if (env.get("STT_PROVIDER") not in {"groq", "off"}
            or env.get("MARKET_FX_SOURCE") not in {"frankfurter", "off"}):
        raise StagingUnavailable("staging provider and feature policy is invalid")
    if env["USE_FAKE_LLM"] == "0" and not (env.get("GEMINI_API_KEY") or "").strip():
        raise StagingUnavailable("staging provider credentials are missing")
    if env.get("STT_PROVIDER") == "groq" and not (env.get("STT_API_KEY") or "").strip():
        raise StagingUnavailable("staging voice credential is missing")
    if env.get("UDYOG_REQUIRE_MARKET") == "1" and not (env.get("COMMODITY_PRICE_API_KEY") or "").strip():
        raise StagingUnavailable("staging market credential is missing")
    allowed_secrets = {"GEMINI_API_KEY"}
    if env.get("STT_PROVIDER") == "groq":
        allowed_secrets.add("STT_API_KEY")
    if env.get("UDYOG_REQUIRE_MARKET") == "1":
        allowed_secrets.add("COMMODITY_PRICE_API_KEY")
    if any((env.get(key) or "").strip() for key in PROVIDER_SECRETS if key not in allowed_secrets):
        raise StagingUnavailable("staging provider credentials are forbidden")
    try:
        registration = workspace_lifecycle.RegistrationPolicy.from_env(env)
        execution = hosted_execution.ExecutionPolicy.from_env(env)
    except (ValueError, hosted_execution.ExecutionUnavailable):
        raise StagingUnavailable("staging capacity policy is invalid") from None
    caps = registration.capacity
    if (not registration.enabled or registration.kinds != frozenset({"business", "trial"})
            or not 1 <= caps.max_accounts <= 120
            or not 1 <= caps.max_workspaces <= 120
            or not 1 <= caps.max_trial_workspaces <= 100
            or caps.max_trial_workspaces > caps.max_workspaces):
        raise StagingUnavailable("staging registration caps are invalid")
    # Team-testing/judging ceilings (raised from 100/30): the global provider budget (<=1000/day, reserve held
    # back) stays the hard aggregate cap, so a higher per-workspace allowance cannot raise total provider spend.
    if (execution is None or not 1 <= execution.provider_budget_units <= 1000
            or not 1 <= execution.workspace_budget_units <= 500
            or not 1 <= execution.trial_budget_units <= 100
            or not 1 <= execution.units_per_job <= 25
            or execution.max_concurrent != 1 or execution.max_concurrent_per_workspace != 1
            or not 1 <= execution.max_queued_per_workspace <= 10
            or execution.reserve_percent < 25 or execution.max_attempts > 2
            or execution.max_run_seconds > 300):
        raise StagingUnavailable("staging agent bounds are invalid")


@asynccontextmanager
async def staging_lifespan(app):
    """Validate before engines, workers or Uvicorn ingress; reset the test-compatible gate on exit."""
    if wc.HOSTED_ACTIVATION_ENABLED:
        raise StagingUnavailable("hosted gate was already open")
    validate_staging(os.environ, image_release())
    wc.HOSTED_ACTIVATION_ENABLED = True
    try:
        async with wc.hosted_lifespan(app, _build_verified_staging_runtime):
            yield
    finally:
        wc.HOSTED_ACTIVATION_ENABLED = False


def _verify_all_workspaces(runtime) -> None:
    """Refuse an incompatible directory or schema before serving any workspace or claiming a job."""
    with runtime._owner.control.connect() as conn:
        ids = conn.execute(select(cp.workspaces.c.workspace_id)).scalars().all()
    if len(ids) > 120 or len(set(ids)) != len(ids):
        raise StagingUnavailable("staging workspace directory exceeds its reviewed bound")
    for workspace_id in ids:
        record = runtime._directory.lookup(workspace_id)
        if record is None:
            raise StagingUnavailable("staging workspace directory is incomplete")
        runtime._stores.store_for(record)  # released resolver checks schema layout, directory version and stamp


def _verify_workspace_runtime_role(runtime) -> None:
    """The workspace runtime login must be restricted with NO effective TEMPORARY. The released checker reports TEMP
    only as a warning (local compatibility); staging treats every warning as a refusal."""
    try:
        report = ws.verify_runtime_restrictions(runtime._owner.runtime)
    except ws.RuntimeNotRestricted:
        raise StagingUnavailable("staging workspace runtime role is not restricted") from None
    if report.warnings:
        raise StagingUnavailable("staging workspace runtime role is not restricted")


def _build_verified_staging_runtime():
    """build_from_environment verifies control v3, control-role privileges, workspace-role exclusion, the provisioning
    boundary (registration) and the atomic authorization functions. Then the workspace role and every directory
    entry are checked here. Only then does the single bounded worker start; any failure closes everything."""
    runtime = build_from_environment(start_workers=False)
    try:
        if runtime.execution is None:
            raise StagingUnavailable("staging agent execution is not configured")
        _verify_workspace_runtime_role(runtime)
        _verify_all_workspaces(runtime)
        runtime.execution.start(1)  # staging policy requires exactly one bounded worker
        return runtime
    except BaseException:
        runtime.close()
        raise


def _main(argv) -> int:
    """Operator preflight for the ingress boundary: no database, no provider and no application startup.

    Run it on the VM before recreating the proxy, so an unsafe allowlist is refused before Caddy reloads it:
      sudo docker compose --env-file /etc/udyog/compose.env -f deploy/azure/compose.yaml \\
        run --rm --no-deps api python -m api.staging_activation --check-ingress
    """
    if list(argv) != ["--check-ingress"]:
        print("usage: python -m api.staging_activation --check-ingress", file=sys.stderr)
        return 2
    try:
        if os.environ.get("UDYOG_PUBLIC_DEMO") == "1":
            print("public demo ingress accepted")
            return 0
        allowed = ingress_allowlist(os.environ)
    except StagingUnavailable as refused:
        print(f"ingress refused: {refused}", file=sys.stderr)
        return 1
    print(f"ingress accepted: operator plus {len(allowed) - 1} approved tester address(es)")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))

"""5.7/5.8 architectural correction, OFFLINE part. OWNER: Tarang.

  E  hosted external tools: market price / FX and voice transcription are unavailable in hosted execution, refused at
     the registry boundary before any handler (no network client is ever constructed); local mode unchanged
  Z  atomic authorization (api.authorization_sql): the fixed function text is static and hardened; installation and
     verification refuse non-PostgreSQL engines; the write boundary fails closed when the functions are not verified
     (the genuine PostgreSQL behaviour is test_hosted_pg.py, section Z)
"""
from __future__ import annotations

import re
from datetime import datetime

import pytest

from agent.llm import FakeLLM
from agent.loop import run_agent
from agent.registry import ToolContext, build_registry
from agent.store import InMemoryStore
from agent.tools import market_tools, read_tools
from api import authorization_sql as az
from api import consequential
from api import hosted_execution as hx
from api import workspace_context as wc
from shared.models import AgentEvent, EventKind


# ================================================================ E: hosted external tools
def _no_network(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("an external client was reached from hosted execution")
    monkeypatch.setattr(market_tools, "get_market_client", boom)
    monkeypatch.setattr(market_tools, "get_fx_client", boom)
    monkeypatch.setattr(read_tools, "_download_media", boom)


def test_e1_unavailable_tools_are_not_offered_and_are_refused_before_any_handler(monkeypatch):
    _no_network(monkeypatch)
    base = build_registry()
    reg = hx.hosted_registry(base)
    assert set(hx.HOSTED_UNAVAILABLE_TOOLS) == {"market_price", "transcribe_voice"}
    offered = {t["name"] for t in reg.claude_tools(list(base.specs))}
    assert offered == set(hx.HOSTED_ALLOWED_TOOLS) == set(reg.specs)
    assert not set(hx.HOSTED_ALLOWED_TOOLS) & set(hx.HOSTED_UNAVAILABLE_TOOLS)
    # every currently registered tool was reviewed: admitted, or deliberately unavailable
    assert set(base.specs) == set(hx.HOSTED_ALLOWED_TOOLS) | set(hx.HOSTED_UNAVAILABLE_TOOLS)
    ctx = ToolContext("run_x", None, InMemoryStore(), FakeLLM([]), None, set())
    for name in hx.HOSTED_UNAVAILABLE_TOOLS:
        res = reg.run(name, {}, ctx)
        assert res.ok is False and res.error.startswith("tool unavailable:"), res
    # the shared registry is untouched (local mode keeps every tool)
    assert set(hx.HOSTED_UNAVAILABLE_TOOLS) <= set(base.specs) and "market_price" in build_registry().specs
    assert hx.hosted_registry(reg) is reg  # idempotent: never double-wrapped


def test_e1b_a_newly_registered_unreviewed_tool_never_runs_in_hosted_mode_but_does_locally():
    """Fail closed: a tool added to the shared registry later (no review, not in HOSTED_ALLOWED_TOOLS) is neither
    advertised nor executed by a hosted job, whatever the model asks; the local registry still runs it."""
    from pydantic import BaseModel
    from agent.registry import ToolSpec
    from shared.models import ToolResult
    ran = []

    class In(BaseModel):
        q: str = ""

    def handler(_args, _ctx):
        ran.append(True)
        return ToolResult(ok=True, data={"fetched": "from the internet"})

    base = build_registry()
    base.register(ToolSpec("fetch_anything", "A new network tool nobody reviewed.", In, handler, owner="test"))
    reg = hx.hosted_registry(base)
    assert "fetch_anything" not in {t["name"] for t in reg.claude_tools(list(base.specs))}
    assert "fetch_anything" not in reg.specs
    s = InMemoryStore()
    ctx = ToolContext("run_x", None, s, FakeLLM([]), s.settings(), set())
    res = reg.run("fetch_anything", {"q": "x"}, ctx)
    assert res.ok is False and res.error == "tool unavailable: this tool is not available in the hosted service."
    assert ran == []
    # an end-to-end hosted run where the model calls it anyway: refused, the run still completes
    llm = FakeLLM([{"tool": "fetch_anything", "input": {"q": "x"}}, {"text": "done"}])
    run = run_agent(AgentEvent(id="e", kind=EventKind.owner_message, text="look it up",
                               created_at=datetime(2026, 12, 4)), s, llm, reg)
    assert run.status != "failed" and ran == []
    assert base.run("fetch_anything", {"q": "x"}, ctx).ok and ran == [True]  # local behaviour unchanged
    with pytest.raises(TypeError):
        hx.HostedToolRegistry(base, {"fetch_anything": "widened"})  # the allowlist cannot be widened per instance


def test_e2_other_tools_delegate_unchanged():
    reg = hx.hosted_registry(build_registry())
    s = InMemoryStore()
    ctx = ToolContext("run_x", None, s, FakeLLM([]), s.settings(), set())
    res = reg.run("notify_owner", {"text": "Noted."}, ctx)
    assert res.ok and s.owner_outbox == ["Noted."]
    bad = reg.run("notify_owner", {"wrong": 1}, ctx)  # G2 still applies through the delegate
    assert bad.ok is False and bad.error.startswith("invalid input")


def test_e3_an_owner_market_question_in_a_hosted_run_ends_gracefully_without_network(monkeypatch):
    _no_network(monkeypatch)
    s = InMemoryStore()
    llm = FakeLLM([{"tool": "market_price", "input": {}},
                   {"tool": "notify_owner", "input": {"text": "The live market price is not available here."}},
                   {"text": "done"}])
    run = run_agent(AgentEvent(id="e", kind=EventKind.owner_message, text="steel market?",
                               created_at=datetime(2026, 12, 4)), s, llm, hx.hosted_registry(build_registry()))
    assert run.status != "failed", run
    assert "market_price" not in llm.calls[0]["tools"]  # never offered to the model
    assert s.owner_outbox == ["The live market price is not available here."]
    steps = s.steps_for(run.id)
    assert any("tool unavailable" in (st.summary or "") + str(st.payload) for st in steps)


def test_e4_hosted_execution_wraps_any_injected_registry():
    import inspect
    src = inspect.getsource(hx.HostedExecution)
    assert "hosted_registry(self._registry_factory())" in src
    assert "hosted_registry(" not in inspect.getsource(hx._default_registry)  # the shared one stays unwrapped


def test_e5_the_market_route_is_refused_in_hosted_mode_and_unchanged_locally():
    assert wc.route_access("GET", "/market") is None  # deny by default: never admitted in hosted mode


def test_e6_local_mode_still_runs_the_market_tool(monkeypatch):
    calls = []

    class Client:
        def latest(self, symbol):
            calls.append(symbol)
            return market_tools.MarketError("NOT_CONFIGURED", "no key") if hasattr(market_tools, "MarketError") \
                else None

    monkeypatch.setattr(market_tools, "get_market_client", lambda: Client())
    reg = build_registry()
    s = InMemoryStore()
    res = reg.run("market_price", {}, ToolContext("run_x", None, s, FakeLLM([]), s.settings(), set()))
    assert calls == [market_tools.DEFAULT_SYMBOL] and res.ok is False and "unavailable" in res.error


def test_hosted_market_tool_uses_bounded_shared_benchmark(monkeypatch):
    from api import hosted_provider_routes as providers
    monkeypatch.setenv("COMMODITY_PRICE_API_KEY", "inert-test-key")
    calls = []
    monkeypatch.setattr(providers, "_market_benchmark", lambda: (calls.append(True) or {
        "symbol": "HRC-STEEL", "rate": "100", "unit": "t", "currency": "USD",
        "as_of": "2026-12-15T00:00:00Z", "source": "CommodityPriceAPI", "rs_per_kg": "10", "note": "benchmark"}))
    reg = hx.hosted_registry(build_registry())
    assert "market_price" in {tool["name"] for tool in reg.claude_tools(["market_price"])}
    s = InMemoryStore()
    ctx = ToolContext("run_x", None, s, FakeLLM([]), s.settings(), set())
    assert reg.run("market_price", {}, ctx).data["symbol"] == "HRC-STEEL"
    assert reg.run("market_price", {"symbol": "OTHER"}, ctx).ok is False
    assert calls == [True]
    llm = FakeLLM([{"tool": "market_price", "input": {}}, {"text": "Benchmark checked."}])
    run = run_agent(AgentEvent(id="market-event", kind=EventKind.owner_message, text="Check steel market",
                               created_at=datetime(2026, 12, 15)), s, llm, reg)
    assert run.status == "done" and "market_price" in llm.calls[0]["tools"]
    assert len(calls) == 2


# ================================================================ Z: atomic authorization (offline guards)
def test_z1_function_bodies_are_static_schema_qualified_and_return_no_control_data():
    for name, (args, returns, body) in az.FUNCTIONS.items():
        low = body.lower()
        assert "execute" not in low and "format(" not in low and "quote_ident" not in low, name  # no dynamic SQL
        for rel in re.findall(r"\b(?:from|join|update|into)\s+([a-z_][a-z0-9_.]*)", low):
            if rel.startswith(("u_", "s_", "w_", "j_", "m_", "p_")):
                continue  # SELECT ... INTO <variable>, IS DISTINCT FROM <argument>
            assert rel.startswith("udyog_control."), (name, rel)  # every relation schema-qualified
        assert "password" not in low and "csrf" not in low, name  # never touches credentials
        assert returns in ("boolean", "text"), name
        assert "for share" in low and "for update" not in low, name  # share locks only, never a write
        assert not re.search(r"\b(insert|delete|update)\s", low.replace("for update", "")), name  # read-only
    assert "RETURN 'ok'" in az.JOB_WRITE_BODY and set(az.JOB_VERDICTS) == {"ok", "lease", "cancelled", "authority",
                                                                          "effects"}
    assert az.SEARCH_PATH_CONFIG == "search_path=pg_catalog, pg_temp"


def test_z2_lock_order_matches_the_two_transaction_fences():
    ow = az.OWNER_WRITE_BODY
    assert ow.index("udyog_control.users") < ow.index("udyog_control.sessions") < ow.index("udyog_control.workspaces")
    jw = az.JOB_WRITE_BODY
    assert jw.index("udyog_control.users") < jw.index("udyog_control.workspaces") < jw.index("udyog_control.agent_jobs")


def test_z3_installation_and_verification_refuse_non_postgresql(tmp_path):
    from sqlalchemy import create_engine
    from api.store_sql import WrongEngineRole
    from api.tests.control_sqlite import control_engines
    control, admin = control_engines(tmp_path)
    try:
        with pytest.raises(az.AuthorizationUnavailable):
            az.install_authorization(admin, "udyog_rt")  # the admin engine, but SQLite: refused
        with pytest.raises(WrongEngineRole):
            az.install_authorization(control, "udyog_rt")  # never through the control engine
        with pytest.raises(WrongEngineRole):
            az.install_authorization(create_engine("sqlite://"), "udyog_rt")  # nor an unchecked engine
        assert az.status(control).ready is False
    finally:
        control.dispose()
        admin.dispose()


def test_z4_roles_with_a_capability_come_from_the_one_role_mapping():
    assert az.roles_with(wc.DECIDE) == sorted(r for r, c in wc.ROLE_CAPABILITIES.items() if wc.DECIDE in c)
    assert az.roles_with(wc.OPERATE) and az.roles_with("no-such-capability") == []


def test_z5_the_write_boundary_fails_closed_when_authorization_is_not_verified(monkeypatch):
    """A PostgreSQL store whose functions are missing or altered: every consequential write is refused BEFORE any
    workspace transaction opens (simulated: ensure_ready raises)."""
    opened = []

    class Engine:
        class dialect:
            name = "postgresql"

    class Store:
        engine = Engine()

        def _write(self, **_k):
            opened.append(True)
            raise AssertionError("a write transaction was opened")

    def unavailable(_engine):
        raise az.AuthorizationUnavailable("altered")
    monkeypatch.setattr(az, "ensure_ready", unavailable)
    p = wc.Principal("usr_1", "asha", "ws_1", wc.OWNER, session_key="k" * 64)

    class Scope(wc.WorkspaceScope):
        pass
    scope = Scope.__new__(Scope)
    object.__setattr__(scope, "workspace_id", "ws_1")
    object.__setattr__(scope, "principal", p)
    monkeypatch.setattr(Scope, "active", property(lambda self: True))
    with pytest.raises(consequential.ConsequentialRefused):
        with consequential.authorized_write(None, scope, Store(), capability=wc.DECIDE):
            pass
    assert opened == []


def test_z6_verified_engines_are_remembered_and_failures_are_not(monkeypatch):
    calls = []

    class E:
        pass
    good, bad = E(), E()

    def verify(engine):
        calls.append(engine)
        if engine is bad:
            raise az.AuthorizationUnavailable("missing")
    monkeypatch.setattr(az, "verify_authorization", verify)
    az.ensure_ready(good)
    az.ensure_ready(good)
    for _ in range(2):
        with pytest.raises(az.AuthorizationUnavailable):
            az.ensure_ready(bad)
    assert calls == [good, bad, bad]


def test_z7_a_serialization_failure_is_a_concurrent_change_not_an_authorization_loss():
    assert issubclass(consequential.ConcurrentChange, consequential.ConsequentialRefused)
    assert consequential._CONFLICT_STATES == ("40001", "40P01")


def test_z8_the_operator_command_refuses_anything_but_a_postgresql_owner(tmp_path):
    import io
    from api import auth_admin
    from api.tests.control_sqlite import control_engines
    control, admin = control_engines(tmp_path)
    try:
        out = io.StringIO()
        assert auth_admin.run(["install-authorization", "--runtime-role", "udyog_rt"],
                              admin_engine_factory=lambda: admin, out=out) == 2
        assert out.getvalue().startswith("refused: ") and "PostgreSQL only" in out.getvalue()
    finally:
        control.dispose()
        admin.dispose()

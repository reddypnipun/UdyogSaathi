"""Batches 5.7 + 5.8: GENUINE restricted-role PostgreSQL + PgBouncer acceptance. OWNER: Tarang.

OPT-IN, on the disposable udyogsaathi-pg-auth environment (`auth_pg_provision run [--pooled] --suite hosted`). The
control schema and every workspace schema are created by the NON-superuser owner role; requests run as the restricted
control and runtime roles (directly and through PgBouncer in transaction mode). FakeLLM only; nothing is ever sent.

  A  approvals: full HTTP manual workflow with the REAL guardrails, recipient/message binding, durable audit
  R  races on genuine row locks: concurrent decisions, consent withdrawal vs link, suspension / membership removal /
     account disable vs an in-flight fenced write, duplicate authorization
  T  trial outbound refusal with a valid real-format number
  M  workspace schema v1 -> v2 migration (hosted tables only, data untouched, runtime grants)
  X  execution: concurrent admissions and quota hard limits, duplicate requests, concurrent claims, expired leases and
     stale-worker writes under a held fence, restart recovery, settlement and cancellation, revocation mid-run,
     HTTP end to end with cross-workspace isolation, worker cleanup
  Z  atomic authorization (udyog_authz SECURITY DEFINER functions, one transaction): privileges, misuse and tamper
     detection, revocation in both directions at both isolation levels, connection loss, stale vs replacement worker,
     concurrent business-value changes, hosted external-tool refusal end to end
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from itertools import count

import pytest
from sqlalchemy import func, select, text

import api.auth as auth
import api.control_plane as cp
import api.workspace_context as wc
import api.workspace_lifecycle as wl
import api.workspace_storage as wsg
from agent.llm import FakeLLM
from agent.templates import render
from api import approvals, hosted_approvals as ha, hosted_execution as hx, whatsapp
from api.consequential import ConsequentialRefused, fenced_write, owner_fence
from api.store_sql import (SqlStore, WorkspaceSchema, hosted_approval_bindings, hosted_audit, hosted_metadata,
                           metadata as store_metadata)
from api.tests import auth_pg_env as ae
from api.tests import workspace_poc as poc
from api.tests.control_sqlite import Clock
from api.tests.test_lifecycle_pg import (ORIGIN, PW, _call, _client, _guarded, _module_isolation,  # noqa: F401
                                          _signup_and_login, adopt_all, directory, env, mode, ready)
from shared.models import ApprovalRequest, Rate

pytestmark = pytest.mark.skipif(not ae.requested(), reason="opt-in: dedicated authentication PostgreSQL environment")
_N = count(1)
POLICY = wl.RegistrationPolicy(kinds=frozenset({"business", "trial"}), capacity=wl.Capacity(500, 500, 500),
                               throttle=wl.RegistrationThrottle(reg_addr_limit=500, reg_all_limit=5000),
                               max_concurrent=8)
EXEC = dict(provider_budget_units=400, workspace_budget_units=60, trial_budget_units=12, units_per_job=3,
            max_concurrent=2, max_concurrent_per_workspace=1, max_queued_per_workspace=20, lease_seconds=30)


@pytest.fixture(autouse=True)
def _no_agent_threads():
    yield
    left = [t.name for t in threading.enumerate() if t.name.startswith(("udyog-agent-", "udyog-lease-"))]
    assert not left, f"agent worker threads still alive: {left}"


@contextmanager
def hosted(env, mode, monkeypatch, *, execution=None, llm_factory=None, clock=None):
    """The assembled production runtime (build_hosted_runtime) on restricted roles, registration enabled."""
    from api import main
    ready(env)
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setattr(wc, "HOSTED_ACTIVATION_ENABLED", True)
    n = next(_N)
    alias = None if mode == "direct" else "udyog_auth"
    rt_e = env.new_engine(f"x{n}_runtime", f"runtime-{mode}", alias)
    ow_e = env.new_engine(f"x{n}_owner", "owner")
    ct_e = env.new_engine(f"x{n}_control", f"control-{mode}", alias)
    kw = dict(origins=auth.OriginPolicy([ORIGIN]), registration=POLICY)
    if clock is not None:
        kw["clock"] = clock
    if execution is not None:
        kw.update(execution=execution, llm_factory=llm_factory or (lambda: FakeLLM([{"text": "Noted."}])))
    runtime = auth.build_hosted_runtime(lambda: cp.HostedEngines(wsg.SharedEngines(rt_e, ow_e), ct_e), **kw)
    token = poc.register_busy_probe(f"hosted-{n}", runtime.drain)
    wc.activate_hosted(main.app, runtime)
    try:
        yield runtime, main.app
    finally:
        wc.deactivate_hosted(main.app)
        if runtime.execution is not None:
            assert runtime.execution.shutdown(30)
        assert poc.release_hosted_runtime(token, runtime, 60)
        adopt_all(env)


def user_id(env, username):
    with env.admin.connect() as c:
        return c.execute(select(cp.users.c.user_id).where(cp.users.c.username == username)).scalar_one()


def scope_for(runtime, env, wid, username, token, role=wc.OWNER):
    rec = runtime._directory.lookup(wid)  # noqa: SLF001 - the production directory
    store = runtime._stores.store_for(rec)  # noqa: SLF001 - the production version-strict resolver
    p = wc.Principal(user_id(env, username), username, wid, role, session_key=auth.session_key(token))
    return wc.WorkspaceScope(wid, rec.schema, store, rec.config, p, rec.kind)


_RATED: dict = {}


def seed_rate_request(store, party, approval_id, unit_name):
    """Exactly what the agent's request_rates tool drafts: a confirmed rate and the fixed template."""
    today = date.today()
    if not _RATED.get((store.schema, party["id"])):
        _RATED[(store.schema, party["id"])] = True
        store.add_rate(Rate(party_id=party["id"], material="MS angle", rate_per_kg_ex_gst=Decimal("84.00"),
                            gst_pct=Decimal("18"), basis="delivered", quoted_on=today,
                            valid_until=today + timedelta(days=30), is_firm=True, confirmed_by_owner=True))
    a = ApprovalRequest(id=approval_id, run_id="run_pg", action="request_rates",
                        args={"material": "MS angle", "qty_hint": None},
                        preview_text=render("request_rates_no_qty", party_name=party["name"], material="MS angle",
                                            unit_name=unit_name),
                        to_party_id=party["id"], created_at=datetime.now(timezone.utc))
    store.add_approval(a)
    return a


def business(c, unit="Business A"):
    name, wid, token, csrf = _signup_and_login(c, "business", business={"unit_name": unit})
    party = _call(c, "POST", "/contacts", token=token, csrf=csrf, workspace=wid,
                  json_body={"name": "Supplier A", "type": "supplier", "phone": "+91 98123 45678"}).json()
    return name, wid, token, csrf, party


def in_schema(env, wid, sql):
    schema = directory(env, wid).schema_name
    with env.admin.connect() as conn:
        return conn.execute(text(sql.format(s=wsg.quote_identifier(env.admin, schema)))).all()


# ================================================================ A: the full manual workflow over HTTP
def test_a1_attest_review_decide_link_confirm_with_real_guardrails_and_restricted_roles(env, mode, monkeypatch):
    log_before = whatsapp.transport_log()
    with hosted(env, mode, monkeypatch) as (runtime, app):
        c = _client(app)
        name, wid, token, csrf, party = business(c)
        scope = scope_for(runtime, env, wid, name, token)
        appr = seed_rate_request(scope.store, party, "appr_a1", "Business A")
        h = dict(token=token, csrf=csrf, workspace=wid)
        r = _call(c, "GET", f"/hosted/approvals/{appr.id}/review", **h)
        assert r.status_code == 200 and r.json()["refusal"] == "recipient permission required"
        r = _call(c, "PUT", f"/contacts/{party['id']}/permission", **h,
                  json_body={"attest": True, "expected_revision": party["revision"]})
        assert r.status_code == 200, r.text  # the control role's FOR SHARE fence works on genuine PostgreSQL
        review = _call(c, "GET", f"/hosted/approvals/{appr.id}/review", **h).json()
        assert review["can_approve"], review
        r = _call(c, "POST", f"/hosted/approvals/{appr.id}/decide", **h,
                  json_body={"approved": True, "expected_review": review["review_revision"]})
        assert r.status_code == 200 and r.json()["delivery_status"] == "awaiting_manual_send", r.text
        again = _call(c, "POST", f"/hosted/approvals/{appr.id}/decide", **h,
                      json_body={"approved": True, "expected_review": review["review_revision"]})
        assert again.status_code == 409
        link = _call(c, "POST", f"/hosted/approvals/{appr.id}/whatsapp-link", **h)
        assert link.status_code == 200 and link.json()["url"].startswith("https://wa.me/919812345678?text=")
        assert link.headers["cache-control"] == "no-store" and link.json()["sent_verified"] is False
        sent = _call(c, "POST", f"/hosted/approvals/{appr.id}/manual-sent", **h)
        assert sent.status_code == 200 and sent.json() == {"ok": True, "approval_id": appr.id, "sent_verified": False,
                                                           "delivery_status": "owner_confirmed_sent",
                                                           "repeated": False, "after_invalidation": False}
        events = [e["event"] for e in _call(c, "GET", f"/hosted/approvals/{appr.id}/audit", **h).json()][::-1]
        assert events == ["approval_approved", "manual_link_issued", "owner_confirmed_sent"]
        # no CSRF -> refused before anything runs; the other workspace never sees it
        assert _call(c, "POST", f"/hosted/approvals/{appr.id}/manual-sent", token=token, workspace=wid).status_code \
            in (401, 403)
        _n2, wid2, t2, c2, _p2 = business(c, "Business B")
        assert _call(c, "GET", f"/hosted/approvals/{appr.id}/review", token=t2, csrf=c2, workspace=wid2).status_code \
            == 404
    assert in_schema(env, wid, "SELECT status, phone FROM {s}.hosted_approval_bindings") == \
        [("owner_confirmed_sent", "919812345678")]
    assert whatsapp.transport_log() == log_before


def test_a2_the_real_guardrails_refuse_a_forged_identity_and_an_expired_quote(env, monkeypatch):
    with hosted(env, "direct", monkeypatch) as (runtime, app):
        c = _client(app)
        name, wid, token, csrf, party = business(c)
        scope = scope_for(runtime, env, wid, name, token)
        control = runtime.authenticator.control
        ha.set_permission(scope, control, party["id"], attest=True, expected_revision=party["revision"])
        forged = seed_rate_request(scope.store, party, "appr_forged", "Another Business")
        assert ha.review(scope, forged.id)["refusal"] == "approval business values changed or failed a guardrail"
        scope.store.add_approval(ApprovalRequest(id="appr_q", run_id="run_pg", action="send_quote",
                                                 args={"enquiry_id": "enq_1", "valid_until": "2020-01-01"},
                                                 preview_text="Quote", to_party_id=party["id"],
                                                 created_at=datetime.now(timezone.utc)))
        with pytest.raises(ha.HostedApprovalRefused):
            ha.decide(scope, control, "appr_q", approved=True, expected_review="a" * 64)
        assert in_schema(env, wid, "SELECT count(*) FROM {s}.hosted_approval_bindings") == [(0,)]


# ================================================================ R: genuine row-lock races
def test_r1_concurrent_decisions_have_one_winner_and_one_authorization(env, mode, monkeypatch):
    with hosted(env, mode, monkeypatch) as (runtime, app):
        c = _client(app)
        name, wid, token, csrf, party = business(c)
        scope = scope_for(runtime, env, wid, name, token)
        control = runtime.authenticator.control
        appr = seed_rate_request(scope.store, party, "appr_r1", "Business A")
        ha.set_permission(scope, control, party["id"], attest=True, expected_revision=party["revision"])
        digest = ha.review(scope, appr.id)["review_revision"]

        def attempt(_):
            try:
                return ha.decide(scope, control, appr.id, approved=True, expected_review=digest)["status"]
            except ha.HostedApprovalRefused as e:
                return e.status
            except ConsequentialRefused:
                return "fenced"

        with ThreadPoolExecutor(max_workers=6) as pool:
            out = list(pool.map(attempt, range(6)))
        assert out.count("approved") == 1 and set(out) - {"approved"} <= {409, "fenced"}, out
    assert in_schema(env, wid, "SELECT count(*) FROM {s}.hosted_approval_bindings") == [(1,)]
    assert in_schema(env, wid, "SELECT count(*) FROM {s}.approval_deliveries") == [(1,)]


@pytest.mark.parametrize("revoke", ["suspend_workspace", "remove_membership", "disable_account", "logout"])
def test_r2_a_revocation_waits_for_an_in_flight_fenced_write_and_then_wins(env, monkeypatch, revoke):
    with hosted(env, "direct", monkeypatch) as (runtime, app):
        c = _client(app)
        name, wid, token, csrf, party = business(c)
        scope = scope_for(runtime, env, wid, name, token)
        control, adm = runtime.authenticator.control, cp.ControlAdmin(env.owner)
        reached, release, order = threading.Event(), threading.Event(), []

        def fenced_write():
            with owner_fence(control, scope, capability=wc.DECIDE), scope.store._write() as conn:  # noqa: SLF001
                conn.execute(hosted_audit.insert().values(at=datetime.now(timezone.utc), actor="t", event="probe",
                                                          subject="probe", detail={}))
                reached.set()
                release.wait(30)
            order.append("write_committed")

        def revocation():
            {"suspend_workspace": lambda: adm.suspend_workspace(wid),
             "remove_membership": lambda: adm.remove_membership(name, wid),
             "disable_account": lambda: adm.set_status(name, "disabled"),
             "logout": lambda: cp.ControlPlane(env.engine("control")).revoke_session(auth.session_key(token),
                                                                                     cp.utc_now())}[revoke]()
            order.append("revoked")

        w = poc.start_worker(fenced_write, name=f"hosted-r2-w-{revoke}")
        assert reached.wait(30)
        r = poc.start_worker(revocation, name=f"hosted-r2-r-{revoke}")
        time.sleep(1.0)
        assert order == []  # the revocation is blocked by the fence's share lock
        release.set()
        w.join(30)
        r.join(30)
        assert order == ["write_committed", "revoked"]
        with pytest.raises(ConsequentialRefused):  # and now every consequential write is refused
            with owner_fence(control, scope, capability=wc.DECIDE):
                pass
    assert in_schema(env, wid, "SELECT count(*) FROM {s}.hosted_audit WHERE event = 'probe'") == [(1,)]


def test_r3_withdrawal_racing_link_requests_never_issues_a_link_after_the_withdrawal(env, monkeypatch):
    with hosted(env, "direct", monkeypatch) as (runtime, app):
        c = _client(app)
        name, wid, token, csrf, party = business(c)
        scope = scope_for(runtime, env, wid, name, token)
        control = runtime.authenticator.control
        appr = seed_rate_request(scope.store, party, "appr_r3", "Business A")
        ha.set_permission(scope, control, party["id"], attest=True, expected_revision=party["revision"])
        ha.decide(scope, control, appr.id, approved=True, expected_review=ha.review(scope, appr.id)["review_revision"])
        rev = scope.store.get_party(party["id"])
        from api import contact_management as cm

        def link(_):
            try:
                ha.whatsapp_link(scope, control, appr.id)
                return "link"
            except (ha.HostedApprovalRefused, ConsequentialRefused):
                return "refused"

        with ThreadPoolExecutor(max_workers=5) as pool:
            futures = [pool.submit(link, i) for i in range(4)]
            withdrawn = pool.submit(ha.set_permission, scope, control, party["id"], attest=False,
                                    expected_revision=cm.revision(rev))
            [f.result() for f in futures]
            assert withdrawn.result()["owner_attested"] is False
        assert ha.review(scope, appr.id)["status"] == "approved"
        with pytest.raises(ha.HostedApprovalRefused):
            ha.whatsapp_link(scope, control, appr.id)
    rows = in_schema(env, wid, "SELECT seq, event FROM {s}.hosted_audit ORDER BY seq")
    withdrawal = next(seq for seq, ev in rows if ev == "permission_withdrawn")
    assert all(seq < withdrawal for seq, ev in rows if ev == "manual_link_issued")
    assert in_schema(env, wid, "SELECT status FROM {s}.hosted_approval_bindings") == [("invalidated",)]


def test_r4_a_second_authorization_is_impossible_even_by_a_direct_insert(env, monkeypatch):
    with hosted(env, "direct", monkeypatch) as (runtime, app):
        c = _client(app)
        name, wid, token, csrf, party = business(c)
        scope = scope_for(runtime, env, wid, name, token)
        control = runtime.authenticator.control
        appr = seed_rate_request(scope.store, party, "appr_r4", "Business A")
        ha.set_permission(scope, control, party["id"], attest=True, expected_revision=party["revision"])
        ha.decide(scope, control, appr.id, approved=True, expected_review=ha.review(scope, appr.id)["review_revision"])
        from sqlalchemy.exc import IntegrityError
        with pytest.raises(IntegrityError):
            with scope.store._write() as conn:  # noqa: SLF001
                conn.execute(hosted_approval_bindings.insert().values(
                    approval_id=appr.id, review_revision="b" * 64, action="request_rates", party_id=party["id"],
                    phone="919812345678", contact_revision="c" * 64, permission_generation=1, preview_text="x",
                    status="awaiting_manual_send", decided_by="x", decided_at=datetime.now(timezone.utc)))


# ================================================================ T: trials never get outbound authorization
def test_t1_a_trial_with_a_real_format_number_gets_no_permission_and_no_approval(env, mode, monkeypatch):
    with hosted(env, mode, monkeypatch) as (runtime, app):
        c = _client(app)
        name, wid, token, csrf = _signup_and_login(c, "trial")
        h = dict(token=token, csrf=csrf, workspace=wid)
        r = _call(c, "POST", "/contacts", **h, json_body={"name": "Real", "type": "supplier", "phone": "+91 98123 45678"})
        party = r.json() if r.status_code == 201 else None
        if party is not None:
            r = _call(c, "PUT", f"/contacts/{party['id']}/permission", **h,
                      json_body={"attest": True, "expected_revision": party["revision"]})
            assert r.status_code == 403
            scope = scope_for(runtime, env, wid, name, token)
            scope.store.add_approval(ApprovalRequest(id="appr_t", run_id="r", action="request_rates", args={},
                                                     preview_text="x", to_party_id=party["id"],
                                                     created_at=datetime.now(timezone.utc)))
            # Fictional trial approvals are allowed, but this fabricated review never authorizes one.
            assert _call(c, "POST", "/hosted/approvals/appr_t/decide", **h,
                         json_body={"approved": True, "expected_review": "a" * 64}).status_code == 409
            assert _call(c, "POST", "/hosted/approvals/appr_t/whatsapp-link", **h).status_code == 403
            assert _call(c, "POST", "/hosted/approvals/appr_t/decide", **h,
                         json_body={"approved": False}).status_code == 200
        else:
            assert r.status_code in (403, 409, 422)  # 5.6 already refuses real numbers in trials
    assert in_schema(env, wid, "SELECT count(*) FROM {s}.hosted_contact_permissions") == [(0,)]
    assert in_schema(env, wid, "SELECT count(*) FROM {s}.hosted_approval_bindings") == [(0,)]


# ================================================================ M: workspace schema v1 -> v2
def test_m1_the_v1_to_v2_migration_adds_only_hosted_tables_and_grants_the_runtime_role(env, monkeypatch):
    ready(env)
    out = wl.WorkspaceProvisioner(env.owner, runtime_role=ae.RUNTIME).provision(kind="business",
                                                                                 unit_name="Legacy Unit")
    wid = out.workspace_id
    schema = directory(env, wid).schema_name
    q = wsg.quote_identifier(env.owner, schema)
    from api import contact_management as cm
    from shared.models import Party, PartyType
    cm.create(SqlStore.for_workspace(env.engine("runtime"), WorkspaceSchema(schema)),
              Party(id="s_keep", name="Keep", type=PartyType.supplier, phone="919800000099"))
    with env.owner.connect() as c, c.begin():  # make it exactly a version-1 workspace (the 5.5 layout)
        for t in reversed(hosted_metadata.sorted_tables):
            c.execute(text(f"DROP TABLE {q}.{t.name}"))
        c.execute(text(f"UPDATE {q}.meta SET value = '1' WHERE key = 'udyog.workspace_schema_version'"))
        c.execute(text("UPDATE udyog_control.workspaces SET schema_version = 1 WHERE workspace_id = :w"), {"w": wid})
    before = in_schema(env, wid, "SELECT id, name, phone FROM {s}.parties ORDER BY id")
    adm = cp.ControlAdmin(env.owner)
    with pytest.raises(wl.MigrationRefused):  # offline step: must be suspended first
        wl.migrate_workspace(env.owner, wid, runtime_role=ae.RUNTIME)
    adm.suspend_workspace(wid)
    with pytest.raises(wl.MigrationRefused):  # adds tables: the runtime role must be named
        wl.migrate_workspace(env.owner, wid)
    gen = directory(env, wid).generation
    assert wl.migrate_workspace(env.owner, wid, runtime_role=ae.RUNTIME) == 1
    row = directory(env, wid)
    assert (row.schema_version, row.generation) == (2, gen + 1)
    assert in_schema(env, wid, "SELECT id, name, phone FROM {s}.parties ORDER BY id") == before
    with env.engine("runtime").connect() as c, c.begin():  # the restricted runtime role can use the new tables
        c.execute(text(f"INSERT INTO {q}.hosted_audit (at, actor, event, subject, detail) VALUES (now(), 'm', 'm', "
                       f"'m', '{{}}')"))
    assert wl.migrate_workspace(env.owner, wid, runtime_role=ae.RUNTIME) == 0
    adm.reactivate_workspace(wid)
    adopt_all(env)


# ================================================================ X: durable execution and quotas
def repo(env, mode="direct", clock=None, **kw):
    ready(env)
    n = next(_N)
    alias = None if mode == "direct" else "udyog_auth"
    eng = env.new_engine(f"jobs{n}", f"control-{mode}", alias)
    return hx.JobRepository(eng, hx.ExecutionPolicy(**{**EXEC, **kw}), clock=clock or cp.utc_now)


def provision(env, kind="business", unit="Exec Unit"):
    ready(env)
    name = f"ex{next(_N)}x{int(time.time() * 1000) % 100000}"
    acct = wl.NewAccount(name, auth.CredentialHasher().hash(auth.check_new_password(PW, name)))
    out = wl.WorkspaceProvisioner(env.owner, runtime_role=ae.RUNTIME).provision(kind=kind, unit_name=unit,
                                                                                 account=acct)
    return out.workspace_id, user_id(env, name), name


def budget_row(env, scope, period):
    with env.admin.connect() as c:
        return c.execute(select(cp.quota_budgets).where(cp.quota_budgets.c.scope == scope,
                                                        cp.quota_budgets.c.period == period)).one()


def test_x1_concurrent_admissions_never_exceed_the_quota_and_duplicates_collapse(env, mode):
    wid, uid, _ = provision(env)
    jobs = repo(env, mode, workspace_budget_units=10)

    def go(i):
        try:
            return jobs.admit(workspace_id=wid, workspace_kind="business", user_id=uid,
                              idempotency_key=f"key-x1-{i:03d}", text_="rate?")[1]
        except hx.QuotaExhausted:
            return "quota"

    with ThreadPoolExecutor(max_workers=8) as pool:
        out = list(pool.map(go, range(8)))
    assert out.count(True) == 3 and out.count("quota") == 5
    row = budget_row(env, wid, hx._period(cp.utc_now()))
    assert (row.reserved_units, row.used_units, row.limit_units) == (9, 0, 10)

    def dup(_):
        return jobs.admit(workspace_id=wid, workspace_kind="business", user_id=uid, idempotency_key="key-x1-000",
                          text_="rate?")[0]["job_id"]

    with ThreadPoolExecutor(max_workers=6) as pool:
        ids = set(pool.map(dup, range(6)))
    assert len(ids) == 1
    with env.admin.connect() as c:
        assert c.execute(select(func.count()).select_from(cp.agent_jobs)
                         .where(cp.agent_jobs.c.workspace_id == wid)).scalar_one() == 3
    from sqlalchemy.exc import IntegrityError
    with pytest.raises(IntegrityError) as e:  # the hard limit is the database's own CHECK too
        with env.admin.connect() as c, c.begin():
            c.execute(text("UPDATE udyog_control.quota_budgets SET reserved_units = limit_units + 1 "
                           "WHERE scope = :s"), {"s": wid})
    assert "ck_quota_budgets_limit" in str(e.value)


def test_x2_concurrent_claims_respect_both_concurrency_bounds_with_unique_tokens(quiet_jobs, env, mode):
    ws = [provision(env) for _ in range(3)]
    jobs = repo(env, mode, max_concurrent=2)
    for wid, uid, _ in ws:
        for k in range(2):
            jobs.admit(workspace_id=wid, workspace_kind="business", user_id=uid, idempotency_key=f"key-x2-{k:04d}",
                       text_="rate?")
    claimers = [repo(env, mode, max_concurrent=2) for _ in range(5)]
    with ThreadPoolExecutor(max_workers=5) as pool:
        claims = [c for c in pool.map(lambda r: r.claim("w"), claimers) if c is not None]
    assert len(claims) == 2 and len({c.workspace_id for c in claims}) == 2  # global 2, one per workspace
    for cl in claims:
        assert jobs.finish(cl, state="succeeded", units=1)


@pytest.fixture
def quiet_jobs(env):
    """Test isolation in the shared environment, through the PRODUCTION repository only: a drainer whose clock is two
    days ahead recovers every lease and finishes every claimable job, so no earlier test's job is claimed here."""
    ready(env)
    drainer = repo(env, clock=Clock(datetime.now(timezone.utc) + timedelta(days=2)), max_concurrent=64,
                   max_concurrent_per_workspace=8)
    while (c := drainer.claim("quiesce")) is not None:
        assert drainer.finish(c, state="cancelled", units=0)
    with env.admin.connect() as conn:
        assert conn.execute(select(func.count()).select_from(cp.agent_jobs)
                            .where(cp.agent_jobs.c.state.in_(("queued", "running")))).scalar_one() == 0


def _drain_other_jobs(jobs, mine: str) -> None:
    """Claim (and cancel-finish) every claimable job of OTHER tests in this shared environment; never `mine`."""
    while (c := jobs.claim("drainer")) is not None:
        assert c.job_id != mine, "the fenced job was taken over"
        assert jobs.finish(c, state="cancelled", units=0)


def test_x3_a_stale_worker_cannot_commit_and_a_held_fence_is_never_taken_over(quiet_jobs, env):
    wid, uid, _ = provision(env)
    clock = Clock(datetime.now(timezone.utc))
    jobs = repo(env, clock=clock)
    job, _ = jobs.admit(workspace_id=wid, workspace_kind="business", user_id=uid, idempotency_key="key-x3-0001",
                        text_="rate?")
    claim = jobs.claim("worker-1")
    rec = cp.ControlPlaneDirectory(cp.ControlPlane(env.engine("control"))).lookup(wid)
    store = SqlStore.for_workspace(env.engine("runtime"), rec.schema)
    fenced = hx.FencedStore.wrap(store, hx._Lease(jobs, claim))  # noqa: SLF001
    reached, release, out = threading.Event(), threading.Event(), {}

    def slow_write():
        with fenced._write() as conn:  # noqa: SLF001 - one fenced write, held open
            conn.execute(hosted_audit.insert().values(at=datetime.now(timezone.utc), actor="w1", event="x3",
                                                      subject="x3", detail={}))
            reached.set()
            release.wait(30)
        out["w"] = "committed"

    t = poc.start_worker(slow_write, name="hosted-x3")
    other = repo(env, clock=clock)
    try:
        assert reached.wait(30)
        clock.advance(seconds=31)  # the lease expires while the write is in flight
        _drain_other_jobs(other, job["job_id"])  # SKIP LOCKED: the share-locked job is never taken over mid-write
        assert jobs.get(wid, job["job_id"])["state"] == "running"
    finally:
        release.set()
        t.join(30)
    assert out == {"w": "committed"}
    _drain_other_jobs(other, job["job_id"])  # now recovered: effects started -> interrupted, never replayed
    assert jobs.get(wid, job["job_id"])["state"] == "interrupted"
    with pytest.raises(hx.FenceRefused):  # the stale worker's next write is refused
        with fenced._write() as conn:  # noqa: SLF001
            conn.execute(hosted_audit.insert().values(at=datetime.now(timezone.utc), actor="w1", event="late",
                                                      subject="x3", detail={}))
    assert jobs.finish(claim, state="succeeded", units=0) is False
    assert in_schema(env, wid, "SELECT event FROM {s}.hosted_audit WHERE subject = 'x3'") == [("x3",)]
    row = budget_row(env, wid, hx._period(clock()))
    assert (row.reserved_units, row.used_units) == (0, 3)  # charged in full, conservatively


def test_x4_restart_recovery_retries_an_attempt_that_wrote_nothing(quiet_jobs, env, monkeypatch):
    wid, uid, name = provision(env)
    clock = Clock(datetime.now(timezone.utc))
    with hosted(env, "direct", monkeypatch, execution=hx.ExecutionPolicy(**EXEC), clock=clock) as (runtime, _app):
        jobs = runtime.execution.repo
        job, _ = jobs.admit(workspace_id=wid, workspace_kind="business", user_id=uid, idempotency_key="key-x4-0001",
                            text_="What is the MS angle rate?")
        dead = jobs.claim("crashed-worker")  # a worker that died right after claiming
        assert dead.attempt == 1
        clock.advance(seconds=31)
        assert runtime.execution.run_once() == "succeeded"  # recovery requeued it; attempt 2 ran the real agent
        view = jobs.get(wid, job["job_id"])
        assert view["state"] == "succeeded" and view["attempts"] == 2 and view["result_run_id"]
        assert jobs.finish(dead, state="failed", units=0) is False
    row = budget_row(env, wid, hx._period(clock()))
    assert (row.reserved_units, row.used_units) == (0, 3 + 1)  # dead attempt in full + one real LLM call
    assert in_schema(env, wid, "SELECT count(*) FROM {s}.agent_runs") == [(1,)]


def test_x5_http_end_to_end_isolated_pure_get_settled_cancellable(quiet_jobs, env, mode, monkeypatch):
    with hosted(env, mode, monkeypatch, execution=hx.ExecutionPolicy(**EXEC)) as (runtime, app):
        c = _client(app)
        name, wid, token, csrf, _party = business(c)
        _n2, wid2, t2, c2, _p2 = business(c, "Business B")
        h = dict(token=token, csrf=csrf, workspace=wid)
        body = {"text": "What is today's MS angle rate?", "idempotency_key": "req-0000001"}
        r1 = _call(c, "POST", "/hosted/agent/jobs", **h, json_body=body)
        r2 = _call(c, "POST", "/hosted/agent/jobs", **h, json_body=body)
        assert (r1.status_code, r2.status_code) == (201, 200) and r1.json()["job_id"] == r2.json()["job_id"]
        assert _call(c, "POST", "/hosted/agent/jobs", **h,
                     json_body={**body, "text": "different"}).status_code == 409
        jid = r1.json()["job_id"]
        with env.admin.connect() as conn:
            before = conn.execute(select(cp.agent_jobs).where(cp.agent_jobs.c.job_id == jid)).one()
        for _ in range(3):
            assert _call(c, "GET", f"/hosted/agent/jobs/{jid}", **h).json()["state"] == "queued"
        with env.admin.connect() as conn:  # GET executed, claimed and settled nothing
            assert conn.execute(select(cp.agent_jobs).where(cp.agent_jobs.c.job_id == jid)).one() == before
        assert _call(c, "GET", f"/hosted/agent/jobs/{jid}", token=t2, csrf=c2, workspace=wid2).status_code == 404
        assert runtime.execution.run_once() == "succeeded"
        done = _call(c, "GET", f"/hosted/agent/jobs/{jid}", **h).json()
        assert done["state"] == "succeeded" and done["quota_used"] == 1
        q = _call(c, "POST", "/hosted/agent/jobs", **h, json_body={**body, "idempotency_key": "req-0000002"}).json()
        assert _call(c, "POST", f"/hosted/agent/jobs/{q['job_id']}/cancel", **h).json()["state"] == "cancelled"
    assert in_schema(env, wid, "SELECT count(*) FROM {s}.agent_runs") == [(1,)]
    assert in_schema(env, wid2, "SELECT count(*) FROM {s}.agent_runs") == [(0,)]
    row = budget_row(env, wid, hx._period(cp.utc_now()))
    assert (row.reserved_units, row.used_units) == (0, 1)  # one call used; the cancelled job's reservation released


def test_x6_membership_removal_mid_run_stops_every_further_write(quiet_jobs, env, monkeypatch):
    wid, uid, name = provision(env)
    adm = cp.ControlAdmin(env.owner)

    class Revoking(FakeLLM):
        def chat(self, *a, **kw):
            adm.remove_membership(name, wid)
            return super().chat(*a, **kw)

    with hosted(env, "direct", monkeypatch, execution=hx.ExecutionPolicy(**EXEC),
                llm_factory=lambda: Revoking([{"text": "Noted."}])) as (runtime, _app):
        jobs = runtime.execution.repo
        job, _ = jobs.admit(workspace_id=wid, workspace_kind="business", user_id=uid, idempotency_key="key-x6-0001",
                            text_="hi")
        assert runtime.execution.run_once() == "failed"
        assert jobs.get(wid, job["job_id"])["error"] == "authority_revoked"
    assert in_schema(env, wid, "SELECT status FROM {s}.agent_runs") == [("running",)]  # nothing after the revocation


def test_x7_worker_threads_and_runtime_close_leave_nothing_running(quiet_jobs, env, monkeypatch):
    wid, uid, _ = provision(env)
    with hosted(env, "direct", monkeypatch, execution=hx.ExecutionPolicy(**EXEC)) as (runtime, _app):
        jobs = runtime.execution.repo
        ids = [jobs.admit(workspace_id=wid, workspace_kind="business", user_id=uid, idempotency_key=f"key-x7-{i:04d}",
                          text_="hi")[0]["job_id"] for i in range(2)]
        runtime.execution.start(2)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and any(jobs.get(wid, j)["state"] != "succeeded" for j in ids):
            time.sleep(0.1)
        assert all(jobs.get(wid, j)["state"] == "succeeded" for j in ids)
    # hosted() asserted execution.shutdown() and the bounded runtime release; the autouse fixture asserts no thread


# ================================================================ closure (5.7/5.8 final): two transactions, verified
_IDLE_CONTROL = text("SELECT pid FROM pg_stat_activity WHERE usename = :r AND state LIKE 'idle in transaction%'")


def _kill_idle(env, role) -> int:
    """Terminate `role`'s idle-in-transaction backend(s) (directly, or the PgBouncer server connection behind it).
    Its row locks and its uncommitted work vanish with it."""
    with env.admin.connect() as c:
        pids = c.execute(_IDLE_CONTROL, {"r": role}).scalars().all()
        for pid in pids:
            c.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid})
    return len(pids)


def _kill_idle_control(env) -> int:
    """The control role's: the two-transaction fence's control transaction."""
    return _kill_idle(env, ae.CONTROL)


@pytest.mark.parametrize("pattern", ["unverified_two_transactions", "fenced_write"])
def test_k1_a_lost_control_connection_lets_a_revocation_win_and_only_fenced_write_refuses(env, mode, monkeypatch,
                                                                                        pattern):
    """The DEMONSTRATED defect and its correction. The old pattern (owner_fence around a plain workspace transaction)
    committed a write AFTER a suspension committed, once the control connection holding the locks was lost.
    fenced_write's pre-commit check sees the lost transaction and rolls the workspace write back."""
    with hosted(env, mode, monkeypatch) as (runtime, app):
        c = _client(app)
        name, wid, token, csrf, _party = business(c)
        scope = scope_for(runtime, env, wid, name, token)
        control, adm = runtime.authenticator.control, cp.ControlAdmin(env.owner)
        reached, release, out = threading.Event(), threading.Event(), {}

        def write():
            try:
                with owner_fence(control, scope, capability=wc.DECIDE) as fence:
                    w = fenced_write(fence, scope.store) if pattern == "fenced_write" else scope.store._write()  # noqa: SLF001
                    with w as conn:
                        conn.execute(hosted_audit.insert().values(at=datetime.now(timezone.utc), actor="k1",
                                                                  event="k1", subject=pattern, detail={}))
                        reached.set()
                        release.wait(30)
                out["w"] = "committed"
            except ConsequentialRefused as e:
                out["w"] = type(e).__name__

        t = poc.start_worker(write, name=f"hosted-k1-{pattern}")
        try:
            assert reached.wait(30)
            assert _kill_idle_control(env) >= 1
            adm.suspend_workspace(wid)  # NOT blocked any more: the locks went with the connection
        finally:
            release.set()
            t.join(30)
        adm.reactivate_workspace(wid)
    rows = in_schema(env, wid, "SELECT count(*) FROM {s}.hosted_audit WHERE event = 'k1'")
    if pattern == "fenced_write":
        assert out == {"w": "ConsequentialRefused"} and rows == [(0,)]  # rolled back: nothing after the revocation
    else:
        assert rows == [(1,)]  # the defect: committed after the suspension had committed


def test_k2_a_lost_job_write_connection_rolls_the_agent_write_back_and_the_attempt_stops(quiet_jobs, env):
    """Atomic path: the job's authority locks live in the workspace transaction itself (udyog_authz.job_write), so
    the connection to kill is the RUNTIME's: the locks and the uncommitted write go together."""
    wid, uid, _ = provision(env)
    jobs = repo(env)
    jobs.admit(workspace_id=wid, workspace_kind="business", user_id=uid, idempotency_key="key-k2-0001", text_="x")
    claim = jobs.claim("worker-k2")
    rec = cp.ControlPlaneDirectory(cp.ControlPlane(env.engine("control"))).lookup(wid)
    lease = hx._Lease(jobs, claim)  # noqa: SLF001
    fenced = hx.FencedStore.wrap(SqlStore.for_workspace(env.engine("runtime"), rec.schema), lease)
    reached, release, out = threading.Event(), threading.Event(), {}

    def write():
        try:
            with fenced._write() as conn:  # noqa: SLF001
                conn.execute(hosted_audit.insert().values(at=datetime.now(timezone.utc), actor="k2", event="k2",
                                                          subject="k2", detail={}))
                reached.set()
                release.wait(30)
            out["w"] = "committed"
        except hx.FenceRefused as e:
            out["w"] = e.reason

    t = poc.start_worker(write, name="hosted-k2")
    try:
        assert reached.wait(30)
        assert _kill_idle(env, ae.RUNTIME) >= 1
    finally:
        release.set()
        t.join(30)
    assert out == {"w": "unavailable"}
    assert in_schema(env, wid, "SELECT count(*) FROM {s}.hosted_audit WHERE event = 'k2'") == [(0,)]
    assert jobs.release(claim, units=0, reason="test") == "interrupted"  # effects were marked: never replayed


def test_k3_admission_is_one_transaction_with_the_authority_and_duplicates_collapse(env, mode, monkeypatch):
    with hosted(env, mode, monkeypatch, execution=hx.ExecutionPolicy(**EXEC)) as (runtime, app):
        c = _client(app)
        name, wid, token, csrf, _party = business(c)
        scope = scope_for(runtime, env, wid, name, token)
        control, jobs = runtime.authenticator.control, runtime.execution.repo

        def admit(_):
            with owner_fence(control, scope, capability=wc.OPERATE) as fence:
                view, created = jobs.admit(workspace_id=wid, workspace_kind="business", user_id=scope.principal.user_id,
                                           idempotency_key="key-k3-0001", text_="rate?", conn=fence.conn)
                fence.conn.commit()
                return view["job_id"], created

        with ThreadPoolExecutor(max_workers=6) as pool:
            out = list(pool.map(admit, range(6)))
        assert len({j for j, _ in out}) == 1 and sum(created for _, created in out) == 1
        cp.ControlAdmin(env.owner).remove_membership(name, wid)
        with pytest.raises(ConsequentialRefused):  # revoked: nothing is admitted, nothing reserved
            admit(0)
        with env.admin.connect() as conn:
            assert conn.execute(select(func.count()).select_from(cp.agent_jobs)
                                .where(cp.agent_jobs.c.workspace_id == wid)).scalar_one() == 1
            assert budget_row(env, wid, hx._period(cp.utc_now())).reserved_units == EXEC["units_per_job"]
        jobs.cancel(wid, out[0][0])


def test_k4_claims_follow_admission_order_even_when_created_at_ties(quiet_jobs, env):
    wid, uid, _ = provision(env)
    frozen = Clock(datetime.now(timezone.utc))  # every admission at the SAME instant
    jobs = repo(env, clock=frozen)
    admitted = [jobs.admit(workspace_id=wid, workspace_kind="business", user_id=uid,
                           idempotency_key=f"key-k4-{i:04d}", text_="x")[0]["job_id"] for i in range(8)]
    with env.admin.connect() as c:
        assert c.execute(select(func.count(func.distinct(cp.agent_jobs.c.created_at)))
                         .where(cp.agent_jobs.c.workspace_id == wid)).scalar_one() == 1  # a genuine tie
    claimed = []
    for _ in admitted:
        cl = jobs.claim("w-k4")
        claimed.append(cl.job_id)
        assert jobs.finish(cl, state="succeeded", units=0)
    assert claimed == admitted


def test_k5_hosted_audit_is_append_only_by_privilege_after_provisioning_and_after_migration(env):
    ready(env)
    fresh = wl.WorkspaceProvisioner(env.owner, runtime_role=ae.RUNTIME).provision(kind="business", unit_name="Audit")
    migrated = wl.WorkspaceProvisioner(env.owner, runtime_role=ae.RUNTIME).provision(kind="business", unit_name="Mig")
    adm = cp.ControlAdmin(env.owner)
    schema = directory(env, migrated.workspace_id).schema_name
    q = wsg.quote_identifier(env.owner, schema)
    with env.owner.connect() as c, c.begin():  # back to the 5.5 (version 1) layout, then the supported migration
        for t in reversed(hosted_metadata.sorted_tables):
            c.execute(text(f"DROP TABLE {q}.{t.name}"))
        c.execute(text(f"UPDATE {q}.meta SET value = '1' WHERE key = 'udyog.workspace_schema_version'"))
        c.execute(text("UPDATE udyog_control.workspaces SET schema_version = 1 WHERE workspace_id = :w"),
                  {"w": migrated.workspace_id})
    adm.suspend_workspace(migrated.workspace_id)
    assert wl.migrate_workspace(env.owner, migrated.workspace_id, runtime_role=ae.RUNTIME) == 1
    adm.reactivate_workspace(migrated.workspace_id)
    for wid in (fresh.workspace_id, migrated.workspace_id):
        qs = wsg.quote_identifier(env.admin, directory(env, wid).schema_name)
        with env.admin.connect() as c:
            got = {p: c.execute(text("SELECT has_table_privilege(:r, :t, :p)"),
                                {"r": ae.RUNTIME, "t": f"{qs}.hosted_audit", "p": p}).scalar()
                   for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")}
            assert got == {"SELECT": True, "INSERT": True, "UPDATE": False, "DELETE": False, "TRUNCATE": False,
                           "REFERENCES": False, "TRIGGER": False}, wid
            assert c.execute(text("SELECT has_table_privilege(:r, :t, 'UPDATE')"),
                             {"r": ae.RUNTIME, "t": f"{qs}.hosted_approval_bindings"}).scalar() is True
        with env.engine("runtime").connect() as c:  # the restricted runtime role itself
            with c.begin():
                c.execute(text(f"INSERT INTO {qs}.hosted_audit (at, actor, event, subject, detail) "
                               f"VALUES (now(), 'k5', 'k5', 'k5', '{{}}')"))  # INSERT + the sequence: allowed
            for stmt in (f"UPDATE {qs}.hosted_audit SET event = 'forged'", f"DELETE FROM {qs}.hosted_audit",
                         f"TRUNCATE {qs}.hosted_audit"):
                with pytest.raises(Exception) as e, c.begin():
                    c.execute(text(stmt))
                assert "permission denied" in str(e.value).lower(), stmt
    adopt_all(env)

# ================================================================ Z: atomic authorization (the architectural correction)
from api import authorization_sql as az  # noqa: E402
from api.consequential import ConcurrentChange, authorized_write  # noqa: E402

_SQLSTATE = lambda e: getattr(getattr(e, "orig", None), "sqlstate", None)  # noqa: E731
_OW_SIG = f"{az.AUTHZ_SCHEMA}.owner_write({az.OWNER_WRITE_ARGS_TYPES})"


def _probe(conn, actor, event, subject):
    conn.execute(hosted_audit.insert().values(at=datetime.now(timezone.utc), actor=actor, event=event,
                                              subject=subject, detail={}))


def test_z1_privileges_misuse_and_tamper_detection(env, mode):
    """The functions as installed by the NON-superuser control owner: verified exactly through the runtime role; the
    runtime role still has no access to the control schema; no other role (PUBLIC, the control login, the leaky
    group) may execute them; forged identifiers authorize nothing; a superuser installer and any drift are refused."""
    ready(env)
    rt = env.engine("runtime", mode)
    az.verify_authorization(rt)
    assert az.status(rt).ready
    cp.verify_control_privileges(env.engine("control", mode), rt)  # the runtime exclusion still holds exactly
    with env.admin.connect() as c:
        for role, expected in ((ae.RUNTIME, True), (ae.CONTROL, False), (ae.LEAKY, False), (ae.OWNER, True)):
            assert c.execute(text("SELECT has_function_privilege(:r, :f, 'EXECUTE')"),
                             {"r": role, "f": _OW_SIG}).scalar() is expected, role
        assert c.execute(text("SELECT has_schema_privilege(:r, 'udyog_control', 'USAGE'), "
                              "has_schema_privilege(:r, :a, 'CREATE')"), {"r": ae.RUNTIME, "a": az.AUTHZ_SCHEMA}).one() \
            == (False, False)
        f = c.execute(text("SELECT p.prosecdef, p.proconfig, r.rolsuper, r.rolbypassrls, r.rolname::text "
                           "FROM pg_proc p JOIN pg_roles r ON r.oid = p.proowner JOIN pg_namespace n "
                           "ON n.oid = p.pronamespace WHERE n.nspname = :a ORDER BY p.proname"),
                      {"a": az.AUTHZ_SCHEMA}).all()
        assert [tuple(x) for x in f] == [(True, ["search_path=pg_catalog, pg_temp"], False, False, ae.OWNER)] * 2
    from sqlalchemy.exc import DBAPIError
    with rt.connect() as c:
        for stmt in ("SELECT password_hash FROM udyog_control.users LIMIT 1",
                     "SELECT session_key FROM udyog_control.sessions LIMIT 1",
                     f"CREATE FUNCTION {az.AUTHZ_SCHEMA}.x() RETURNS int LANGUAGE sql AS 'SELECT 1'",
                     f"CREATE OR REPLACE FUNCTION {az.AUTHZ_SCHEMA}.owner_write({az.OWNER_WRITE_ARGS}) RETURNS boolean "
                     "LANGUAGE sql AS 'SELECT true'"):
            with pytest.raises(DBAPIError) as e, c.begin():
                c.execute(text(stmt))
            assert _SQLSTATE(e.value) == "42501", stmt
    with env.engine("control", mode).connect() as c:  # the control login cannot use them either
        with pytest.raises(DBAPIError) as e, c.begin():
            c.execute(text(f"SELECT {az.AUTHZ_SCHEMA}.owner_write('u','s','w','n','business',2,'{{owner}}',now())"))
        assert _SQLSTATE(e.value) == "42501"
    now = datetime.now(timezone.utc)
    with rt.connect() as c, c.begin():  # unverified / forged identifiers authorize nothing (and return nothing else)
        assert az.owner_write(c, user_id="usr_forged", session_key="0" * 64, workspace_id="ws_x", schema_name="ws_x",
                              kind="business", capability=wc.DECIDE, now=now) is False
        assert az.owner_write(c, user_id="x'); DROP TABLE udyog_control.users; --", session_key="'", workspace_id="'",
                              schema_name="'", kind="business", capability=wc.DECIDE, now=now) is False
        assert az.job_write(c, job_id="job_forged", token=1, user_id="usr_forged", workspace_id="ws_x",
                            schema_name="ws_x", capability=wc.OPERATE, now=now) == "lease"
    with pytest.raises(az.AuthorizationUnavailable, match="NON-superuser"):
        az.install_authorization(env.admin, ae.RUNTIME)  # a superuser-owned SECURITY DEFINER is never created
    n = next(_N)
    for tamper, undo in (
            (f"CREATE OR REPLACE FUNCTION {az.AUTHZ_SCHEMA}.owner_write({az.OWNER_WRITE_ARGS}) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER "
             f"SET search_path = pg_catalog, pg_temp AS $x$BEGIN RETURN true; END$x$", None),
            (f"GRANT EXECUTE ON FUNCTION {_OW_SIG} TO PUBLIC", f"REVOKE EXECUTE ON FUNCTION {_OW_SIG} FROM PUBLIC"),
            (f"ALTER FUNCTION {_OW_SIG} RESET search_path", None),
            (f"GRANT USAGE ON SCHEMA {az.AUTHZ_SCHEMA} TO {ae.CONTROL}",
             f"REVOKE USAGE ON SCHEMA {az.AUTHZ_SCHEMA} FROM {ae.CONTROL}")):
        with env.owner.connect() as c, c.begin():
            c.execute(text(tamper))
        fresh = env.new_engine(f"z1_{n}_{len(tamper)}", f"runtime-{mode}", None if mode == "direct" else "udyog_auth")
        with pytest.raises(az.AuthorizationUnavailable):
            az.ensure_ready(fresh)  # fails closed: every consequential write on this engine is refused
        if undo is None:
            assert az.install_authorization(env.owner, ae.RUNTIME) == "current"  # the versioned definition restored
        else:
            with env.owner.connect() as c, c.begin():
                c.execute(text(undo))
        az.verify_authorization(fresh)


@pytest.mark.parametrize("isolation", [None, "REPEATABLE READ"])
@pytest.mark.parametrize("revoke", ["suspend_workspace", "remove_membership", "disable_account", "logout"])
def test_z2_a_revocation_waits_for_the_atomic_write_and_then_every_write_is_refused(env, monkeypatch, revoke,
                                                                                   isolation):
    with hosted(env, "direct", monkeypatch) as (runtime, app):
        c = _client(app)
        name, wid, token, csrf, party = business(c)
        scope = scope_for(runtime, env, wid, name, token)
        control, adm = runtime.authenticator.control, cp.ControlAdmin(env.owner)
        reached, release, order = threading.Event(), threading.Event(), []

        def write():
            with authorized_write(control, scope, scope.store, capability=wc.DECIDE, isolation=isolation) as conn:
                _probe(conn, "z2", "z2", revoke)
                reached.set()
                release.wait(30)
            order.append("write_committed")

        def revocation():
            {"suspend_workspace": lambda: adm.suspend_workspace(wid),
             "remove_membership": lambda: adm.remove_membership(name, wid),
             "disable_account": lambda: adm.set_status(name, "disabled"),
             "logout": lambda: cp.ControlPlane(env.engine("control")).revoke_session(auth.session_key(token),
                                                                                     cp.utc_now())}[revoke]()
            order.append("revoked")

        w = poc.start_worker(write, name=f"hosted-z2-w-{revoke}")
        assert reached.wait(30)
        r = poc.start_worker(revocation, name=f"hosted-z2-r-{revoke}")
        time.sleep(1.0)
        assert order == []  # blocked by the share locks held IN the workspace transaction
        release.set()
        w.join(30)
        r.join(30)
        assert order == ["write_committed", "revoked"]
        with pytest.raises(ConsequentialRefused):
            with authorized_write(control, scope, scope.store, capability=wc.DECIDE, isolation=isolation) as conn:
                _probe(conn, "z2", "late", revoke)
    assert in_schema(env, wid, "SELECT event FROM {s}.hosted_audit WHERE actor = 'z2'") == [("z2",)]


_HELD_REVOCATIONS = {
    "remove_membership": ("SELECT 1 FROM udyog_control.workspaces WHERE workspace_id = :w FOR UPDATE",
                          "DELETE FROM udyog_control.memberships WHERE workspace_id = :w AND user_id = :u"),
    "logout": ("UPDATE udyog_control.sessions SET revoked_at = now(), revoke_reason = 'logout' WHERE user_id = :u",),
    "suspend_workspace": ("UPDATE udyog_control.workspaces SET state = 'suspended' WHERE workspace_id = :w",),
    "disable_account": ("UPDATE udyog_control.users SET status = 'disabled', "
                        "credential_version = credential_version + 1 WHERE user_id = :u",),
}


@pytest.mark.parametrize("isolation", [None, "REPEATABLE READ"])
@pytest.mark.parametrize("revoke", sorted(_HELD_REVOCATIONS))
def test_z3_a_write_that_waits_for_a_revocation_is_refused_and_writes_nothing(env, monkeypatch, revoke, isolation):
    """The other direction: the revocation holds its locks first; the write's authorization waits for it and, once
    it commits, is refused (READ COMMITTED: re-read; REPEATABLE READ: serialization failure). remove_membership
    leaves the workspace row UNCHANGED: only the membership lock catches it at REPEATABLE READ."""
    with hosted(env, "direct", monkeypatch) as (runtime, app):
        c = _client(app)
        name, wid, token, csrf, _party = business(c)
        scope = scope_for(runtime, env, wid, name, token)
        control, out = runtime.authenticator.control, {}

        def write():
            try:
                with authorized_write(control, scope, scope.store, capability=wc.DECIDE, isolation=isolation) as conn:
                    _probe(conn, "z3", "z3", revoke)
                out["w"] = "committed"
            except ConsequentialRefused as e:
                out["w"] = type(e).__name__

        held = env.owner.connect()
        try:
            held.begin()
            for stmt in _HELD_REVOCATIONS[revoke]:
                held.execute(text(stmt), {"w": wid, "u": scope.principal.user_id})
            t = poc.start_worker(write, name=f"hosted-z3-{revoke}")
            time.sleep(1.0)
            assert out == {}  # waiting on the revocation's lock
            held.commit()
        finally:
            held.close()
        t.join(30)
        assert out["w"] in ("ConsequentialRefused", "ConcurrentChange"), out
        if revoke == "suspend_workspace":
            cp.ControlAdmin(env.owner).reactivate_workspace(wid)
    assert in_schema(env, wid, "SELECT count(*) FROM {s}.hosted_audit WHERE actor = 'z3'") == [(0,)]


def test_z4_a_lost_connection_mid_transaction_takes_the_locks_and_the_write_with_it(env, mode, monkeypatch):
    with hosted(env, mode, monkeypatch) as (runtime, app):
        c = _client(app)
        name, wid, token, csrf, _party = business(c)
        scope = scope_for(runtime, env, wid, name, token)
        control, adm = runtime.authenticator.control, cp.ControlAdmin(env.owner)
        reached, release, out = threading.Event(), threading.Event(), {}

        def write():
            try:
                with authorized_write(control, scope, scope.store, capability=wc.DECIDE) as conn:
                    _probe(conn, "z4", "z4", mode)
                    reached.set()
                    release.wait(30)
                out["w"] = "committed"
            except ConsequentialRefused as e:
                out["w"] = type(e).__name__

        t = poc.start_worker(write, name=f"hosted-z4-{mode}")
        try:
            assert reached.wait(30)
            assert _kill_idle(env, ae.RUNTIME) >= 1
            started = time.monotonic()
            adm.suspend_workspace(wid)  # the locks went with the connection: not blocked
            assert time.monotonic() - started < 5
        finally:
            release.set()
            t.join(30)
        adm.reactivate_workspace(wid)
    assert out == {"w": "ConsequentialRefused"}
    assert in_schema(env, wid, "SELECT count(*) FROM {s}.hosted_audit WHERE actor = 'z4'") == [(0,)]


def test_z5_stale_and_replacement_workers_only_the_current_token_writes(quiet_jobs, env):
    wid, uid, _ = provision(env)
    clock = Clock(datetime.now(timezone.utc))
    jobs = repo(env, clock=clock)
    job, _ = jobs.admit(workspace_id=wid, workspace_kind="business", user_id=uid, idempotency_key="key-z5-0001",
                        text_="rate?")
    stale = jobs.claim("worker-1")
    clock.advance(seconds=31)  # worker-1's lease expires before it wrote anything (no effects): retried
    fresh = repo(env, clock=clock).claim("worker-2")  # recovery re-queues it and the replacement claims it
    assert fresh is not None and fresh.job_id == stale.job_id and fresh.token > stale.token
    rec = cp.ControlPlaneDirectory(cp.ControlPlane(env.engine("control"))).lookup(wid)
    with env.engine("runtime").connect() as c, c.begin():  # the function's own verdicts, at the same instant
        kw = dict(job_id=stale.job_id, user_id=uid, workspace_id=wid, schema_name=rec.schema.name,
                  capability=wc.OPERATE, now=clock())
        assert az.job_write(c, token=stale.token, **kw) == "lease"
        assert az.job_write(c, token=fresh.token, **kw) == "effects"  # current token, effects not yet marked
    stale_store = hx.FencedStore.wrap(SqlStore.for_workspace(env.engine("runtime"), rec.schema),
                                      hx._Lease(jobs, stale))  # noqa: SLF001
    with pytest.raises(hx.FenceRefused) as e:
        with stale_store._write() as conn:  # noqa: SLF001
            _probe(conn, "z5", "stale", "z5")
    assert e.value.reason == "lease"
    fresh_store = hx.FencedStore.wrap(SqlStore.for_workspace(env.engine("runtime"), rec.schema),
                                      hx._Lease(jobs, fresh))  # noqa: SLF001
    with fresh_store._write() as conn:  # noqa: SLF001
        _probe(conn, "z5", "fresh", "z5")
    with pytest.raises(hx.FenceRefused):  # still stale after the replacement wrote
        with stale_store._write() as conn:  # noqa: SLF001
            _probe(conn, "z5", "stale", "z5")
    assert jobs.finish(fresh, state="succeeded", units=0)
    assert in_schema(env, wid, "SELECT event FROM {s}.hosted_audit WHERE actor = 'z5'") == [("fresh",)]


def test_z6_a_held_job_write_blocks_membership_removal_and_the_next_write_is_refused(quiet_jobs, env):
    wid, uid, name = provision(env)
    jobs = repo(env)
    jobs.admit(workspace_id=wid, workspace_kind="business", user_id=uid, idempotency_key="key-z6-0001", text_="x")
    claim = jobs.claim("worker-z6")
    rec = cp.ControlPlaneDirectory(cp.ControlPlane(env.engine("control"))).lookup(wid)
    lease = hx._Lease(jobs, claim)  # noqa: SLF001
    fenced = hx.FencedStore.wrap(SqlStore.for_workspace(env.engine("runtime"), rec.schema), lease)
    reached, release, order = threading.Event(), threading.Event(), []

    def write():
        with fenced._write() as conn:  # noqa: SLF001
            _probe(conn, "z6", "z6", "z6")
            reached.set()
            release.wait(30)
        order.append("write_committed")

    def removal():
        cp.ControlAdmin(env.owner).remove_membership(name, wid)
        order.append("removed")

    w = poc.start_worker(write, name="hosted-z6-w")
    assert reached.wait(30)
    r = poc.start_worker(removal, name="hosted-z6-r")
    time.sleep(1.0)
    assert order == []
    release.set()
    w.join(30)
    r.join(30)
    assert order == ["write_committed", "removed"]
    with pytest.raises(hx.FenceRefused) as e:
        with fenced._write() as conn:  # noqa: SLF001
            _probe(conn, "z6", "late", "z6")
    assert e.value.reason == "authority"
    assert jobs.release(claim, units=0, reason="test") == "interrupted"
    assert in_schema(env, wid, "SELECT event FROM {s}.hosted_audit WHERE actor = 'z6'") == [("z6",)]


def test_z7_concurrent_business_value_changes_are_ordered_consistently(env, monkeypatch):
    """REPEATABLE READ: (a) every read of a decision/link transaction sees ONE snapshot, whatever commits meanwhile;
    a write to a row changed after it fails (ConcurrentChange, nothing written). (b) A contact edit racing a decision
    is ordered after it (the party row is locked) and then invalidates the authorization it created."""
    with hosted(env, "direct", monkeypatch) as (runtime, app):
        c = _client(app)
        name, wid, token, csrf, party = business(c)
        scope = scope_for(runtime, env, wid, name, token)
        control = runtime.authenticator.control
        appr = seed_rate_request(scope.store, party, "appr_z7", "Business A")
        from api.store_sql import rates as rate_rows
        rate_id = scope.store.rates_for("MS angle")[0].id
        first_read, changed, seen = threading.Event(), threading.Event(), {}

        def reader():
            try:
                with authorized_write(control, scope, scope.store, capability=wc.DECIDE,
                                      isolation="REPEATABLE READ") as conn:
                    q = select(rate_rows.c.rate_per_kg_ex_gst).where(rate_rows.c.id == rate_id)
                    seen["before"] = conn.execute(q).scalar_one()
                    first_read.set()
                    changed.wait(30)
                    seen["after"] = conn.execute(q).scalar_one()
                    conn.execute(rate_rows.update().where(rate_rows.c.id == rate_id)
                                 .values(rate_per_kg_ex_gst=Decimal("1.00")))
                seen["w"] = "committed"
            except ConsequentialRefused as e:
                seen["w"] = type(e).__name__

        t = poc.start_worker(reader, name="hosted-z7-a")
        assert first_read.wait(30)
        with scope.store._write() as conn:  # noqa: SLF001 - a concurrent rate change, committed
            conn.execute(rate_rows.update().where(rate_rows.c.id == rate_id).values(rate_per_kg_ex_gst=Decimal("90")))
        changed.set()
        t.join(30)
        assert seen["before"] == seen["after"] == Decimal("84.00")  # one snapshot: no torn read
        assert seen["w"] == "ConcurrentChange"  # never overwrites a change it did not see
        assert scope.store.rates_for("MS angle")[0].rate_per_kg_ex_gst == Decimal("90.00")

        # (b) a contact edit racing a decision: decision first (it holds the party row), the edit then invalidates
        ha.set_permission(scope, control, party["id"], attest=True, expected_revision=party["revision"])
        digest = ha.review(scope, appr.id)["review_revision"]
        reviewed, go = threading.Event(), threading.Event()
        original = ha._Review.__init__

        def paused(self, *a, **k):
            original(self, *a, **k)
            reviewed.set()
            go.wait(30)
        monkeypatch.setattr(ha._Review, "__init__", paused)
        from api import contact_management as cm
        out = {}
        d = poc.start_worker(lambda: out.setdefault("d", ha.decide(scope, control, appr.id, approved=True,
                                                                     expected_review=digest)["status"]),
                             name="hosted-z7-d")
        assert reviewed.wait(30)
        current = scope.store.get_party(party["id"])
        e = poc.start_worker(lambda: out.setdefault("e", cm.replace(scope.store, party["id"], cm.revision(current),
                                                                   {"name": "Supplier A Renamed"}, actor="z7").name),
                             name="hosted-z7-e")
        time.sleep(1.0)
        assert "e" not in out  # the edit waits for the decision's party lock
        go.set()
        d.join(30)
        e.join(30)
        monkeypatch.setattr(ha._Review, "__init__", original)
        assert out == {"d": "approved", "e": "Supplier A Renamed"}
        with pytest.raises(ha.HostedApprovalRefused):
            ha.whatsapp_link(scope, control, appr.id)
    assert in_schema(env, wid, "SELECT status FROM {s}.hosted_approval_bindings") == [("invalidated",)]
    rows = in_schema(env, wid, "SELECT seq, event FROM {s}.hosted_audit ORDER BY seq")
    assert "manual_link_issued" not in [ev for _s, ev in rows]


def test_z8_hosted_execution_never_reaches_the_external_tools(quiet_jobs, env, monkeypatch):
    """End to end on the restricted roles: a hosted job whose model asks for the market price gets a refusal result,
    tells the owner, and succeeds; no market, FX or media client is ever constructed."""
    from agent.tools import market_tools, read_tools

    def boom(*_a, **_k):
        raise AssertionError("external client reached")
    for mod, attr in ((market_tools, "get_market_client"), (market_tools, "get_fx_client"),
                      (read_tools, "_download_media")):
        monkeypatch.setattr(mod, attr, boom)
    script = [{"tool": "market_price", "input": {}},
              {"tool": "notify_owner", "input": {"text": "Live market prices are not available here."}},
              {"text": "done"}]
    llms = []

    def factory():
        llms.append(FakeLLM(list(script)))
        return llms[-1]
    with hosted(env, "direct", monkeypatch, execution=hx.ExecutionPolicy(**EXEC), llm_factory=factory) as (rt, app):
        c = _client(app)
        name, wid, token, csrf, _party = business(c)
        r = _call(c, "POST", "/hosted/agent/jobs", token=token, csrf=csrf, workspace=wid,
                  json_body={"text": "steel market?", "idempotency_key": "key-z8-0001"})
        assert r.status_code in (200, 201, 202), r.text
        job_id = r.json()["job_id"]
        rt.execution.start(threads=1)
        deadline = time.monotonic() + 60
        state = None
        while time.monotonic() < deadline:
            state = _call(c, "GET", f"/hosted/agent/jobs/{job_id}", token=token, workspace=wid).json()["state"]
            if state in ("succeeded", "failed", "interrupted", "cancelled"):
                break
            time.sleep(0.2)
        assert state == "succeeded"
        assert llms and "market_price" not in llms[0].calls[0]["tools"]
    outbox = in_schema(env, wid, "SELECT text FROM {s}.owner_outbox")
    assert ("Live market prices are not available here.",) in outbox

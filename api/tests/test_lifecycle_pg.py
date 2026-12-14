"""Batch 5.5: GENUINE PostgreSQL + PgBouncer acceptance for workspace provisioning, lifecycle, onboarding and
workspace-schema migrations. OWNER: Tarang.

OPT-IN, against the same disposable udyogsaathi-pg-auth environment as api/tests/test_auth_pg.py (one fresh run per
suite: `auth_pg_provision run [--pooled] --suite lifecycle`). Here the control schema and every workspace schema are
created and owned by udyog_auth_owner: a LOGIN role with NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS,
no role membership, CONNECT + CREATE on the database only, DIRECT connection only. The bootstrap superuser is used
only for read-only inspection, damage injection and the tracked cleanup; never for a positive provisioning path.

Groups
  B   the provisioning boundary (accepted for the owner role, refused for a superuser; genuine permission errors)
  L   atomic provisioning: business (clean) / trial (fictional sample); a failure at EVERY phase leaves nothing
  C   concurrency: duplicate usernames, capacity races, generated-identifier collisions, a terminated backend
  H   the assembled hosted runtime with registration, per mode (direct / PgBouncer): tenant isolation, lifecycle
  V   workspace-schema migrations with fixture steps, damage refusal, verification-cache invalidation
  ZZ  no orphan: every workspace schema has its directory row; final audit
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from itertools import count

import psycopg
import pytest
from sqlalchemy import insert, select, text

import api.auth as auth
import api.authorization_sql as az
import api.control_plane as cp
import api.workspace_context as wc
import api.workspace_lifecycle as wl
import api.workspace_storage as wsg
from api.store_sql import (SCHEMA_VERSION_META_KEY, SqlStore, WorkspaceSchema, meta, metadata as store_metadata,
                           workspace_tables)
from api.tests import auth_pg_env as ae
from api.tests import legacy_pg_env as lg
from api.tests import rt_env as rt
from api.tests import workspace_poc as poc

pytestmark = pytest.mark.skipif(not ae.requested(), reason="opt-in: needs TEST_AUTH_PG_ENABLED=1 and the disposable "
                                                           "authentication environment (auth_pg_provision.py)")
ORIGIN = "https://app.example.test"
PW = "correct horse battery staple"
_N = count(1)
V = wl.WORKSPACE_SCHEMA_VERSION  # the current workspace layout (5.7: 2); fixture steps start here
STORE_TABLES = sorted(t.split(".")[-1] for t in workspace_tables())  # 5.7: a provisioned workspace has both sets
POLICY = wl.RegistrationPolicy(kinds=frozenset({"business", "trial"}), capacity=wl.Capacity(500, 500, 500),
                               throttle=wl.RegistrationThrottle(reg_addr_limit=500, reg_all_limit=5000),
                               max_concurrent=8)


# ================================================================ environment
@pytest.fixture(autouse=True, scope="module")
def _module_isolation():
    with lg.dotenv_suppressed():
        yield


@pytest.fixture(scope="module")
def env(_module_isolation):
    cfg = ae.load_config()
    if cfg is None:
        pytest.skip(f"{ae.ENABLE_VAR} is not set")
    with ae.open_environment(cfg) as e:
        yield e
        adopt_all(e)  # every schema the production provisioner created is tracked before cleanup
    assert e.report is not None and e.report.status == "clean", f"cleanup report: {e.report}"


@pytest.fixture(autouse=True)
def _guarded(env):
    before = rt.live_worker_names()
    if before or poc.busy_probes():
        pytest.fail(f"refused to start: worker(s) {before} / busy probes {poc.busy_probes()} still active")
    yield
    left = rt.live_worker_names()
    if left or poc.busy_probes():
        pytest.fail(f"worker(s) still running {left}; busy probes {poc.busy_probes()}")


@pytest.fixture(params=["direct", "pooled"])
def mode(request, env):
    if request.param == "pooled" and not env.pooled:
        pytest.skip(f"pooled variant: needs {ae.POOLED_VAR}=1")
    return request.param


_READY: dict = {}


def ready(env) -> None:
    """Once: the control schema created BY THE OWNER ROLE (the production migration, direct), tracked as the owner's,
    with the control role granted by its owner, and (5.7/5.8 correction) the atomic authorization functions installed
    by the same non-superuser owner, EXECUTE for the workspace runtime role only."""
    if _READY:
        return
    assert cp.apply_control_migrations(env.owner) == "created"
    env.tracker.control_created(owner=ae.OWNER)
    cp.grant_control_runtime(env.owner, ae.CONTROL)
    assert az.install_authorization(env.owner, ae.RUNTIME) == "created"
    env.tracker.authz_created(owner=ae.OWNER)
    _READY["ok"] = True


def adopt_all(env) -> None:
    if not _READY:
        return
    with env.admin.connect() as c:
        names = c.execute(text("SELECT schema_name FROM udyog_control.workspaces")).scalars().all()
    for name in names:
        if name not in env.tracker.records:
            env.tracker.adopt_provisioned(name)


def provisioner(env) -> wl.WorkspaceProvisioner:
    return wl.WorkspaceProvisioner(env.owner, runtime_role=ae.RUNTIME)


def facts(env) -> dict:
    """Everything provisioning could leave behind (read by the superuser, read-only)."""
    with env.admin.connect() as c:
        return dict(c.execute(text("""
            SELECT (SELECT count(*) FROM pg_namespace WHERE nspname ~ '^ws_[0-9a-f]{16}$') AS schemas,
                   (SELECT count(*) FROM udyog_control.workspaces) AS workspaces,
                   (SELECT count(*) FROM udyog_control.users) AS users,
                   (SELECT count(*) FROM udyog_control.memberships) AS memberships,
                   (SELECT count(*) FROM udyog_control.workspace_activity) AS activity""")).mappings().one())


def directory(env, wid):
    with env.admin.connect() as c:
        return c.execute(select(cp.workspaces).where(cp.workspaces.c.workspace_id == wid)).one()


def in_workspace(env, schema_name, sql):
    q = wsg.quote_identifier(env.admin, schema_name)
    with env.admin.connect() as c:
        return c.execute(text(sql.format(s=q))).all()


def account(name):
    return wl.NewAccount(name, auth.CredentialHasher().hash(auth.check_new_password(PW, name)))


def uname(prefix="u"):
    return f"{prefix}{next(_N)}x{int(time.time() * 1000) % 100000}"


# ================================================================ B: the provisioning boundary
def test_b1_the_owner_role_passes_the_boundary_and_the_superuser_is_refused(env):
    ready(env)
    cp.verify_provisioning_boundary(env.owner)
    with pytest.raises(cp.InsufficientPrivileges) as e:
        cp.verify_provisioning_boundary(env.admin)
    assert "superuser" in str(e.value) and "does not own the control schema" in str(e.value)


def test_b2_the_owner_role_has_nothing_cluster_wide_genuine_server_refusals(env):
    ready(env)
    for sql in ("CREATE ROLE udyog_should_not_exist", "CREATE DATABASE udyog_should_not_exist",
                "ALTER ROLE udyog_auth_runtime SUPERUSER", "CREATE TEMP TABLE t (x int)",
                "CREATE TABLE public.t (x int)", "GRANT udyog_auth_leaky TO udyog_auth_owner"):
        with pytest.raises(Exception) as e:
            if sql.startswith("CREATE DATABASE"):  # cannot run inside a transaction block: autocommit probe
                with env.owner.connect() as c:
                    c.execution_options(isolation_level="AUTOCOMMIT").execute(text(sql))
            else:
                with env.owner.connect() as c, c.begin():
                    c.execute(text(sql))
        assert getattr(getattr(e.value, "orig", None), "sqlstate", "") == "42501", sql
    with env.admin.connect() as c:
        assert c.execute(text("SELECT count(*) FROM pg_roles WHERE rolname = 'udyog_should_not_exist'")).scalar() == 0


def test_b3_the_owner_role_is_direct_only_the_pooler_does_not_know_it(env):
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(host=ae.HOST, port=ae.POOLED_PORT, dbname="udyog_auth", user=ae.OWNER,
                        passfile=env.cfg.passfile("owner"), require_auth="scram-sha-256",
                        connect_timeout=ae.CONNECT_TIMEOUT_S).close()


# ================================================================ L: atomic provisioning
def test_l1_a_business_workspace_is_complete_clean_stamped_granted_and_owned(env):
    ready(env)
    name = uname("biz")
    done = provisioner(env).provision(kind="business", profile=wl.BusinessProfile("Alpha Fab", "Pune",
                                                                                   "27ABCDE1234F1Z5"),
                                      account=account(name))
    adopt_all(env)
    row = directory(env, done.workspace_id)
    assert (row.kind, row.state, row.schema_version, row.generation, row.verification, row.owner_phone) == \
        ("business", "active", V, 1, "mock_verified", "")
    assert wl.WORKSPACE_ID_RE.fullmatch(done.workspace_id) and WorkspaceSchema(row.schema_name)
    with env.admin.connect() as c:
        owner = c.execute(text("SELECT pg_get_userbyid(nspowner)::text FROM pg_namespace WHERE nspname = :s"),
                          {"s": row.schema_name}).scalar()
        tables = sorted(c.execute(text("SELECT relname::text FROM pg_class WHERE relnamespace = to_regnamespace(:s) "
                                       "AND relkind = 'r'"), {"s": row.schema_name}).scalars())
        privs = c.execute(text("SELECT has_table_privilege(:r, format('%I.parties', CAST(:s AS text)), p) FROM "
                               "unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE']) p"),
                          {"r": ae.RUNTIME, "s": row.schema_name}).scalars().all()
        member = c.execute(select(cp.memberships.c.role).join(cp.users, cp.users.c.user_id == cp.memberships.c.user_id)
                           .where(cp.users.c.username == name)).all()
    assert owner == ae.OWNER and tables == STORE_TABLES and privs == [True, True, True, False, False]
    assert [m.role for m in member] == ["owner"]
    assert in_workspace(env, row.schema_name, "SELECT value FROM {s}.meta WHERE key = 'udyog.workspace_schema_version'") \
        == [(str(V),)]
    for t in ("parties", "rates", "freight_rates", "enquiries", "approvals", "price_history"):
        assert in_workspace(env, row.schema_name, "SELECT count(*) FROM {s}." + t) == [(0,)], t  # clean


def test_l2_a_trial_workspace_carries_only_the_fictional_sample_and_no_contact(env):
    ready(env)
    done = provisioner(env).provision(kind="trial", account=account(uname("trial")))
    adopt_all(env)
    row = directory(env, done.workspace_id)
    assert (row.kind, row.verification, row.unit_name, row.owner_phone, row.gstin, row.city) == \
        ("trial", "not_applicable", wl.TRIAL_UNIT_NAME, "", None, None)
    parties = in_workspace(env, row.schema_name, "SELECT name, phone FROM {s}.parties ORDER BY id")
    assert parties and all("(fictional)" in n and p.startswith("000000000") for n, p in parties)
    assert in_workspace(env, row.schema_name, "SELECT count(*) FROM {s}.enquiries") == [(0,)]


@pytest.mark.parametrize("phase", [*wsg.PROVISIONING_PHASES, "in_extension_after_directory", "during_trial_seed"])
def test_l3_a_failure_at_any_phase_leaves_nothing_at_all(env, monkeypatch, phase):
    ready(env)
    before = facts(env)

    class Boom(RuntimeError):
        pass
    if phase in wsg.PROVISIONING_PHASES:
        def after(p):
            if p == phase:
                raise Boom("injected")
        monkeypatch.setattr(wsg, "_after_phase", after)
    elif phase == "in_extension_after_directory":  # after the account, directory, activity and membership inserts
        monkeypatch.setattr(cp, "stamp_workspace_version", lambda *a, **k: (_ for _ in ()).throw(Boom("x")))
    else:
        monkeypatch.setattr(SqlStore, "_apply_seed", lambda *a, **k: (_ for _ in ()).throw(Boom("x")))
    name = uname("fail")
    with pytest.raises(wl.ProvisioningFailed):
        provisioner(env).provision(kind="trial", account=account(name))
    assert facts(env) == before  # no schema, directory row, account, membership or activity row
    monkeypatch.undo()
    done = provisioner(env).provision(kind="trial", account=account(name))  # the same username is still free
    adopt_all(env)
    assert directory(env, done.workspace_id).state == "active"


def test_l4_an_existing_owner_and_a_team_workspace_without_members(env):
    ready(env)
    name = uname("op")
    cp.ControlAdmin(env.owner).create_user(auth.new_user_id(), name,
                                          auth.CredentialHasher().hash(auth.check_new_password(PW, name)))
    team = provisioner(env).provision(kind="business", unit_name="Team workspace")
    owned = provisioner(env).provision(kind="business", unit_name="Owned", owner_username=name)
    adopt_all(env)
    with env.admin.connect() as c:
        counts = dict(c.execute(text("SELECT workspace_id, count(*) FROM udyog_control.memberships WHERE workspace_id "
                                     "IN (:a, :b) GROUP BY workspace_id"), {"a": team.workspace_id,
                                                                           "b": owned.workspace_id}).all())
    assert counts == {owned.workspace_id: 1}
    before = facts(env)
    with pytest.raises(wl.ProvisioningFailed):
        provisioner(env).provision(kind="business", owner_username="nobody-here")
    assert facts(env) == before


# ================================================================ C: concurrency
def _register(env, reg, **kw):
    try:
        return reg.register(client="203.0.113.50", **kw).workspace_id
    except wl.LifecycleError as e:
        return type(e).__name__


def _registration(env, policy=POLICY):
    return wl.Registration(provisioner(env), cp.ControlPlane(env.engine("control")), policy=policy)


def test_c1_concurrent_registrations_of_one_username_create_exactly_one_account_and_workspace(env, monkeypatch):
    ready(env)
    phases = []
    monkeypatch.setattr(wsg, "_after_phase", lambda phase: phases.append(phase))
    reg, name, before = _registration(env), uname("dup"), facts(env)
    out = poc.bounded_race(4, lambda i: _register(env, reg, kind="trial", username=name, password=PW), timeout=300)
    adopt_all(env)
    winners = [o for o in out if o.startswith("wsp_")]
    assert len(winners) == 1 and sorted(o for o in out if not o.startswith("wsp_")) == ["UsernameUnavailable"] * 3
    assert phases.count("schema_created") == 1  # refused duplicates never start DDL
    after = facts(env)
    assert {k: after[k] - before[k] for k in after} == {"schemas": 1, "workspaces": 1, "users": 1, "memberships": 1,
                                                        "activity": 1}


def test_c2_the_capacity_cap_holds_under_a_race(env, monkeypatch):
    ready(env)
    phases = []
    monkeypatch.setattr(wsg, "_after_phase", lambda phase: phases.append(phase))
    with env.admin.connect() as c:
        live = c.execute(text("SELECT count(*) FROM udyog_control.workspaces WHERE kind = 'trial' "
                              "AND state <> 'deleted'")).scalar()
    policy = wl.RegistrationPolicy(kinds=frozenset({"trial"}), capacity=wl.Capacity(10_000, 10_000, live + 2),
                                   throttle=POLICY.throttle, max_concurrent=8)
    reg, before = _registration(env, policy), facts(env)
    out = poc.bounded_race(5, lambda i: _register(env, reg, kind="trial", username=uname("cap"), password=PW),
                           timeout=300)
    adopt_all(env)
    assert sum(o.startswith("wsp_") for o in out) == 2 and out.count("CapacityReached") == 3
    assert phases.count("schema_created") == 2  # capacity refusals happen before DDL
    assert facts(env)["schemas"] - before["schemas"] == 2  # the refused ones left nothing


def test_c3_generated_identifier_collisions_are_retried_with_fresh_ones(env, monkeypatch):
    ready(env)
    existing = provisioner(env).provision(kind="business", unit_name="Collide")
    adopt_all(env)
    old = directory(env, existing.workspace_id)
    # attempt 1: the existing schema name (42P06); attempt 2: a fresh schema but the existing id (23505); attempt 3 ok
    ids, schemas = iter([existing.workspace_id, existing.workspace_id]), iter([WorkspaceSchema(old.schema_name)])
    real_id, real_gen = wl.new_workspace_id, WorkspaceSchema.generate
    monkeypatch.setattr(wl, "new_workspace_id", lambda: next(ids, None) or real_id())
    monkeypatch.setattr(WorkspaceSchema, "generate", classmethod(lambda cls: next(schemas, None) or real_gen()))
    done = provisioner(env).provision(kind="business", unit_name="After collisions")  # schema 42P06, then pk 23505
    adopt_all(env)
    assert done.workspace_id != existing.workspace_id
    assert directory(env, existing.workspace_id) == old  # the existing workspace untouched


def test_c4_a_backend_terminated_mid_provisioning_leaves_nothing(env, monkeypatch):
    """Stands in for a crash or shutdown during provisioning: the provisioning connection is killed by the server
    while its transaction holds the new (uncommitted, invisible) schema."""
    ready(env)
    before, reached, release = facts(env), threading.Event(), threading.Event()

    def after(p):
        if p == "tables_created":
            reached.set()
            release.wait(60)
    monkeypatch.setattr(wsg, "_after_phase", after)
    out = {}

    def work():
        try:
            provisioner(env).provision(kind="trial", account=account(uname("kill")))
            out["r"] = "created"
        except wl.LifecycleError as e:
            out["r"] = type(e).__name__
    t = poc.start_worker(work, name="lifecycle-c4")
    try:
        assert reached.wait(60)
        assert facts(env) == before  # in progress: nothing visible to anyone else
        with env.admin.connect() as c:
            killed = c.execute(text("SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity WHERE usename = :o "
                                    "AND state = 'idle in transaction'"), {"o": ae.OWNER}).scalar()
        assert killed == 1
    finally:
        release.set()
        t.join(60)
    assert out == {"r": "ProvisioningFailed"} and facts(env) == before


# ================================================================ H: the assembled hosted runtime with registration
@contextmanager
def _hosted(env, mode, monkeypatch, registration=POLICY):
    from api import main
    ready(env)
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setattr(wc, "HOSTED_ACTIVATION_ENABLED", True)
    n = next(_N)
    alias = None if mode == "direct" else "udyog_auth"
    rt_e = env.new_engine(f"h{n}_runtime", f"runtime-{mode}", alias)
    ow_e = env.new_engine(f"h{n}_owner", "owner")
    ct_e = env.new_engine(f"h{n}_control", f"control-{mode}", alias)
    runtime = auth.build_hosted_runtime(lambda: cp.HostedEngines(wsg.SharedEngines(rt_e, ow_e), ct_e),
                                        origins=auth.OriginPolicy([ORIGIN]), registration=registration)
    token = poc.register_busy_probe(f"lifecycle-hosted-{n}", runtime.drain)
    wc.activate_hosted(main.app, runtime)
    try:
        yield runtime, main.app
    finally:
        wc.deactivate_hosted(main.app)
        assert poc.release_hosted_runtime(token, runtime, 60)


def _call(client, method, path, *, token=None, csrf=None, workspace=None, json_body=None):
    client.cookies.clear()
    h = {"Origin": ORIGIN}
    if token:
        h["Cookie"] = f"{auth.SESSION_COOKIE}={token}"
    if csrf:
        h["X-CSRF-Token"] = csrf
    if workspace:
        h["X-Udyog-Workspace"] = workspace
    return client.request(method, path, headers=h, **({"json": json_body} if json_body is not None else {}))


def _client(app):
    from fastapi.testclient import TestClient
    return TestClient(app, base_url=ORIGIN, raise_server_exceptions=False)


def _signup_and_login(c, kind, **extra):
    name = uname(kind[:3])
    r = _call(c, "POST", "/auth/register", json_body={"kind": kind, "username": name, "password": PW, **extra})
    assert r.status_code == 201, r.text
    assert "set-cookie" not in r.headers
    wid = r.json()["workspace_id"]
    r = _call(c, "POST", "/auth/login", json_body={"username": name, "password": PW})
    assert r.status_code == 200
    token, body = r.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1], r.json()
    assert [m["workspace_id"] for m in body["memberships"]] == [wid] and body["selected_workspace_id"] == wid
    return name, wid, token, body["csrf_token"]


def test_h1_registration_to_first_request_isolated_per_tenant(env, mode, monkeypatch):
    with _hosted(env, mode, monkeypatch) as (runtime, app):
        c = _client(app)
        assert _call(c, "GET", "/auth/registration").json() == {"enabled": True, "kinds": ["business", "trial"],
                                                                "business_verification": "mock"}
        _t, trial, ttok, tcsrf = _signup_and_login(c, "trial")
        _b, biz, btok, _bcsrf = _signup_and_login(c, "business", business={"unit_name": "Real Fab"})
        tp = _call(c, "GET", "/parties", token=ttok, workspace=trial)
        bp = _call(c, "GET", "/parties", token=btok, workspace=biz)
        assert tp.status_code == 200 and tp.json() and all("(fictional)" in p["name"] for p in tp.json())
        assert bp.status_code == 200 and bp.json() == []  # a new business starts clean
        for forged in (biz, "wsA", "wsp_" + "f" * 24):  # a trial never reaches another workspace
            r = _call(c, "POST", "/auth/workspace", token=ttok, csrf=tcsrf, json_body={"workspace_id": forged})
            assert r.status_code == 403
            assert _call(c, "GET", "/parties", token=ttok, workspace=forged).status_code == 409
    adopt_all(env)


def test_h2_suspension_reactivation_and_retirement_take_effect_on_the_next_request(env, mode, monkeypatch):
    adm = cp.ControlAdmin(env.owner)
    with _hosted(env, mode, monkeypatch) as (runtime, app):
        c = _client(app)
        _n, wid, tok, _csrf = _signup_and_login(c, "trial")
        assert _call(c, "GET", "/parties", token=tok, workspace=wid).status_code == 200
        adm.suspend_workspace(wid)
        assert _call(c, "GET", "/parties", token=tok, workspace=wid).status_code == 403
        adm.reactivate_workspace(wid)
        assert _call(c, "GET", "/parties", token=tok, workspace=wid).status_code == 200
        adm.retire_workspace(wid)
        assert _call(c, "GET", "/parties", token=tok, workspace=wid).status_code == 403
        with pytest.raises(cp.AdminRefused):
            adm.reactivate_workspace(wid)
    adopt_all(env)
    assert directory(env, wid).generation == 4


def test_h3_a_lost_response_is_recovered_by_login_and_a_repeat_is_refused(env, mode, monkeypatch):
    with _hosted(env, mode, monkeypatch) as (runtime, app):
        c, name = _client(app), uname("lost")
        body = {"kind": "trial", "username": name, "password": PW}
        assert _call(c, "POST", "/auth/register", json_body=body).status_code == 201  # response "lost"
        before = facts(env)
        again = _call(c, "POST", "/auth/register", json_body=body)
        assert again.status_code == 409 and PW not in again.text and name not in again.text
        assert facts(env) == before  # the repeat created nothing
        assert _call(c, "POST", "/auth/login", json_body={"username": name, "password": PW}).status_code == 200
    adopt_all(env)


def test_h4_a_superuser_admin_role_refuses_to_start_registration_and_closes_engines(env, monkeypatch):
    ready(env)
    n, made = next(_N), []

    def engines():
        k = len(made)
        e = cp.HostedEngines(wsg.SharedEngines(env.new_engine(f"s{n}_{k}_rt", "runtime-direct"),
                                               env.new_engine(f"s{n}_{k}_ad", "admin")),
                             env.new_engine(f"s{n}_{k}_ct", "control-direct"))
        made.append(e)
        return e
    with pytest.raises(cp.InsufficientPrivileges):
        auth.build_hosted_runtime(engines, origins=auth.OriginPolicy([ORIGIN]), registration=POLICY)
    assert made[-1].closed
    runtime = auth.build_hosted_runtime(engines, origins=auth.OriginPolicy([ORIGIN]))  # registration disabled: fine
    assert runtime.onboarding is None and runtime.close(timeout=10) is True


# ================================================================ V: migrations and the verification cache
def _fixture_step(source, *, fail=False, online=False):
    def apply(c):
        c.execute(insert(meta).values(key=f"fixture.step.{source}", value="applied"))
        if fail:
            raise RuntimeError("injected step failure")
    return wl.WorkspaceMigration(source, apply, online=online, description="test fixture only")


def _stamp(env, schema):
    return in_workspace(env, schema, "SELECT value FROM {s}.meta WHERE key = '" + SCHEMA_VERSION_META_KEY + "'")


def test_v1_a_fixture_migration_is_ordered_transactional_and_preserves_data(env):
    ready(env)
    adm = cp.ControlAdmin(env.owner)
    done = provisioner(env).provision(kind="trial", account=account(uname("mig")))
    adopt_all(env)
    wid, schema = done.workspace_id, directory(env, done.workspace_id).schema_name
    parties_before = in_workspace(env, schema, "SELECT id, name FROM {s}.parties ORDER BY id")
    with pytest.raises(wl.MigrationRefused):  # an offline step needs a suspended workspace
        wl.migrate_workspace(env.owner, wid, registry=(_fixture_step(V),), target=V + 1)
    adm.suspend_workspace(wid)
    gen = directory(env, wid).generation
    with pytest.raises(RuntimeError):  # a failing step: nothing changed at all
        wl.migrate_workspace(env.owner, wid, registry=(_fixture_step(V), _fixture_step(V + 1, fail=True)),
                             target=V + 2)
    row = directory(env, wid)
    assert (row.schema_version, row.generation) == (V, gen) and _stamp(env, schema) == [(str(V),)]
    assert in_workspace(env, schema, "SELECT count(*) FROM {s}.meta WHERE key LIKE 'fixture.%'") == [(0,)]
    reg = (_fixture_step(V + 1), _fixture_step(V))
    out = poc.bounded_race(2, lambda i: wl.migrate_workspace(env.owner, wid, registry=reg, target=V + 2),
                           timeout=120)
    assert sorted(out) == [0, 2]  # concurrent migrations serialise on the directory row: one applies, one is current
    row = directory(env, wid)
    assert (row.schema_version, row.generation) == (V + 2, gen + 1) and _stamp(env, schema) == [(str(V + 2),)]
    assert in_workspace(env, schema, "SELECT key FROM {s}.meta WHERE key LIKE 'fixture.%' ORDER BY key") == \
        [(f"fixture.step.{V}",), (f"fixture.step.{V + 1}",)]
    assert in_workspace(env, schema, "SELECT id, name FROM {s}.parties ORDER BY id") == parties_before
    with pytest.raises(wl.MigrationRefused):  # newer than this code: refused, never "downgraded"
        wl.migrate_workspace(env.owner, wid)
    resolver = wc.SqlStoreResolver(env.engine("runtime"), require_version=True)
    with pytest.raises(wc.WorkspaceUnavailable):  # this code (version V) never serves a version V+2 workspace
        resolver.store_for(cp.ControlPlane(env.engine("control")).workspace_record(wid))
    adm.retire_workspace(wid)  # keep later tests' trial counts honest


def test_v2_a_damaged_stamp_is_refused_by_migration_and_by_the_resolver(env):
    ready(env)
    done = provisioner(env).provision(kind="business", unit_name="Damaged")
    adopt_all(env)
    schema = directory(env, done.workspace_id).schema_name
    q = wsg.quote_identifier(env.admin, schema)
    with env.admin.connect() as c, c.begin():
        c.execute(text(f"UPDATE {q}.meta SET value = '7' WHERE key = :k"), {"k": SCHEMA_VERSION_META_KEY})
    with pytest.raises(wl.MigrationRefused):
        wl.migrate_workspace(env.owner, done.workspace_id, registry=(_fixture_step(V, online=True),), target=V + 1)
    resolver = wc.SqlStoreResolver(env.engine("runtime"), require_version=True)
    with pytest.raises(wc.WorkspaceUnavailable):
        resolver.store_for(cp.ControlPlane(env.engine("control")).workspace_record(done.workspace_id))
    assert _stamp(env, schema) == [("7",)]  # nothing repaired


def test_v3_the_verification_cache_is_not_trusted_after_a_lifecycle_change(env, mode):
    ready(env)
    adm, ctl = cp.ControlAdmin(env.owner), cp.ControlPlane(env.engine("control", mode))
    done = provisioner(env).provision(kind="business", unit_name="Cache")
    adopt_all(env)
    schema = directory(env, done.workspace_id).schema_name
    resolver = wc.SqlStoreResolver(env.engine("runtime", mode), require_version=True)
    store = resolver.store_for(ctl.workspace_record(done.workspace_id))
    assert store.list_parties() == []
    q = wsg.quote_identifier(env.admin, schema)
    with env.owner.connect() as c, c.begin():  # damage made outside the lifecycle operations
        c.execute(text(f"ALTER TABLE {q}.price_history RENAME TO price_history_moved"))
    try:
        # KNOWN LIMITATION (documented): without a generation change the cached verification is still trusted
        resolver.store_for(ctl.workspace_record(done.workspace_id))
        adm.suspend_workspace(done.workspace_id)
        adm.reactivate_workspace(done.workspace_id)  # generation +2: every process re-verifies
        with pytest.raises(wc.WorkspaceUnavailable):
            resolver.store_for(ctl.workspace_record(done.workspace_id))
    finally:
        with env.owner.connect() as c, c.begin():
            c.execute(text(f"ALTER TABLE {q}.price_history_moved RENAME TO price_history"))
    assert isinstance(resolver.store_for(ctl.workspace_record(done.workspace_id)), SqlStore)


def test_v4_the_bridge_adopts_only_complete_schemas_and_stamps_them_in_the_same_transaction(env):
    ready(env)
    adm = cp.ControlAdmin(env.owner)
    ws = env.tracker.new_workspace()
    wsg.provision_workspace_schema(env.owner, ws, runtime_role=ae.RUNTIME, seed_path=None)
    env.tracker.workspace_created(ws, owner=ae.OWNER)
    q = wsg.quote_identifier(env.admin, ws.name)
    with env.owner.connect() as c, c.begin():
        c.execute(text(f"ALTER TABLE {q}.rates RENAME TO rates_moved"))
    before = facts(env)
    with pytest.raises(cp.AdminRefused):
        adm.register_workspace("wsBridge" + str(next(_N)), ws, kind="business")
    assert facts(env) == before and _stamp(env, ws.name) == []
    with env.owner.connect() as c, c.begin():
        c.execute(text(f"ALTER TABLE {q}.rates_moved RENAME TO rates"))
    wid = "wsBridge" + str(next(_N))
    adm.register_workspace(wid, ws, kind="business")
    assert _stamp(env, ws.name) == [("2",)] and directory(env, wid).schema_version == 2


# ================================================================ ZZ
def test_zz_no_orphan_schema_and_nothing_left_running(env):
    ready(env)
    with env.admin.connect() as c:
        orphans = c.execute(text("SELECT nspname::text FROM pg_namespace n WHERE nspname ~ '^ws_[0-9a-f]{16}$' AND "
                                 "NOT EXISTS (SELECT 1 FROM udyog_control.workspaces w WHERE w.schema_name = "
                                 "n.nspname)")).scalars().all()
        rows_without_schema = c.execute(text("SELECT count(*) FROM udyog_control.workspaces w WHERE "
                                             "to_regnamespace(w.schema_name) IS NULL")).scalar()
    assert orphans == [] and rows_without_schema == 0  # every schema has its directory row and vice versa
    assert rt.live_worker_names() == [] and poc.busy_probes() == [] and poc.unresolved_releases() == {}
    a = ae.audit(env.admin)
    assert {k: a[k] for k in ("busy_backends", "open_xids", "prepared", "advisory_locks", "memberships")} == \
        {"busy_backends": 0, "open_xids": 0, "prepared": 0, "advisory_locks": 0, "memberships": 0}

"""Batch 5.4f: the authentication acceptance harness's own safety rules, WITHOUT a database. OWNER: Tarang.

api/tests/auth_pg_env.py refuses unsafe configuration, URLs, targets and destructive steps before anything happens;
these tests prove each refusal offline (no Docker, no PostgreSQL, no credential is ever read).
"""
from __future__ import annotations

import threading
from pathlib import Path

import pytest
from sqlalchemy.engine import URL

from api.tests import auth_pg_env as ae
from api.tests import auth_pg_provision as prov
from api.tests import rt_env as rt
from api.tests import workspace_poc as poc

INSTANCE, RUN = "0123456789abcdef", "fedcba9876543210"


@pytest.fixture
def cred(tmp_path, monkeypatch):
    local = tmp_path / "local"
    d = local / ae.CREDENTIAL_DIR_NAME
    d.mkdir(parents=True)
    for f in ae.PASSFILES.values():
        (d / f).write_text("not read by the harness\n", encoding="ascii")
    (d / ae.INSTANCE_FILE).write_text(INSTANCE + "\n", encoding="ascii")
    (d / ae.RUN_FILE).write_text(RUN + "\n", encoding="ascii")
    env = {ae.ENABLE_VAR: "1", ae.DIR_VAR: str(d), ae.INSTANCE_VAR: INSTANCE, ae.RUN_VAR: RUN,
           "LOCALAPPDATA": str(local), "DATABASE_URL": ""}
    return d, env


def test_not_enabled_is_a_skip_and_anything_malformed_is_refused(cred):
    d, env = cred
    assert ae.load_config({}) is None and ae.load_config({ae.ENABLE_VAR: ""}) is None
    cfg = ae.load_config(env)
    assert cfg.instance == INSTANCE and cfg.run_id == RUN and not cfg.pooled and str(d) not in repr(cfg)
    bad = [{ae.ENABLE_VAR: "yes"}, {ae.POOLED_VAR: "true"}, {"PGPASSWORD": "x"}, {"PGHOST": ""},
           {"DATABASE_URL": "postgresql://x"}, {"TEST_POSTGRES_URL": "x"}, {"STORAGE_MODE": "hosted"},
           {"CONTROL_ADMIN_DATABASE_URL": "x"}, {ae.DIR_VAR: str(d.parent)}, {ae.DIR_VAR: ""},
           {ae.INSTANCE_VAR: "ABCDEF0123456789"}, {ae.INSTANCE_VAR: "1" * 16}, {ae.RUN_VAR: "2" * 16},
           {ae.RUN_VAR: INSTANCE}, {"LOCALAPPDATA": "relative"}]
    for over in bad:
        with pytest.raises(ae.UnsafeTarget):
            ae.load_config({**env, **over})


def test_missing_credential_files_or_a_run_equal_to_the_instance_are_refused(cred):
    d, env = cred
    (d / ae.RUN_FILE).write_text(INSTANCE + "\n", encoding="ascii")
    with pytest.raises(ae.UnsafeTarget):
        ae.load_config({**env, ae.RUN_VAR: INSTANCE})
    (d / ae.RUN_FILE).write_text(RUN + "\n", encoding="ascii")
    (d / "control.pgpass").unlink()
    with pytest.raises(ae.UnsafeTarget) as e:
        ae.load_config(env)
    assert str(d) not in str(e.value)


def test_urls_are_refused_unless_they_are_exactly_the_purposes_shape(cred):
    d, env = cred
    cfg = ae.load_config(env)
    assert ae.url_for(cfg, "admin").port == ae.DIRECT_PORT
    assert ae.url_for(cfg, "control-pooled", "udyog_auth_single").database == "udyog_auth_single"
    with pytest.raises(ae.UnsafeTarget):
        ae.url_for(cfg, "control-pooled", "postgres")
    ok = ae.url_for(cfg, "runtime-direct")
    bad = [ok.set(port=ae.POOLED_PORT), ok.set(host="localhost"), ok.set(username=ae.ADMIN),
           ok.set(password="secret"), ok.set(database="postgres"),
           ok.update_query_dict({"sslmode": "disable"}), ok.update_query_dict({"require_auth": "password"}),
           ok.update_query_dict({"passfile": str(d / "admin.pgpass")}), ok.set(drivername="postgresql+psycopg2")]
    for u in bad:
        with pytest.raises(ae.UnsafeTarget):
            ae.validate_url(u, "runtime-direct", cfg)
    admin_via_pooler = ae.url_for(cfg, "admin").set(port=ae.POOLED_PORT)
    with pytest.raises(ae.UnsafeTarget):  # the administrator never goes through PgBouncer
        ae.validate_url(admin_via_pooler, "admin", cfg)
    with pytest.raises(ae.UnsafeTarget):
        ae.validate_url(URL.create("postgresql+psycopg", host=ae.HOST), "nonsense")


def _idn(user, marker=None, started="t0", port=ae.SERVER_PORT, db=ae.DATABASE, cu=None):
    return rt.Identity(db, user, cu or user, port, started, marker or ae.expected_marker(INSTANCE))


def test_identity_problems_catch_every_wrong_target():
    good = {"admin": _idn(ae.ADMIN), "control_direct": _idn(ae.CONTROL)}
    users = {"admin": ae.ADMIN, "control_direct": ae.CONTROL}
    assert ae.identity_problems(INSTANCE, good, users) == []
    for bad in ({"control_direct": _idn(ae.CONTROL, marker=ae.expected_marker("f" * 16))},
                {"control_direct": _idn(ae.CONTROL, started="t1")}, {"control_direct": _idn(ae.ADMIN)},
                {"control_direct": _idn(ae.CONTROL, cu=ae.LEAKY)}, {"control_direct": _idn(ae.CONTROL, port=6432)},
                {"control_direct": _idn(ae.CONTROL, db="udyog_poc")}):
        assert ae.identity_problems(INSTANCE, {**good, **bad}, users)
    assert ae.identity_problems(INSTANCE, {"admin": good["admin"]}, users)  # a target not verified


def test_freshness_role_and_audit_rules():
    fresh = dict(extra_schemas=0, public_relations=0, roles=",".join(ae.EXPECTED_ROLES),
                 databases="postgres,template0,template1,udyog_auth", prepared=0, memberships=0)
    assert ae.fresh_problems(fresh) == []
    for over in (dict(extra_schemas=1), dict(public_relations=2), dict(roles=ae.ADMIN), dict(prepared=1),
                 dict(memberships=1), dict(databases="postgres,udyog_auth")):
        assert ae.fresh_problems({**fresh, **over}), over

    def role(name, **over):
        r = dict(name=name, rolcanlogin=name != ae.LEAKY, rolsuper=False, rolcreatedb=False, rolcreaterole=False,
                 rolreplication=False, rolbypassrls=False, rolinherit=False, db_temp=False, db_create=False,
                 db_connect=name != ae.LEAKY, postgres_connect=False, public_create=False,
                 settings='search_path=""' if name != ae.LEAKY else None)
        r.update(over)
        return r
    rows = [role(ae.CONTROL), role(ae.LEAKY), role(ae.OWNER, db_create=True), role(ae.RUNTIME)]
    assert ae.role_problems(rows) == []
    for name, over in ((ae.CONTROL, dict(db_temp=True)), (ae.RUNTIME, dict(rolsuper=True)),
                       (ae.RUNTIME, dict(settings="search_path=public")), (ae.CONTROL, dict(postgres_connect=True)),
                       (ae.LEAKY, dict(rolcanlogin=True)), (ae.RUNTIME, dict(public_create=True)),
                       # 5.5: the provisioning role: schema creation only, nothing cluster-wide
                       (ae.OWNER, dict(rolsuper=True)), (ae.OWNER, dict(rolcreaterole=True)),
                       (ae.OWNER, dict(db_create=False)), (ae.OWNER, dict(db_temp=True))):
        changed = [{**r, **(over if r["name"] == name else {})} for r in rows]
        assert ae.role_problems(changed), (name, over)
    assert ae.role_problems(rows[:2])  # a role missing
    assert ae.role_problems([r for r in rows if r["name"] != ae.OWNER])  # the provisioning role missing
    clean = dict(schemas_left=0, busy_backends=0, open_xids=0, prepared=0, advisory_locks=0, memberships=0,
                 roles=",".join(ae.EXPECTED_ROLES), idle_by_role="udyog_auth_control=2")
    assert ae.audit_problems(clean) == []  # idle pooler server connections are reported, not a problem
    for over in (dict(schemas_left=1), dict(open_xids=1), dict(advisory_locks=1), dict(roles="x")):
        assert ae.audit_problems({**clean, **over}), over


class NoDatabase:
    """An 'engine' that fails the test if the harness tries to use it."""

    def connect(self):
        raise AssertionError("the database was touched")


def test_a_tracked_drop_is_deferred_never_forced_while_work_is_active():
    tracker = ae.SchemaTracker(NoDatabase(), RUN, quiesce_s=0.05)
    with pytest.raises(ae.UnsafeTarget):
        tracker.drop("ws_0123456789abcdef")  # never created by this invocation
    ws = tracker.new_workspace()
    tracker.records[ws.name].state = "marked"
    token = poc.register_busy_probe("auth-targets-busy", lambda timeout: 1)
    try:
        assert tracker.drop(ws.name) is False  # deferred before any database access
        assert "still active" in tracker.records[ws.name].reason and tracker.outstanding() == [ws.name]
    finally:
        poc.unregister_busy_probe(token)


def test_cleanup_disposes_and_drops_nothing_while_a_registered_worker_runs(tmp_path):
    release = threading.Event()
    t = poc.start_worker(lambda: release.wait(30), name="auth-targets-worker")
    disposed = []

    class E:
        def dispose(self):
            disposed.append(1)
    cfg = ae.AuthConfig(tmp_path, INSTANCE, False, RUN)
    try:
        report = ae.cleanup_environment({"cfg": cfg, "admin": E(), "engines": {"control_direct": E()},
                                         "tracker": ae.SchemaTracker(NoDatabase(), RUN)}, quiesce_s=0.05)
        assert report.status == "deferred" and disposed == [] and "auth-targets-worker" in report.live_workers
    finally:
        release.set()
        t.join(10)


def test_markers_and_the_userlist_shape():
    assert ae.schema_marker(RUN).endswith("run=" + RUN)
    for bad in ("", "x" * 16, RUN.upper()):
        with pytest.raises(ae.UnsafeTarget):
            ae.schema_marker(bad)
    v = "SCRAM-SHA-256$4096:" + "A" * 22 + "==$" + "B" * 43 + "=:" + "C" * 43 + "="
    assert prov.USERLIST_RE.fullmatch(f'"udyog_auth_control" "{v}"')
    assert not prov.USERLIST_RE.fullmatch(f'"udyog_auth_admin" "{v}"')  # never the administrator
    assert not prov.USERLIST_RE.fullmatch('"udyog_auth_runtime" "md5abc"')
    assert {"admin.pw", "userlist.txt", "control.pgpass"} <= set(prov.SECRET_FILES)
    ini = Path(ae.INI_PATH).read_text(encoding="utf-8")
    for forbidden in ("auth_user", "auth_query", "password=", "user="):
        assert forbidden not in ini.split("[pgbouncer]")[0].split("[databases]")[1] or forbidden == "user="
    assert "pool_mode = transaction" in ini and "auth_type = scram-sha-256" in ini and "admin_users =\n" in ini

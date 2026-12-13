"""Batch 5.3c.3b: DATABASE-FREE checks for the legacy PostgreSQL compatibility harness. OWNER: Tarang.

No database, no Docker, no credentials, no network: dummy files in tmp_path, a fake administrative executor, and
SQLAlchemy engines that are never connected (or SQLite stand-ins where an engine object is needed).
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

import api.store_sql as sq
from api.tests import legacy_pg_env as lg
from api.tests import rt_env as rt
from api.tests import test_legacy_pg as lgmod
from api.tests import test_store_contract as contract
from api.tests import test_store_sql as ssql
from api.tests import test_store_sql_insert_claim as claim
from api.tests import workspace_poc as poc

INSTANCE = "0123456789abcdef"
RUN = "a1b2c3d4e5f60718"
STARTED = "2026-12-13 10:00:00+00"


# ================================================================ configuration
@pytest.fixture
def layout(tmp_path):
    local = tmp_path / "Local"
    d = local / lg.CREDENTIAL_DIR_NAME
    d.mkdir(parents=True)
    for name in lg.PASSFILES.values():
        (d / name).write_text("dummy, never read by the harness\n", encoding="ascii")
    (d / lg.INSTANCE_FILE).write_text(INSTANCE + "\n", encoding="ascii")
    (d / lg.RUN_FILE).write_text(RUN + "\n", encoding="ascii")
    env = {"LOCALAPPDATA": str(local), lg.ENABLE_VAR: "1", lg.DIR_VAR: str(d), lg.INSTANCE_VAR: INSTANCE,
           lg.RUN_VAR: RUN}
    return d, env


@pytest.fixture
def cfg(layout):
    return lg.load_config(layout[1])


def _refused(env, *, leak: tuple = ()) -> str:
    with pytest.raises(lg.UnsafeTarget) as e:
        lg.load_config(env)
    for value in leak:
        assert value not in str(e.value)
    return str(e.value)


def test_lg_unset_opt_in_means_skip_and_touches_nothing(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("the filesystem was inspected although the experiment is not enabled")
    monkeypatch.setattr(Path, "is_dir", boom)
    for env in ({}, {lg.ENABLE_VAR: ""}, {lg.ENABLE_VAR: " "}, {"DATABASE_URL": "postgresql://x@h/y",
                                                                 "TEST_RT_ENABLED": "1"}):
        assert lg.load_config(env) is None


@pytest.mark.parametrize("value", ["0", "true", "yes", "2", "1 1"])
def test_lg_a_malformed_opt_in_fails_instead_of_skipping(layout, value):
    assert lg.ENABLE_VAR in _refused({**layout[1], lg.ENABLE_VAR: value})


def test_lg_a_valid_layout_is_accepted_and_its_repr_holds_no_path(layout, cfg):
    d, _env = layout
    assert (cfg.credential_dir, cfg.instance, cfg.run_id) == (d, INSTANCE, RUN) and str(d) not in repr(cfg)


@pytest.mark.parametrize("var", [*rt.LIBPQ_ENV, "DATABASE_URL", "STORAGE_MODE"])
def test_lg_libpq_overrides_database_url_and_storage_mode_are_refused(layout, var):
    msg = _refused({**layout[1], var: "secret-looking-value"}, leak=("secret-looking-value",))
    assert var in msg


def test_lg_the_credential_directory_must_be_exactly_the_experiments_own(layout, tmp_path):
    d, env = layout
    leak = (str(d), str(tmp_path))
    _refused({k: v for k, v in env.items() if k != lg.DIR_VAR}, leak=leak)
    _refused({**env, lg.DIR_VAR: "udyog-legacy"}, leak=leak)
    for other in ("udyog-rt", "udyog-poc"):
        (tmp_path / "Local" / other).mkdir()
        _refused({**env, lg.DIR_VAR: str(tmp_path / "Local" / other)}, leak=leak)
    _refused({**env, "LOCALAPPDATA": str(tmp_path / "Elsewhere")}, leak=leak)


@pytest.mark.parametrize("missing", [*lg.PASSFILES.values(), lg.INSTANCE_FILE, lg.RUN_FILE])
def test_lg_every_required_file_must_exist(layout, missing):
    d, env = layout
    (d / missing).unlink()
    assert missing in _refused(env, leak=(str(d),))


def test_lg_reparse_points_and_redirected_paths_are_refused(layout, monkeypatch):
    d, env = layout
    real = lg._is_reparse_point
    for target in (d, d / "app.pgpass", d / lg.RUN_FILE):
        monkeypatch.setattr(lg, "_is_reparse_point", lambda p, t=target: Path(p) == t or real(p))
        _refused(env, leak=(str(d),))
    monkeypatch.setattr(lg, "_is_reparse_point", real)
    monkeypatch.setattr(lg.os.path, "realpath", lambda p: str(Path(p).parent / "redirected"))
    _refused(env, leak=(str(d),))


def test_lg_instance_and_run_ids_must_match_the_directory_and_differ(layout):
    d, env = layout
    _refused({**env, lg.INSTANCE_VAR: "fedcba9876543210"})
    _refused({**env, lg.RUN_VAR: "fedcba9876543210"})  # not the latest invocation
    _refused({**env, lg.RUN_VAR: RUN.upper()})
    (d / lg.RUN_FILE).write_text(INSTANCE + "\n", encoding="ascii")
    _refused({**env, lg.RUN_VAR: INSTANCE})


# ================================================================ URLs
def test_lg_builders_produce_exact_password_free_urls(cfg):
    a = lg.admin_url(cfg)
    assert (a.drivername, a.username, a.host, a.port, a.database, a.password) == (
        "postgresql+psycopg", lg.ADMIN, "127.0.0.1", 55434, "udyog_legacy", None)
    assert dict(a.query) == {"passfile": cfg.passfile("admin"), "require_auth": "scram-sha-256"}
    name = lg.new_database_name()
    s = lg.app_url(cfg, name)
    assert isinstance(s, str) and s.startswith("postgresql://udyog_legacy_app@127.0.0.1:55434/" + name + "?")
    u = make_url(s)
    assert u.password is None and dict(u.query) == {"passfile": cfg.passfile("app"), "require_auth": "scram-sha-256"}
    assert sq.normalise_url(s).drivername == "postgresql+psycopg"  # the production normaliser applies
    assert make_url(lg.app_url(cfg, lg.DENIED_DB, "app-denied")).database == "postgres"


def _mutations(cfg, name):
    good = make_url(lg.app_url(cfg, name))
    q = dict(good.query)
    return {
        "sqlite": good.set(drivername="sqlite"), "localhost": good.set(host="localhost"),
        "poc port": good.set(port=55432), "rt port": good.set(port=55433), "admin user": good.set(username=lg.ADMIN),
        "bootstrap db": good.set(database=lg.BOOTSTRAP_DB), "postgres db": good.set(database="postgres"),
        "upper db": good.set(database=name.upper()), "other db": good.set(database="lg_xyz"),
        "password": good.set(password="pw-should-not-be-here"),
        "extra query": good.update_query_dict({"sslmode": "disable"}),
        "no require_auth": good.set(query={"passfile": q["passfile"]}),
        "weak require_auth": good.update_query_dict({"require_auth": "md5"}),
        "admin passfile": good.update_query_dict({"passfile": cfg.passfile("admin")}),
        "relative passfile": good.update_query_dict({"passfile": "app.pgpass"}),
        "foreign passfile": good.update_query_dict({"passfile": str(cfg.credential_dir.parent / "app.pgpass")}),
    }


def test_lg_every_mutation_of_an_application_url_is_refused_without_echoing_it(cfg):
    name = lg.new_database_name()
    for label, u in _mutations(cfg, name).items():
        with pytest.raises(lg.UnsafeTarget) as e:
            lg.validate_url(u, "app", cfg)
        msg = str(e.value)
        assert "pw-should-not-be-here" not in msg and str(cfg.credential_dir) not in msg and name not in msg, label


def test_lg_the_admin_and_denied_purposes_accept_only_their_own_targets(cfg):
    name = lg.new_database_name()
    with pytest.raises(lg.UnsafeTarget):
        lg.validate_url(make_url(lg.app_url(cfg, name)), "admin", cfg)
    with pytest.raises(lg.UnsafeTarget):
        lg.validate_url(lg.admin_url(cfg).set(database=name), "admin", cfg)
    with pytest.raises(lg.UnsafeTarget):
        lg.app_url(cfg, "template1", "app-denied")
    with pytest.raises(lg.UnsafeTarget):
        lg.app_url(cfg, "postgres")  # the ordinary purpose never reaches a non-generated database


def test_lg_the_production_legacy_engine_passes_passfile_and_require_auth_to_psycopg_unchanged(cfg):
    """api.store_sql._make_engine(url) is create_engine(u, pool_pre_ping=True, connect_args={"prepare_threshold":
    None}): a QueuePool engine (no NullPool option). Built here WITHOUT connecting: the dialect's connect arguments
    carry the password file and require_auth and no password."""
    e = sq._make_engine(lg.app_url(cfg, lg.new_database_name()))
    try:
        _args, kw = e.dialect.create_connect_args(e.url)
        assert kw["passfile"] == cfg.passfile("app") and kw["require_auth"] == "scram-sha-256"
        assert "password" not in kw and kw["host"] == "127.0.0.1" and kw["port"] == 55434
        assert type(e.pool).__name__ == "QueuePool" and e.pool._pre_ping is True and e.driver == "psycopg"
    finally:
        e.dispose()


# ================================================================ names, markers, identity
def test_lg_generated_names_are_unique_well_formed_and_the_only_quotable_ones():
    names = {lg.new_database_name() for _ in range(500)}
    assert len(names) == 500 and all(lg.DB_RE.fullmatch(n) for n in names)
    n = names.pop()
    assert lg.quoted(n) == f'"{n}"'
    for bad in ("lg_ABC", 'lg_0123456789abcde"', "postgres", "lg_0123456789abcdef; DROP", "", None, "LG_" + "0" * 16):
        with pytest.raises(lg.UnsafeTarget):
            lg.quoted(bad)


def test_lg_markers_name_the_instance_and_database():
    n = lg.new_database_name()
    assert lg.cluster_marker(INSTANCE) == "udyogsaathi-legacy batch-5.3c.3b instance=" + INSTANCE
    assert lg.database_marker(INSTANCE, n) == lg.cluster_marker(INSTANCE) + " db=" + n
    assert re.fullmatch(r"[a-z0-9 .=_-]+", lg.database_marker(INSTANCE, n))  # safe inside a SQL literal
    with pytest.raises(lg.UnsafeTarget):
        lg.cluster_marker("XYZ")


def _cluster(**kw):
    base = lg.Identity(lg.BOOTSTRAP_DB, lg.ADMIN, lg.ADMIN, 5432, STARTED, lg.cluster_marker(INSTANCE), lg.ADMIN,
                       lg.cluster_marker(INSTANCE))
    return replace(base, **kw)


def _app(name, **kw):
    base = lg.Identity(name, lg.APP, lg.APP, 5432, STARTED, lg.database_marker(INSTANCE, name), lg.APP,
                       lg.cluster_marker(INSTANCE))
    return replace(base, **kw)


@pytest.mark.parametrize("change", [dict(database="postgres"), dict(session_user="x"), dict(current_user="x"),
                                    dict(server_port=5433), dict(server_port=None), dict(marker=None),
                                    dict(marker="udyogsaathi-legacy batch-5.3c.3b instance=" + "f" * 16),
                                    dict(cluster_marker=None)])
def test_lg_bootstrap_identity_mismatches_are_reported(change):
    assert lg.cluster_problems(INSTANCE, _cluster()) == []
    assert lg.cluster_problems(INSTANCE, _cluster(**change))
    assert lg.cluster_problems(INSTANCE, _cluster(), "another start time")


@pytest.mark.parametrize("change", [dict(database="lg_" + "f" * 16), dict(session_user=lg.ADMIN),
                                    dict(current_user=lg.ADMIN), dict(server_port=55434), dict(started="other"),
                                    dict(owner=lg.ADMIN), dict(marker=None), dict(cluster_marker=None)])
def test_lg_generated_database_identity_mismatches_are_reported(change):
    n = "lg_" + "1" * 16
    assert lg.database_problems(INSTANCE, n, _app(n), STARTED) == []
    problems = lg.database_problems(INSTANCE, n, _app(n, **change), STARTED)
    assert problems and not [p for p in problems if n in p or INSTANCE in p]


def test_lg_verification_uses_a_short_lived_engine_disposed_before_any_store(cfg):
    n, log = lg.new_database_name(), []

    class E:
        def dispose(self):
            log.append("disposed")
    lg.verify_app_database(cfg, n, STARTED, engine_factory=lambda u: log.append("engine") or E(),
                           reader=lambda e: log.append("read") or _app(n))
    assert log == ["engine", "read", "disposed"]
    log.clear()
    with pytest.raises(lg.UnsafeTarget, match="No store was constructed"):
        lg.verify_app_database(cfg, n, STARTED, engine_factory=lambda u: E(), reader=lambda e: _app(n, owner="x"))
    log.clear()

    def broken(_e):
        raise RuntimeError("connection to server at 127.0.0.1 failed: secret detail")
    with pytest.raises(lg.UnsafeTarget) as e:
        lg.verify_app_database(cfg, n, STARTED, engine_factory=lambda u: log.append("engine") or E(), reader=broken)
    assert "secret detail" not in str(e.value) and log == ["engine", "disposed"]


# ================================================================ the database tracker (fake administrative executor)
class FakeOps:
    """Simulates the catalogue effects of the harness's statements. `fail[prefix] = "before" | "after"` makes the
    statement fail without effect, or fail after taking effect (an ambiguous outcome)."""

    def __init__(self):
        self.cluster = _cluster()
        self.log, self.dbs, self.fail = [], {}, {}
        self.facts_broken, self.session_counts = False, []

    def identity(self):
        self.log.append("identity")
        return self.cluster

    def execute(self, sql):
        self.log.append(sql)
        mode = next((m for p, m in self.fail.items() if sql.startswith(p)), None)
        if mode == "before":
            raise RuntimeError("simulated failure")
        name = re.search(r'"(lg_[0-9a-f]{16})"', sql).group(1)
        if sql.startswith("CREATE DATABASE"):
            self.dbs[name] = {"owner": re.search(r"OWNER (\w+)$", sql).group(1), "marker": None, "pub": True}
        elif sql.startswith("COMMENT ON DATABASE"):
            self.dbs[name]["marker"] = re.search(r"IS '(.*)'$", sql).group(1)
        elif sql.startswith("REVOKE ALL ON DATABASE"):
            self.dbs[name]["pub"] = False
        elif sql.startswith("DROP DATABASE"):
            del self.dbs[name]
        if mode == "after":
            raise RuntimeError("simulated connection loss after the server acted")

    def facts(self, name):
        self.log.append("facts")
        if self.facts_broken:
            raise RuntimeError("probe failed")
        d = self.dbs.get(name)
        return lg.DbFacts(False) if d is None else lg.DbFacts(True, d["owner"], d["marker"], d["pub"])

    def sessions(self, name):
        self.log.append("sessions")
        if len(self.session_counts) > 1:
            return self.session_counts.pop(0)
        return self.session_counts[0] if self.session_counts else 0  # the last value persists

    def dispose(self):
        self.log.append("dispose")


@pytest.fixture
def ops():
    return FakeOps()


@pytest.fixture
def tracker(ops, cfg):
    return lg.LegacyDatabases(ops, cfg, STARTED, quiesce_s=0.1, session_wait_s=0.5, sleep=lambda _s: None,
                              reap=lambda _t: [])


def _statements(ops):
    return [x for x in ops.log if x not in ("identity", "facts", "sessions", "dispose")]


def test_lg_creation_records_each_step_and_marks_before_revoking(tracker, ops):
    n = tracker.create()
    assert tracker.records[n].history == ["reserved", "created", "marked", "verified"]
    assert ops.log[0] == "identity"  # the bootstrap target is verified before CREATE DATABASE
    assert _statements(ops) == [f'CREATE DATABASE "{n}" OWNER {lg.APP}',
                                f"COMMENT ON DATABASE \"{n}\" IS '{lg.database_marker(INSTANCE, n)}'",
                                f'REVOKE ALL ON DATABASE "{n}" FROM PUBLIC']


def test_lg_an_ambiguous_create_is_preserved_never_marked_and_never_dropped(tracker, ops):
    ops.fail["CREATE DATABASE"] = "after"
    with pytest.raises(lg.UnsafeTarget):
        tracker.create()
    (n,) = tracker.records
    assert tracker.records[n].state == "deferred" and n in ops.dbs and ops.dbs[n]["marker"] is None
    assert tracker.drop(n) is False and tracker.records[n].state == "deferred"
    assert not [x for x in _statements(ops) if x.startswith(("COMMENT", "DROP"))]


def test_lg_a_create_whose_outcome_cannot_be_probed_is_preserved(tracker, ops):
    ops.fail["CREATE DATABASE"] = "before"
    ops.facts_broken = True
    with pytest.raises(lg.UnsafeTarget):
        tracker.create()
    (rec,) = tracker.records.values()
    assert rec.state == "deferred" and "unknown" in rec.reason


def test_lg_a_cleanly_failed_create_leaves_nothing_to_clean(tracker, ops):
    ops.fail["CREATE DATABASE"] = "before"
    with pytest.raises(lg.UnsafeTarget):
        tracker.create()
    (n,) = tracker.records
    assert tracker.records[n].state == "absent" and tracker.drop(n) is True and tracker.outstanding() == {}


def test_lg_a_failed_marker_preserves_the_database_and_is_never_retried(tracker, ops):
    ops.fail["COMMENT ON DATABASE"] = "before"
    with pytest.raises(lg.UnsafeTarget):
        tracker.create()
    (n,) = tracker.records
    assert tracker.records[n].history == ["reserved", "created", "deferred"]
    del ops.fail["COMMENT ON DATABASE"]
    assert tracker.drop(n) is False and n in ops.dbs
    tracker.sweep()
    assert n in ops.dbs and tracker.records[n].state == "deferred"
    assert sum(x.startswith("COMMENT") for x in _statements(ops)) == 1  # the failed attempt only; never re-marked
    assert not [x for x in _statements(ops) if x.startswith("DROP")]


def test_lg_a_failed_revoke_leaves_a_marked_database_that_a_guarded_drop_removes(tracker, ops):
    ops.fail["REVOKE ALL"] = "before"
    with pytest.raises(lg.UnsafeTarget):
        tracker.create()
    (n,) = tracker.records
    assert tracker.records[n].state == "marked"
    assert tracker.drop(n) is True and n not in ops.dbs and tracker.records[n].state == "dropped"


def test_lg_drops_are_exact_never_forced_and_refuse_untracked_or_malformed_names(tracker, ops):
    n = tracker.create()
    assert tracker.drop(n) is True
    drops = [x for x in _statements(ops) if x.startswith("DROP")]
    assert drops == [f'DROP DATABASE "{n}"'] and "FORCE" not in " ".join(_statements(ops))
    for bad in ("lg_" + "f" * 16, "postgres", "lg_*", 'lg_0123456789abcdef" OR 1'):
        with pytest.raises(lg.UnsafeTarget):
            tracker.drop(bad)


@pytest.mark.parametrize("tamper", ["owner", "marker", "marker-removed"])
def test_lg_a_database_whose_owner_or_marker_no_longer_matches_is_preserved(tracker, ops, tamper):
    n = tracker.create()
    if tamper == "owner":
        ops.dbs[n]["owner"] = "someone_else"
    elif tamper == "marker":
        ops.dbs[n]["marker"] = lg.database_marker("f" * 16, n)
    else:
        ops.dbs[n]["marker"] = None
    assert tracker.drop(n) is False and n in ops.dbs and tracker.records[n].state == "deferred"
    assert not [x for x in _statements(ops) if x.startswith(("DROP", "COMMENT ON DATABASE")) and x != _statements(
        ops)[1]]


def test_lg_remaining_sessions_defer_the_drop_and_nothing_is_terminated(tracker, ops):
    n = tracker.create()
    ops.session_counts = [2]
    assert tracker.drop(n) is False and n in ops.dbs and "session" in tracker.records[n].reason
    assert not [x for x in _statements(ops) if x.startswith("DROP") or "terminate" in x.lower()]
    ops.session_counts = [1, 1, 0]
    assert tracker.drop(n) is True and n not in ops.dbs  # a later, quiet attempt succeeds


def test_lg_a_changed_bootstrap_identity_refuses_create_and_drop(tracker, ops):
    ops.cluster = _cluster(started="another server")
    with pytest.raises(lg.UnsafeTarget):
        tracker.create()
    assert _statements(ops) == []  # nothing issued at all
    ops.cluster = _cluster()
    n = tracker.create()
    ops.cluster = _cluster(marker=None)
    assert tracker.drop(n) is False and n in ops.dbs


def test_lg_a_failed_drop_is_preserved_unless_the_database_is_really_gone(tracker, ops):
    n = tracker.create()
    ops.fail["DROP DATABASE"] = "before"
    assert tracker.drop(n) is False and n in ops.dbs and tracker.records[n].state == "deferred"
    ops.fail["DROP DATABASE"] = "after"
    assert tracker.drop(n) is True and tracker.records[n].state == "dropped"


def test_lg_registered_resources_are_closed_before_the_session_check_and_failures_recorded(tracker, ops):
    n = tracker.create()
    order = []

    class Store:
        def close(self):
            order.append("store")

    class Engine:
        def dispose(self):
            order.append("engine")
            raise RuntimeError("dispose failed: detail")
    tracker.register(n, Store())
    tracker.register(n, Engine())
    real = ops.sessions
    ops.sessions = lambda name: order.append("sessions") or real(name)
    assert tracker.drop(n) is True and order[:3] == ["store", "engine", "sessions"]
    assert len(tracker.close_failures) == 1 and "detail" not in tracker.close_failures[0]
    with pytest.raises(lg.UnsafeTarget):
        tracker.register("lg_" + "e" * 16, Store())


@pytest.fixture
def blocked_worker():
    import threading
    started, release = threading.Event(), threading.Event()
    t = poc.start_worker(lambda: (started.set(), release.wait(30)), name="lg53c3b-blocked-probe")
    assert started.wait(10)
    yield t, release
    release.set()
    t.join(10)
    assert not t.is_alive()


def test_lg_a_live_worker_defers_the_drop_and_nothing_is_closed_or_issued(tracker, ops, blocked_worker):
    t, release = blocked_worker
    n = tracker.create()
    closed = []

    class Store:
        def close(self):
            closed.append(1)
    tracker.register(n, Store())
    before = list(ops.log)
    assert tracker.drop(n) is False and "worker" in tracker.records[n].reason
    assert ops.log == before and closed == [] and n in ops.dbs
    tracker.sweep()
    assert ops.log == before and closed == []  # the sweep also defers as a whole
    release.set()
    t.join(10)
    assert tracker.drop(n) is True and closed == [1]


# ================================================================ the environment and its cleanup report
def test_lg_a_stale_report_refuses_the_run_before_any_engine(layout, cfg):
    d, _env = layout
    (d / lg.CLEANUP_REPORT_FILE).write_text("{}", encoding="utf-8")
    made = []
    with pytest.raises(lg.UnsafeTarget, match="earlier invocation"):
        with lg.open_environment(cfg, ops_factory=lambda c: made.append(1) or FakeOps()):
            raise AssertionError("must not be yielded")
    assert made == [] and (d / lg.CLEANUP_REPORT_FILE).read_text(encoding="utf-8") == "{}"


def test_lg_a_wrong_bootstrap_target_refuses_before_any_database(layout, cfg):
    fake = FakeOps()
    fake.cluster = _cluster(marker=None)
    with pytest.raises(lg.UnsafeTarget, match="Nothing was created"):
        with lg.open_environment(cfg, ops_factory=lambda c: fake):
            raise AssertionError("must not be yielded")
    assert _statements(fake) == [] and fake.log[-1] == "dispose"
    report = json.loads((layout[0] / lg.CLEANUP_REPORT_FILE).read_text(encoding="utf-8"))
    assert report["run_id"] == RUN and report["status"] == "clean" and report["created"] == 0


def test_lg_a_clean_run_reports_clean_and_an_unremovable_database_reports_failed(layout, cfg):
    fake = FakeOps()
    with lg.open_environment(cfg, ops_factory=lambda c: fake, quiesce_s=0.1, session_wait_s=0.1) as env:
        env.tracker.sleep = lambda _s: None
        a = env.tracker.create()
        b = env.tracker.create()
        assert env.tracker.drop(a) is True
    assert env.report.status == "clean" and env.report.created == 2 and env.report.dropped == 2  # b: the sweep
    assert b not in fake.dbs
    (layout[0] / lg.CLEANUP_REPORT_FILE).unlink()
    fake = FakeOps()
    with lg.open_environment(cfg, ops_factory=lambda c: fake, quiesce_s=0.1, session_wait_s=0.1) as env:
        env.tracker.sleep = lambda _s: None
        n = env.tracker.create()
        fake.dbs[n]["marker"] = None  # ownership can no longer be established
    assert env.report.status == "failed" and n in env.report.outstanding and n in fake.dbs
    on_disk = json.loads((layout[0] / lg.CLEANUP_REPORT_FILE).read_text(encoding="utf-8"))
    assert on_disk["status"] == "failed" and on_disk["run_id"] == RUN


# ================================================================ statement recorder
def test_lg_the_statement_recorder_sees_engines_created_later_and_is_removed_afterwards(tmp_path):
    path = (tmp_path / "rec.db").as_posix()
    with lg.record_statements(path) as got:
        e = create_engine(f"sqlite:///{path}")  # created INSIDE the block, like the legacy constructor's engine
        with e.begin() as c:
            c.execute(text("CREATE TABLE t (a int)"))
            c.execute(text("INSERT INTO t VALUES (1)"))
        other = create_engine("sqlite://")
        with other.begin() as c:
            c.execute(text("SELECT 1"))  # another database: not recorded
    with e.begin() as c:
        c.execute(text("INSERT INTO t VALUES (2)"))  # after the block: not recorded
    e.dispose()
    other.dispose()
    assert lg.ddl(got) == ["CREATE TABLE t (a int)"] and len(got) == 2


# ================================================================ reused-test inventory (database module, collected but skipped)
def test_lg_the_reused_inventory_is_exact_and_every_exclusion_is_deliberate():
    reg = lgmod.REGISTERED
    by_module = {}
    for new, (module, original) in reg.items():
        by_module.setdefault(module, set()).add(original)
        assert new.startswith(("test_lg_contract__", "test_lg_sql__", "test_lg_claim__"))
    contract_all = {n for n in vars(contract) if n.startswith("test_")}
    sql_all = {n for n in vars(ssql) if n.startswith("test_")}
    claim_all = {n for n in vars(claim) if n.startswith("test_")}
    assert by_module[contract.__name__] == contract_all - lgmod.CONTRACT_EXCLUDED and len(contract_all) == 43
    assert by_module[ssql.__name__] == sql_all - lgmod.SQL_EXCLUDED
    assert by_module[claim.__name__] == claim_all and len(claim_all) == 7
    assert lgmod.SQL_EXCLUDED <= sql_all and lgmod.CONTRACT_EXCLUDED <= contract_all
    assert lgmod.DECIMAL_VALUES_EXCLUDED == ("1E+2",)
    dec = getattr(lgmod, "test_lg_sql__decimals_round_trip_exactly")
    (mark,) = [m for m in dec.pytestmark if m.name == "parametrize"]
    original = [m for m in ssql.test_decimals_round_trip_exactly.pytestmark if m.name == "parametrize"][0]
    assert list(mark.args[1]) == [v for v in original.args[1] if v != "1E+2"]
    assert "1E+2" in original.args[1]  # the original module is unchanged


def test_lg_the_database_module_defines_every_fixture_the_reused_tests_use_and_never_sqlite():
    src = Path(lgmod.__file__).read_text(encoding="utf-8")
    for fixture in ("url", "open_store", "store", "owned", "pg_like"):
        assert re.search(rf"^def {fixture}\(", src, re.M), fixture
    code = "\n".join(line for line in src.splitlines() if not line.lstrip().startswith("#"))
    code = re.sub(r'"""[\s\S]*?"""', "", code)  # docstrings may describe SQLite; code may not open it
    assert not re.search(r"sqlite(:|3|_d)|create_engine\(", code), "the database module must not open SQLite"
    # the corrected lifecycle wiring (5.3c.3b correction batch)
    assert 'mp.setattr(ssql, "subprocess", lg.tracked_subprocess_namespace())' in src
    assert "lg.release_singleton(legacy.tracker, lgdb.name, api.deps.close_store, mp.undo" in src
    assert not re.search(r"def deps_db\([^)]*monkeypatch", src)  # no automatic restore of api.deps state


# ================================================================ singleton release (L10 deps_db teardown)
def test_lg_a_live_worker_prevents_singleton_closure_restore_and_any_destructive_cleanup(tracker, ops, blocked_worker):
    t, release = blocked_worker
    n = tracker.create()
    calls, store, mp = [], object(), object()
    assert lg.release_singleton(tracker, n, lambda: calls.append("close"), lambda: calls.append("restore"),
                                keep=(mp, store), quiesce_s=0.1) is False
    assert calls == []  # engine not disposed, api.deps state not reset under the worker
    assert tracker.records[n].state == "held" and tracker.held[n] == (mp, store) and "worker" in tracker.records[n].reason
    before = list(ops.log)
    release.set()
    t.join(10)
    assert not t.is_alive()
    assert tracker.drop(n) is False  # still held after the worker ended: only a reviewed recovery may remove it
    tracker.sweep()
    assert ops.log == before and n in ops.dbs and calls == []
    assert tracker.outstanding()[n].startswith("held:")


def test_lg_after_normal_termination_the_singleton_is_closed_then_restored_and_the_database_dropped(tracker, ops):
    n = tracker.create()
    calls = []
    assert lg.release_singleton(tracker, n, lambda: calls.append("close"), lambda: calls.append("restore"),
                                quiesce_s=0.1) is True
    assert calls == ["close", "restore"] and tracker.records[n].state == "verified" and tracker.held == {}
    assert tracker.drop(n) is True and tracker.outstanding() == {}


def test_lg_a_failing_singleton_close_still_restores_and_prevents_a_clean_report(tracker, ops, cfg):
    n = tracker.create()
    calls = []

    def bad_close():
        calls.append("close")
        raise RuntimeError("dispose failed: detail")
    assert lg.release_singleton(tracker, n, bad_close, lambda: calls.append("restore"), quiesce_s=0.1) is True
    assert calls == ["close", "restore"] and len(tracker.close_failures) == 1
    assert "detail" not in tracker.close_failures[0]
    assert tracker.drop(n) is True
    r = lg.build_report(cfg, tracker, len(rt.JOIN_TIMEOUTS), admin_disposed=True, children=[], killed=[])
    assert r.outstanding == {} and r.close_failures and r.status == "failed"


# ================================================================ cleanup report status
def _report(**kw):
    return lg.LegacyCleanupReport(**{"status": "", "admin_disposed": True, **kw})


@pytest.mark.parametrize("change, expected", [
    ({}, "clean"),
    ({"live_workers": ["w"]}, "deferred"),
    ({"live_children": [4242]}, "deferred"),
    ({"join_timeouts": ["w"]}, "failed"),
    ({"outstanding": {"lg_" + "1" * 16: "deferred: x"}}, "failed"),
    ({"outstanding": {"lg_" + "1" * 16: "held: x"}}, "failed"),
    ({"close_failures": ["x"]}, "failed"),
    ({"killed_children": [4242]}, "failed"),
    ({"admin_disposed": False}, "failed"),
])
def test_lg_only_a_fully_resolved_cleanup_is_reported_clean(change, expected):
    assert lg.report_status(_report(**change)) == expected


def test_lg_a_recorded_close_failure_can_never_produce_a_clean_report(tracker, ops, cfg):
    n = tracker.create()

    class Store:
        def close(self):
            raise RuntimeError("close failed")
    tracker.register(n, Store())
    assert tracker.drop(n) is True  # the database itself is removed ...
    r = lg.build_report(cfg, tracker, len(rt.JOIN_TIMEOUTS), admin_disposed=True, children=[], killed=[])
    assert r.outstanding == {} and r.status == "failed"  # ... but the run is not clean


def test_lg_a_failed_administrative_disposal_prevents_a_clean_report(layout, cfg):
    class BadDispose(FakeOps):
        def dispose(self):
            raise RuntimeError("admin dispose failed")
    with lg.open_environment(cfg, ops_factory=lambda c: BadDispose()) as env:
        pass
    assert env.report.admin_disposed is False and env.report.status == "failed"
    on_disk = json.loads((layout[0] / lg.CLEANUP_REPORT_FILE).read_text(encoding="utf-8"))
    assert on_disk["status"] == "failed" and on_disk["admin_disposed"] is False


# ================================================================ child processes of reused tests
def _child(seconds: float) -> lg.TrackedPopen:
    return lg.TrackedPopen([sys.executable, "-I", "-c", f"import time; time.sleep({seconds})"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def test_lg_the_tracked_subprocess_namespace_changes_only_popen():
    ns = lg.tracked_subprocess_namespace()
    assert ns.Popen is lg.TrackedPopen and issubclass(lg.TrackedPopen, subprocess.Popen)
    assert ns.PIPE is subprocess.PIPE and ns.run is subprocess.run and ns.TimeoutExpired is subprocess.TimeoutExpired
    assert lg.LegacyDatabases(FakeOps(), None, STARTED).reap is lg.reap_children  # the real reaper by default


def test_lg_a_child_that_outlives_communicate_timeout_is_tracked_killed_and_confirmed_terminated():
    """The reused test's path: communicate(timeout) raises TimeoutExpired and does NOT end the child. The harness still
    sees it (registered at start), kills it after the bounded wait and confirms exit by its OS status."""
    p = _child(60)
    try:
        assert p in lg.CHILDREN
        with pytest.raises(subprocess.TimeoutExpired):
            p.communicate(timeout=0.2)
        assert lg.live_children([p]) == [p.pid]  # still running: a zero-session snapshot would prove nothing
        killed: list = []
        assert lg.reap_children(0.2, children=[p], killed=killed) == []
        assert killed == [p.pid] and p.poll() is not None
    finally:
        if p.poll() is None:
            p.kill()
            p.wait(10)


def test_lg_a_child_that_exits_on_its_own_is_reaped_without_being_killed():
    p = _child(0)
    killed: list = []
    assert lg.reap_children(30, children=[p], killed=killed) == [] and killed == [] and p.returncode == 0
    p.communicate()


def test_lg_a_child_whose_termination_cannot_be_confirmed_defers_the_drop(tracker, ops):
    class Unkillable:
        pid = 4242

        def poll(self):
            return None

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("child", timeout)

        def kill(self):
            pass
    killed: list = []
    assert lg.reap_children(0.1, children=[Unkillable()], killed=killed) == [4242] and killed == [4242]
    n = tracker.create()
    closed = []

    class Store:
        def close(self):
            closed.append(1)
    tracker.register(n, Store())
    tracker.reap = lambda _t: [4242]
    before = list(ops.log)
    assert tracker.drop(n) is False and "child process" in tracker.records[n].reason
    assert ops.log == before and closed == [] and n in ops.dbs  # nothing closed, nothing issued
    r = lg.build_report(lg.LegacyConfig(Path("."), INSTANCE, RUN), tracker, len(rt.JOIN_TIMEOUTS),
                        admin_disposed=True, children=[Unkillable()], killed=killed)
    assert r.live_children == [4242] and r.status == "deferred"
    tracker.reap = lambda _t: []
    assert tracker.drop(n) is True and closed == [1]


# ================================================================ environment isolation (W0 correction)
ROOT = Path(__file__).resolve().parents[2]


def test_lg_the_real_pytest_environment_has_the_conftest_empty_database_url_and_it_is_accepted(layout):
    """The W0 failure, reproduced on the REAL os.environ of this pytest process: api/tests/conftest.py:9 has set
    DATABASE_URL to "" before any test module runs. load_config must accept exactly that."""
    import os
    assert "DATABASE_URL" in os.environ and os.environ["DATABASE_URL"] == ""
    real = {k: v for k, v in os.environ.items() if k not in lg.FORBIDDEN_ENV or k == "DATABASE_URL"}  # a dev's PG*
    cfg = lg.load_config({**real, **layout[1]})  # vars elsewhere would be refused, as they should be
    assert cfg is not None and cfg.instance == INSTANCE and lg.forbidden_env_present(real) == []


@pytest.mark.parametrize("value", [" ", "\t", "postgresql://u@h/db", "sqlite:///x.db", "0"])
def test_lg_a_whitespace_or_non_empty_database_url_is_refused_without_echoing_it(layout, value):
    msg = _refused({**layout[1], "DATABASE_URL": value})
    assert "DATABASE_URL" in msg and (value.strip() == "" or value not in msg)


@pytest.mark.parametrize("var", [*rt.LIBPQ_ENV, "STORAGE_MODE"])
def test_lg_every_other_forbidden_variable_is_refused_even_when_empty(layout, var):
    assert var in _refused({**layout[1], "DATABASE_URL": "", var: ""})


def test_lg_one_rule_for_configuration_tests_and_held_databases(cfg):
    name = lg.new_database_name()
    held = lg.app_url(cfg, name)
    assert lg.forbidden_env_present({}) == [] and lg.forbidden_env_present({"DATABASE_URL": ""}) == []
    assert lg.forbidden_env_present({"DATABASE_URL": held}) == ["DATABASE_URL"]  # the strict pre-test rule
    assert lg.forbidden_env_present({"DATABASE_URL": held}, held_database_urls=[held]) == []  # post-test, held only
    other = lg.app_url(cfg, lg.new_database_name())
    for value in (other, held + " ", held.replace("55434", "55432")):
        assert lg.forbidden_env_present({"DATABASE_URL": value}, held_database_urls=[held]) == ["DATABASE_URL"]
    assert lg.forbidden_env_present({"DATABASE_URL": held, "PGPASSWORD": ""}, held_database_urls=[held]) == [
        "PGPASSWORD"]


def test_lg_dotenv_is_suppressed_inside_the_block_and_restored_after(tmp_path, monkeypatch):
    import dotenv
    import dotenv.main
    original, original_main = dotenv.load_dotenv, dotenv.main.load_dotenv
    envf = tmp_path / ".env"
    envf.write_text("LG_DOTENV_PROBE=1\n", encoding="utf-8")
    monkeypatch.delenv("LG_DOTENV_PROBE", raising=False)
    before = len(lg.DOTENV_BLOCKED)
    with lg.dotenv_suppressed():
        from dotenv import load_dotenv  # what `from dotenv import load_dotenv` in api.main would bind
        assert load_dotenv(envf) is False and dotenv.main.load_dotenv(envf) is False
        assert "LG_DOTENV_PROBE" not in __import__("os").environ and len(lg.DOTENV_BLOCKED) == before + 2
    assert dotenv.load_dotenv is original and dotenv.main.load_dotenv is original_main


def test_lg_dotenv_suppression_covers_an_already_imported_api_main_and_restores_it(monkeypatch):
    import types as _t
    fake = _t.ModuleType("api.main")
    sentinel = object()
    fake.load_dotenv = sentinel
    monkeypatch.setitem(sys.modules, "api.main", fake)
    with lg.dotenv_suppressed():
        assert fake.load_dotenv is lg.blocked_load_dotenv
    assert fake.load_dotenv is sentinel


def test_lg_an_api_main_first_imported_during_suppression_gets_the_real_function_back(monkeypatch):
    import types as _t
    import dotenv
    original = dotenv.load_dotenv
    monkeypatch.delitem(sys.modules, "api.main", raising=False)
    with lg.dotenv_suppressed():
        fake = _t.ModuleType("api.main")
        fake.load_dotenv = dotenv.load_dotenv  # the import-time binding
        sys.modules["api.main"] = fake
        assert fake.load_dotenv is lg.blocked_load_dotenv
    assert fake.load_dotenv is original and dotenv.load_dotenv is original


def test_lg_dotenv_is_restored_even_when_the_block_fails():
    import dotenv
    original = dotenv.load_dotenv
    with pytest.raises(RuntimeError):
        with lg.dotenv_suppressed():
            raise RuntimeError("module failed")
    assert dotenv.load_dotenv is original


def test_lg_the_database_module_wires_isolation_first_and_restores_l10_state_before_the_post_check():
    src = Path(lgmod.__file__).read_text(encoding="utf-8")
    assert re.search(r"^def legacy\(_module_isolation\):", src, re.M)  # explicit order: isolation, then config
    iso = src[src.index("def _module_isolation"):src.index("def legacy(")]
    assert iso.index("lg.dotenv_suppressed()") < iso.index("mp.setattr(") < iso.index("yield")
    assert "lg.forbidden_env_present(os.environ)" in src  # strict pre-test check
    assert "lg.forbidden_env_present(os.environ, held_database_urls=_held_urls(legacy))" in src  # post-test check
    denied = src[src.index("def test_lg_l10_a_database_the_role"):]
    assert "pytest.MonkeyPatch.context()" in denied and "monkeypatch" not in denied.split("\n", 1)[0]
    assert 'mp.setattr(lg.TrackedPopen, "launch_check"' in src


def test_lg_pytest_resolves_the_module_fixtures_in_the_intended_order(tmp_path):
    """Measured from pytest's own fixture closure (item.fixturenames, the setup order) for the L10 database case and a
    reused case, in a collection-only subprocess with the opt-in disabled: nothing is set up or connected."""
    (tmp_path / "lg_order_probe.py").write_text(
        "def pytest_collection_finish(session):\n"
        "    for item in session.items:\n"
        "        info = item._fixtureinfo.name2fixturedefs\n"
        "        print('ORDER', item.name, ' '.join(item.fixturenames))\n"
        "        for n in ('legacy', '_guarded', 'lgdb', 'deps_db'):\n"
        "            if n in info:\n"
        "                print('ARGS', item.name, n, ' '.join(info[n][-1].argnames))\n", encoding="utf-8")
    env = {k: v for k, v in __import__("os").environ.items() if k not in (lg.ENABLE_VAR, "PYTHONPATH")}
    env["PYTHONPATH"] = str(tmp_path)
    out = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
                          "-p", "lg_order_probe", str(ROOT / "api/tests/test_legacy_pg.py"),
                          "-k", "l10_database_url_selects or contract__get_party_returns"],
                         cwd=ROOT, capture_output=True, text=True, timeout=120, env=env)
    orders = dict(re.findall(r"^ORDER (\S+) (.*)$", out.stdout, re.M))
    args = {(t, f): a.split() for t, f, a in re.findall(r"^ARGS (\S+) (\S+) ?(.*)$", out.stdout, re.M)}
    assert out.returncode == 0 and len(orders) == 2, out.stdout[-2000:]
    for test, names in orders.items():
        n = names.split()
        # pytest sets up a fixture's own arguments first: legacy (the first module fixture in the closure) therefore
        # brings up _module_isolation before load_config; _guarded needs legacy; lgdb needs legacy.
        assert args[(test, "legacy")] == ["_module_isolation"], test
        assert "legacy" in args[(test, "_guarded")] and args[(test, "lgdb")] == ["legacy"], test
        assert n.index("legacy") < n.index("_guarded") < n.index("lgdb"), test
        if "l10" in test:  # set up before deps_db => torn down after it: the post-check sees the restored state
            assert n.index("_guarded") < n.index("deps_db") and args[(test, "deps_db")] == ["legacy", "lgdb"]


# ================================================================ child environment and target
def test_lg_a_child_with_a_forbidden_variable_or_untracked_target_is_never_started(cfg):
    name = lg.new_database_name()
    good = lg.app_url(cfg, name)
    check = lambda args, env: lg.child_launch_problems(args, env, cfg, {name})  # noqa: E731
    base = {k: v for k, v in __import__("os").environ.items() if k not in lg.FORBIDDEN_ENV}
    started = len(lg.CHILDREN)
    cases = [({**base, "PGPASSWORD": "x"}, good), ({**base, "DATABASE_URL": good}, good),
             (base, lg.app_url(cfg, lg.new_database_name())), (base, good.replace("55434", "55432")),
             (base, "sqlite:///elsewhere.db")]
    for env, url in cases:
        problems = check([sys.executable, "-c", "pass", url], env)
        assert problems and not any(url in p for p in problems)  # refused, and the argument is never echoed
    assert check([sys.executable, "-c", "pass", good], {**base, "DATABASE_URL": ""}) == []
    old = lg.TrackedPopen.launch_check
    try:
        lg.TrackedPopen.launch_check = staticmethod(check)
        with pytest.raises(lg.UnsafeTarget, match="before starting"):
            lg.TrackedPopen([sys.executable, "-c", "pass", good], env={**base, "PGPASSWORD": "x"})
        assert len(lg.CHILDREN) == started  # nothing was started or registered
        p = lg.TrackedPopen([sys.executable, "-I", "-c", "pass", good], env={**base, "DATABASE_URL": ""})
        assert p.wait(30) == 0 and lg.CHILDREN[-1] is p
    finally:
        lg.TrackedPopen.launch_check = old


def test_lg_the_reused_child_imports_neither_api_main_nor_dotenv():
    """The child of test_new_id_is_unique_across_processes runs `from api.store_sql import SqlStore` with the parent's
    environment: it must not reach load_dotenv (it has no suppression of its own)."""
    env = {**{k: v for k, v in __import__("os").environ.items() if k not in lg.FORBIDDEN_ENV},
           "DATABASE_URL": "", "PYTHONPATH": str(ROOT)}
    out = subprocess.run([sys.executable, "-c", "import sys; from api.store_sql import SqlStore; "
                          "print(int('api.main' in sys.modules), int('dotenv' in sys.modules))"],
                         cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0 and out.stdout.split() == ["0", "0"], out.stderr[-500:]

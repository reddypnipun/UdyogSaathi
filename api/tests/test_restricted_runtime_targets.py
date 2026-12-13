"""Batch 5.3c.3a: DATABASE-FREE checks for the genuine restricted-runtime experiment. OWNER: Tarang.

No database, no Docker, no credentials, no network: every file here is a throwaway in tmp_path with dummy content,
every engine is an in-memory SQLite stand-in, and every identity is a fake. Covers: strict opt-in and configuration
validation, per-purpose URL validation (one password file per kind of connection), refusal before any write on a
target-identity mismatch, the static PgBouncer configuration, the SCRAM helper (RFC 7677 vector: stored key AND server
key), the role-switch watch, and worker safety (active workers block disposal and destructive cleanup; cleanup
proceeds only after real termination).
"""
from __future__ import annotations

import base64
import configparser
import hashlib
import hmac
import io
import json
import re
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event

from api.tests import rt_env as rt
from api.tests import rt_scram_tool as tool
from api.tests import workspace_poc as poc

INSTANCE = "0123456789abcdef"
RUN = "a1b2c3d4e5f60718"


# ================================================================ configuration
@pytest.fixture
def layout(tmp_path):
    """A complete, dummy credential directory under a fake LOCALAPPDATA (no real secret anywhere)."""
    local = tmp_path / "Local"
    d = local / rt.CREDENTIAL_DIR_NAME
    d.mkdir(parents=True)
    for name in rt.PASSFILES.values():
        (d / name).write_text("dummy, never read by the harness\n", encoding="ascii")
    (d / rt.INSTANCE_FILE).write_text(INSTANCE + "\n", encoding="ascii")
    (d / rt.RUN_FILE).write_text(RUN + "\n", encoding="ascii")
    env = {"LOCALAPPDATA": str(local), rt.ENABLE_VAR: "1", rt.DIR_VAR: str(d), rt.INSTANCE_VAR: INSTANCE,
           rt.RUN_VAR: RUN}
    return d, env


def _refused(env, *, leak: tuple = ()) -> str:
    with pytest.raises(rt.UnsafeTarget) as e:
        rt.load_config(env)
    msg = str(e.value)
    for value in leak:
        assert value not in msg
    return msg


def test_rt_unset_opt_in_means_skip_and_touches_nothing(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("the filesystem was inspected although the experiment is not enabled")
    monkeypatch.setattr(Path, "is_dir", boom)
    for env in ({}, {rt.ENABLE_VAR: ""}, {rt.ENABLE_VAR: "  "}, {"TEST_POSTGRES_URL": "postgresql://x@127.0.0.1/y",
                                                                 "TEST_PGBOUNCER_ENABLED": "1"}):
        assert rt.load_config(env) is None


@pytest.mark.parametrize("value", ["0", "true", "yes", "2", "1 1"])
def test_rt_a_malformed_opt_in_fails_instead_of_skipping(layout, value):
    _d, env = layout
    assert rt.ENABLE_VAR in _refused({**env, rt.ENABLE_VAR: value})
    assert rt.POOLED_VAR in _refused({**env, rt.POOLED_VAR: value})


def test_rt_a_valid_layout_is_accepted_and_its_repr_holds_no_path(layout):
    d, env = layout
    cfg = rt.load_config(env)
    assert cfg.instance == INSTANCE and cfg.pooled is False and cfg.credential_dir == d
    assert str(d) not in repr(cfg)
    assert rt.load_config({**env, rt.POOLED_VAR: "1"}).pooled is True


@pytest.mark.parametrize("var", rt.LIBPQ_ENV)
def test_rt_every_libpq_environment_override_is_refused(layout, var):
    _d, env = layout
    msg = _refused({**env, var: "secret-looking-value"}, leak=("secret-looking-value",))
    assert var in msg


def test_rt_the_credential_directory_must_be_exactly_the_experiments_own(layout, tmp_path):
    d, env = layout
    leak = (str(d), str(tmp_path))
    _refused({k: v for k, v in env.items() if k != rt.DIR_VAR}, leak=leak)
    _refused({**env, rt.DIR_VAR: "udyog-rt"}, leak=leak)  # relative
    other = tmp_path / "Local" / "udyog-poc"
    other.mkdir()
    _refused({**env, rt.DIR_VAR: str(other)}, leak=leak)
    _refused({**env, "LOCALAPPDATA": str(tmp_path / "Elsewhere")}, leak=leak)
    _refused({**env, "LOCALAPPDATA": ""}, leak=leak)


@pytest.mark.parametrize("missing", [*rt.PASSFILES.values(), rt.INSTANCE_FILE, rt.RUN_FILE])
def test_rt_every_credential_file_must_exist(layout, missing):
    d, env = layout
    (d / missing).unlink()
    assert missing in _refused(env, leak=(str(d),))


def test_rt_reparse_points_and_redirected_paths_are_refused(layout, monkeypatch):
    d, env = layout
    real = rt._is_reparse_point
    for target in (d, d / "runtime.pgpass", d / rt.INSTANCE_FILE):
        monkeypatch.setattr(rt, "_is_reparse_point", lambda p, t=target: Path(p) == t or real(p))
        _refused(env, leak=(str(d),))
    monkeypatch.setattr(rt, "_is_reparse_point", real)
    monkeypatch.setattr(rt.os.path, "realpath", lambda p: str(Path(p).parent / "redirected"))
    _refused(env, leak=(str(d),))


def test_rt_the_instance_id_must_be_well_formed_and_match_the_directory(layout):
    d, env = layout
    _refused({**env, rt.INSTANCE_VAR: "fedcba9876543210"})  # well formed, different
    _refused({**env, rt.INSTANCE_VAR: INSTANCE.upper()})
    _refused({**env, rt.INSTANCE_VAR: ""})
    (d / rt.INSTANCE_FILE).write_text("not-hex\n", encoding="ascii")
    _refused(env)


def test_rt_the_run_id_must_be_the_latest_invocation_recorded_by_the_wrapper(layout):
    d, env = layout
    assert rt.load_config(env).run_id == RUN
    assert rt.RUN_VAR in _refused({**env, rt.RUN_VAR: "fedcba9876543210"})  # an older or other invocation
    _refused({k: v for k, v in env.items() if k != rt.RUN_VAR})
    _refused({**env, rt.RUN_VAR: RUN.upper()})
    (d / rt.RUN_FILE).write_text(INSTANCE + "\n", encoding="ascii")
    _refused({**env, rt.RUN_VAR: INSTANCE})  # must be a fresh id, not the instance id
    (d / rt.RUN_FILE).write_text("not-hex\n", encoding="ascii")
    _refused(env)


# ================================================================ URLs: one password file per kind of connection
@pytest.fixture
def cfg(layout):
    return rt.load_config({**layout[1], rt.POOLED_VAR: "1"})


def test_rt_every_builder_produces_its_own_purposes_exact_url(cfg):
    a = rt.admin_url(cfg)
    assert (a.username, a.port, a.database, a.password) == (rt.ADMIN, 55433, "udyog_rt", None)
    assert dict(a.query) == {"passfile": cfg.passfile("admin"), "require_auth": "scram-sha-256"}
    r = rt.runtime_direct_url(cfg)
    assert (r.username, r.port, r.database) == (rt.RUNTIME, 55433, "udyog_rt")
    assert dict(r.query)["passfile"] == cfg.passfile("runtime")
    for alias in rt.POOL_ALIASES:
        p = rt.runtime_pooled_url(cfg, alias)
        assert (p.username, p.port, p.database) == (rt.RUNTIME, 56433, alias)
        assert dict(p.query)["passfile"] == cfg.passfile("runtime")
    c = rt.stats_console_url(cfg)
    assert (c.username, c.port, c.database) == (rt.STATS, 56433, "pgbouncer")
    assert dict(c.query)["passfile"] == cfg.passfile("stats")
    for db in rt.DENIED_DATABASES:
        assert rt.runtime_denied_db_url(cfg, db).database == db
    assert rt.runtime_unlisted_alias_url(cfg).database == "postgres"
    assert {rt.stats_session_url(cfg, p).port for p in (55433, 56433)} == {55433, 56433}
    # the admin password file is never offered to a runtime or pooled purpose, and vice versa
    assert all(rt.PURPOSES[p][3] != "admin" for p in rt.PURPOSES if p != "admin")
    assert rt.PURPOSES["admin"][1] == frozenset({55433})  # the admin never goes through PgBouncer


def _mutations(cfg):
    good = rt.runtime_direct_url(cfg)
    q = dict(good.query)
    return {
        "localhost": good.set(host="localhost"),
        "poc port": good.set(port=55432),
        "pooled port": good.set(port=56433),
        "poc database": good.set(database="udyog_poc"),
        "admin user": good.set(username=rt.ADMIN),
        "poc user": good.set(username="udyog_poc"),
        "password in url": good.set(password="s3cret-in-url"),
        "extra parameter": good.set(query={**q, "service": "x"}),
        "host override": good.set(query={**q, "hostaddr": "10.0.0.1"}),
        "no require_auth": good.set(query={"passfile": q["passfile"]}),
        "weaker require_auth": good.set(query={**q, "require_auth": "password"}),
        "admin passfile": good.set(query={**q, "passfile": cfg.passfile("admin")}),
        "relative passfile": good.set(query={**q, "passfile": "runtime.pgpass"}),
        "other driver": good.set(drivername="postgresql+psycopg2"),
    }


@pytest.mark.parametrize("what", [
    "localhost", "poc port", "pooled port", "poc database", "admin user", "poc user", "password in url",
    "extra parameter", "host override", "no require_auth", "weaker require_auth", "admin passfile",
    "relative passfile", "other driver"])
def test_rt_the_url_validator_refuses_each_deviation_without_echoing_values(cfg, what):
    u = _mutations(cfg)[what]
    with pytest.raises(rt.UnsafeTarget) as e:
        rt.validate_url(u, "runtime-direct", cfg)
    msg = str(e.value)
    assert "s3cret-in-url" not in msg and str(cfg.credential_dir) not in msg and "10.0.0.1" not in msg


def test_rt_a_passfile_from_another_directory_is_refused(cfg, tmp_path):
    u = rt.runtime_direct_url(cfg)
    elsewhere = str(tmp_path / "other" / "runtime.pgpass")
    with pytest.raises(rt.UnsafeTarget):
        rt.validate_url(u.set(query={**dict(u.query), "passfile": elsewhere}), "runtime-direct", cfg)


def test_rt_synthetic_probes_carry_a_generated_wrong_password_and_no_passfile(cfg):
    a, b = rt.synthetic_url(rt.RUNTIME, 55433, "udyog_rt"), rt.synthetic_url(rt.RUNTIME, 55433, "udyog_rt")
    assert a.password.startswith("synthetic-") and a.password != b.password and dict(a.query) == {
        "require_auth": "scram-sha-256"}
    assert rt.synthetic_url(rt.ADMIN, 56433, "udyog_rt").username == rt.ADMIN  # the admin-through-PgBouncer probe
    for bad in (a._replace(password=None), a.set(query={**dict(a.query), "passfile": cfg.passfile("runtime")}),
                a.set(username=rt.STATS), a.set(database="postgres")):
        with pytest.raises(rt.UnsafeTarget):
            rt.validate_url(bad, "synthetic")


def test_rt_pooled_aliases_are_a_fixed_allowlist(cfg):
    for alias in ("postgres", "udyog_poc", "udyog_rt_hazard", "pgbouncer"):
        with pytest.raises(rt.UnsafeTarget):
            rt.runtime_pooled_url(cfg, alias)


def test_rt_constants_are_disjoint_from_the_existing_poc_environment(cfg):
    assert {rt.DIRECT_PORT, rt.POOLED_PORT}.isdisjoint({poc.ALLOWED_PORT, poc.POOLED_PORT})
    assert rt.DATABASE != poc.ALLOWED_DATABASE and not set(rt.POOL_ALIASES) & set(poc.POOLED_ALIASES)
    assert poc.ALLOWED_BOOTSTRAP_USER not in {rt.ADMIN, rt.RUNTIME, rt.STATS}
    assert rt.CREDENTIAL_DIR_NAME != "udyog-poc" and rt.ENABLE_VAR != poc.ENV_VAR != rt.POOLED_VAR
    with pytest.raises(poc.UnsafeTarget):  # the PoC validator refuses every experiment URL...
        poc.validate_poc_url(rt.admin_url(cfg).set(query={}))
    poc_like = rt.admin_url(cfg).set(port=poc.ALLOWED_PORT, database=poc.ALLOWED_DATABASE,
                                     username=poc.ALLOWED_BOOTSTRAP_USER)
    with pytest.raises(rt.UnsafeTarget):  # ...and this validator refuses every PoC-shaped one
        rt.validate_url(poc_like, "admin", cfg)


# ================================================================ target identity: refusal before any write
GOOD_STARTED = "2026-12-13 10:00:00+00"


def ident(user, **kw):
    base = dict(database="udyog_rt", session_user=user, current_user=user, server_port=5432, started=GOOD_STARTED,
                marker=rt.expected_marker(INSTANCE))
    base.update(kw)
    return rt.Identity(**base)


EXPECTED = {"admin": rt.ADMIN, "direct": rt.RUNTIME, "four": rt.RUNTIME, "single": rt.RUNTIME}


def good_identities():
    return {"admin": ident(rt.ADMIN), "direct": ident(rt.RUNTIME), "four": ident(rt.RUNTIME),
            "single": ident(rt.RUNTIME)}


def test_rt_matching_identities_pass():
    assert rt.identity_problems(INSTANCE, good_identities(), EXPECTED) == []
    assert rt.expected_marker(INSTANCE) == "udyogsaathi-rt batch-5.3c.3a instance=" + INSTANCE


@pytest.mark.parametrize("target, change, phrase", [
    ("admin", {"marker": None}, "marker is absent"),
    ("four", {"marker": None}, "marker is absent"),
    ("direct", {"marker": rt.MARKER_PREFIX + "fedcba9876543210"}, "not this instance's"),
    ("single", {"marker": "udyogsaathi-poc"}, "not this instance's"),
    ("four", {"database": "udyog_poc"}, "not the experiment database"),
    ("direct", {"server_port": 5433}, "unexpected server port"),
    ("four", {"started": "2026-12-13 11:00:00+00"}, "postmaster start time differs"),
    ("direct", {"current_user": "udyog_rt_admin"}, "role switch"),
    ("four", {"session_user": rt.ADMIN, "current_user": rt.ADMIN}, "not the expected login role"),
    ("admin", {"session_user": rt.RUNTIME, "current_user": rt.RUNTIME}, "not the expected login role"),
])
def test_rt_every_identity_mismatch_is_refused_without_values(target, change, phrase):
    got = good_identities()
    got[target] = ident(got[target].session_user, **change)
    problems = rt.identity_problems(INSTANCE, got, EXPECTED)
    assert any(phrase in p and p.startswith(target) for p in problems), problems
    with pytest.raises(rt.UnsafeTarget) as e:
        rt.verify_targets(INSTANCE, {k: (lambda v=v: v) for k, v in got.items()}, EXPECTED)
    assert "No experimental write was made" in str(e.value)
    assert INSTANCE not in str(e.value) and "udyog_poc" not in str(e.value) and "11:00" not in str(e.value)


def test_rt_an_unreadable_target_is_refused_without_the_driver_message():
    def broken():
        raise RuntimeError("connection to server at 127.0.0.1 port 55433 password=hunter2 failed")
    with pytest.raises(rt.UnsafeTarget) as e:
        rt.verify_targets(INSTANCE, {"admin": lambda: ident(rt.ADMIN), "direct": broken}, EXPECTED)
    assert "hunter2" not in str(e.value) and "55433" not in str(e.value) and "RuntimeError" in str(e.value)


def test_rt_an_unverified_target_is_itself_a_problem():
    got = good_identities()
    del got["single"]
    assert any("not verified" in p for p in rt.identity_problems(INSTANCE, got, EXPECTED))


class FakeTracker:
    def __init__(self, log, engine):
        self.log, self.engine, self.schemas, self.controls, self.roles = log, engine, set(), set(), set()
        log.append("tracker")

    def drop_all(self):
        self.log.append("drop_all")
        return []


def _harness(log, identities):
    """Real SQLite engines as stand-ins (event listeners need a real Engine; they never connect here)."""
    made = {}

    def factory(purpose, url, cfg_, **kw):
        e = create_engine("sqlite://")
        name = "admin" if purpose == "admin" else f"{url.port}/{url.database}#{len(made)}"
        made[name] = e
        log.append(f"engine:{purpose}:{url.port}:{url.database}")
        event.listen(e, "engine_disposed", lambda _e, n=name: log.append(f"disposed:{n}"))
        return e

    def reader(engine):
        name = next(n for n, e in made.items() if e is engine)
        log.append(f"identity:{name}")
        if name == "admin":
            return identities["admin"]
        port_db = name.split("#")[0]
        return identities[{"55433/udyog_rt": "direct", "56433/udyog_rt": "four",
                           "56433/udyog_rt_single": "single"}[port_db]]
    return factory, reader, made


@pytest.mark.parametrize("pooled", [False, True])
def test_rt_a_marker_mismatch_refuses_before_the_tracker_or_any_write_exists(layout, pooled):
    env = {**layout[1], **({rt.POOLED_VAR: "1"} if pooled else {})}
    cfg_ = rt.load_config(env)
    log: list = []
    bad = good_identities()
    bad["direct"] = ident(rt.RUNTIME, marker=None)
    factory, reader, made = _harness(log, bad)
    with pytest.raises(rt.UnsafeTarget):
        with rt.open_environment(cfg_, engine_factory=factory, identity_reader=reader,
                                 tracker_factory=lambda e: FakeTracker(log, e), quiesce_s=0.5):
            raise AssertionError("the environment must not be yielded")
    assert "tracker" not in log and "drop_all" not in log  # nothing could write
    assert log.index("identity:admin") < min(i for i, x in enumerate(log) if x.startswith("identity:") and
                                             x != "identity:admin")  # the admin target is read first
    assert sum(x.startswith("disposed:") for x in log) == len(made)  # every engine disposed
    pooled_engines = [x for x in log if x.startswith("engine:runtime-pooled")]
    assert bool(pooled_engines) is pooled  # pooled targets exist (and are checked) only when enabled
    report = json.loads((layout[0] / rt.CLEANUP_REPORT_FILE).read_text(encoding="utf-8"))
    assert report["status"] == "clean" and report["instance"] == INSTANCE and report["run_id"] == RUN


def test_rt_verified_targets_yield_the_environment_and_the_tracker_comes_after_verification(layout):
    cfg_ = rt.load_config({**layout[1], rt.POOLED_VAR: "1"})
    log: list = []
    factory, reader, _made = _harness(log, good_identities())
    with rt.open_environment(cfg_, engine_factory=factory, identity_reader=reader,
                             tracker_factory=lambda e: FakeTracker(log, e), quiesce_s=0.5) as env:
        assert set(env.runtimes) == set(rt.POSITIVE_RUNTIMES) and set(env.identities) == set(EXPECTED)
        last_identity = max(i for i, x in enumerate(log) if x.startswith("identity:"))
        assert log.index("tracker") > last_identity
        assert all(rt.simulation_listeners(e) == [] for e in env.runtimes.values())
    assert env.report.status == "clean" and log[-1] == "disposed:admin" and "drop_all" in log
    assert log.index("drop_all") > max(i for i, x in enumerate(log) if x.startswith("disposed:") and
                                       x != "disposed:admin")  # runtime engines disposed before the drops


# ---------------------------------------------------------------- cleanup-report freshness
def _clean_run(cfg_, log):
    factory, reader, _made = _harness(log, good_identities())
    with rt.open_environment(cfg_, engine_factory=factory, identity_reader=reader,
                             tracker_factory=lambda e: FakeTracker(log, e), quiesce_s=0.5) as env:
        pass
    return env


def test_rt_an_unarchived_earlier_report_refuses_the_run_before_any_engine_and_is_left_untouched(layout):
    d, env = layout
    cfg_ = rt.load_config(env)
    _clean_run(cfg_, [])
    old = (d / rt.CLEANUP_REPORT_FILE).read_bytes()
    (d / rt.RUN_FILE).write_text("fedcba9876543210\n", encoding="ascii")  # the wrapper started a newer invocation
    newer = rt.load_config({**env, rt.RUN_VAR: "fedcba9876543210"})
    log: list = []
    with pytest.raises(rt.UnsafeTarget, match="earlier invocation"):
        _clean_run(newer, log)
    assert log == [] and (d / rt.CLEANUP_REPORT_FILE).read_bytes() == old  # no engine; the old report untouched


def test_rt_a_report_is_written_atomically_only_while_its_run_is_the_latest(layout):
    d, env = layout
    cfg_ = rt.load_config(env)
    report = rt.cleanup_environment({}, None, None, quiesce_s=0.1, instance=INSTANCE, run_id=RUN)
    assert report.run_id == RUN and rt.write_cleanup_report(cfg_, report) is True
    assert json.loads((d / rt.CLEANUP_REPORT_FILE).read_text(encoding="utf-8"))["run_id"] == RUN
    assert not (d / (rt.CLEANUP_REPORT_FILE + ".tmp")).exists()
    (d / rt.CLEANUP_REPORT_FILE).unlink()
    (d / rt.RUN_FILE).write_text("fedcba9876543210\n", encoding="ascii")  # superseded by a newer invocation
    assert rt.write_cleanup_report(cfg_, report) is False and not (d / rt.CLEANUP_REPORT_FILE).exists()
    (d / rt.RUN_FILE).write_text(RUN + "\n", encoding="ascii")
    mismatched = rt.cleanup_environment({}, None, None, quiesce_s=0.1, instance=INSTANCE, run_id="")
    assert rt.write_cleanup_report(cfg_, mismatched) is False and not (d / rt.CLEANUP_REPORT_FILE).exists()


# ================================================================ static PgBouncer configuration
INI_TEXT = rt.INI_PATH.read_text(encoding="utf-8")
EXPECTED_PGBOUNCER = {
    "listen_addr": "0.0.0.0", "listen_port": "6432", "unix_socket_dir": "", "auth_type": "scram-sha-256",
    "auth_file": "/etc/pgbouncer/userlist.txt", "admin_users": "", "stats_users": "udyog_rt_stats",
    "pool_mode": "transaction", "default_pool_size": "4", "min_pool_size": "0", "reserve_pool_size": "0",
    "max_client_conn": "100", "max_prepared_statements": "0", "server_reset_query": "",
    "server_reset_query_always": "0", "track_extra_parameters": "IntervalStyle",
    "ignore_startup_parameters": "extra_float_digits", "query_wait_timeout": "30", "client_tls_sslmode": "disable",
    "server_tls_sslmode": "disable", "log_connections": "1", "log_disconnections": "1"}


def _ini():
    p = configparser.ConfigParser(interpolation=None, delimiters=("=",))
    p.optionxform = str
    p.read_string(INI_TEXT)
    return p


def test_rt_ini_has_exactly_the_two_transaction_pooled_aliases():
    p = _ini()
    assert p.sections() == ["databases", "pgbouncer"]
    dbs = {k: dict(kv.split("=", 1) for kv in v.split()) for k, v in p["databases"].items()}
    assert set(dbs) == set(rt.POOL_ALIASES)
    for alias, size in rt.POOL_ALIASES.items():
        assert dbs[alias] == {"host": "udyogsaathi-pg-rt", "port": "5432", "dbname": "udyog_rt",
                              "pool_size": str(size), "reserve_pool_size": "0", "pool_mode": "transaction"}


def test_rt_ini_settings_are_exact():
    assert dict(_ini()["pgbouncer"]) == EXPECTED_PGBOUNCER


def test_rt_ini_has_no_forced_user_no_admin_and_no_secret():
    lines = [ln for ln in INI_TEXT.splitlines() if ln.strip() and not ln.lstrip().startswith(";")]
    body = "\n".join(lines)
    for forbidden in (r"\buser\s*=", r"\bpassword\s*=", r"\bauth_user\b", r"\bauth_query\b", r"\bauth_dbname\b",
                      r"^\s*\*\s*=", r"\btrust\b", r"\bplain\b", r"\bmd5\b", r"\bany\b", r"udyog_rt_admin",
                      r"udyog_poc", r"55432|56432"):
        assert not re.search(forbidden, body, re.I | re.M), forbidden
    # the only 64-hex string allowed is the accepted (public) PgBouncer image digest
    assert "SCRAM-SHA-256$" not in INI_TEXT
    assert re.findall(r"[0-9a-f]{64}", INI_TEXT) == [poc.PGBOUNCER_IMAGE_DIGEST.split(":", 1)[1]]


# ================================================================ SCRAM helper
# RFC 7677 section 3: user "user", password "pencil"
RFC = dict(password=b"pencil", salt=base64.b64decode("W22ZaJ0SNY7soEsUEjb6gQ=="), iterations=4096,
           client_first_bare="n=user,r=rOprNGfwEbeRWgbNEkqO",
           server_first="r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0,s=W22ZaJ0SNY7soEsUEjb6gQ==,i=4096",
           client_final_wo_proof="c=biws,r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0",
           proof="dHzbZapWIk4jUhN+Ute9ytag9zjfMHgsqmmiz7AndVQ=",
           server_signature="6rriTRBi23WpRR/wtup+mMhUZUn/dB5nLTJRsjl95G4=")


def _auth_message() -> bytes:
    return ",".join((RFC["client_first_bare"], RFC["server_first"], RFC["client_final_wo_proof"])).encode()


def test_rt_scram_keys_reproduce_the_rfc7677_client_proof_and_server_signature():
    client_key, stored_key, server_key = tool.scram_keys(RFC["password"], RFC["salt"], RFC["iterations"])
    am = _auth_message()
    client_signature = hmac.new(stored_key, am, hashlib.sha256).digest()  # uses the STORED key
    proof = bytes(a ^ b for a, b in zip(client_key, client_signature))
    assert base64.b64encode(proof).decode() == RFC["proof"]
    server_signature = hmac.new(server_key, am, hashlib.sha256).digest()  # uses the SERVER key
    assert base64.b64encode(server_signature).decode() == RFC["server_signature"]
    # the server side: recover ClientKey from the RFC proof and check it against the stored key alone
    recovered = bytes(a ^ b for a, b in zip(base64.b64decode(RFC["proof"]), client_signature))
    assert hashlib.sha256(recovered).digest() == stored_key


def test_rt_the_verifier_encodes_those_keys_in_postgresqls_format():
    v = tool.verifier(RFC["password"], salt=RFC["salt"])
    assert tool.VERIFIER_RE.fullmatch(v)
    head, keys = v.split("$", 1)[1].split("$")
    iterations, salt = head.split(":")
    stored_b64, server_b64 = keys.split(":")
    _ck, stored_key, server_key = tool.scram_keys(RFC["password"], RFC["salt"], 4096)
    assert (int(iterations), base64.b64decode(salt)) == (4096, RFC["salt"])
    assert (base64.b64decode(stored_b64), base64.b64decode(server_b64)) == (stored_key, server_key)
    am = _auth_message()
    assert base64.b64encode(hmac.new(base64.b64decode(server_b64), am, hashlib.sha256).digest()).decode() == \
        RFC["server_signature"]
    assert tool.verifier(b"pencil") != tool.verifier(b"pencil")  # a fresh random salt each time


DUMMY = "ab" * 32  # a well-formed DUMMY password (64 hex): never a real credential


class Pipe(io.StringIO):
    def isatty(self):
        return False


class Tty(io.StringIO):
    def isatty(self):
        return True


def _write(tmp_path, content: bytes, name="dummy.pw") -> str:
    p = tmp_path / name
    p.write_bytes(content)
    return str(p)


def test_rt_the_tool_writes_one_quiet_alter_role_script_only_to_a_pipe(tmp_path):
    out, err = Pipe(), io.StringIO()
    assert tool.main([_write(tmp_path, DUMMY.encode() + b"\n"), "udyog_rt_runtime"], out, err) == 0
    s = out.getvalue()
    assert err.getvalue() == "" and DUMMY not in s
    lines = s.splitlines()
    alter = [ln for ln in lines if ln.startswith("ALTER ROLE")]
    assert len(alter) == 1 and re.fullmatch(r"ALTER ROLE udyog_rt_runtime PASSWORD '(.+)';", alter[0])
    assert tool.VERIFIER_RE.fullmatch(re.fullmatch(r"ALTER ROLE \S+ PASSWORD '(.+)';", alter[0]).group(1))
    before = lines[:lines.index(alter[0])]
    for needed in ("\\set ON_ERROR_STOP on", "\\set QUIET on", "\\set ECHO none", "\\set VERBOSITY terse",
                   "\\set SHOW_CONTEXT never", "SET log_statement = 'none';", "SET log_min_error_statement = panic;",
                   "SET log_min_duration_statement = -1;"):
        assert needed in before, needed


def test_rt_the_tool_refuses_a_terminal_and_prints_nothing_there(tmp_path):
    out, err = Tty(), io.StringIO()
    assert tool.main([_write(tmp_path, DUMMY.encode()), "udyog_rt_runtime"], out, err) == 2
    assert out.getvalue() == "" and "terminal" in err.getvalue() and DUMMY not in err.getvalue()


def test_rt_the_allowlist_is_exactly_the_three_non_administrator_roles():
    assert tool.ALLOWED_ROLES == ("udyog_rt_runtime", "udyog_rt_stats", "udyog_legacy_app")
    assert not [r for r in tool.ALLOWED_ROLES if "admin" in r]


def test_rt_the_tool_writes_the_legacy_application_roles_script(tmp_path):
    out, err = Pipe(), io.StringIO()
    assert tool.main([_write(tmp_path, DUMMY.encode() + b"\n"), "udyog_legacy_app"], out, err) == 0
    alter = [ln for ln in out.getvalue().splitlines() if ln.startswith("ALTER ROLE")]
    assert err.getvalue() == "" and DUMMY not in out.getvalue() and len(alter) == 1
    m = re.fullmatch(r"ALTER ROLE udyog_legacy_app PASSWORD '(.+)';", alter[0])
    assert m and tool.VERIFIER_RE.fullmatch(m.group(1))


@pytest.mark.parametrize("args_kind", ["admin role", "legacy admin role", "unknown role", "no args", "extra arg"])
def test_rt_the_tool_refuses_roles_outside_the_allowlist_and_bad_usage(tmp_path, args_kind):
    f = _write(tmp_path, DUMMY.encode())
    args = {"admin role": [f, "udyog_rt_admin"], "legacy admin role": [f, "udyog_legacy_admin"],
            "unknown role": [f, "postgres"], "no args": [], "extra arg": [f, "udyog_rt_runtime", "x"]}[args_kind]
    out, err = Pipe(), io.StringIO()
    assert tool.main(args, out, err) == 2
    assert out.getvalue() == "" and DUMMY not in err.getvalue()


@pytest.mark.parametrize("content", [b"", b"abc", (DUMMY.upper()).encode(), (DUMMY + "\nsecond").encode(),
                                     (DUMMY + "0").encode(), b"z" * 64, b"\xff" * 64, (DUMMY + "\r\n\r\n").encode()])
def test_rt_the_tool_refuses_malformed_password_files_without_echoing_them(tmp_path, content):
    f = _write(tmp_path, content)
    out, err = Pipe(), io.StringIO()
    assert tool.main([f, "udyog_rt_runtime"], out, err) == 2
    e = err.getvalue()
    assert out.getvalue() == "" and f not in e and str(tmp_path) not in e
    if content.strip():
        assert content.decode("latin-1").strip()[:8] not in e


def test_rt_the_tool_refuses_missing_and_relative_paths(tmp_path):
    for path in (str(tmp_path / "absent.pw"), "relative.pw", str(tmp_path)):
        out, err = Pipe(), io.StringIO()
        assert tool.main([path, "udyog_rt_runtime"], out, err) == 2 and out.getvalue() == ""


def test_rt_an_unexpected_failure_prints_no_traceback_or_secret(tmp_path, monkeypatch):
    def leaky(_pw, **_kw):
        raise ValueError("SCRAM-SHA-256$4096:leaked " + DUMMY)
    monkeypatch.setattr(tool, "verifier", leaky)
    out, err = Pipe(), io.StringIO()
    assert tool.main([_write(tmp_path, DUMMY.encode()), "udyog_rt_runtime"], out, err) == 2
    assert out.getvalue() == "" and err.getvalue().strip() == "refused: unexpected failure"


def test_rt_the_tool_runs_isolated_as_the_runbook_invokes_it(tmp_path):
    f = _write(tmp_path, DUMMY.encode() + b"\r\n")
    p = subprocess.run([sys.executable, "-I", str(Path(tool.__file__)), f, "udyog_rt_stats"], capture_output=True,
                       text=True, timeout=60)
    assert p.returncode == 0 and p.stderr == "" and DUMMY not in p.stdout
    assert p.stdout.count("ALTER ROLE udyog_rt_stats PASSWORD 'SCRAM-SHA-256$4096:") == 1
    bad = subprocess.run([sys.executable, "-I", str(Path(tool.__file__)), f, "udyog_rt_admin"], capture_output=True,
                         text=True, timeout=60)
    assert bad.returncode == 2 and bad.stdout == "" and "Traceback" not in bad.stderr
    legacy = subprocess.run([sys.executable, "-I", str(Path(tool.__file__)), f, "udyog_legacy_app"],
                            capture_output=True, text=True, timeout=60)
    assert legacy.returncode == 0 and legacy.stderr == "" and DUMMY not in legacy.stdout
    assert legacy.stdout.count("ALTER ROLE udyog_legacy_app PASSWORD 'SCRAM-SHA-256$4096:") == 1


# ================================================================ role-switch watch and login classification
@pytest.mark.parametrize("sql, hit", [
    ("SET ROLE udyog_rt_admin", True), ("set local role x", True), ("SET SESSION ROLE x", True),
    ("RESET ROLE", True), ("SET SESSION AUTHORIZATION udyog_rt_admin", True), ("RESET SESSION AUTHORIZATION", True),
    ("SELECT set_config('role', 'x', true)", True), ("BEGIN; SET LOCAL ROLE x; COMMIT", True),
    ("SET LOCAL statement_timeout = '5s'", False), ("SELECT 'SET ROLE x'", False), ("-- SET ROLE x\nSELECT 1", False),
    ("SELECT rolname FROM pg_roles", False), ("SELECT set_config('application_name', 'x', true)", False)])
def test_rt_role_switches_are_recognised(sql, hit):
    assert rt.is_role_switch(sql) is hit


def test_rt_the_53a_role_simulation_listener_is_detected_on_an_engine():
    from api.tests.test_workspace_storage_pg import simulate_role
    e = create_engine("sqlite://")
    assert rt.simulation_listeners(e) == []
    simulate_role(e, "poc_rt_" + "0" * 16)
    assert rt.simulation_listeners(e) == ["_set_local_role"]


@pytest.mark.parametrize("message, category", [
    ('connection failed: FATAL:  permission denied for database "postgres"\nDETAIL:  User does not have CONNECT '
     'privilege.', "connect-denied"),
    ('FATAL:  role "udyog_rt_stats" is not permitted to log in', "nologin"),
    ('FATAL:  password authentication failed for user "udyog_rt_runtime"', "password-failed"),
    ("FATAL:  SASL authentication failed", "password-failed"),
    ("ERROR:  server login has been failing, cached error: x", "pooler-server-login-failing"),
    ('FATAL:  no such database: postgres', "no-such-database"),
    ("fe_sendauth: no password supplied", "no-password"),
    ('auth method "trust" requirement failed: authentication method requirement "scram-sha-256" failed',
     "auth-not-scram"),
    ("something else entirely", "other")])
def test_rt_login_failures_are_classified_into_fixed_categories(message, category):
    assert rt.classify_login_error(message) == category


# ================================================================ worker safety
@pytest.fixture
def blocked_worker():
    started, release = threading.Event(), threading.Event()
    t = poc.start_worker(lambda: (started.set(), release.wait(30)), name="rt53c3a-blocked-probe")
    assert started.wait(10)
    yield t, release
    release.set()
    t.join(10)
    assert not t.is_alive()


def _disposal_log(engine, log, name):
    event.listen(engine, "engine_disposed", lambda _e: log.append(f"disposed:{name}"))
    return engine


def test_rt_an_active_worker_blocks_engine_disposal_until_it_really_ends(blocked_worker):
    t, release = blocked_worker
    log: list = []
    e = _disposal_log(create_engine("sqlite://"), log, "four")
    rt.guard_disposal({"four": e}, quiesce_s=0.2)
    rt.guard_disposal({"four": e}, quiesce_s=0.2)  # idempotent
    before = len(rt.DISPOSAL_REFUSED)
    with pytest.warns(RuntimeWarning, match="rt53c3a-blocked-probe"):
        assert e.dispose() is None
    assert log == [] and rt.DISPOSAL_REFUSED[before:] == [("four", ["rt53c3a-blocked-probe"])]
    t.join(0.2)
    assert t.is_alive()  # a timed-out join is not termination
    release.set()
    t.join(10)
    e.dispose()
    assert log == ["disposed:four"]


def test_rt_an_active_worker_defers_all_cleanup_and_cleanup_runs_after_real_termination(blocked_worker):
    t, release = blocked_worker
    log: list = []
    engines = {n: _disposal_log(create_engine("sqlite://"), log, n) for n in ("direct", "four")}
    admin = _disposal_log(create_engine("sqlite://"), log, "admin")
    rt.guard_disposal(engines, quiesce_s=0.2)
    tracker = FakeTracker(log, admin)
    tracker.schemas.add("ws_" + "1" * 16)
    report = rt.cleanup_environment(engines, admin, tracker, quiesce_s=0.2, instance=INSTANCE)
    assert report.status == "deferred" and report.live_workers == ["rt53c3a-blocked-probe"]
    assert report.disposed == [] and report.not_disposed == ["admin", "direct", "four"] and report.tracked_left == 1
    assert log == ["tracker"]  # nothing disposed, nothing dropped
    release.set()
    t.join(10)
    report = rt.cleanup_environment(engines, admin, tracker, quiesce_s=0.2, instance=INSTANCE)
    assert report.status == "clean" and report.live_workers == []
    assert log == ["tracker", "disposed:direct", "disposed:four", "drop_all", "disposed:admin"]


def test_rt_reused_raw_threads_are_registered_and_their_joins_are_bounded(monkeypatch):
    ns = rt.registered_threading_namespace()
    assert ns.Event is threading.Event and ns.Thread is rt.RegisteredThread
    monkeypatch.setattr(rt.RegisteredThread, "DEFAULT_JOIN_S", 0.2)
    release, done = threading.Event(), []
    t = ns.Thread(target=lambda: (release.wait(30), done.append(1)))
    assert t.daemon is True and t not in poc.live_workers()
    before = len(rt.JOIN_TIMEOUTS)
    t.start()
    try:
        assert t in poc.live_workers()
        with pytest.raises(rt.WorkerJoinTimeout):  # the reused test's unbounded join: bounded, and it FAILS the test
            t.join()
        t.join(0.05)  # an explicit timeout keeps the caller's semantics (no raise) but is still recorded
        assert t.is_alive() and t in poc.live_workers()  # timed out: NOT termination, still registered
        assert rt.JOIN_TIMEOUTS[before:] == [t.name, t.name]
        report = rt.cleanup_environment({}, None, None, quiesce_s=0.1, join_timeouts_from=before)
        assert report.status == "deferred" and report.join_timeouts == [t.name, t.name]
    finally:
        release.set()
        threading.Thread.join(t, 10)  # the real, uncapped join for this test's own cleanup
    assert not t.is_alive() and t not in poc.live_workers() and done == [1]
    assert issubclass(rt.WorkerJoinTimeout, AssertionError)


def test_rt_a_reused_test_that_swallows_its_own_join_timeout_still_cannot_end_clean(monkeypatch):
    """Even if a reused test caught the failure and asserted nothing, the final gate refuses independently."""
    monkeypatch.setattr(rt.RegisteredThread, "DEFAULT_JOIN_S", 0.1)
    release = threading.Event()
    t = rt.registered_threading_namespace().Thread(target=lambda: release.wait(30))
    t.start()
    try:
        try:
            t.join()
        except AssertionError:
            pass  # a careless test
        assert rt.cleanup_environment({}, None, None, quiesce_s=0.1).status == "deferred"
    finally:
        release.set()
        threading.Thread.join(t, 10)
    assert rt.cleanup_environment({}, None, None, quiesce_s=0.1).status == "clean"


def test_rt_a_registered_thread_that_fails_to_start_is_not_left_registered(monkeypatch):
    t = rt.RegisteredThread(target=lambda: None)
    monkeypatch.setattr(threading.Thread, "start", lambda self: (_ for _ in ()).throw(RuntimeError("no thread")))
    with pytest.raises(RuntimeError):
        t.start()
    assert t not in poc._WORKERS


def test_rt_a_bounded_race_straggler_stays_registered_and_blocks_tracked_drops():
    release = threading.Event()
    with pytest.raises(AssertionError, match="did not finish"):
        poc.bounded_race(1, lambda _i: release.wait(30), timeout=0.2)
    stragglers = [t for t in poc.live_workers() if t.name.startswith("poc-race-")]
    try:
        assert stragglers  # bounded_race registers through start_worker: the shared registry sees it
        statements: list = []
        e = create_engine("sqlite://")
        event.listen(e, "before_cursor_execute", lambda *a: statements.append(1))
        tracker = poc.PooledTracker(e, quiesce_timeout=0.1)
        tracker.schemas.add("ws_" + "2" * 16)
        out = tracker.drop_all()
        assert len(out) == 1 and out[0].startswith("cleanup deferred") and statements == []
        assert rt.cleanup_environment({}, None, tracker, quiesce_s=0.1).status == "deferred"
    finally:
        release.set()
        for t in stragglers:
            t.join(10)
    assert not [t for t in stragglers if t.is_alive()]

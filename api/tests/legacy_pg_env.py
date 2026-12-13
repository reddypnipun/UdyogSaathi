"""Batch 5.3c.3b: test-only harness for LEGACY (single-database) SqlStore compatibility on real PostgreSQL. OWNER: Tarang.

NOT PRODUCTION CODE. One disposable PostgreSQL 16.16 container (udyogsaathi-pg-legacy, 127.0.0.1:55434, bootstrap database
udyog_legacy) where every database-dependent test gets its OWN generated database (lg_ + 16 hex), owned by the application
role udyog_legacy_app, and the PRODUCTION legacy constructor SqlStore(url) runs on it unchanged. The PoC (55432/56432) and
the removed 5.3c.3a environment are never named or reachable from here.

Opt-in and configuration (validated BEFORE any engine exists; never DATABASE_URL, .env or a URL from the environment):
  TEST_LEGACY_PG_ENABLED=1          unset/empty = the suite skips; any other value = refused (fails, never skips)
  TEST_LEGACY_PG_CREDENTIAL_DIR     exactly %LOCALAPPDATA%\\udyog-legacy: a plain directory (no link, junction or other
                                    reparse point, itself or its files), real path equal to its path
  TEST_LEGACY_PG_INSTANCE           16 hex = the directory's instance.id = the cluster marker on udyog_legacy
  TEST_LEGACY_PG_RUN_ID             16 hex = the directory's current-run.id (written by the wrapper before each run)
  Refused when set: every libpq override (rt_env.LIBPQ_ENV), DATABASE_URL, STORAGE_MODE.

Credentials: two libpq password files, selected PER URL with the `passfile` parameter (the production legacy engine,
api.store_sql._make_engine, passes URL query parameters to psycopg unchanged), always with require_auth=scram-sha-256:
  admin.pgpass  127.0.0.1:55434:udyog_legacy:udyog_legacy_admin   the harness's administrative engine only
  app.pgpass    127.0.0.1:55434:*:udyog_legacy_app                legacy stores (the database field must be a wildcard:
                                                                  the names are generated); every app URL is validated
                                                                  here, and identity + markers are verified on the server
The harness never reads a password file and no URL carries a password.

Engines, as they really are:
  * administrative: sqlalchemy.create_engine(NullPool, AUTOCOMMIT) on udyog_legacy (CREATE/DROP DATABASE cannot run in a
    transaction). Harness only.
  * legacy: api.store_sql._make_engine(url: str | URL) -> create_engine(u, pool_pre_ping=True,
    connect_args={"prepare_threshold": None}): a default QueuePool. It has NO NullPool option, so identity verification
    uses a short-lived _make_engine engine that makes one connection and is DISPOSED before SqlStore(url) is constructed;
    the store's own engine is then verified too (a read, after its constructor).

Database lifecycle (LegacyDatabases): a name is RESERVED (recorded) before CREATE DATABASE; a successful CREATE is recorded
at once (created); then the marker (COMMENT, set exactly once, never rewritten) -> marked; then REVOKE ALL FROM PUBLIC;
then verified (owner, marker, no PUBLIC entry). A failed or ambiguous CREATE is probed: absent -> nothing to clean;
present without a marker, or not probeable -> DEFERRED and preserved. A drop happens only after: registered workers have
really ended (bounded), every store/engine registered for that database is closed, the bootstrap identity is re-verified,
the name is tracked and well-formed, the owner and marker match exactly, and no session remains (bounded wait). Then
DROP DATABASE "<exact name>" (never WITH (FORCE), never a pattern, never a terminated backend). Anything else: DEFERRED.
"""
from __future__ import annotations

import os
import re
import secrets
import stat
import subprocess
import sys
import threading
import time
import types
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Collection, Iterator, Mapping, Optional

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.pool import NullPool

import api.store_sql as sq
from api.tests import rt_env as rt
from api.tests import workspace_poc as poc

# ---------------------------------------------------------------- constants (never the PoC's or 5.3c.3a's)
HOST = "127.0.0.1"
PORT = 55434
SERVER_PORT = 5432
BOOTSTRAP_DB = "udyog_legacy"
ADMIN = "udyog_legacy_admin"
APP = "udyog_legacy_app"
DENIED_DB = "postgres"  # CONNECT revoked from PUBLIC at provisioning: the L10 failure target
EXPERIMENT = "batch-5.3c.3b"
CLUSTER_MARKER_PREFIX = "udyogsaathi-legacy " + EXPERIMENT + " instance="
DB_RE = re.compile(r"lg_[0-9a-f]{16}")
HEX16 = re.compile(r"[0-9a-f]{16}")
CREDENTIAL_DIR_NAME = "udyog-legacy"
PASSFILES = {"admin": "admin.pgpass", "app": "app.pgpass"}
INSTANCE_FILE = "instance.id"
RUN_FILE = rt.RUN_FILE  # "current-run.id": same freshness mechanism as 5.3c.3a
CLEANUP_REPORT_FILE = rt.CLEANUP_REPORT_FILE
REQUIRE_AUTH = "scram-sha-256"
CONNECT_TIMEOUT_S = 10
QUIESCE_S = 60.0
SESSION_WAIT_S = 10.0

ENABLE_VAR = "TEST_LEGACY_PG_ENABLED"
DIR_VAR = "TEST_LEGACY_PG_CREDENTIAL_DIR"
INSTANCE_VAR = "TEST_LEGACY_PG_INSTANCE"
RUN_VAR = "TEST_LEGACY_PG_RUN_ID"
FORBIDDEN_ENV = (*rt.LIBPQ_ENV, "DATABASE_URL", "STORAGE_MODE")
# api/tests/conftest.py:9 sets DATABASE_URL = "" for EVERY test (isolation from a developer's database) after the
# wrapper's `env -u` and before this module's fixtures run. Exactly "" configures no database (api.deps strips it and
# uses memory), so it alone is tolerated; whitespace or any other value is still refused, as is any other forbidden
# variable even when empty (an empty libpq variable still changes libpq).
CONFTEST_EMPTY = {"DATABASE_URL": ""}


def forbidden_env_present(env: Mapping[str, str], *, held_database_urls: Collection[str] = ()) -> list[str]:
    """The ONE rule for configuration and every per-test check: names of forbidden variables present (never values).
    held_database_urls: exact validated application URLs of HELD databases (L10 singleton never restored because a
    worker was alive) - DATABASE_URL equal to one of them is reported by the hold, not here. Only the post-test check
    passes them; nothing else is ever accepted."""
    present = []
    for name in FORBIDDEN_ENV:
        value = env.get(name)
        if value is None or CONFTEST_EMPTY.get(name) == value:
            continue
        if name == "DATABASE_URL" and value in held_database_urls:
            continue
        present.append(name)
    return sorted(present)


class UnsafeTarget(poc.UnsafeTarget):
    """Refused before connecting, before a write, or before a destructive step. Messages never carry a value or path."""


def cluster_marker(instance: str) -> str:
    if not isinstance(instance, str) or not HEX16.fullmatch(instance):
        raise UnsafeTarget("refused: the instance id is not 16 lowercase hex characters")
    return CLUSTER_MARKER_PREFIX + instance


def database_marker(instance: str, name: str) -> str:
    return f"{cluster_marker(instance)} db={checked_name(name)}"


def checked_name(name: object) -> str:
    if not isinstance(name, str) or not DB_RE.fullmatch(name):
        raise UnsafeTarget("refused: not a generated legacy database name")
    return name


def new_database_name() -> str:
    return "lg_" + secrets.token_hex(8)


def quoted(name: str) -> str:
    return '"' + checked_name(name) + '"'  # the regex admits no quote, space or other special character


# ---------------------------------------------------------------- configuration
@dataclass(frozen=True)
class LegacyConfig:
    credential_dir: Path
    instance: str
    run_id: str

    def passfile(self, kind: str) -> str:
        return str(self.credential_dir / PASSFILES[kind])

    def __repr__(self) -> str:
        return f"LegacyConfig(instance={self.instance!r}, run_id={self.run_id!r})"


def _flag(env: Mapping[str, str], name: str) -> bool:
    raw = (env.get(name) or "").strip()
    if not raw:
        return False
    if raw != "1":
        raise UnsafeTarget(f"refused: {name} must be exactly 1 (or unset)")
    return True


def _is_reparse_point(path: Path) -> bool:
    st = os.lstat(path)
    return bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)) or \
        stat.S_ISLNK(st.st_mode)


def _same_path(a, b) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def load_config(env: Mapping[str, str] = os.environ) -> Optional[LegacyConfig]:
    """None when not enabled (the suite skips, nothing is inspected). Otherwise a validated config or UnsafeTarget."""
    if not _flag(env, ENABLE_VAR):
        return None
    present = forbidden_env_present(env)
    if present:
        raise UnsafeTarget("refused: these variables must be unset for the experiment (" + ", ".join(present) + ")")
    raw_dir, local = (env.get(DIR_VAR) or "").strip(), (env.get("LOCALAPPDATA") or "").strip()
    if not raw_dir:
        raise UnsafeTarget(f"refused: {DIR_VAR} is not set")
    if not local or not os.path.isabs(local):
        raise UnsafeTarget("refused: LOCALAPPDATA is not an absolute path")
    d = Path(raw_dir)
    if not d.is_absolute():
        raise UnsafeTarget(f"refused: {DIR_VAR} is not an absolute path")
    if not _same_path(d, Path(local) / CREDENTIAL_DIR_NAME):
        raise UnsafeTarget(f"refused: {DIR_VAR} is not the experiment's own directory (%LOCALAPPDATA%\\udyog-legacy)")
    try:
        if not d.is_dir() or _is_reparse_point(d):
            raise UnsafeTarget(f"refused: {DIR_VAR} is not a plain directory (missing, or a link or junction)")
        if not _same_path(os.path.realpath(d), d):
            raise UnsafeTarget(f"refused: {DIR_VAR} resolves somewhere else (a link or junction in its path)")
        for name in (*PASSFILES.values(), INSTANCE_FILE, RUN_FILE):
            f = d / name
            if not f.is_file() or _is_reparse_point(f):
                raise UnsafeTarget(f"refused: the credential directory lacks a plain {name}")
        instance_file = (d / INSTANCE_FILE).read_text(encoding="ascii", errors="replace").strip()
        run_file = (d / RUN_FILE).read_text(encoding="ascii", errors="replace").strip()
    except OSError:
        raise UnsafeTarget(f"refused: {DIR_VAR} could not be inspected") from None
    instance, run_id = (env.get(INSTANCE_VAR) or "").strip(), (env.get(RUN_VAR) or "").strip()
    if not (HEX16.fullmatch(instance) and HEX16.fullmatch(instance_file)) or instance != instance_file:
        raise UnsafeTarget(f"refused: {INSTANCE_VAR} is malformed or does not match the directory's instance.id")
    if not (HEX16.fullmatch(run_id) and HEX16.fullmatch(run_file)) or run_id != run_file:
        raise UnsafeTarget(f"refused: {RUN_VAR} is malformed or is not the latest invocation in {RUN_FILE}")
    if run_id == instance:
        raise UnsafeTarget(f"refused: {RUN_VAR} must be a fresh id, not the instance id")
    return LegacyConfig(d, instance, run_id)


# ---------------------------------------------------------------- URLs (constants only; validated per purpose)
PURPOSES = {  # purpose -> (user, database rule, passfile kind)
    "admin": (ADMIN, lambda db: db == BOOTSTRAP_DB, "admin"),
    "app": (APP, lambda db: isinstance(db, str) and bool(DB_RE.fullmatch(db)), "app"),
    "app-denied": (APP, lambda db: db == DENIED_DB, "app"),
}


def validate_url(u: URL, purpose: str, cfg: LegacyConfig) -> None:
    user, db_ok, kind = PURPOSES[purpose]
    problems = []
    if u.drivername not in ("postgresql", "postgresql+psycopg"):
        problems.append("driver is not PostgreSQL/psycopg")
    if u.host != HOST:
        problems.append("host is not the loopback literal")
    if u.port != PORT:
        problems.append("port is not the legacy experiment's")
    if u.username != user:
        problems.append("user is not this purpose's role")
    if not db_ok(u.database):
        problems.append("database is not allowed for this purpose")
    if u.password is not None:
        problems.append("a password is in the URL")
    q = dict(u.query)
    if set(q) != {"passfile", "require_auth"}:
        problems.append("query parameters are not exactly passfile and require_auth")
    if q.get("require_auth") != REQUIRE_AUTH:
        problems.append("require_auth is not scram-sha-256")
    pf = q.get("passfile")
    if not isinstance(pf, str) or not os.path.isabs(pf) or not _same_path(pf, cfg.passfile(kind)):
        problems.append("passfile is not this purpose's file in the experiment directory")
    if problems:
        raise UnsafeTarget(f"{purpose} target refused before connecting: " + "; ".join(problems) + ".")


def _url(cfg: LegacyConfig, purpose: str, database: str, drivername: str) -> URL:
    user, _rule, kind = PURPOSES[purpose]
    u = URL.create(drivername, username=user, host=HOST, port=PORT, database=database,
                   query={"passfile": cfg.passfile(kind), "require_auth": REQUIRE_AUTH})
    validate_url(u, purpose, cfg)
    return u


def admin_url(cfg: LegacyConfig) -> URL:
    return _url(cfg, "admin", BOOTSTRAP_DB, "postgresql+psycopg")


def app_url(cfg: LegacyConfig, name: str, purpose: str = "app") -> str:
    """The STRING the legacy constructor takes (api.deps passes DATABASE_URL as a string). Scheme postgresql://, so the
    production normalise_url is exercised. No password; validated again after a render/parse round trip."""
    s = _url(cfg, purpose, name, "postgresql").render_as_string(hide_password=False)
    validate_url(make_url(s), purpose, cfg)
    return s


# ---------------------------------------------------------------- identity
IDENTITY_SQL = text(
    "SELECT current_database()::text AS database, session_user::text AS su, current_user::text AS cu, "
    "inet_server_port() AS port, pg_postmaster_start_time()::text AS started, "
    "shobj_description(d.oid, 'pg_database') AS marker, pg_get_userbyid(d.datdba)::text AS owner, "
    "(SELECT shobj_description(b.oid, 'pg_database') FROM pg_database b WHERE b.datname = :bootstrap) AS cluster "
    "FROM pg_database d WHERE d.datname = current_database()")


@dataclass(frozen=True)
class Identity:
    database: str
    session_user: str
    current_user: str
    server_port: Optional[int]
    started: str
    marker: Optional[str]
    owner: str
    cluster_marker: Optional[str]


def read_identity(engine: Engine) -> Identity:
    with engine.connect() as c:
        with c.begin():
            r = c.execute(IDENTITY_SQL, {"bootstrap": BOOTSTRAP_DB}).mappings().one()
    return Identity(r["database"], r["su"], r["cu"], r["port"], r["started"], r["marker"], r["owner"], r["cluster"])


def cluster_problems(instance: str, idn: Identity, started: Optional[str] = None) -> list[str]:
    """The administrative connection on the bootstrap database. Value-free messages."""
    p = []
    if idn.database != BOOTSTRAP_DB:
        p.append("not the bootstrap database")
    if (idn.session_user, idn.current_user) != (ADMIN, ADMIN):
        p.append("not the administrative login (or a role switch is in effect)")
    if idn.server_port != SERVER_PORT:
        p.append("unexpected server port")
    if idn.marker != cluster_marker(instance) or idn.cluster_marker != cluster_marker(instance):
        p.append("the cluster marker is absent or not this instance's")
    if started is not None and idn.started != started:
        p.append("a different server (postmaster start time differs)")
    return p


def database_problems(instance: str, name: str, idn: Identity, started: str) -> list[str]:
    """An application connection on a generated database."""
    p = []
    if idn.database != checked_name(name):
        p.append("not the generated database")
    if (idn.session_user, idn.current_user) != (APP, APP):
        p.append("not the application login (or a role switch is in effect)")
    if idn.server_port != SERVER_PORT:
        p.append("unexpected server port")
    if idn.started != started:
        p.append("a different server (postmaster start time differs)")
    if idn.owner != APP:
        p.append("the database is not owned by the application role")
    if idn.marker != database_marker(instance, name):
        p.append("the database marker is absent or not this instance's")
    if idn.cluster_marker != cluster_marker(instance):
        p.append("the cluster marker is absent or not this instance's")
    return p


def verify_app_database(cfg: LegacyConfig, name: str, started: str, *,
                        engine_factory: Callable[[str], Engine] = sq._make_engine,
                        reader: Callable[[Engine], Identity] = read_identity) -> Identity:
    """Short-lived PRODUCTION legacy engine (_make_engine; QueuePool), one connection, disposed before returning."""
    engine = engine_factory(app_url(cfg, name))
    try:
        try:
            idn = reader(engine)
        except Exception as e:  # noqa: BLE001 - driver messages can quote targets
            raise UnsafeTarget(f"the generated database's identity could not be read ({poc.safe_error(e)}); no "
                               "store was constructed") from None
    finally:
        engine.dispose()
    problems = database_problems(cfg.instance, name, idn, started)
    if problems:
        raise UnsafeTarget("generated database refused: " + "; ".join(problems) + ". No store was constructed.")
    return idn


# ---------------------------------------------------------------- administrative operations (harness only)
@dataclass(frozen=True)
class DbFacts:
    exists: bool
    owner: Optional[str] = None
    marker: Optional[str] = None
    public_acl: Optional[bool] = None


FACTS_SQL = text(
    "SELECT pg_get_userbyid(d.datdba)::text AS owner, shobj_description(d.oid, 'pg_database') AS marker, "
    "EXISTS (SELECT 1 FROM aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a WHERE a.grantee = 0) AS pub "
    "FROM pg_database d WHERE d.datname = :n")
SESSIONS_SQL = text("SELECT count(*) FROM pg_stat_activity WHERE datname = :n")


class AdminOps:
    """NullPool + AUTOCOMMIT on the bootstrap database (CREATE/DROP DATABASE cannot run inside a transaction)."""

    def __init__(self, cfg: LegacyConfig):
        u = admin_url(cfg)
        self.engine = create_engine(u, poolclass=NullPool, isolation_level="AUTOCOMMIT",
                                    connect_args={"prepare_threshold": None, "connect_timeout": CONNECT_TIMEOUT_S})

    def identity(self) -> Identity:
        return read_identity(self.engine)

    def execute(self, sql: str) -> None:
        with self.engine.connect() as c:
            c.exec_driver_sql(sql)

    def facts(self, name: str) -> DbFacts:
        with self.engine.connect() as c:
            r = c.execute(FACTS_SQL, {"n": checked_name(name)}).mappings().first()
        return DbFacts(False) if r is None else DbFacts(True, r["owner"], r["marker"], bool(r["pub"]))

    def sessions(self, name: str) -> int:
        with self.engine.connect() as c:
            return int(c.execute(SESSIONS_SQL, {"n": checked_name(name)}).scalar_one())

    def scalar(self, sql: str, **params):
        with self.engine.connect() as c:
            return c.execute(text(sql), params).scalar()

    def rows(self, sql: str, **params) -> list[tuple]:
        with self.engine.connect() as c:
            return [tuple(r) for r in c.execute(text(sql), params).all()]

    def dispose(self) -> None:
        self.engine.dispose()


# ---------------------------------------------------------------- child processes started by reused tests
# test_store_sql.test_new_id_is_unique_across_processes starts `python -c` children on the generated database and uses
# communicate(timeout=120), which does NOT kill a child on timeout, and its first failing assert skips the remaining
# children. For THIS experiment its module-level `subprocess` is replaced (module-scoped monkeypatch, undone afterwards)
# by a namespace whose Popen registers every child here. Termination evidence is the OS exit status (poll() is not
# None), never a zero-session snapshot: a surviving child could reconnect later.
CHILDREN: list = []  # every child ever started through TrackedPopen in this process; never cleared
KILLED_CHILDREN: list = []  # pids this harness had to kill because they outlived the bounded wait; never cleared
_CHILDREN_LOCK = threading.Lock()
KILL_WAIT_S = 10.0


def child_launch_problems(args, env: Mapping[str, str], cfg: LegacyConfig, tracked: Collection[str]) -> list[str]:
    """What a reused test's child would inherit, checked BEFORE it starts (value-free messages): the same forbidden-
    variable rule as configuration, and every URL-looking argument must be a validated application URL for a database
    tracked in this run (the child reads its target only from argv; DATABASE_URL is the conftest's "")."""
    problems = [f"forbidden variable {n} in the child's environment" for n in forbidden_env_present(env)]
    argv = [args] if isinstance(args, (str, bytes)) else list(args)
    for a in argv:
        a = os.fsdecode(a) if isinstance(a, bytes) else str(a)
        if "://" not in a:
            continue
        try:
            u = make_url(a)
            validate_url(u, "app", cfg)
            if u.database not in tracked:
                raise UnsafeTarget("untracked database")
        except Exception:  # noqa: BLE001 - never echo the argument
            problems.append("a database URL argument is not a validated URL for a tracked generated database")
    return problems


class TrackedPopen(subprocess.Popen):
    # Set by the database module (module-scoped monkeypatch) once the configuration and tracker exist:
    # callable(args, env) -> list of problems. None = only the forbidden-variable rule.
    launch_check: Optional[Callable] = None

    def __init__(self, args, *rest, **kwargs):
        env = kwargs.get("env")
        env = os.environ if env is None else env
        check = type(self).launch_check
        problems = check(args, env) if check is not None else \
            [f"forbidden variable {n} in the child's environment" for n in forbidden_env_present(env)]
        if problems:
            raise UnsafeTarget("child process refused before starting: " + "; ".join(problems))
        super().__init__(args, *rest, **kwargs)  # registered only once really started (a failed start has no child)
        with _CHILDREN_LOCK:
            CHILDREN.append(self)


def tracked_subprocess_namespace():
    """A stand-in for the `subprocess` module inside ONE reused test module: everything real except Popen."""
    ns = types.SimpleNamespace(**{k: getattr(subprocess, k) for k in dir(subprocess) if not k.startswith("__")})
    ns.Popen = TrackedPopen
    return ns


def live_children(children: Optional[list] = None) -> list[int]:
    with _CHILDREN_LOCK:
        pool = list(CHILDREN if children is None else children)
    return [p.pid for p in pool if p.poll() is None]


def reap_children(timeout: float, children: Optional[list] = None, killed: Optional[list] = None) -> list[int]:
    """Bounded wait (one deadline) for every tracked child to exit. A child still running after it is one of OUR OWN
    test children that outlived its test: it is killed (recorded in KILLED_CHILDREN, which prevents a clean report) and
    waited for again. Returns the pids still not confirmed terminated (the caller then preserves the database)."""
    with _CHILDREN_LOCK:
        pool = list(CHILDREN if children is None else children)
    killed = KILLED_CHILDREN if killed is None else killed
    deadline = time.monotonic() + timeout
    for p in pool:
        if p.poll() is None:
            try:
                p.wait(max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
    for p in pool:
        if p.poll() is None:
            killed.append(p.pid)
            try:
                p.kill()
                p.wait(KILL_WAIT_S)
            except (OSError, subprocess.TimeoutExpired):
                pass
    return [p.pid for p in pool if p.poll() is None]


# ---------------------------------------------------------------- .env isolation
# api.main calls load_dotenv() at import time (api/main.py:23); the reused insert-claim test imports api.main lazily
# (api/approvals.py:131, inside decide()). load_dotenv never overrides an existing variable, but it ADDS any variable
# only .env defines (a libpq PGPASSWORD would take precedence over the URL's passfile), mid-run, after configuration was
# validated. While the legacy module runs, every reachable binding is replaced by a no-op that records the attempt.
DOTENV_BLOCKED: list = []  # one entry per suppressed call; never cleared


def blocked_load_dotenv(*_args, **_kwargs) -> bool:
    DOTENV_BLOCKED.append(1)
    return False  # what load_dotenv returns when it set nothing


@contextmanager
def dotenv_suppressed() -> Iterator[None]:
    """Patches dotenv.load_dotenv and dotenv.main.load_dotenv (so a FIRST import of api.main during the block binds the
    no-op) and, when api.main is ALREADY imported, its own binding too (it would only matter on a reload). Exit, normal
    or not: the originals are restored, including api.main's binding if api.main was first imported inside the block
    (it would otherwise keep the no-op). Nothing is changed outside the test process; production code is untouched."""
    import dotenv
    import dotenv.main as dotenv_main
    saved = [(dotenv, dotenv.load_dotenv), (dotenv_main, dotenv_main.load_dotenv)]
    original = dotenv_main.load_dotenv
    main_mod = sys.modules.get("api.main")
    main_saved = getattr(main_mod, "load_dotenv", None) if main_mod is not None else None
    for module, _f in saved:
        module.load_dotenv = blocked_load_dotenv
    if main_mod is not None and main_saved is not None:
        main_mod.load_dotenv = blocked_load_dotenv
    try:
        yield
    finally:
        for module, f in saved:
            module.load_dotenv = f
        now = sys.modules.get("api.main")
        if now is not None and getattr(now, "load_dotenv", None) is blocked_load_dotenv:
            now.load_dotenv = main_saved if (now is main_mod and main_saved is not None) else original


# ---------------------------------------------------------------- database tracker
@dataclass
class DbRecord:
    state: str = "reserved"  # reserved | created | marked | verified | held | dropped | absent | deferred
    reason: str = ""
    history: list = field(default_factory=list)

    def move(self, state: str, reason: str = "") -> None:
        self.history.append(state)
        self.state, self.reason = state, reason


FINAL_OK = ("dropped", "absent")


class LegacyDatabases:
    """Every generated database, from reservation to verified removal. Never drops by pattern, never forces."""

    def __init__(self, ops, cfg: LegacyConfig, started: str, *, quiesce_s: float = QUIESCE_S,
                 session_wait_s: float = SESSION_WAIT_S, sleep: Callable[[float], None] = time.sleep,
                 reap: Callable[[float], list] = reap_children):
        self.ops, self.cfg, self.started = ops, cfg, started
        self.quiesce_s, self.session_wait_s, self.sleep, self.reap = quiesce_s, session_wait_s, sleep, reap
        self.records: dict[str, DbRecord] = {}
        self.closables: dict[str, list] = {}
        self.close_failures: list[str] = []
        self.held: dict[str, tuple] = {}  # name -> objects kept alive for a deferred cleanup (never closed here)

    def hold(self, name: str, reason: str, *keep) -> None:
        """Freeze a database for review: never closed, dropped or swept by this harness afterwards; the objects that a
        still-running worker may use (stores, the monkeypatch holding api.deps state) are kept referenced here."""
        if name not in self.records:
            raise UnsafeTarget("refused: holding an untracked database")
        self.records[name].move("held", reason)
        self.held[name] = keep

    # -- safety gates
    def _require_bootstrap(self) -> None:
        try:
            idn = self.ops.identity()
        except Exception as e:  # noqa: BLE001
            raise UnsafeTarget(f"bootstrap identity could not be read ({poc.safe_error(e)})") from None
        problems = cluster_problems(self.cfg.instance, idn, self.started)
        if problems:
            raise UnsafeTarget("bootstrap target refused: " + "; ".join(problems))

    def _probe(self, name: str) -> Optional[DbFacts]:
        try:
            return self.ops.facts(name)
        except Exception:  # noqa: BLE001 - unknown outcome: the caller preserves
            return None

    # -- creation
    def create(self) -> str:
        name = checked_name(new_database_name())
        rec = self.records[name] = DbRecord()
        rec.history.append("reserved")
        self._require_bootstrap()  # before the first destructive-capable statement for this name
        try:
            self.ops.execute(f"CREATE DATABASE {quoted(name)} OWNER {APP}")
        except Exception as e:  # noqa: BLE001 - outcome may be ambiguous (connection lost after the server acted)
            facts = self._probe(name)
            if facts is None:
                rec.move("deferred", f"CREATE DATABASE failed ({poc.safe_error(e)}) and its outcome is unknown: "
                                     "preserved for review")
            elif not facts.exists:
                rec.move("absent", f"CREATE DATABASE failed ({poc.safe_error(e)}); nothing was created")
            else:
                rec.move("deferred", f"CREATE DATABASE reported failure ({poc.safe_error(e)}) but the database "
                                     "exists without a marker: preserved, never marked afterwards")
            raise UnsafeTarget(f"generated database not created: {rec.reason}") from None
        rec.move("created")
        try:
            self.ops.execute(f"COMMENT ON DATABASE {quoted(name)} IS '{database_marker(self.cfg.instance, name)}'")
        except Exception as e:  # noqa: BLE001
            rec.move("deferred", f"created, but the marker could not be set ({poc.safe_error(e)}): preserved, "
                                 "never re-marked")
            raise UnsafeTarget(f"generated database not usable: {rec.reason}") from None
        rec.move("marked")
        try:
            self.ops.execute(f"REVOKE ALL ON DATABASE {quoted(name)} FROM PUBLIC")
        except Exception as e:  # noqa: BLE001 - marked: still eligible for a guarded drop
            rec.reason = f"PUBLIC privileges could not be revoked ({poc.safe_error(e)})"
            raise UnsafeTarget(f"generated database not usable: {rec.reason}") from None
        facts = self._probe(name)
        if facts is None or not facts.exists or facts.owner != APP or \
                facts.marker != database_marker(self.cfg.instance, name) or facts.public_acl:
            rec.reason = "post-creation verification failed (owner, marker or PUBLIC privileges)"
            raise UnsafeTarget(f"generated database not usable: {rec.reason}")
        rec.move("verified")
        return name

    # -- resources opened on a database
    def register(self, name: str, obj) -> None:
        if name not in self.records:
            raise UnsafeTarget("refused: registering a resource for an untracked database")
        self.closables.setdefault(name, []).append(obj)

    def _close_all(self, name: str) -> None:
        for obj in self.closables.pop(name, []):
            try:
                (obj.close if hasattr(obj, "close") else obj.dispose)()
            except Exception as e:  # noqa: BLE001 - the session check below decides
                self.close_failures.append(f"{name}: {type(obj).__name__} close failed ({poc.safe_error(e)})")

    # -- removal
    def drop(self, name: str) -> bool:
        rec = self.records.get(name)
        if rec is None or not isinstance(name, str) or not DB_RE.fullmatch(name):
            raise UnsafeTarget("refused: dropping an untracked or malformed database name")
        if rec.state in FINAL_OK:
            return True
        if rec.state == "held":
            return False  # frozen for review: nothing closed, nothing dropped
        if poc.quiesce_workers(self.quiesce_s):
            rec.move("deferred", f"registered worker(s) still running {rt.live_worker_names()}: nothing closed or "
                                 "dropped")
            return False
        survivors = self.reap(self.quiesce_s)
        if survivors:
            rec.move("deferred", f"{len(survivors)} child process(es) not confirmed terminated: nothing closed or "
                                 "dropped")
            return False
        self._close_all(name)
        try:
            self._require_bootstrap()
        except UnsafeTarget as e:
            rec.move("deferred", str(e))
            return False
        facts = self._probe(name)
        if facts is None:
            rec.move("deferred", "ownership could not be inspected: preserved")
            return False
        if not facts.exists:
            rec.move("absent", "the database no longer exists")
            return True
        if facts.owner != APP or facts.marker != database_marker(self.cfg.instance, name):
            rec.move("deferred", "owner or marker does not match this instance: preserved, never re-marked")
            return False
        deadline = time.monotonic() + self.session_wait_s
        while True:
            try:
                n = self.ops.sessions(name)
            except Exception:  # noqa: BLE001
                rec.move("deferred", "sessions could not be inspected: preserved")
                return False
            if n == 0:
                break
            if time.monotonic() >= deadline:
                rec.move("deferred", f"{n} session(s) still connected: not terminated, not forced, preserved")
                return False
            self.sleep(0.2)
        try:
            self.ops.execute(f"DROP DATABASE {quoted(name)}")
        except Exception as e:  # noqa: BLE001
            after = self._probe(name)
            if after is not None and not after.exists:
                rec.move("dropped", f"DROP reported {poc.safe_error(e)} but the database is gone")
                return True
            rec.move("deferred", f"DROP DATABASE failed ({poc.safe_error(e)}): preserved")
            return False
        after = self._probe(name)
        if after is None or after.exists:
            rec.move("deferred", "DROP DATABASE returned but absence could not be confirmed")
            return False
        rec.move("dropped")
        return True

    def sweep(self) -> None:
        """Module end: one more guarded attempt for anything not yet removed (the guard alone decides). One bounded
        quiesce first: while a registered worker is alive nothing is closed or dropped at all."""
        pending = [n for n, r in self.records.items() if r.state not in (*FINAL_OK, "held")]
        if pending and poc.quiesce_workers(self.quiesce_s):
            for name in pending:
                self.records[name].move("deferred", f"registered worker(s) still running {rt.live_worker_names()}: "
                                                    "nothing closed or dropped")
            return
        for name, rec in list(self.records.items()):
            if rec.state not in (*FINAL_OK, "held"):
                try:
                    self.drop(name)
                except UnsafeTarget as e:
                    rec.move("deferred", str(e))

    def outstanding(self) -> dict[str, str]:
        return {n: f"{r.state}: {r.reason}" for n, r in self.records.items() if r.state not in FINAL_OK}


def release_singleton(tracker: LegacyDatabases, name: str, close: Callable[[], None], restore: Callable[[], None], *,
                      keep: tuple = (), quiesce_s: float = QUIESCE_S) -> bool:
    """Teardown of the api.deps singleton used by L10. ONE bounded quiesce of the registered workers (termination is
    is_alive() turning False, never daemon status or a join that returned). Any worker still alive: close() and
    restore() are NOT called (the engine is not disposed, api.deps._store / DATABASE_URL are not reset under it), the
    database is HELD (never dropped or swept afterwards; `keep` stays referenced) and False is returned so the caller
    fails the test. Otherwise close() then restore() (restore also after a failing close, which is recorded as a close
    failure and so prevents a clean report)."""
    if poc.quiesce_workers(quiesce_s):
        tracker.hold(name, f"registered worker(s) still running {rt.live_worker_names()}: the api.deps singleton was "
                           "not closed and its state was not restored", *keep)
        return False
    try:
        close()
    except Exception as e:  # noqa: BLE001
        tracker.close_failures.append(f"{name}: api.deps singleton close failed ({poc.safe_error(e)})")
    finally:
        restore()
    return True


# ---------------------------------------------------------------- statement recorder (DDL evidence)
DDL_RE = re.compile(r"^\s*(CREATE|ALTER|DROP|COMMENT|GRANT|REVOKE|TRUNCATE)\b", re.I)


@contextmanager
def record_statements(database: str) -> Iterator[list]:
    """Every statement SQLAlchemy sends on ANY engine whose URL names `database` (class-level listener, removed on
    exit, so it sees engines created inside the legacy constructor). Statement text only, never parameters."""
    got: list[str] = []

    def before(conn, _cursor, statement, _params, _context, _executemany):
        if conn.engine.url.database == database:
            got.append(statement)
    event.listen(Engine, "before_cursor_execute", before)
    try:
        yield got
    finally:
        event.remove(Engine, "before_cursor_execute", before)


def ddl(statements: list[str]) -> list[str]:
    return [s for s in statements if DDL_RE.match(s)]


# ---------------------------------------------------------------- per-test database handle and the environment
class LegacyDatabase:
    """One generated database: its validated URL, and the only ways tests open legacy stores/engines on it."""

    def __init__(self, env: "LegacyEnv", name: str):
        self.env, self.name = env, checked_name(name)
        self.url = app_url(env.cfg, name)
        self.verified = False

    def verify(self) -> Identity:
        idn = verify_app_database(self.env.cfg, self.name, self.env.started)
        self.verified = True
        return idn

    def open_store(self, **kw) -> sq.SqlStore:
        """PRODUCTION legacy constructor on this database, after identity verification on a disposed engine; the
        store is registered at once and its own engine's identity is then checked (application login, markers)."""
        if not self.verified:
            self.verify()
        s = sq.SqlStore(self.url, **kw)
        self.env.tracker.register(self.name, s)
        problems = database_problems(self.env.cfg.instance, self.name, read_identity(s.engine), self.env.started)
        if problems:
            raise UnsafeTarget("legacy store engine refused: " + "; ".join(problems))
        return s

    def engine(self) -> Engine:
        """A registered PRODUCTION legacy engine (_make_engine) for setup/inspection on this database."""
        if not self.verified:
            self.verify()
        e = sq._make_engine(self.url)
        self.env.tracker.register(self.name, e)
        return e


@dataclass
class LegacyCleanupReport:
    status: str  # clean | failed | deferred
    run_id: str = ""
    instance: str = ""
    live_workers: list = field(default_factory=list)
    join_timeouts: list = field(default_factory=list)
    created: int = 0
    dropped: int = 0
    outstanding: dict = field(default_factory=dict)
    close_failures: list = field(default_factory=list)
    live_children: list = field(default_factory=list)
    killed_children: list = field(default_factory=list)
    admin_disposed: bool = False
    pid: int = 0
    finished_at: str = ""


def report_status(r: LegacyCleanupReport) -> str:
    """deferred: something may still be running (a registered worker or a child process). clean: ONLY when nothing is
    running or was force-ended, no join timed out, nothing is outstanding (held, deferred or never confirmed), no close
    failed and the administrative engine was disposed. Anything else: failed."""
    if r.live_workers or r.live_children:
        return "deferred"
    if (r.join_timeouts or r.outstanding or r.close_failures or r.killed_children or not r.admin_disposed):
        return "failed"
    return "clean"


def build_report(cfg: LegacyConfig, tracker: Optional[LegacyDatabases], joins_from: int, *,
                 admin_disposed: bool, killed_from: int = 0,
                 children: Optional[list] = None, killed: Optional[list] = None) -> LegacyCleanupReport:
    records = list(tracker.records.values()) if tracker else []
    r = LegacyCleanupReport(
        status="", run_id=cfg.run_id, instance=cfg.instance, live_workers=rt.live_worker_names(),
        join_timeouts=list(rt.JOIN_TIMEOUTS[joins_from:]),
        created=sum(1 for x in records if "created" in x.history),
        dropped=sum(1 for x in records if x.state == "dropped"),
        outstanding=tracker.outstanding() if tracker else {},
        close_failures=list(tracker.close_failures) if tracker else [],
        live_children=live_children(children),
        killed_children=list((KILLED_CHILDREN if killed is None else killed)[killed_from:]),
        admin_disposed=admin_disposed, pid=os.getpid(), finished_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    r.status = report_status(r)
    return r


@dataclass
class LegacyEnv:
    cfg: LegacyConfig
    ops: object
    cluster: Identity
    tracker: LegacyDatabases
    report: Optional[LegacyCleanupReport] = None

    @property
    def started(self) -> str:
        return self.cluster.started

    def database(self) -> LegacyDatabase:
        return LegacyDatabase(self, self.tracker.create())


@contextmanager
def open_environment(cfg: LegacyConfig, *, ops_factory: Callable[[LegacyConfig], object] = AdminOps,
                     quiesce_s: float = QUIESCE_S, session_wait_s: float = SESSION_WAIT_S) -> Iterator[LegacyEnv]:
    """Stale report -> refused before anything exists. Admin engine -> the bootstrap identity is the FIRST statement
    (UnsafeTarget, nothing created) -> tracker -> tests. Exit: guarded sweep, admin disposed, atomic invocation-specific
    report (rt_env.write_cleanup_report: only while current-run.id still names this run)."""
    stale = rt.stale_report_problem(cfg)
    if stale:
        raise UnsafeTarget(stale)
    joins_from, killed_from = len(rt.JOIN_TIMEOUTS), len(KILLED_CHILDREN)
    ops = ops_factory(cfg)
    tracker: Optional[LegacyDatabases] = None
    env: Optional[LegacyEnv] = None
    try:
        try:
            cluster = ops.identity()
        except Exception as e:  # noqa: BLE001
            raise UnsafeTarget(f"bootstrap identity could not be read ({poc.safe_error(e)}); nothing was "
                               "created") from None
        problems = cluster_problems(cfg.instance, cluster)
        if problems:
            raise UnsafeTarget("bootstrap target refused: " + "; ".join(problems) + ". Nothing was created.")
        tracker = LegacyDatabases(ops, cfg, cluster.started, quiesce_s=quiesce_s, session_wait_s=session_wait_s)
        env = LegacyEnv(cfg, ops, cluster, tracker)
        yield env
    finally:
        if tracker is not None:
            tracker.sweep()
        admin_disposed = False
        try:
            ops.dispose()
            admin_disposed = True
        except Exception:  # noqa: BLE001 - recorded as admin_disposed=False: never a clean report
            pass
        report = build_report(cfg, tracker, joins_from, admin_disposed=admin_disposed, killed_from=killed_from)
        if env is not None:
            env.report = report
        try:
            rt.write_cleanup_report(cfg, report)
        except OSError:
            pass

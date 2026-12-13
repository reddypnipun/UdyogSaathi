"""Batch 5.3c.3a: test-only harness for the GENUINE restricted-runtime experiment. OWNER: Tarang.

NOT PRODUCTION CODE. A separate, disposable PostgreSQL 16 + PgBouncer 1.26.1 environment (udyogsaathi-pg-rt on
127.0.0.1:55433, udyogsaathi-pgbouncer-rt on 127.0.0.1:56433, database udyog_rt) where the runtime engines log in AS the
restricted role udyog_rt_runtime, directly and through PgBouncer. No SET ROLE / SET LOCAL ROLE simulation anywhere in a
positive path. The 5.2/5.3 PoC environment (udyog_poc, ports 55432/56432, TEST_POSTGRES_URL, TEST_PGBOUNCER_ENABLED) is
never read, named or reachable from here: different constants, a different opt-in, a different credential directory.

Opt-in and configuration (all read from the environment, validated BEFORE any engine exists; never DATABASE_URL, .env,
TEST_POSTGRES_URL or a URL from the environment):
  TEST_RT_ENABLED=1            unset/empty = the suite skips; any other value = refused (fails, never skips)
  TEST_RT_POOLED_ENABLED=1     optional; unset/empty = pooled targets skip; any other value = refused
  TEST_RT_CREDENTIAL_DIR       must be exactly %LOCALAPPDATA%\\udyog-rt: an existing directory, no symlink, junction or
                               other reparse point (itself or the four files below), its real path equal to its path
  TEST_RT_INSTANCE             16 lowercase hex: the instance id generated at provisioning; must equal the directory's
                               instance.id file AND the database's pre-existing identity marker (checked on the server)
  The libpq environment overrides (PGPASSWORD, PGSERVICE, PGHOST, PGOPTIONS, ... see LIBPQ_ENV) must all be unset.

Credentials: three exact-entry libpq password files in the protected directory, one per kind of connection, selected
PER ENGINE with the libpq `passfile` connection parameter (URL query; the production factories pass URL query
parameters to psycopg unchanged), together with require_auth=scram-sha-256 (the client refuses any server or pooler
that does not complete SCRAM: no silent trust, password or md5). URLs are built here from constants and never carry a
password, except the deliberately SYNTHETIC wrong passwords of negative probes (generated in-process, never real).
  admin.pgpass    127.0.0.1:55433:udyog_rt:udyog_rt_admin                         admin engine only
  runtime.pgpass  127.0.0.1:55433:{udyog_rt,postgres,template1}:udyog_rt_runtime  runtime engines and probes only
                  127.0.0.1:56433:{udyog_rt,udyog_rt_single,postgres}:udyog_rt_runtime
  stats.pgpass    127.0.0.1:56433:pgbouncer:udyog_rt_stats                         console, and the two NOLOGIN probes
                  127.0.0.1:{56433,55433}:udyog_rt:udyog_rt_stats
The harness never opens or reads a password file (libpq does). Separate files are NOT an operating-system boundary
between engines in one Python process: they prevent a wrong engine from silently getting another role's password.

Target verification, before ANY experimental write: the database comment was set at provisioning (runbook R6) to
expected_marker(instance). The first statement on the admin engine, then on every runtime target, reads the identity
(database, session_user, current_user, server port, postmaster start time, marker); all must agree and match the
expected instance and role, or UnsafeTarget is raised and nothing is written. The marker is never written by the tests.

Workers: every thread is started through workspace_poc.start_worker (OwnedWorker-free here; bounded_race registers its
threads the same way, workspace_poc.py bounded_race -> start_worker). ONE registry (workspace_poc._WORKERS) gates both
runtime-engine disposal (guard_disposal) and destructive cleanup (cleanup_environment + PooledTracker._require_quiet).
A timed-out join is never treated as termination; no thread is ever killed; pool timeouts do not bound statements.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import stat
import threading
import time
import warnings
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Mapping, Optional

import psycopg
from sqlalchemy import event, text
from sqlalchemy.engine import URL, Engine

import api.workspace_storage as wsg
from api.tests import workspace_poc as poc

# ---------------------------------------------------------------- constants (never the PoC's)
RT_HOST = "127.0.0.1"  # only this literal: pgpass host matching is exact, so "localhost" is refused
DIRECT_PORT = 55433
POOLED_PORT = 56433
SERVER_PORT = 5432  # inet_server_port() inside the container, for every target
DATABASE = "udyog_rt"
ADMIN = "udyog_rt_admin"
RUNTIME = "udyog_rt_runtime"
STATS = "udyog_rt_stats"
POOL_ALIASES = {"udyog_rt": 4, "udyog_rt_single": 1}
CONSOLE_DB = "pgbouncer"
DENIED_DATABASES = ("postgres", "template1")
UNLISTED_POOLED_DB = "postgres"  # not a PgBouncer alias: must be refused
EXPERIMENT = "batch-5.3c.3a"
MARKER_PREFIX = "udyogsaathi-rt " + EXPERIMENT + " instance="
INSTANCE_RE = re.compile(r"[0-9a-f]{16}")
CREDENTIAL_DIR_NAME = "udyog-rt"
PASSFILES = {"admin": "admin.pgpass", "runtime": "runtime.pgpass", "stats": "stats.pgpass"}
INSTANCE_FILE = "instance.id"
RUN_FILE = "current-run.id"  # written by the validation wrapper before EACH pytest invocation (non-secret)
CLEANUP_REPORT_FILE = "cleanup-report.json"
RUN_RE = re.compile(r"[0-9a-f]{16}")
EXPECTED_SEARCH_PATH = '""'  # SET search_path = '' as current_setting() shows it
REQUIRE_AUTH = "scram-sha-256"
CONNECT_TIMEOUT_S = 10
QUIESCE_S = 60.0
INI_PATH = Path(__file__).with_name("pgbouncer_rt.ini")

ENABLE_VAR = "TEST_RT_ENABLED"
POOLED_VAR = "TEST_RT_POOLED_ENABLED"
DIR_VAR = "TEST_RT_CREDENTIAL_DIR"
INSTANCE_VAR = "TEST_RT_INSTANCE"
RUN_VAR = "TEST_RT_RUN_ID"

# libpq reads these from the environment when a connection parameter is absent (PGPASSWORD even before a passfile):
# any of them could redirect a connection or supply a credential, so all must be unset.
LIBPQ_ENV = ("PGHOST", "PGHOSTADDR", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD", "PGPASSFILE", "PGREQUIREAUTH",
             "PGCHANNELBINDING", "PGSERVICE", "PGSERVICEFILE", "PGSYSCONFDIR", "PGOPTIONS", "PGAPPNAME", "PGSSLMODE",
             "PGREQUIRESSL", "PGSSLNEGOTIATION", "PGSSLCOMPRESSION", "PGSSLCERT", "PGSSLKEY", "PGSSLCERTMODE",
             "PGSSLROOTCERT", "PGSSLCRL", "PGSSLCRLDIR", "PGSSLSNI", "PGREQUIREPEER", "PGSSLMINPROTOCOLVERSION",
             "PGSSLMAXPROTOCOLVERSION", "PGGSSENCMODE", "PGGSSDELEGATION", "PGKRBSRVNAME", "PGGSSLIB",
             "PGCONNECT_TIMEOUT", "PGCLIENTENCODING", "PGTARGETSESSIONATTRS", "PGLOADBALANCEHOSTS", "PGDATESTYLE",
             "PGTZ", "PGGEQO", "PGLOCALEDIR", "PGOAUTHDEBUG")


class UnsafeTarget(poc.UnsafeTarget):
    """Refused before connecting (or before any write). Messages name the rule, never a value or a path.
    A subclass of the PoC's UnsafeTarget, so workspace_poc.sanitized_setup (which lets poc.UnsafeTarget through
    unchanged) passes it through without any change to that module."""


def expected_marker(instance: str) -> str:
    if not isinstance(instance, str) or not INSTANCE_RE.fullmatch(instance):
        raise UnsafeTarget("refused: the instance id is not 16 lowercase hex characters")
    return MARKER_PREFIX + instance


# ---------------------------------------------------------------- configuration
@dataclass(frozen=True)
class RtConfig:
    credential_dir: Path
    instance: str
    pooled: bool
    run_id: str = ""

    def passfile(self, kind: str) -> str:
        return str(self.credential_dir / PASSFILES[kind])

    def __repr__(self) -> str:  # no path in reprs or assertion output
        return f"RtConfig(instance={self.instance!r}, pooled={self.pooled}, run_id={self.run_id!r})"


def _flag(env: Mapping[str, str], name: str) -> bool:
    raw = (env.get(name) or "").strip()
    if not raw:
        return False
    if raw != "1":
        raise UnsafeTarget(f"refused: {name} must be exactly 1 (or unset)")
    return True


def _is_reparse_point(path: Path) -> bool:
    """A symlink, junction or any other reparse point (Windows), or a symlink elsewhere."""
    st = os.lstat(path)
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)) or stat.S_ISLNK(st.st_mode)


def _same_path(a: str | Path, b: str | Path) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def load_config(env: Mapping[str, str] = os.environ) -> Optional[RtConfig]:
    """None when the experiment is not enabled (the suite skips). Otherwise a fully validated RtConfig, or
    UnsafeTarget naming the failed rule. Reads only the five TEST_RT_* variables, LOCALAPPDATA, and the non-secret
    instance.id and current-run.id files; never a password file."""
    if not _flag(env, ENABLE_VAR):
        return None
    pooled = _flag(env, POOLED_VAR)
    present = sorted(v for v in LIBPQ_ENV if env.get(v) is not None)
    if present:
        raise UnsafeTarget("refused: libpq environment overrides are set (" + ", ".join(present) + "); run the "
                           "experiment with them unset")
    raw_dir, local = (env.get(DIR_VAR) or "").strip(), (env.get("LOCALAPPDATA") or "").strip()
    if not raw_dir:
        raise UnsafeTarget(f"refused: {DIR_VAR} is not set")
    if not local or not os.path.isabs(local):
        raise UnsafeTarget("refused: LOCALAPPDATA is not an absolute path")
    d = Path(raw_dir)
    if not d.is_absolute():
        raise UnsafeTarget(f"refused: {DIR_VAR} is not an absolute path")
    if not _same_path(d, Path(local) / CREDENTIAL_DIR_NAME):
        raise UnsafeTarget(f"refused: {DIR_VAR} is not the experiment's own directory (%LOCALAPPDATA%\\udyog-rt)")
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
    instance = (env.get(INSTANCE_VAR) or "").strip()
    if not INSTANCE_RE.fullmatch(instance):
        raise UnsafeTarget(f"refused: {INSTANCE_VAR} is not 16 lowercase hex characters")
    if not INSTANCE_RE.fullmatch(instance_file):
        raise UnsafeTarget("refused: instance.id is not 16 lowercase hex characters")
    if instance_file != instance:
        raise UnsafeTarget(f"refused: {INSTANCE_VAR} does not match the credential directory's instance.id")
    run_id = (env.get(RUN_VAR) or "").strip()
    if not RUN_RE.fullmatch(run_id) or not RUN_RE.fullmatch(run_file):
        raise UnsafeTarget(f"refused: {RUN_VAR} or {RUN_FILE} is not 16 lowercase hex characters")
    if run_id != run_file:
        raise UnsafeTarget(f"refused: {RUN_VAR} is not the latest invocation recorded in {RUN_FILE}")
    if run_id == instance:
        raise UnsafeTarget(f"refused: {RUN_VAR} must be a fresh id, not the instance id")
    return RtConfig(d, instance, pooled, run_id)


# ---------------------------------------------------------------- URLs (built from constants, validated per purpose)
# purpose -> (users, ports, databases, passfile kind or None for SYNTHETIC wrong-password probes)
PURPOSES: dict[str, tuple[frozenset, frozenset, frozenset, Optional[str]]] = {
    "admin": (frozenset({ADMIN}), frozenset({DIRECT_PORT}), frozenset({DATABASE}), "admin"),
    "runtime-direct": (frozenset({RUNTIME}), frozenset({DIRECT_PORT}), frozenset({DATABASE}), "runtime"),
    "runtime-pooled": (frozenset({RUNTIME}), frozenset({POOLED_PORT}), frozenset(POOL_ALIASES), "runtime"),
    "runtime-denied-db": (frozenset({RUNTIME}), frozenset({DIRECT_PORT}), frozenset(DENIED_DATABASES), "runtime"),
    "runtime-unlisted-alias": (frozenset({RUNTIME}), frozenset({POOLED_PORT}), frozenset({UNLISTED_POOLED_DB}),
                               "runtime"),
    "stats-console": (frozenset({STATS}), frozenset({POOLED_PORT}), frozenset({CONSOLE_DB}), "stats"),
    "stats-session": (frozenset({STATS}), frozenset({DIRECT_PORT, POOLED_PORT}), frozenset({DATABASE}), "stats"),
    "synthetic": (frozenset({RUNTIME, ADMIN}), frozenset({DIRECT_PORT, POOLED_PORT}),
                  frozenset({DATABASE, *POOL_ALIASES}), None),
}


def validate_url(u: URL, purpose: str, cfg: Optional[RtConfig] = None) -> None:
    """Refuse every URL except the exact shape this purpose allows. Messages name the rule, never the value."""
    if purpose not in PURPOSES:
        raise UnsafeTarget("refused: unknown connection purpose")
    users, ports, dbs, passkind = PURPOSES[purpose]
    problems = []
    if u.drivername != "postgresql+psycopg":
        problems.append("the driver must be postgresql+psycopg")
    if u.host != RT_HOST:
        problems.append(f"the host must be {RT_HOST}")
    if u.port not in ports:
        problems.append("the port is not allowed for this purpose")
    if u.database not in dbs:
        problems.append("the database is not allowed for this purpose")
    if u.username not in users:
        problems.append("the user is not allowed for this purpose")
    q = dict(u.query)
    if q.get("require_auth") != REQUIRE_AUTH:
        problems.append("require_auth=scram-sha-256 is required")
    if passkind is None:
        if set(q) != {"require_auth"}:
            problems.append("a synthetic probe takes no query parameter but require_auth")
        if not u.password:
            problems.append("a synthetic probe needs its generated wrong password")
    else:
        if set(q) != {"passfile", "require_auth"}:
            problems.append("only passfile and require_auth are accepted as query parameters")
        if u.password is not None:
            problems.append("no password may appear in a URL (the password file supplies it)")
        pf = q.get("passfile")
        if not isinstance(pf, str) or Path(pf).name != PASSFILES[passkind] or not Path(pf).is_absolute():
            problems.append("the password file is not this purpose's own file")
        elif cfg is not None and not _same_path(pf, cfg.passfile(passkind)):
            problems.append("the password file is not in the validated credential directory")
    if problems:
        raise UnsafeTarget(f"{purpose} target refused before connecting: " + "; ".join(problems) + ".")


def _url(cfg: RtConfig, purpose: str, user: str, port: int, database: str) -> URL:
    passkind = PURPOSES[purpose][3]
    u = URL.create("postgresql+psycopg", username=user, host=RT_HOST, port=port, database=database,
                   query={"passfile": cfg.passfile(passkind), "require_auth": REQUIRE_AUTH})
    validate_url(u, purpose, cfg)
    return u


def admin_url(cfg: RtConfig) -> URL:
    return _url(cfg, "admin", ADMIN, DIRECT_PORT, DATABASE)


def runtime_direct_url(cfg: RtConfig) -> URL:
    return _url(cfg, "runtime-direct", RUNTIME, DIRECT_PORT, DATABASE)


def runtime_pooled_url(cfg: RtConfig, alias: str) -> URL:
    if alias not in POOL_ALIASES:
        raise UnsafeTarget("refused pooled alias: not in the fixed allowlist")
    return _url(cfg, "runtime-pooled", RUNTIME, POOLED_PORT, alias)


def runtime_denied_db_url(cfg: RtConfig, database: str) -> URL:
    return _url(cfg, "runtime-denied-db", RUNTIME, DIRECT_PORT, database)


def runtime_unlisted_alias_url(cfg: RtConfig) -> URL:
    return _url(cfg, "runtime-unlisted-alias", RUNTIME, POOLED_PORT, UNLISTED_POOLED_DB)


def stats_console_url(cfg: RtConfig) -> URL:
    return _url(cfg, "stats-console", STATS, POOLED_PORT, CONSOLE_DB)


def stats_session_url(cfg: RtConfig, port: int) -> URL:
    return _url(cfg, "stats-session", STATS, port, DATABASE)


def synthetic_url(user: str, port: int, database: str) -> URL:
    """A deliberately WRONG, freshly generated password (never a real credential, never the admin's real password)."""
    u = URL.create("postgresql+psycopg", username=user, password="synthetic-" + secrets.token_hex(16), host=RT_HOST,
                   port=port, database=database, query={"require_auth": REQUIRE_AUTH})
    validate_url(u, "synthetic")
    return u


def _conninfo(u: URL) -> dict:
    """psycopg keyword arguments for an already-validated URL. Called inline only (never kept in a variable)."""
    kw = {"host": u.host, "port": u.port, "dbname": u.database, "user": u.username,
          "connect_timeout": CONNECT_TIMEOUT_S, **dict(u.query)}
    if u.password is not None:
        kw["password"] = u.password
    return kw


# ---------------------------------------------------------------- engines (PRODUCTION factories, unchanged)
def make_engine(purpose: str, url: URL, cfg: RtConfig, **pool) -> Engine:
    """admin -> wsg.make_admin_engine; everything else -> wsg.make_runtime_engine. Validated again here."""
    validate_url(url, purpose, cfg)
    factory = wsg.make_admin_engine if purpose == "admin" else wsg.make_runtime_engine
    return factory(url, connect_timeout=CONNECT_TIMEOUT_S, **pool)


# ---------------------------------------------------------------- target identity (read-only, before any write)
IDENTITY_SQL = text(
    "SELECT current_database()::text AS database, session_user::text AS su, current_user::text AS cu, "
    "inet_server_port() AS server_port, pg_postmaster_start_time()::text AS started, "
    "shobj_description(d.oid, 'pg_database') AS marker "
    "FROM pg_database d WHERE d.datname = current_database()")


@dataclass(frozen=True)
class Identity:
    database: str
    session_user: str
    current_user: str
    server_port: Optional[int]
    started: str
    marker: Optional[str]


def read_identity(engine: Engine) -> Identity:
    """One read-only transaction: no SET, no write."""
    with engine.connect() as c:
        with c.begin():
            r = c.execute(IDENTITY_SQL).mappings().one()
    return Identity(r["database"], r["su"], r["cu"], r["server_port"], r["started"], r["marker"])


def identity_problems(instance: str, got: Mapping[str, Identity], expected_users: Mapping[str, str]) -> list[str]:
    """Pure. Problems name the target and the component, never a value. The first target is the reference for the
    server start time (the admin target, read first)."""
    marker = expected_marker(instance)
    problems, started = [], None
    for name, idn in got.items():
        if idn.database != DATABASE:
            problems.append(f"{name}: not the experiment database")
        if idn.marker is None:
            problems.append(f"{name}: the identity marker is absent")
        elif idn.marker != marker:
            problems.append(f"{name}: the identity marker is not this instance's")
        if idn.server_port != SERVER_PORT:
            problems.append(f"{name}: unexpected server port")
        if idn.session_user != idn.current_user:
            problems.append(f"{name}: current_user differs from session_user (a role switch is in effect)")
        if idn.session_user != expected_users.get(name):
            problems.append(f"{name}: not the expected login role")
        if started is None:
            started = idn.started
        elif idn.started != started:
            problems.append(f"{name}: a different server (postmaster start time differs)")
    missing = sorted(set(expected_users) - set(got))
    if missing:
        problems.append("targets not verified: " + ", ".join(missing))
    return problems


def verify_targets(instance: str, readers: Mapping[str, Callable[[], Identity]],
                   expected_users: Mapping[str, str]) -> dict[str, Identity]:
    """Read every target's identity (in order; the admin first) and refuse on ANY problem. Reading is the first
    database operation on each target; nothing is written here or before this returns."""
    got: dict[str, Identity] = {}
    for name, read in readers.items():
        try:
            got[name] = read()
        except UnsafeTarget:
            raise
        except Exception as e:  # noqa: BLE001 - driver messages can quote targets
            raise UnsafeTarget(f"{name}: identity could not be read ({poc.safe_error(e)}). No experimental write "
                               "was made.") from None
    problems = identity_problems(instance, got, expected_users)
    if problems:
        raise UnsafeTarget("target verification failed: " + "; ".join(problems) + ". No experimental write was made.")
    return got


# ---------------------------------------------------------------- login probes (negative controls)
@dataclass(frozen=True)
class LoginOutcome:
    ok: bool
    category: Optional[str] = None  # a fixed category, never the driver message
    session_user: Optional[str] = None


# connection-time failures carry no SQLSTATE in psycopg (no result object), so the FATAL message is classified here
# into a fixed category and discarded; nothing of the message leaves this function.
_LOGIN_CATEGORIES = (
    ("connect-denied", re.compile(r"permission denied for database|does not have CONNECT privilege", re.I)),
    ("nologin", re.compile(r"is not permitted to log in", re.I)),
    ("pooler-server-login-failing", re.compile(r"server login has been failing|server login failed", re.I)),
    ("password-failed", re.compile(r"password authentication failed|SASL authentication failed|"
                                   r"SCRAM authentication failed", re.I)),
    ("no-such-database", re.compile(r"no such database|does not exist", re.I)),
    ("auth-not-scram", re.compile(r"authentication method requirement", re.I)),
    ("no-password", re.compile(r"no password supplied", re.I)),
)


def classify_login_error(message: str) -> str:
    for category, rx in _LOGIN_CATEGORIES:
        if rx.search(message or ""):
            return category
    return "other"


def attempt_login(url: URL, purpose: str, cfg: Optional[RtConfig] = None) -> LoginOutcome:
    validate_url(url, purpose, cfg)
    try:
        conn = psycopg.connect(**_conninfo(url), autocommit=True, prepare_threshold=None)
    except psycopg.Error as e:
        return LoginOutcome(False, classify_login_error(str(e)))
    try:
        su = conn.execute("SELECT session_user::text").fetchone()[0]
    finally:
        conn.close()
    return LoginOutcome(True, None, su)


# ---------------------------------------------------------------- PgBouncer stats console (read-only)
CONSOLE_COMMANDS = frozenset({"SHOW VERSION", "SHOW CONFIG", "SHOW DATABASES", "SHOW POOLS", "SHOW SERVERS",
                              "SHOW CLIENTS", "SHOW USERS"})
REFUSAL_PROBE = "RELOAD"  # an admin-only console command; a stats user must be refused (harmless if it were not)


class ConsoleError(RuntimeError):
    """Never carries a driver message."""


@contextmanager
def console(cfg: RtConfig) -> Iterator[Callable[[str], list[dict]]]:
    u = stats_console_url(cfg)
    try:
        conn = psycopg.connect(**_conninfo(u), autocommit=True, prepare_threshold=None,
                               cursor_factory=psycopg.ClientCursor)
    except psycopg.Error as e:
        raise ConsoleError(f"could not open the PgBouncer stats console ({classify_login_error(str(e))})") from None

    def show(command: str) -> list[dict]:
        if command not in CONSOLE_COMMANDS:
            raise ValueError("refused console command: not in the read-only allowlist")
        try:
            cur = conn.execute(command)
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]
        except psycopg.Error as e:
            raise ConsoleError(f"the console refused {command} ({poc.safe_error(e)})") from None
    try:
        yield show
    finally:
        conn.close()


def console_refuses_admin_command(cfg: RtConfig) -> bool:
    """True if the stats user's console session refuses REFUSAL_PROBE."""
    u = stats_console_url(cfg)
    conn = psycopg.connect(**_conninfo(u), autocommit=True, prepare_threshold=None,
                           cursor_factory=psycopg.ClientCursor)
    try:
        conn.execute(REFUSAL_PROBE)
        return False
    except psycopg.Error:
        return True
    finally:
        conn.close()


# ---------------------------------------------------------------- no role-switch simulation (positive engines)
_ROLE_SWITCH = re.compile(r"(SET( SESSION| LOCAL)? ROLE|RESET ROLE|SET( SESSION)? SESSION AUTHORIZATION|"
                          r"RESET SESSION AUTHORIZATION)\b")
_SET_CONFIG_ROLE = re.compile(r"SET_CONFIG\s*\(\s*'(ROLE|SESSION_AUTHORIZATION)'", re.I)


def is_role_switch(sql: str) -> bool:
    for raw, masked in poc._Scan.statements(sql or ""):
        norm = " ".join(masked.split()).upper()
        if _ROLE_SWITCH.match(norm) or _SET_CONFIG_ROLE.search(raw):
            return True
    return False


class RoleSwitchWatch:
    """before_cursor_execute on every POSITIVE runtime engine: counts statements and role switches (no text kept)."""

    def __init__(self):
        self.count, self.switches, self._lock = 0, 0, threading.Lock()

    def attach(self, engine: Engine) -> "RoleSwitchWatch":
        event.listen(engine, "before_cursor_execute", self._on)
        return self

    def _on(self, _c, _cur, statement, _p, _ctx, _many) -> None:
        hit = is_role_switch(statement)
        with self._lock:
            self.count += 1
            self.switches += int(hit)


SIMULATION_LISTENER_NAMES = frozenset({"_set_local_role"})  # test_workspace_storage_pg.simulate_role's listener


def simulation_listeners(engine: Engine) -> list[str]:
    """Names of begin listeners that are the 5.3a role SIMULATION. Other begin listeners (audits) are allowed."""
    return sorted(getattr(fn, "__name__", "?") for fn in engine.dispatch.begin
                  if getattr(fn, "__name__", "") in SIMULATION_LISTENER_NAMES)


# ---------------------------------------------------------------- worker safety (one registry: workspace_poc._WORKERS)
DISPOSAL_REFUSED: list = []  # (engine name, worker names): diagnostics, never cleared
JOIN_TIMEOUTS: list = []  # names of RegisteredThreads whose join() returned while still alive; never cleared


class WorkerJoinTimeout(AssertionError):
    """An unbounded join in a reused test timed out: the worker is still running (and still registered)."""


def live_worker_names() -> list[str]:
    return sorted(t.name for t in poc.live_workers())


class RegisteredThread(threading.Thread):
    """A drop-in threading.Thread for REUSED tests that start raw threads (test_store_contract.py does, with unbounded
    join()). It registers in the shared registry (workspace_poc._WORKERS) from start() until its target really returns,
    is a daemon (a stuck thread cannot hang interpreter exit), and bounds join(): join() with no timeout waits at most
    DEFAULT_JOIN_S. A join that times out is NOT termination: the thread stays registered, so disposal and tracked
    drops keep refusing, and the reused test's own result assertions fail."""
    DEFAULT_JOIN_S = 120.0

    def __init__(self, *args, **kwargs):
        kwargs["daemon"] = True
        super().__init__(*args, **kwargs)

    def start(self) -> None:
        with poc._WORKERS_LOCK:
            poc._WORKERS.add(self)
        try:
            super().start()
        except BaseException:
            with poc._WORKERS_LOCK:
                poc._WORKERS.discard(self)
            raise

    def run(self) -> None:
        try:
            super().run()
        finally:
            with poc._WORKERS_LOCK:
                poc._WORKERS.discard(self)

    def join(self, timeout: Optional[float] = None) -> None:
        """The reused test's own timeout is kept (capped). A join that the caller made UNBOUNDED and that times out
        raises WorkerJoinTimeout, so the reused test fails at that line instead of continuing on partial results;
        every timed-out join (bounded or not) is recorded in JOIN_TIMEOUTS. Neither is proof of completion."""
        super().join(self.DEFAULT_JOIN_S if timeout is None else min(timeout, self.DEFAULT_JOIN_S))
        if self.is_alive():
            JOIN_TIMEOUTS.append(self.name)
            if timeout is None:
                raise WorkerJoinTimeout(f"registered worker {self.name!r} still running after "
                                        f"{self.DEFAULT_JOIN_S:g}s (an unbounded join in a reused test)")


def registered_threading_namespace():
    """A stand-in for the `threading` module inside ONE reused test module's globals (monkeypatched, then undone):
    everything is the real threading module except Thread."""
    import types
    ns = types.SimpleNamespace(**{k: getattr(threading, k) for k in dir(threading) if not k.startswith("__")})
    ns.Thread = RegisteredThread
    return ns


def guard_disposal(engines: Mapping[str, Engine], quiesce_s: float = QUIESCE_S) -> None:
    """Wrap dispose() on each engine (idempotent): while a registered worker is alive after ONE bounded wait, the
    engine is NOT disposed (RuntimeWarning naming the workers); otherwise the original dispose() runs."""
    for name, engine in engines.items():
        if getattr(engine, "_rt53c3a_guarded", False):
            continue
        original = engine.dispose

        def guarded(*args, _orig=original, _name=name, **kwargs):
            if poc.quiesce_workers(quiesce_s):
                names = live_worker_names()
                DISPOSAL_REFUSED.append((_name, names))
                warnings.warn(f"engine {_name!r} NOT disposed: registered worker(s) still running {names}",
                              RuntimeWarning, stacklevel=2)
                return None
            return _orig(*args, **kwargs)
        engine.dispose = guarded
        engine._rt53c3a_guarded = True


@dataclass
class CleanupReport:
    status: str  # "clean" | "deferred" (workers alive: nothing disposed or dropped) | "failed" (drops failed)
    live_workers: list = field(default_factory=list)
    disposed: list = field(default_factory=list)
    not_disposed: list = field(default_factory=list)
    drop_failures: list = field(default_factory=list)
    tracked_left: int = 0
    instance: str = ""
    run_id: str = ""  # the invocation this report belongs to (teardown requires it to equal current-run.id)
    join_timeouts: list = field(default_factory=list)
    pid: int = 0
    finished_at: str = ""


def _tracked_count(tracker) -> int:
    if tracker is None:
        return 0
    return len(getattr(tracker, "schemas", ())) + len(getattr(tracker, "controls", ())) + \
        len(getattr(tracker, "roles", ()))


def cleanup_environment(engines: Mapping[str, Engine], admin: Optional[Engine], tracker, *,
                        quiesce_s: float = QUIESCE_S, instance: str = "", run_id: str = "",
                        join_timeouts_from: int = 0) -> CleanupReport:
    """Bounded quiesce (ONE deadline) -> if any registered worker is alive: dispose NOTHING, drop NOTHING, report
    "deferred" with the worker names. Otherwise: dispose the runtime engines, then tracked drops on the admin engine
    (PooledTracker refuses again if a worker appeared), then dispose the admin engine. This gate is independent of any
    test's own assertions: a live registered worker always prevents "clean"."""
    base = dict(instance=instance, run_id=run_id, join_timeouts=list(JOIN_TIMEOUTS[join_timeouts_from:]),
                pid=os.getpid(), finished_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    if poc.quiesce_workers(quiesce_s):
        return CleanupReport("deferred", live_worker_names(), [], sorted([*engines, *(["admin"] if admin else [])]),
                             [], _tracked_count(tracker), **base)
    disposed, not_disposed = [], []
    for name, e in engines.items():
        try:
            e.dispose()
            disposed.append(name)
        except Exception as err:  # noqa: BLE001
            not_disposed.append(f"{name} ({type(err).__name__})")
    failures = list(tracker.drop_all()) if tracker is not None else []
    if admin is not None:
        admin.dispose()
        disposed.append("admin")
    status = "clean" if not failures and not not_disposed and not live_worker_names() else "failed"
    return CleanupReport(status, live_worker_names(), disposed, not_disposed, failures, _tracked_count(tracker),
                         **base)


def stale_report_problem(cfg: RtConfig) -> Optional[str]:
    """A cleanup report already in the directory belongs to an EARLIER invocation: the wrapper must archive it before
    starting a run, so an old "clean" report can never vouch for this one."""
    if (cfg.credential_dir / CLEANUP_REPORT_FILE).exists():
        return (f"refused: an earlier invocation's {CLEANUP_REPORT_FILE} is still in the experiment directory; the "
                "validation wrapper archives it before each run")
    return None


def write_cleanup_report(cfg: RtConfig, report: CleanupReport) -> bool:
    """Non-secret JSON in the experiment directory, written atomically, and ONLY while this invocation is still the
    latest one recorded in current-run.id (otherwise nothing is written and False is returned). Teardown requires
    status "clean" AND run_id == current-run.id."""
    d = cfg.credential_dir
    try:
        latest = (d / RUN_FILE).read_text(encoding="ascii", errors="replace").strip()
    except OSError:
        return False
    if not cfg.run_id or report.run_id != cfg.run_id or latest != cfg.run_id:
        return False
    tmp = d / (CLEANUP_REPORT_FILE + ".tmp")
    tmp.write_text(json.dumps(asdict(report), indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, d / CLEANUP_REPORT_FILE)
    return True


# ---------------------------------------------------------------- the environment
POSITIVE_RUNTIMES = {  # name -> (purpose, alias or None, pool kwargs); all log in AS udyog_rt_runtime
    "direct": ("runtime-direct", None, {"pool_size": 3, "max_overflow": 2, "pool_timeout": 30}),
    "four": ("runtime-pooled", "udyog_rt", {"pool_size": 5, "max_overflow": 10, "pool_timeout": 30}),
    "single": ("runtime-pooled", "udyog_rt_single", {"pool_size": 5, "max_overflow": 10, "pool_timeout": 30}),
    "single_one": ("runtime-pooled", "udyog_rt_single", {"pool_size": 1, "max_overflow": 0, "pool_timeout": 20}),
    "sweep_four": ("runtime-pooled", "udyog_rt", {"pool_size": 5, "max_overflow": 10, "pool_timeout": 30}),
    "sweep_single": ("runtime-pooled", "udyog_rt_single", {"pool_size": 5, "max_overflow": 10, "pool_timeout": 30}),
}
POOLED_NAMES = frozenset(n for n, spec in POSITIVE_RUNTIMES.items() if spec[0] == "runtime-pooled")
IDENTITY_TARGETS = {"admin": "admin", "direct": "direct", "four": "four", "single": "single"}  # identity name -> engine


def runtime_url_for(cfg: RtConfig, name: str) -> URL:
    purpose, alias, _kw = POSITIVE_RUNTIMES[name]
    return runtime_direct_url(cfg) if alias is None else runtime_pooled_url(cfg, alias)


@dataclass
class RtEnv:
    cfg: RtConfig
    admin: Engine
    tracker: object
    runtimes: dict
    identities: dict
    recorder: poc.StatementRecorder
    driver_audit: poc.DriverSettingsAudit
    role_watch: RoleSwitchWatch
    ddl: object
    hygiene_before: dict = field(default_factory=dict)
    report: Optional[CleanupReport] = None

    @property
    def pooled(self) -> bool:
        return self.cfg.pooled

    def probe_engine(self, name: str) -> Engine:
        """A NEW, UNWATCHED NullPool runtime engine for deliberate failing probes (caller disposes). Same login."""
        return make_engine(POSITIVE_RUNTIMES[name][0], runtime_url_for(self.cfg, name), self.cfg, nullpool=True)

    def extra_runtime_engine(self, name: str, **pool) -> Engine:
        """A new, WATCHED runtime engine for positive work (caller disposes)."""
        e = make_engine(POSITIVE_RUNTIMES[name][0], runtime_url_for(self.cfg, name), self.cfg, **pool)
        _watch(self, e)
        return e


def _watch(env_or_parts, engine: Engine) -> None:
    env_or_parts.driver_audit.attach(engine)
    env_or_parts.recorder.attach(engine)
    env_or_parts.role_watch.attach(engine)
    env_or_parts.ddl.attach(engine)


@contextmanager
def open_environment(cfg: RtConfig, *, engine_factory: Callable[..., Engine] = make_engine,
                     identity_reader: Callable[[Engine], Identity] = read_identity,
                     tracker_factory: Callable[[Engine], object] = poc.PooledTracker,
                     ddl_factory: Optional[Callable[[], object]] = None,
                     quiesce_s: float = QUIESCE_S) -> Iterator[RtEnv]:
    """Order: every URL validated -> engines created (no connection) -> identity read FIRST on the admin, then each
    runtime target, and verified (UnsafeTarget, nothing written) -> only then the tracker exists and tests may write.
    Pooled engines and checks exist only when cfg.pooled. Cleanup: cleanup_environment (worker-gated), report written,
    and the fixture asserts status "clean"."""
    stale = stale_report_problem(cfg)  # before anything exists: the old report is left untouched for the wrapper
    if stale:
        raise UnsafeTarget(stale)
    joins_at_start = len(JOIN_TIMEOUTS)
    names = [n for n in POSITIVE_RUNTIMES if cfg.pooled or n not in POOLED_NAMES]
    urls = {"admin": admin_url(cfg), **{n: runtime_url_for(cfg, n) for n in names}}  # validates every target first
    engines: dict = {}
    admin = None
    tracker = None
    env: Optional[RtEnv] = None
    try:
        admin = engine_factory("admin", urls["admin"], cfg, pool_size=3, max_overflow=2, pool_timeout=30)
        for n in names:
            engines[n] = engine_factory(POSITIVE_RUNTIMES[n][0], urls[n], cfg, **POSITIVE_RUNTIMES[n][2])
        targets = {k: v for k, v in IDENTITY_TARGETS.items() if v == "admin" or v in engines}
        readers = {k: (lambda e=(admin if v == "admin" else engines[v]): identity_reader(e))
                   for k, v in targets.items()}
        expected = {k: (ADMIN if v == "admin" else RUNTIME) for k, v in targets.items()}
        identities = verify_targets(cfg.instance, readers, expected)
        guard_disposal(engines, quiesce_s)  # before any worker can exist
        if ddl_factory is None:
            from api.tests.test_workspace_storage_pg import DdlWatch  # the accepted 5.3a DDL watch, unchanged
            ddl_factory = DdlWatch
        parts = RtEnv(cfg, admin, None, engines, identities, poc.StatementRecorder(), poc.DriverSettingsAudit(),
                      RoleSwitchWatch(), ddl_factory())
        for e in engines.values():
            _watch(parts, e)
        tracker = tracker_factory(admin)  # first object that can write: only after verification
        parts.tracker = tracker
        env = parts
        yield env
    finally:
        report = cleanup_environment(engines, admin, tracker, quiesce_s=quiesce_s, instance=cfg.instance,
                                     run_id=cfg.run_id, join_timeouts_from=joins_at_start)
        if env is not None:
            env.report = report
        try:
            write_cleanup_report(cfg, report)
        except OSError:
            pass  # the fixture's own assertion still reports the outcome

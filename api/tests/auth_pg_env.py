"""Batch 5.4f: test-only harness for the GENUINE control-plane / authentication acceptance. OWNER: Tarang.

NOT PRODUCTION CODE. A separate, disposable PostgreSQL 16 + PgBouncer 1.26.1 environment (udyogsaathi-pg-auth on
127.0.0.1:55434, udyogsaathi-pgbouncer-auth on 127.0.0.1:56434, database udyog_auth, network udyog-auth-net),
provisioned by api/tests/auth_pg_provision.py. The 5.2 PoC environment (udyog_poc, 55432/56432) and the earlier
5.3c.3a/b environments are never read, named or reachable from here: different constants, opt-in and credential
directory. It reuses the accepted safeguards instead of new ones: rt_env (configuration rules, libpq environment
refusal, reparse-point checks, identity SQL, the cleanup-report file protocol) and workspace_poc (the ONE worker
registry, busy probes, release_hosted_runtime, guard_engine_disposal).

Roles (each logs in with its OWN password over SCRAM; no SET ROLE substitute anywhere in a positive path):
  udyog_auth_admin    bootstrap superuser, owner; DIRECT connection only (migrations, operator writes, DDL, audits)
  udyog_auth_control  LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT, search_path ''
  udyog_auth_runtime  the same attributes (the workspace runtime role)
  udyog_auth_leaky    NOLOGIN group, used only to prove that privileges reachable through membership are detected
PUBLIC has no CONNECT/TEMPORARY on any database and no CREATE on public.

Opt-in and configuration (validated BEFORE any engine exists; never DATABASE_URL, .env or a URL from the environment):
  TEST_AUTH_PG_ENABLED=1         unset/empty = the suite skips; any other value = refused (fails, never skips)
  TEST_AUTH_PG_POOLED_ENABLED=1  optional; unset/empty = pooled cases skip; any other value = refused
  TEST_AUTH_PG_CREDENTIAL_DIR    exactly %LOCALAPPDATA%\\udyog-auth: a plain directory (no link, junction or reparse
                                 point) holding admin.pgpass, control.pgpass, runtime.pgpass, instance.id, current-run.id
  TEST_AUTH_PG_INSTANCE          16 lowercase hex = instance.id = the database marker (checked on the server)
  TEST_AUTH_PG_RUN_ID            16 lowercase hex = current-run.id (written by the provisioning script's `run`)
  The libpq PG* overrides and DATABASE_URL (except the conftest's exact ""), STORAGE_MODE, TEST_POSTGRES_URL and the
  operator CLI's *_DATABASE_URL variables must be unset.

Destructive cleanup is tracked and verified: a schema is dropped only if THIS invocation created it (the environment
is proven fresh before the first write, and every schema it creates is marked with this run's id at once), its owner
is the administrator, its marker is this run's, and it contains only the expected relations. A drop never waits
unboundedly (lock_timeout), never terminates a backend and never runs while a registered worker or busy probe is
active or an engine disposal is unresolved: then cleanup is DEFERRED and reported, never forced.
"""
from __future__ import annotations

import os
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Mapping, Optional

import psycopg
from sqlalchemy import text
from sqlalchemy.engine import URL, Engine

import api.authorization_sql as az
import api.control_plane as cp
import api.workspace_storage as wsg
from api.store_sql import WorkspaceSchema, workspace_tables
from api.tests import rt_env as rt
from api.tests import workspace_poc as poc

# ---------------------------------------------------------------- constants (never another environment's)
HOST = "127.0.0.1"
DIRECT_PORT, POOLED_PORT, SERVER_PORT = 55434, 56434, 5432
DATABASE = "udyog_auth"
POOL_ALIASES = {"udyog_auth": 4, "udyog_auth_single": 1}
ADMIN, CONTROL, RUNTIME, LEAKY = "udyog_auth_admin", "udyog_auth_control", "udyog_auth_runtime", "udyog_auth_leaky"
OWNER = "udyog_auth_owner"  # 5.5: the NON-superuser provisioning role (owns the control and workspace schemas)
EXPECTED_ROLES = (ADMIN, CONTROL, LEAKY, OWNER, RUNTIME)  # sorted, pg_* excluded
EXPERIMENT = "batch-5.4f"
MARKER_PREFIX = "udyogsaathi-auth " + EXPERIMENT + " instance="
SCHEMA_MARK_PREFIX = "udyogsaathi-auth " + EXPERIMENT + " run="
HEX16 = re.compile(r"[0-9a-f]{16}")
CREDENTIAL_DIR_NAME = "udyog-auth"
PASSFILES = {"admin": "admin.pgpass", "control": "control.pgpass", "runtime": "runtime.pgpass",
             "owner": "owner.pgpass"}
INSTANCE_FILE, RUN_FILE, CLEANUP_REPORT_FILE = rt.INSTANCE_FILE, rt.RUN_FILE, rt.CLEANUP_REPORT_FILE
REQUIRE_AUTH = "scram-sha-256"
CONNECT_TIMEOUT_S = 10
QUIESCE_S = 60.0
LOCK_TIMEOUT = "15s"
INI_PATH = Path(__file__).with_name("pgbouncer_auth.ini")

ENABLE_VAR, POOLED_VAR = "TEST_AUTH_PG_ENABLED", "TEST_AUTH_PG_POOLED_ENABLED"
DIR_VAR, INSTANCE_VAR, RUN_VAR = "TEST_AUTH_PG_CREDENTIAL_DIR", "TEST_AUTH_PG_INSTANCE", "TEST_AUTH_PG_RUN_ID"
FORBIDDEN_ENV = (*rt.LIBPQ_ENV, "DATABASE_URL", "STORAGE_MODE", "TEST_POSTGRES_URL", "TEST_PGBOUNCER_ENABLED",
                 "CONTROL_ADMIN_DATABASE_URL", "CONTROL_RUNTIME_DATABASE_URL", "WORKSPACE_RUNTIME_DATABASE_URL")
CONFTEST_EMPTY = {"DATABASE_URL": ""}  # api/tests/conftest.py sets exactly this for every test: no database


class UnsafeTarget(poc.UnsafeTarget):
    """Refused before connecting, before a write, or before a destructive step. Messages never carry a value or path."""


def expected_marker(instance: str) -> str:
    if not isinstance(instance, str) or not HEX16.fullmatch(instance):
        raise UnsafeTarget("refused: the instance id is not 16 lowercase hex characters")
    return MARKER_PREFIX + instance


def schema_marker(run_id: str) -> str:
    if not isinstance(run_id, str) or not HEX16.fullmatch(run_id):
        raise UnsafeTarget("refused: the run id is not 16 lowercase hex characters")
    return SCHEMA_MARK_PREFIX + run_id


# ---------------------------------------------------------------- configuration
@dataclass(frozen=True)
class AuthConfig:
    credential_dir: Path
    instance: str
    pooled: bool
    run_id: str = ""

    def passfile(self, kind: str) -> str:
        return str(self.credential_dir / PASSFILES[kind])

    def __repr__(self) -> str:  # no path in reprs or assertion output
        return f"AuthConfig(instance={self.instance!r}, pooled={self.pooled}, run_id={self.run_id!r})"


def forbidden_env_present(env: Mapping[str, str]) -> list[str]:
    """Names (never values) of forbidden variables present. The conftest's exact DATABASE_URL="" is tolerated."""
    return sorted(n for n in FORBIDDEN_ENV if env.get(n) is not None and CONFTEST_EMPTY.get(n) != env.get(n))


def _flag(env: Mapping[str, str], name: str) -> bool:
    raw = (env.get(name) or "").strip()
    if not raw:
        return False
    if raw != "1":
        raise UnsafeTarget(f"refused: {name} must be exactly 1 (or unset)")
    return True


def requested(env: Mapping[str, str] = os.environ) -> bool:
    """Collection-time switch only (non-empty). load_config then validates strictly and FAILS on anything malformed."""
    return bool((env.get(ENABLE_VAR) or "").strip())


def load_config(env: Mapping[str, str] = os.environ) -> Optional[AuthConfig]:
    """None when not enabled. Otherwise a fully validated AuthConfig, or UnsafeTarget naming the failed rule. Reads
    only the TEST_AUTH_PG_* variables, LOCALAPPDATA and the non-secret instance.id / current-run.id; never a password
    file."""
    if not _flag(env, ENABLE_VAR):
        return None
    pooled = _flag(env, POOLED_VAR)
    present = forbidden_env_present(env)
    if present:
        raise UnsafeTarget("refused: forbidden variables are set (" + ", ".join(present) + "); unset them")
    raw_dir, local = (env.get(DIR_VAR) or "").strip(), (env.get("LOCALAPPDATA") or "").strip()
    if not raw_dir:
        raise UnsafeTarget(f"refused: {DIR_VAR} is not set")
    if not local or not os.path.isabs(local):
        raise UnsafeTarget("refused: LOCALAPPDATA is not an absolute path")
    d = Path(raw_dir)
    if not d.is_absolute() or not rt._same_path(d, Path(local) / CREDENTIAL_DIR_NAME):
        raise UnsafeTarget(f"refused: {DIR_VAR} is not the experiment's own directory (%LOCALAPPDATA%\\udyog-auth)")
    try:
        if not d.is_dir() or rt._is_reparse_point(d):
            raise UnsafeTarget(f"refused: {DIR_VAR} is not a plain directory (missing, or a link or junction)")
        if not rt._same_path(os.path.realpath(d), d):
            raise UnsafeTarget(f"refused: {DIR_VAR} resolves somewhere else (a link or junction in its path)")
        for name in (*PASSFILES.values(), INSTANCE_FILE, RUN_FILE):
            f = d / name
            if not f.is_file() or rt._is_reparse_point(f):
                raise UnsafeTarget(f"refused: the credential directory lacks a plain {name}")
        instance_file = (d / INSTANCE_FILE).read_text(encoding="ascii", errors="replace").strip()
        run_file = (d / RUN_FILE).read_text(encoding="ascii", errors="replace").strip()
    except OSError:
        raise UnsafeTarget(f"refused: {DIR_VAR} could not be inspected") from None
    instance = (env.get(INSTANCE_VAR) or "").strip()
    if not HEX16.fullmatch(instance) or instance_file != instance:
        raise UnsafeTarget(f"refused: {INSTANCE_VAR} is malformed or does not match instance.id")
    run_id = (env.get(RUN_VAR) or "").strip()
    if not HEX16.fullmatch(run_id) or run_file != run_id:
        raise UnsafeTarget(f"refused: {RUN_VAR} is malformed or is not the latest invocation in {RUN_FILE}")
    if run_id == instance:
        raise UnsafeTarget(f"refused: {RUN_VAR} must be a fresh id, not the instance id")
    return AuthConfig(d, instance, pooled, run_id)


# ---------------------------------------------------------------- URLs (built from constants, validated per purpose)
# purpose -> (user, ports, databases, passfile kind). Administrator: DIRECT only (never through the pooler).
PURPOSES: dict[str, tuple[str, frozenset, frozenset, str]] = {
    "admin": (ADMIN, frozenset({DIRECT_PORT}), frozenset({DATABASE}), "admin"),
    "owner": (OWNER, frozenset({DIRECT_PORT}), frozenset({DATABASE}), "owner"),  # 5.5: DIRECT only, like admin
    "control-direct": (CONTROL, frozenset({DIRECT_PORT}), frozenset({DATABASE}), "control"),
    "control-pooled": (CONTROL, frozenset({POOLED_PORT}), frozenset(POOL_ALIASES), "control"),
    "runtime-direct": (RUNTIME, frozenset({DIRECT_PORT}), frozenset({DATABASE}), "runtime"),
    "runtime-pooled": (RUNTIME, frozenset({POOLED_PORT}), frozenset(POOL_ALIASES), "runtime"),
}
FACTORIES = {"admin": wsg.make_admin_engine, "owner": wsg.make_admin_engine, "control": cp.make_control_engine,
             "runtime": wsg.make_runtime_engine}


def validate_url(u: URL, purpose: str, cfg: Optional[AuthConfig] = None) -> None:
    if purpose not in PURPOSES:
        raise UnsafeTarget("refused: unknown connection purpose")
    user, ports, dbs, passkind = PURPOSES[purpose]
    problems = []
    if u.drivername != "postgresql+psycopg":
        problems.append("the driver must be postgresql+psycopg")
    if u.host != HOST:
        problems.append(f"the host must be {HOST}")
    if u.port not in ports:
        problems.append("the port is not allowed for this purpose")
    if u.database not in dbs:
        problems.append("the database is not allowed for this purpose")
    if u.username != user:
        problems.append("the user is not allowed for this purpose")
    if u.password is not None:
        problems.append("no password may appear in a URL (the password file supplies it)")
    q = dict(u.query)
    if set(q) != {"passfile", "require_auth"} or q.get("require_auth") != REQUIRE_AUTH:
        problems.append("exactly passfile and require_auth=scram-sha-256 are required as query parameters")
    pf = q.get("passfile")
    if not isinstance(pf, str) or Path(pf).name != PASSFILES[passkind] or not Path(pf).is_absolute():
        problems.append("the password file is not this purpose's own file")
    elif cfg is not None and not rt._same_path(pf, cfg.passfile(passkind)):
        problems.append("the password file is not in the validated credential directory")
    if problems:
        raise UnsafeTarget(f"{purpose} target refused before connecting: " + "; ".join(problems) + ".")


def url_for(cfg: AuthConfig, purpose: str, alias: Optional[str] = None) -> URL:
    user, ports, _dbs, passkind = PURPOSES[purpose]
    pooled = purpose.endswith("-pooled")
    if pooled and alias not in POOL_ALIASES:
        raise UnsafeTarget("refused pooled alias: not in the fixed allowlist")
    u = URL.create("postgresql+psycopg", username=user, host=HOST, port=POOLED_PORT if pooled else DIRECT_PORT,
                   database=alias if pooled else DATABASE,
                   query={"passfile": cfg.passfile(passkind), "require_auth": REQUIRE_AUTH})
    validate_url(u, purpose, cfg)
    return u


def make_engine(cfg: AuthConfig, purpose: str, alias: Optional[str] = None, **pool) -> Engine:
    """The PRODUCTION factory for the purpose's role (admin / control / runtime), on a validated URL."""
    u = url_for(cfg, purpose, alias)
    kind = purpose.split("-")[0]
    return FACTORIES[kind](u, connect_timeout=CONNECT_TIMEOUT_S, **pool)


def raw_connect(cfg: AuthConfig, purpose: str, alias: Optional[str] = None) -> psycopg.Connection:
    """A raw autocommit psycopg connection on a validated URL (pooling-mode probes only). Caller closes."""
    u = url_for(cfg, purpose, alias)
    return psycopg.connect(host=u.host, port=u.port, dbname=u.database, user=u.username,
                           connect_timeout=CONNECT_TIMEOUT_S, autocommit=True, prepare_threshold=None,
                           **dict(u.query))


# ---------------------------------------------------------------- identity (read-only, before any write)
def identity_problems(instance: str, got: Mapping[str, rt.Identity], expected_users: Mapping[str, str]) -> list[str]:
    """Pure. Problems name the target and the component, never a value. The first target (the administrator) is the
    reference for the server start time."""
    marker, problems, started = expected_marker(instance), [], None
    for name, idn in got.items():
        if idn.database != DATABASE:
            problems.append(f"{name}: not the experiment database")
        if idn.marker != marker:
            problems.append(f"{name}: the identity marker is absent or not this instance's")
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


def verify_identities(instance: str, engines: Mapping[str, Engine], expected_users: Mapping[str, str]) -> dict:
    got = {}
    for name, engine in engines.items():
        try:
            got[name] = rt.read_identity(engine)
        except Exception as e:  # noqa: BLE001 - driver messages can quote targets
            raise UnsafeTarget(f"{name}: identity could not be read ({poc.safe_error(e)}). No write was made.") from None
    problems = identity_problems(instance, got, expected_users)
    if problems:
        raise UnsafeTarget("target verification failed: " + "; ".join(problems) + ". No write was made.")
    return got


# ---------------------------------------------------------------- freshness and role configuration (admin, read-only)
FRESH_SQL = text("""
SELECT (SELECT count(*) FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname NOT IN ('public', 'information_schema'))
         AS extra_schemas,
       (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public')
         AS public_relations,
       (SELECT string_agg(rolname::text, ',' ORDER BY rolname) FROM pg_roles WHERE rolname !~ '^pg_') AS roles,
       (SELECT string_agg(datname::text, ',' ORDER BY datname) FROM pg_database) AS databases,
       (SELECT count(*) FROM pg_prepared_xacts) AS prepared,
       (SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member
         WHERE r.rolname IN (:control, :runtime, :owner)) AS memberships
""")

ROLE_SQL = text("""
SELECT r.rolname::text AS name, r.rolcanlogin, r.rolsuper, r.rolcreatedb, r.rolcreaterole, r.rolreplication,
       r.rolbypassrls, r.rolinherit,
       has_database_privilege(r.oid, :db, 'TEMPORARY') AS db_temp,
       has_database_privilege(r.oid, :db, 'CREATE') AS db_create,
       has_database_privilege(r.oid, :db, 'CONNECT') AS db_connect,
       has_database_privilege(r.oid, 'postgres', 'CONNECT') AS postgres_connect,
       has_schema_privilege(r.oid, 'public', 'CREATE') AS public_create,
       (SELECT array_to_string(s.setconfig, ',') FROM pg_db_role_setting s
         WHERE s.setrole = r.oid AND s.setdatabase = (SELECT oid FROM pg_database WHERE datname = :db)) AS settings
  FROM pg_roles r WHERE r.rolname IN (:control, :runtime, :leaky, :owner) ORDER BY r.rolname
""")


def fresh_problems(f: Mapping) -> list[str]:
    """Pure: the database must be exactly as provisioned (nothing from an earlier invocation, no adoption)."""
    p = []
    if f["extra_schemas"]:
        p.append("unexpected schemas exist (an earlier invocation's leftovers are never adopted)")
    if f["public_relations"]:
        p.append("relations exist in public")
    if f["roles"] != ",".join(EXPECTED_ROLES):
        p.append("the role set is not exactly the provisioned one")
    if f["databases"] != ",".join(sorted(("postgres", "template0", "template1", DATABASE))):
        p.append("the database set is not exactly the provisioned one")
    if f["prepared"]:
        p.append("prepared transactions exist")
    if f["memberships"]:
        p.append("the control or runtime role is a member of another role")
    return p


def role_problems(rows: list[Mapping]) -> list[str]:
    """Pure: the restricted roles' attributes and database-level privileges (effective, PUBLIC included)."""
    p, by = [], {r["name"]: r for r in rows}
    for name in (CONTROL, RUNTIME, LEAKY):
        r = by.get(name)
        if r is None:
            p.append(f"{name}: missing")
            continue
        for key in ("rolsuper", "rolcreatedb", "rolcreaterole", "rolreplication", "rolbypassrls", "db_temp",
                    "db_create", "postgres_connect", "public_create"):
            if r[key]:
                p.append(f"{name}: {key} must be false")
        if name == LEAKY:
            if r["rolcanlogin"] or r["db_connect"]:
                p.append(f"{name}: must not be able to log in or connect")
            continue
        if not r["rolcanlogin"] or not r["db_connect"]:
            p.append(f"{name}: must log in and connect to the experiment database")
        if r["settings"] != 'search_path=""':
            p.append(f"{name}: the database-level search_path is not exactly empty")
    o = by.get(OWNER)  # 5.5: the provisioning role: CREATE on the database and nothing cluster-wide
    if o is None:
        p.append(f"{OWNER}: missing")
    else:
        for key in ("rolsuper", "rolcreatedb", "rolcreaterole", "rolreplication", "rolbypassrls", "db_temp",
                    "postgres_connect", "public_create"):
            if o[key]:
                p.append(f"{OWNER}: {key} must be false")
        if not (o["rolcanlogin"] and o["db_connect"] and o["db_create"]):
            p.append(f"{OWNER}: must log in, connect and create schemas in the experiment database")
    return p


def check_fresh_and_roles(admin: Engine) -> None:
    with admin.connect() as c, c.begin():
        f = dict(c.execute(FRESH_SQL, {"control": CONTROL, "runtime": RUNTIME, "owner": OWNER}).mappings().one())
        rows = [dict(r) for r in c.execute(ROLE_SQL, {"db": DATABASE, "control": CONTROL, "runtime": RUNTIME,
                                                     "leaky": LEAKY, "owner": OWNER}).mappings()]
    problems = fresh_problems(f) + role_problems(rows)
    if problems:
        raise UnsafeTarget("environment refused before any write: " + "; ".join(problems))


# ---------------------------------------------------------------- tracked schemas
CONTROL_RELATIONS = frozenset(cp.CONTROL_TABLES)
WORKSPACE_RELATIONS = frozenset(t.split(".")[-1] for t in workspace_tables())  # 5.7: + hosted-only tables
SCHEMA_FACTS_SQL = text("""
SELECT pg_get_userbyid(n.nspowner)::text AS owner, obj_description(n.oid, 'pg_namespace') AS marker,
       coalesce((SELECT array_agg(c.relname::text ORDER BY c.relname) FROM pg_class c
                  WHERE c.relnamespace = n.oid AND c.relkind IN ('r', 'p', 'v', 'm', 'f')), '{}') AS relations,
       (SELECT count(*) FROM pg_proc p WHERE p.pronamespace = n.oid) AS functions,
       (SELECT count(*) FROM pg_type t WHERE t.typnamespace = n.oid AND t.typtype NOT IN ('c', 'b')) AS types
  FROM pg_namespace n WHERE n.nspname = :s
""")


@dataclass
class SchemaRecord:
    name: str
    kind: str  # "control" | "authz" | "workspace"
    state: str = "reserved"  # reserved -> marked -> dropped | absent | deferred
    reason: str = ""
    owner: str = ADMIN  # 5.5: the role that must own it (the administrator, or the provisioning role)


class SchemaTracker:
    """Every schema this invocation creates. The control schema's name is fixed; workspace schemas are generated.
    mark() right after creation (COMMENT ... IS run marker); drop() only after every verification passes."""

    def __init__(self, admin: Engine, run_id: str, *, quiesce_s: float = QUIESCE_S):
        self.admin, self.run_id, self.quiesce_s = admin, run_id, quiesce_s
        self.marker = schema_marker(run_id)
        self.records: dict[str, SchemaRecord] = {}

    # -- creation
    def control_created(self, owner: str = ADMIN) -> None:
        """Called right after apply_control_migrations returned "created" (or a test created the schema itself)."""
        self._mark(cp.CONTROL_SCHEMA, "control", owner)

    def authz_created(self, owner: str = OWNER) -> None:
        """5.7/5.8: the atomic authorization schema (api.authorization_sql), installed by the control-schema owner.
        It may hold exactly the expected functions and nothing else; dropped after the workspaces, before control."""
        self._mark(az.AUTHZ_SCHEMA, "authz", owner)

    def new_workspace(self) -> WorkspaceSchema:
        ws = WorkspaceSchema.generate()
        self.records[ws.name] = SchemaRecord(ws.name, "workspace")  # reserved BEFORE it can exist
        return ws

    def workspace_created(self, ws: WorkspaceSchema, owner: str = ADMIN) -> None:
        self._mark(ws.name, "workspace", owner)

    def adopt_provisioned(self, name: str) -> None:
        """5.5: a workspace schema whose name the PRODUCTION provisioner generated (so it could not be reserved
        first). Accepted only because the environment was proven fresh before this run wrote anything and only this
        run writes; it must be owned by the provisioning role and carry no other run's marker."""
        WorkspaceSchema(name)  # the generated form only
        self._mark(name, "workspace", OWNER)

    def _mark(self, name: str, kind: str, owner: str = ADMIN) -> None:
        rec = self.records.get(name)
        if rec is None:
            rec = self.records[name] = SchemaRecord(name, kind, owner=owner)
        rec.owner = owner
        with self.admin.connect() as c, c.begin():
            f = c.execute(SCHEMA_FACTS_SQL, {"s": name}).mappings().first()
            if f is None or f["owner"] != owner or f["marker"] not in (None, self.marker):
                rec.state, rec.reason = "deferred", "refused to mark: absent, foreign owner or another marker"
                raise UnsafeTarget(f"refused: schema {name} cannot be marked as this run's")
            q = wsg.quote_identifier(c, name)
            if not re.fullmatch(r"[a-z0-9 .=-]+", self.marker):  # utility statements take no bind parameters
                raise UnsafeTarget("refused: the schema marker has unexpected characters")
            c.execute(text(f"COMMENT ON SCHEMA {q} IS '{self.marker}'"))
        rec.state, rec.reason = "marked", ""

    # -- removal
    def _quiet_problem(self) -> Optional[str]:
        busy = poc.quiesce_workers(self.quiesce_s)
        if busy:
            return f"{busy} registered worker(s) / busy probe(s) still active"
        undisposed = poc.unresolved_disposals()
        if undisposed:
            return f"engine disposal unresolved for {undisposed}"
        return None

    def drop(self, name: str) -> bool:
        """True = dropped (or never created). False = deferred: the reason is recorded, nothing was forced."""
        rec = self.records.get(name)
        if rec is None:
            raise UnsafeTarget("refused: this schema was not created by this invocation")
        if rec.state in ("dropped", "absent"):
            return True
        quiet = self._quiet_problem()
        if quiet:
            rec.state, rec.reason = "deferred", quiet
            return False
        allowed = (CONTROL_RELATIONS if rec.kind == "control" else frozenset() if rec.kind == "authz"
                   else WORKSPACE_RELATIONS)
        functions = len(az.FUNCTIONS) if rec.kind == "authz" else 0
        try:
            with self.admin.connect() as c, c.begin():
                c.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
                f = c.execute(SCHEMA_FACTS_SQL, {"s": name}).mappings().first()
                if f is None:
                    rec.state = "absent"
                    return True
                if rec.state != "marked" or f["owner"] != rec.owner or f["marker"] != self.marker:
                    rec.state, rec.reason = "deferred", "not verifiably this run's (state, owner or marker)"
                    return False
                if set(f["relations"]) - allowed or f["functions"] != functions or f["types"]:
                    rec.state, rec.reason = "deferred", "contains unexpected objects: preserved for review"
                    return False
                c.execute(text(f"DROP SCHEMA {wsg.quote_identifier(c, name)} CASCADE"))
            with self.admin.connect() as c:
                gone = c.execute(text("SELECT to_regnamespace(:s) IS NULL"), {"s": name}).scalar()
        except Exception as e:  # noqa: BLE001 - a lock timeout or a lost connection: preserved, never forced
            rec.state, rec.reason = "deferred", f"drop failed ({poc.safe_error(e)})"
            return False
        rec.state = "dropped" if gone else "deferred"
        rec.reason = "" if gone else "still present after DROP"
        return bool(gone)

    def drop_all(self) -> list[str]:
        failures = []
        order = {"workspace": 0, "authz": 1, "control": 2}  # workspaces first, control last
        for name in sorted(self.records, key=lambda n: (order[self.records[n].kind], n)):
            if not self.drop(name):
                failures.append(f"{name}: {self.records[name].reason}")
        return failures

    def outstanding(self) -> list[str]:
        return sorted(n for n, r in self.records.items() if r.state not in ("dropped", "absent"))


# ---------------------------------------------------------------- final audit (admin, read-only)
AUDIT_SQL = text("""
SELECT (SELECT count(*) FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname NOT IN ('public', 'information_schema'))
         AS schemas_left,
       (SELECT count(*) FROM pg_stat_activity WHERE pid <> pg_backend_pid() AND backend_type = 'client backend'
         AND state IS DISTINCT FROM 'idle') AS busy_backends,
       (SELECT count(*) FROM pg_stat_activity WHERE pid <> pg_backend_pid() AND backend_xid IS NOT NULL) AS open_xids,
       (SELECT count(*) FROM pg_prepared_xacts) AS prepared,
       (SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
         WHERE a.pid <> pg_backend_pid() AND l.locktype = 'advisory') AS advisory_locks,
       (SELECT coalesce(string_agg(u || '=' || n, ',' ORDER BY u), '') FROM (
          SELECT usename::text AS u, count(*) AS n FROM pg_stat_activity
           WHERE pid <> pg_backend_pid() AND backend_type = 'client backend' GROUP BY usename) s) AS idle_by_role,
       (SELECT string_agg(rolname::text, ',' ORDER BY rolname) FROM pg_roles WHERE rolname !~ '^pg_') AS roles,
       (SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member
         WHERE r.rolname IN (:control, :runtime, :owner)) AS memberships
""")


def audit(admin: Engine) -> dict:
    with admin.connect() as c, c.begin():
        return dict(c.execute(AUDIT_SQL, {"control": CONTROL, "runtime": RUNTIME, "owner": OWNER}).mappings().one())


def audit_problems(a: Mapping) -> list[str]:
    """Pure. Idle pooler server connections (PgBouncer keeps them until server_idle_timeout) are reported in
    idle_by_role but are not a problem: they hold no transaction, lock or schema."""
    p = []
    for key in ("schemas_left", "busy_backends", "open_xids", "prepared", "advisory_locks", "memberships"):
        if a.get(key):
            p.append(f"{key}={a[key]}")
    if a.get("roles") != ",".join(EXPECTED_ROLES):
        p.append("the role set changed")
    return p


# ---------------------------------------------------------------- the environment
@dataclass
class AuthCleanupReport:
    status: str  # "clean" | "deferred" (work active: nothing disposed or dropped) | "failed"
    run_id: str = ""
    instance: str = ""
    live_workers: list = field(default_factory=list)
    busy_probes: list = field(default_factory=list)
    disposed: list = field(default_factory=list)
    not_disposed: list = field(default_factory=list)
    drop_failures: list = field(default_factory=list)
    schemas: dict = field(default_factory=dict)  # name -> state
    unresolved_releases: dict = field(default_factory=dict)
    audit: dict = field(default_factory=dict)
    audit_problems: list = field(default_factory=list)
    join_timeouts: list = field(default_factory=list)
    pid: int = 0
    finished_at: str = ""


ENGINE_SPECS = {  # name -> (purpose, alias, pool kwargs); every positive engine logs in as its own role
    "control_direct": ("control-direct", None, {"pool_size": 8, "max_overflow": 4, "pool_timeout": 30}),
    "runtime_direct": ("runtime-direct", None, {"pool_size": 4, "max_overflow": 2, "pool_timeout": 30}),
    "control_pooled": ("control-pooled", "udyog_auth", {"pool_size": 8, "max_overflow": 4, "pool_timeout": 30}),
    "runtime_pooled": ("runtime-pooled", "udyog_auth", {"pool_size": 4, "max_overflow": 2, "pool_timeout": 30}),
}
EXPECTED_USERS = {"admin": ADMIN, "control_direct": CONTROL, "runtime_direct": RUNTIME, "control_pooled": CONTROL,
                  "runtime_pooled": RUNTIME, "owner": OWNER}


@dataclass
class AuthEnv:
    cfg: AuthConfig
    admin: Engine
    engines: dict
    identities: dict
    tracker: SchemaTracker
    extra_engines: dict = field(default_factory=dict)
    report: Optional[AuthCleanupReport] = None

    @property
    def pooled(self) -> bool:
        return self.cfg.pooled

    @property
    def owner(self) -> Engine:
        """5.5: the NON-superuser provisioning role's engine (production make_admin_engine, DIRECT)."""
        return self.engines["owner"]

    def modes(self) -> list[str]:
        return ["direct"] + (["pooled"] if self.pooled else [])

    def engine(self, kind: str, mode: str = "direct") -> Engine:
        return self.engines[f"{kind}_{mode}"]

    def new_engine(self, name: str, purpose: str, alias: Optional[str] = None, **pool) -> Engine:
        """An extra positive engine (identity-verified, disposal-guarded, disposed by cleanup)."""
        if name in self.engines or name in self.extra_engines:
            raise ValueError("engine name in use")
        e = make_engine(self.cfg, purpose, alias, **pool)
        verify_identities(self.cfg.instance, {name: e}, {name: PURPOSES[purpose][0]})
        poc.guard_engine_disposal({name: e})
        self.extra_engines[name] = e
        return e


def cleanup_environment(env_parts: dict, *, quiesce_s: float = QUIESCE_S, joins_from: int = 0) -> AuthCleanupReport:
    """ONE bounded quiesce. Work still active -> "deferred": NOTHING disposed or dropped. Otherwise: dispose the
    positive engines (guarded), tracked verified drops on the admin engine, the final read-only audit, then dispose the
    admin engine."""
    cfg, admin, tracker = env_parts["cfg"], env_parts.get("admin"), env_parts.get("tracker")
    engines = {**env_parts.get("engines", {}), **env_parts.get("extra", {})}
    base = dict(run_id=cfg.run_id, instance=cfg.instance, join_timeouts=list(rt.JOIN_TIMEOUTS[joins_from:]),
                pid=os.getpid(), unresolved_releases=dict(poc.unresolved_releases()))
    finished = lambda: time.strftime("%Y-%m-%dT%H:%M:%S%z")  # noqa: E731
    if poc.quiesce_workers(quiesce_s):
        return AuthCleanupReport("deferred", live_workers=rt.live_worker_names(), busy_probes=poc.busy_probes(),
                                 not_disposed=sorted([*engines, "admin"]),
                                 schemas={n: r.state for n, r in (tracker.records.items() if tracker else ())},
                                 finished_at=finished(), **base)
    disposed, not_disposed = [], []
    for name, e in engines.items():
        try:
            e.dispose()
            disposed.append(name)
        except Exception as err:  # noqa: BLE001 - DisposalRefused included: recorded, never ignored
            not_disposed.append(f"{name} ({type(err).__name__})")
    failures = tracker.drop_all() if tracker is not None else []
    a, ap = {}, []
    if admin is not None:
        try:
            a = audit(admin)
            ap = audit_problems(a)
        except Exception as err:  # noqa: BLE001
            ap = [f"audit failed ({poc.safe_error(err)})"]
        admin.dispose()
        disposed.append("admin")
    status = "clean" if not (failures or not_disposed or ap or rt.live_worker_names() or base["unresolved_releases"]
                             or base["join_timeouts"]) else "failed"
    return AuthCleanupReport(status, disposed=disposed, not_disposed=not_disposed, drop_failures=failures,
                             schemas={n: r.state for n, r in (tracker.records.items() if tracker else ())},
                             audit={k: (v if isinstance(v, (int, str)) or v is None else str(v)) for k, v in a.items()},
                             audit_problems=ap, live_workers=rt.live_worker_names(), busy_probes=poc.busy_probes(),
                             finished_at=finished(), **base)


@contextmanager
def open_environment(cfg: AuthConfig, *, quiesce_s: float = QUIESCE_S) -> Iterator[AuthEnv]:
    """Order: no stale report -> every URL validated -> engines created (no connection) -> identity read FIRST on the
    administrator, then on every other target, and verified -> freshness and role configuration verified -> only then
    the tracker exists and tests may write. Pooled engines exist only when cfg.pooled. Cleanup: cleanup_environment
    (worker-gated), then the report is written (only while this invocation is still current)."""
    stale = rt.stale_report_problem(cfg)
    if stale:
        raise UnsafeTarget(stale)
    joins_at_start = len(rt.JOIN_TIMEOUTS)
    names = [n for n in ENGINE_SPECS if cfg.pooled or not n.endswith("_pooled")]
    for n in names:  # validate every target before anything is created
        url_for(cfg, ENGINE_SPECS[n][0], ENGINE_SPECS[n][1])
    parts: dict = {"cfg": cfg, "engines": {}, "extra": {}}
    env: Optional[AuthEnv] = None
    try:
        parts["admin"] = admin = make_engine(cfg, "admin", pool_size=4, max_overflow=4, pool_timeout=30)
        for n in names:
            purpose, alias, pool = ENGINE_SPECS[n]
            parts["engines"][n] = make_engine(cfg, purpose, alias, **pool)
        parts["engines"]["owner"] = make_engine(cfg, "owner", pool_size=4, max_overflow=4, pool_timeout=30)
        identities = verify_identities(cfg.instance, {"admin": admin, **parts["engines"]},
                                       {k: EXPECTED_USERS[k] for k in ("admin", *names, "owner")})
        check_fresh_and_roles(admin)
        poc.guard_engine_disposal(parts["engines"])
        parts["tracker"] = tracker = SchemaTracker(admin, cfg.run_id, quiesce_s=quiesce_s)
        env = AuthEnv(cfg, admin, parts["engines"], identities, tracker)
        parts["extra"] = env.extra_engines
        yield env
    finally:
        report = cleanup_environment(parts, quiesce_s=quiesce_s, joins_from=joins_at_start)
        if env is not None:
            env.report = report
        try:
            rt.write_cleanup_report(cfg, report)
        except OSError:
            pass  # the fixture's own assertion still reports the outcome

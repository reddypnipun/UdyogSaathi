"""Batch 5.2a: test-only harness for the PostgreSQL workspace-isolation proof of concept. OWNER: Tarang.

NOT PRODUCTION CODE. Nothing in api/, agent/, engine/ or shared/ imports this module. It lets the tests drive the real
api.store_sql.SqlStore (every query method unchanged) against one PostgreSQL schema per workspace on one shared engine.

Every experimental override that needs a production implementation later (Batch 5.3) is tagged "POC-OVERRIDE-<n>":
  1 make_shared_engine     one engine and pool for every workspace (production: one engine per SqlStore)
  2 WorkspaceSqlStore      engine passed in, no DDL in the constructor (production: creates its own engine,
                           runs check_schema + create_all + the counter row on construction)
  3 WorkspaceSqlStore.close  never disposes the shared pool (production: engine.dispose())
  4 _read/_write           schema_translate_map={None: schema} on every connection it opens (production: none)
  5 _CallerTransactionStore  runs the real seed() inside a transaction the caller owns (production: seed() always
                           opens and commits its own transaction)
  6 check_schema_in        SQLAlchemy Inspector with an explicit schema= (production check_schema inspects the
                           connection's default schema only)
  7 provision_workspace    control row + CREATE SCHEMA + create_all + counter row + seed in ONE transaction
  8 control_plane          an explicitly schema-qualified control table and a resolver workspace id -> schema
  9 use_workspace / require_store  a request-scoped context variable that fails closed
 10 counter row            the id_counter insert copied from SqlStore.__init__ (two lines)

Database safety: only TEST_POSTGRES_URL is read (never DATABASE_URL or .env), it is validated with SQLAlchemy URL
parsing before any connection exists, and no message here ever contains the URL, a password or a driver message.
Schemas and roles are created with random, pattern-checked names and only the ones this process created and tracked are
ever dropped. The database, the public schema and every other schema or role are never altered.

Batch 5.2b (additive, at the end of this file): PgBouncer transaction-pooling helpers. Pooled and console targets are
DERIVED from the already-validated TEST_POSTGRES_URL (only port and database change), validated again before any
connection, and used only when TEST_PGBOUNCER_ENABLED=1. Destructive operations (DROP, pg_terminate_backend) only ever
run on the verified direct engine.
"""
from __future__ import annotations

import contextvars
import os
import re
import secrets
import sys
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Mapping, Optional

import psycopg
from sqlalchemy import (CheckConstraint, Column, MetaData, Table, Text, create_engine, event, func, inspect, select,
                        text, update)
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.engine import URL, Connection, Engine, make_url
from sqlalchemy.pool import NullPool

from api.store_sql import COUNTER, SEED, SchemaMismatchError, SqlStore, id_counter, metadata

# ---------------------------------------------------------------- names (server-generated, strictly validated)
WORKSPACE_SCHEMA_RE = re.compile(r"ws_[0-9a-f]{16}")
CONTROL_SCHEMA_RE = re.compile(r"poc_ctl_[0-9a-f]{16}")
ROLE_RE = re.compile(r"poc_rt_[0-9a-f]{16}")


class InvalidSchemaName(ValueError):
    """A schema or role name that did not come from the generator. The bad value is never echoed."""


def _checked(name: object, pattern: re.Pattern, what: str) -> str:
    if not isinstance(name, str) or not pattern.fullmatch(name):
        raise InvalidSchemaName(f"refused {what} name: it does not match the server-generated pattern")
    return name


def checked_workspace_schema(name: object) -> str:
    return _checked(name, WORKSPACE_SCHEMA_RE, "workspace schema")


def checked_control_schema(name: object) -> str:
    return _checked(name, CONTROL_SCHEMA_RE, "control schema")


def checked_role(name: object) -> str:
    return _checked(name, ROLE_RE, "role")


def new_workspace_schema() -> str:
    return "ws_" + secrets.token_hex(8)


def new_control_schema() -> str:
    return "poc_ctl_" + secrets.token_hex(8)


def new_role() -> str:
    return "poc_rt_" + secrets.token_hex(8)


def quote_ident(name: str) -> str:
    """Only ever called with a name that passed one of the checks above: [a-z0-9_] only, so quoting is exact."""
    if not re.fullmatch(r"[a-z0-9_]+", name):
        raise InvalidSchemaName("refused identifier")
    return f'"{name}"'


def translate_map(schema: str) -> dict:
    """The ONLY translate map the harness builds: unqualified (workspace) tables -> this workspace schema. Tables with
    an explicit schema (the control plane) have a key other than None and are never rewritten.
    Always a NEW dict: SQLAlchemy writes into the dict it is given (see SQLALCHEMY_NONE_ALIAS), so one dict is never
    shared between connections, stores, workspaces or threads."""
    return {None: checked_workspace_schema(schema)}


# SQLAlchemy 2.x renders a None-keyed map by writing an alias INTO THE CALLER'S DICT
# (sqlalchemy/sql/compiler.py, IdentifierPreparer._render_schema_translates: `d["_none"] = d[None]`), so after the
# first statement a connection's map is {None: ws, "_none": ws}. The alias is accepted only with the same value.
SQLALCHEMY_NONE_ALIAS = "_none"


class UnsafeTranslateMap(RuntimeError):
    """A connection's schema_translate_map is missing or is not exactly one workspace mapping. Values never echoed."""


def mapped_workspace(mapping: object) -> str:
    """The workspace schema a translate map selects. Accepts ONLY {None: ws} or {None: ws, "_none": ws} with ws a
    generated workspace schema name; anything else (no map, no None key, a different or conflicting alias, any other
    key that could redirect the control plane or another schema) raises UnsafeTranslateMap."""
    if not isinstance(mapping, dict) or None not in mapping:
        raise UnsafeTranslateMap("no workspace translate map")
    if set(mapping) - {None, SQLALCHEMY_NONE_ALIAS}:
        raise UnsafeTranslateMap("the translate map has unexpected schema mappings")
    try:
        schema = checked_workspace_schema(mapping[None])
    except InvalidSchemaName:
        raise UnsafeTranslateMap("the translate map does not target a workspace schema") from None
    if SQLALCHEMY_NONE_ALIAS in mapping and mapping[SQLALCHEMY_NONE_ALIAS] != schema:
        raise UnsafeTranslateMap("the translate map's internal alias conflicts with its workspace")
    return schema


def connection_workspace(conn) -> str:
    """The workspace a connection is mapped to (mapped_workspace on its execution options), or UnsafeTranslateMap."""
    return mapped_workspace(conn.get_execution_options().get("schema_translate_map"))


# ---------------------------------------------------------------- target validation (before any connection)
ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost"})
ALLOWED_PORT = 55432
ALLOWED_DATABASE = "udyog_poc"
ALLOWED_BOOTSTRAP_USER = "udyog_poc"
ENV_VAR = "TEST_POSTGRES_URL"


class UnsafeTarget(RuntimeError):
    """TEST_POSTGRES_URL does not name the disposable proof-of-concept database. Raised before connecting."""


def validate_poc_url(u: URL, *, runtime_role: Optional[str] = None) -> None:
    """Refuse every target except the disposable PoC database. Messages name the rule, never the value."""
    problems = []
    if u.drivername not in ("postgresql+psycopg", "postgresql", "postgres"):
        problems.append("the driver must be PostgreSQL with psycopg (postgresql+psycopg)")
    if u.host not in ALLOWED_HOSTS:
        problems.append("the host must be 127.0.0.1 or localhost")
    if u.port != ALLOWED_PORT:
        problems.append(f"the port must be {ALLOWED_PORT}")
    if u.database != ALLOWED_DATABASE:
        problems.append(f"the database must be {ALLOWED_DATABASE}")
    if runtime_role is None:
        if u.username != ALLOWED_BOOTSTRAP_USER:
            problems.append(f"the user must be {ALLOWED_BOOTSTRAP_USER}")
    elif u.username != checked_role(runtime_role):
        problems.append("the runtime-role URL must use the generated role")
    if u.query:
        # libpq parameters in the query string (host=, hostaddr=, port=, dbname=, service=, ...) can redirect the
        # connection away from the host and port checked above, so none are accepted.
        problems.append("no query parameters are accepted")
    if problems:
        raise UnsafeTarget(f"{ENV_VAR} refused before connecting: " + "; ".join(problems) + ".")


def poc_database_url(env: Mapping[str, str] = os.environ) -> Optional[URL]:
    """The validated PoC URL, or None if the variable is not set (the PostgreSQL experiments are opt-in). Never falls
    back to DATABASE_URL, .env or anything else."""
    raw = (env.get(ENV_VAR) or "").strip()
    if not raw:
        return None
    try:
        u = make_url(raw)
    except Exception:  # noqa: BLE001 - the parser's message could quote the URL
        raise UnsafeTarget(f"{ENV_VAR} is not a parseable SQLAlchemy URL.") from None
    validate_poc_url(u)
    return u.set(drivername="postgresql+psycopg")


# ---------------------------------------------------------------- POC-OVERRIDE-1: one shared engine
def make_shared_engine(url: URL, *, runtime_role: Optional[str] = None, **pool) -> Engine:
    """The production PostgreSQL engine settings (api.store_sql._make_engine) plus explicit pool sizing, shared by every
    workspace. hide_parameters: a failing statement's error never shows bound values."""
    validate_poc_url(url, runtime_role=runtime_role)
    return create_engine(url.set(drivername="postgresql+psycopg"), pool_pre_ping=True,
                         connect_args={"prepare_threshold": None}, hide_parameters=True, **pool)


# ---------------------------------------------------------------- POC-OVERRIDE-2..4: the real SqlStore per schema
class WorkspaceSqlStore(SqlStore):
    """The real SqlStore (every protocol method inherited unchanged) reading and writing one workspace schema on a
    shared engine. Only engine ownership, close() and connection acquisition differ."""

    def __init__(self, engine: Engine, schema: str, owner_phone: str = ""):  # POC-OVERRIDE-2
        if engine.dialect.name != "postgresql":
            raise ValueError("the workspace proof of concept is PostgreSQL only")
        self.url = None  # never holds a URL: nothing to print
        self.engine = engine
        self.schema = checked_workspace_schema(schema)
        self._owner_phone = owner_phone
        self._insert = pg.insert

    def close(self) -> None:  # POC-OVERRIDE-3: the shared pool outlives every store
        return None

    # POC-OVERRIDE-4: a NEW map per connection (SQLAlchemy mutates the dict it renders with; never shared)
    @contextmanager
    def _write(self) -> Iterator[Connection]:
        with self.engine.connect() as c:
            c.execution_options(store_write=True, schema_translate_map=translate_map(self.schema))
            with c.begin():
                yield c

    @contextmanager
    def _read(self) -> Iterator[Connection]:
        with self.engine.connect() as c:
            c.execution_options(schema_translate_map=translate_map(self.schema))
            with c.begin():
                yield c


class _CallerTransactionStore(WorkspaceSqlStore):
    """POC-OVERRIDE-5: the real SqlStore methods (seed() above all) run on a connection and transaction the caller
    owns. Nothing is committed here; an exception propagates to the caller's transaction, which rolls back."""

    def __init__(self, conn: Connection, schema: str):
        super().__init__(conn.engine, schema)
        # Fail closed: the connection must be mapped to exactly this workspace. Semantic check (mapped_workspace),
        # not dict equality: SQLAlchemy adds its "_none" alias to the map once a statement has been rendered.
        if connection_workspace(conn) != self.schema:
            raise UnsafeTranslateMap("the caller's connection is mapped to a different workspace")
        self._conn = conn

    @contextmanager
    def _write(self) -> Iterator[Connection]:
        yield self._conn

    _read = _write


# ---------------------------------------------------------------- POC-OVERRIDE-6: explicit Inspector schema
def check_schema_in(bind, schema: str) -> None:
    """api.store_sql.check_schema with schema= on every Inspector call. Same rules: a missing column or a missing
    one-decision CHECK is a SchemaMismatchError; tables that do not exist yet are fine. Never alters anything."""
    schema = checked_workspace_schema(schema)
    insp = inspect(bind)
    existing = set(insp.get_table_names(schema=schema))
    problems = []
    for name, table in metadata.tables.items():
        if name not in existing:
            continue
        have = {c["name"] for c in insp.get_columns(name, schema=schema)}
        missing = sorted(c.name for c in table.columns if c.name not in have)
        if missing:
            problems.append(f"table {name} lacks columns {', '.join(missing)}")
        want_checks = {c.name for c in table.constraints if isinstance(c, CheckConstraint)}
        if want_checks:
            have_checks = {c.get("name") for c in insp.get_check_constraints(name, schema=schema)}
            for ck in sorted(want_checks - have_checks):
                problems.append(f"table {name} lacks CHECK {ck}")
    if problems:
        raise SchemaMismatchError(f"workspace schema {schema} does not match this SqlStore (" + "; ".join(problems)
                                  + "). Nothing was changed.")


# ---------------------------------------------------------------- POC-OVERRIDE-8: control plane
@dataclass(frozen=True)
class ControlPlane:
    schema: str
    metadata: MetaData
    workspaces: Table


def control_plane(schema: str) -> ControlPlane:
    """An explicitly schema-qualified control table. MetaData(schema=...) gives every table a non-None schema, so a
    {None: workspace} translate map can never rewrite it."""
    md = MetaData(schema=checked_control_schema(schema))
    ws = Table("workspaces", md,
               Column("id", Text, primary_key=True),
               Column("schema_name", Text, nullable=False, unique=True),
               Column("state", Text, nullable=False))
    return ControlPlane(schema, md, ws)


class UnknownWorkspace(LookupError):
    """No active workspace with that id. The id is not echoed."""


def control_plane_resolver(engine: Engine, cp: ControlPlane, owner_phone: str = "") -> Callable[[str], SqlStore]:
    """workspace id -> WorkspaceSqlStore, read from the control table on an UNTRANSLATED connection. The stored schema
    name is validated again before use: a tampered row cannot select public or an arbitrary schema."""
    def resolve(workspace_id: str) -> SqlStore:
        if not isinstance(workspace_id, str) or not workspace_id:
            raise UnknownWorkspace("no active workspace with that id")
        with engine.connect() as c:
            if "schema_translate_map" in c.get_execution_options():
                raise RuntimeError("control-plane connections must never carry a workspace translate map")
            row = c.execute(select(cp.workspaces.c.schema_name, cp.workspaces.c.state)
                            .where(cp.workspaces.c.id == workspace_id)).first()
        if row is None or row.state != "active":
            raise UnknownWorkspace("no active workspace with that id")
        return WorkspaceSqlStore(engine, row.schema_name, owner_phone=owner_phone)  # validates the name again
    return resolve


# ---------------------------------------------------------------- POC-OVERRIDE-7 + 10: transactional provisioning
class InjectedFailure(RuntimeError):
    """Raised on purpose inside provisioning to prove the rollback."""


PROVISION_FAIL_POINTS = ("after_control_row", "after_create_schema", "after_create_all", "after_seed",
                         "before_commit")


def provision_workspace(engine: Engine, schema: str, *, cp: Optional[ControlPlane] = None,
                        workspace_id: Optional[str] = None, seed: bool = True, fail_at: Optional[str] = None,
                        seed_path: Path = SEED) -> None:
    """One transaction: control row (provisioning) -> CREATE SCHEMA -> translated create_all -> counter row -> the real
    SqlStore.seed() -> control row active -> commit. PostgreSQL DDL is transactional, so any failure leaves nothing."""
    schema = checked_workspace_schema(schema)
    if fail_at is not None and fail_at not in PROVISION_FAIL_POINTS:
        raise ValueError("unknown fail point")

    def maybe_fail(point: str) -> None:
        if fail_at == point:
            raise InjectedFailure(point)

    with engine.connect() as c:
        with c.begin():
            if cp is not None:
                c.execute(cp.workspaces.insert().values(id=workspace_id, schema_name=schema, state="provisioning"))
            maybe_fail("after_control_row")
            c.execute(text(f"CREATE SCHEMA {quote_ident(schema)}"))
            maybe_fail("after_create_schema")
            c.execution_options(schema_translate_map=translate_map(schema))
            check_schema_in(c, schema)  # a new schema has no tables: passes
            metadata.create_all(c)  # translated DDL, inside this transaction
            maybe_fail("after_create_all")
            bound = _CallerTransactionStore(c, schema)
            with bound._write() as w:  # POC-OVERRIDE-10: copied from SqlStore.__init__
                w.execute(pg.insert(id_counter).values(name=COUNTER, value=0)
                          .on_conflict_do_nothing(index_elements=["name"]))
            if seed:
                bound.seed(seed_path)  # the real seed(), in this transaction
            maybe_fail("after_seed")
            if cp is not None:  # the control table keeps its own schema on this translated connection
                c.execute(update(cp.workspaces).where(cp.workspaces.c.id == workspace_id).values(state="active"))
            maybe_fail("before_commit")


def schema_exists(engine: Engine, schema: str) -> bool:
    with engine.connect() as c:
        return c.execute(text("SELECT 1 FROM pg_namespace WHERE nspname = :n"), {"n": schema}).first() is not None


def snapshot(engine: Engine, schema: str) -> dict[str, list[tuple]]:
    """Every row of every store table in one workspace schema, in primary-key order: a full content comparison."""
    with engine.connect() as c:
        c.execution_options(schema_translate_map=translate_map(schema))
        with c.begin():
            return {t.name: [tuple(r) for r in c.execute(select(t).order_by(*t.primary_key.columns)).all()]
                    for t in metadata.sorted_tables}


# ---------------------------------------------------------------- cleanup: only what this process created
class RefusedCleanup(RuntimeError):
    pass


class Tracker:
    """Creates and records disposable schemas and roles; drops only names it recorded (and that match the patterns)."""

    def __init__(self, engine: Engine):
        self.engine = engine
        self.schemas: set[str] = set()
        self.controls: set[str] = set()
        self.roles: set[str] = set()
        self._lock = threading.Lock()

    def new_schema(self) -> str:
        name = new_workspace_schema()
        with self._lock:
            self.schemas.add(name)
        return name

    def drop_schema(self, name: str) -> None:
        with self._lock:
            if name not in self.schemas:
                raise RefusedCleanup("refused: this schema was not created by this test run")
        with self.engine.begin() as c:
            c.execute(text(f"DROP SCHEMA IF EXISTS {quote_ident(checked_workspace_schema(name))} CASCADE"))
        with self._lock:
            self.schemas.discard(name)

    def create_control(self) -> ControlPlane:
        name = new_control_schema()
        with self._lock:
            self.controls.add(name)
        cp = control_plane(name)
        with self.engine.begin() as c:
            c.execute(text(f"CREATE SCHEMA {quote_ident(name)}"))
            cp.metadata.create_all(c)
        return cp

    def create_runtime_role(self, schemas: list[str]) -> tuple[str, str]:
        """A disposable LOGIN role with no special attributes, an empty search_path in this database only, and DML on
        the given workspace schemas. Returns (role, generated password); the password is never printed."""
        role, password = new_role(), secrets.token_urlsafe(24)
        with self._lock:
            self.roles.add(role)
        q = quote_ident(checked_role(role))
        try:
            with self.engine.begin() as c:
                c.execute(text(f"CREATE ROLE {q} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION "
                               f"NOBYPASSRLS CONNECTION LIMIT 4 PASSWORD '{password}'"))
                c.execute(text(f"ALTER ROLE {q} IN DATABASE {quote_ident(ALLOWED_DATABASE)} SET search_path = ''"))
        except Exception as e:  # noqa: BLE001 - the statement text holds the generated password: never chain it
            raise RuntimeError(f"creating the disposable runtime role failed ({type(e).__name__})") from None
        for s in schemas:
            self.grant_schema(role, s)
        return role, password

    def grant_schema(self, role: str, schema: str) -> None:
        r, s = quote_ident(checked_role(role)), quote_ident(checked_workspace_schema(schema))
        with self.engine.begin() as c:
            c.execute(text(f"GRANT USAGE ON SCHEMA {s} TO {r}"))
            c.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {s} TO {r}"))
            c.execute(text(f"GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA {s} TO {r}"))

    def revoke_schema(self, role: str, schema: str) -> None:
        r, s = quote_ident(checked_role(role)), quote_ident(checked_workspace_schema(schema))
        with self.engine.begin() as c:
            c.execute(text(f"REVOKE ALL ON ALL TABLES IN SCHEMA {s} FROM {r}"))
            c.execute(text(f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA {s} FROM {r}"))
            c.execute(text(f"REVOKE USAGE ON SCHEMA {s} FROM {r}"))

    def drop_role(self, role: str) -> None:
        with self._lock:
            if role not in self.roles:
                raise RefusedCleanup("refused: this role was not created by this test run")
        q = quote_ident(checked_role(role))
        with self.engine.begin() as c:
            exists = c.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role}).first()
            if exists:
                c.execute(text(f"DROP OWNED BY {q}"))  # privileges granted to it in this database
                c.execute(text(f"DROP ROLE {q}"))
        with self._lock:
            self.roles.discard(role)

    def drop_all(self) -> list[str]:
        """Best effort, everything tracked: roles, then workspace schemas, then control schemas. Returns the names of
        the kinds of objects that could not be dropped (no values that could hold secrets)."""
        failed = []
        for role in sorted(self.roles):
            try:
                self.drop_role(role)
            except Exception as e:  # noqa: BLE001
                failed.append(f"role ({type(e).__name__})")
        for name in sorted(self.schemas):
            try:
                self.drop_schema(name)
            except Exception as e:  # noqa: BLE001
                failed.append(f"workspace schema ({type(e).__name__})")
        for name in sorted(self.controls):
            try:
                with self.engine.begin() as c:
                    c.execute(text(f"DROP SCHEMA IF EXISTS {quote_ident(checked_control_schema(name))} CASCADE"))
                self.controls.discard(name)
            except Exception as e:  # noqa: BLE001
                failed.append(f"control schema ({type(e).__name__})")
        return failed


# ---------------------------------------------------------------- POC-OVERRIDE-9: request-scoped workspace
class WorkspaceContextMissing(RuntimeError):
    """A store was needed but no workspace was selected for this request or task: fail closed, never a default."""


class WorkspaceContextConflict(RuntimeError):
    """A workspace is already selected in this context; switching mid-request is refused."""


@dataclass(frozen=True)
class WorkspaceContext:
    workspace_id: str
    store: object


_current: contextvars.ContextVar[Optional[WorkspaceContext]] = contextvars.ContextVar("poc_workspace", default=None)


class WorkspaceRegistry:
    """workspace id -> store, via a resolver (the control plane in the database tests, a dict in the unit tests).
    Resolved stores are cached; a resolver failure caches nothing."""

    def __init__(self, resolve: Callable[[str], object]):
        self._resolve = resolve
        self._stores: dict[str, object] = {}
        self._lock = threading.Lock()

    def store_for(self, workspace_id: str) -> object:
        if not isinstance(workspace_id, str) or not workspace_id:
            raise UnknownWorkspace("no active workspace with that id")
        with self._lock:
            s = self._stores.get(workspace_id)
            if s is None:
                s = self._resolve(workspace_id)
                self._stores[workspace_id] = s
            return s


@contextmanager
def use_workspace(registry: WorkspaceRegistry, workspace_id: str) -> Iterator[object]:
    """Select one workspace for the current context (request, task or thread). Resolved BEFORE the context is set, so
    an unknown id leaves no context behind. Always reset on exit, exceptions included."""
    if _current.get() is not None:
        raise WorkspaceContextConflict("a workspace is already selected in this context")
    store = registry.store_for(workspace_id)
    token = _current.set(WorkspaceContext(workspace_id, store))
    try:
        yield store
    finally:
        _current.reset(token)


def require_store():
    """The selected workspace's store. No selection = WorkspaceContextMissing (no default store, no fallback)."""
    ctx = _current.get()
    if ctx is None:
        raise WorkspaceContextMissing("no workspace is selected for this request")
    return ctx.store


def current_workspace_id() -> Optional[str]:
    ctx = _current.get()
    return ctx.workspace_id if ctx else None


class WorkspaceMiddleware:
    """Pure ASGI middleware, TEST ONLY (no authentication, the header is trusted): x-poc-workspace -> use_workspace
    around the whole request. Without the header nothing is selected and every route that needs a store fails closed.
    Production would select the workspace from the authenticated session and a checked membership instead."""

    def __init__(self, app, reg: WorkspaceRegistry):
        self.app, self.reg = app, reg

    async def __call__(self, scope, receive, send):
        wid = dict(scope.get("headers") or []).get(b"x-poc-workspace") if scope["type"] == "http" else None
        if wid is None:
            await self.app(scope, receive, send)
            return
        with use_workspace(self.reg, wid.decode()):
            await self.app(scope, receive, send)


# =====================================================================================================================
# Batch 5.2b: PgBouncer transaction pooling (additive; nothing above this line changed behaviour)
# =====================================================================================================================
PGBOUNCER_ENV_VAR = "TEST_PGBOUNCER_ENABLED"
POOLED_PORT = 56432
POOLED_ALIASES = ("udyog_poc", "udyog_poc_single", "udyog_poc_hazard")
POSITIVE_ALIASES = ("udyog_poc", "udyog_poc_single")
HAZARD_ALIAS = "udyog_poc_hazard"
ALIAS_POOL_SIZE = {"udyog_poc": 4, "udyog_poc_single": 1, "udyog_poc_hazard": 1}
CONSOLE_DATABASE = "pgbouncer"
UPSTREAM_HOST = "udyogsaathi-pg-poc"
UPSTREAM_PORT = 5432
PGBOUNCER_VERSION = "1.26.1"
PGBOUNCER_IMAGE_DIGEST = "sha256:488422e38cff912895d0d65d8963fcd306e6ac589a724398b6eb8e294e94d624"
CONNECT_TIMEOUT_S = 10
INI_PATH = Path(__file__).with_name("pgbouncer_poc.ini")
# Startup parameters PgBouncer itself keeps in step per client (with SET, so pg_settings shows source='session').
# Anything else with source='session' on a pooled backend is leaked session state.
PGBOUNCER_MANAGED_PARAMETERS = ("application_name", "client_encoding", "datestyle", "timezone",
                                "standard_conforming_strings", "intervalstyle")


def pgbouncer_enabled(env: Mapping[str, str] = os.environ) -> bool:
    """The PgBouncer experiments are opt-in: exactly TEST_PGBOUNCER_ENABLED=1."""
    return (env.get(PGBOUNCER_ENV_VAR) or "").strip() == "1"


def validate_pooled_url(u: URL, *, console: bool = False) -> None:
    """Refuse every pooled target except a fixed alias (or the stats console) on the local PgBouncer. Messages name the
    rule, never the value."""
    problems = []
    if u.drivername not in ("postgresql+psycopg", "postgresql", "postgres"):
        problems.append("the driver must be PostgreSQL with psycopg (postgresql+psycopg)")
    if u.host not in ALLOWED_HOSTS:
        problems.append("the host must be 127.0.0.1 or localhost")
    if u.port != POOLED_PORT:
        problems.append(f"the pooled port must be {POOLED_PORT}")
    if console:
        if u.database != CONSOLE_DATABASE:
            problems.append(f"the console database must be {CONSOLE_DATABASE}")
    elif u.database not in POOLED_ALIASES:
        problems.append("the database must be one of the fixed pooled aliases")
    if u.username != ALLOWED_BOOTSTRAP_USER:
        problems.append(f"the user must be {ALLOWED_BOOTSTRAP_USER}")
    if u.query:
        problems.append("no query parameters are accepted")
    if problems:
        raise UnsafeTarget("pooled target refused before connecting: " + "; ".join(problems) + ".")


def pooled_url(direct: URL, alias: str) -> URL:
    """A pooled alias URL derived from the VALIDATED direct URL: only the port and the database change."""
    validate_poc_url(direct)
    if alias not in POOLED_ALIASES:
        raise UnsafeTarget("refused pooled alias: not in the fixed allowlist")
    u = direct.set(drivername="postgresql+psycopg", port=POOLED_PORT, database=alias)
    validate_pooled_url(u)
    return u


def console_url(direct: URL) -> URL:
    """The PgBouncer stats console, derived from the validated direct URL. Never used by a store engine."""
    validate_poc_url(direct)
    u = direct.set(drivername="postgresql+psycopg", port=POOLED_PORT, database=CONSOLE_DATABASE)
    validate_pooled_url(u, console=True)
    return u


def _libpq_kwargs(u: URL) -> dict:
    """psycopg keyword arguments for an already-validated URL. Called inline only (never kept in a local variable), so
    no traceback frame holds the password."""
    kw = {"host": u.host, "port": u.port, "dbname": u.database, "user": u.username,
          "connect_timeout": CONNECT_TIMEOUT_S}
    if u.password is not None:
        kw["password"] = u.password
    return kw


def safe_error(e: BaseException) -> str:
    """Exception type and SQLSTATE only: never a message that could quote a statement, a value or a target."""
    orig = getattr(e, "orig", None) or e
    state = getattr(orig, "sqlstate", None)
    return f"{type(e).__name__}/{type(orig).__name__}" + (f"[{state}]" if state else "")


class UnsafePooledConnection(RuntimeError):
    """A pooled DBAPI connection did not have the required driver settings."""


class PooledSetupError(RuntimeError):
    """A setup step failed. Carries the step name, exception type and SQLSTATE only: never a driver or SQLAlchemy
    message (which can quote host, port, user or statement text)."""


_SAFE_MESSAGE_ERRORS = ()  # filled in below, once the harness's own exception classes exist


@contextmanager
def sanitized_setup(step: str) -> Iterator[None]:
    """Wrap a fixture-setup step (SQLAlchemy engine connects, alias identity probes, preflight, sweeps): any failure
    becomes PooledSetupError(step, type, SQLSTATE) with the original suppressed (`from None`). The harness's own
    exceptions, whose messages are written to be value-free, pass through unchanged."""
    try:
        yield
    except _SAFE_MESSAGE_ERRORS:
        raise
    except Exception as e:  # noqa: BLE001
        raise PooledSetupError(f"{step} failed ({safe_error(e)})") from None


def make_pooled_engine(url: URL, *, nullpool: bool = False, **pool) -> Engine:
    """The production engine settings (pre-ping, prepare_threshold=None, hidden parameters) pointed at a validated
    pooled alias. nullpool=True: every checkout is a new client connection to PgBouncer."""
    validate_pooled_url(url)
    kw = dict(pool_pre_ping=True, hide_parameters=True,
              connect_args={"prepare_threshold": None, "connect_timeout": CONNECT_TIMEOUT_S})
    if nullpool:
        if pool:
            raise ValueError("NullPool takes no pool sizing")
        kw["poolclass"] = NullPool
    return create_engine(url.set(drivername="postgresql+psycopg"), **kw, **pool)


class DriverSettingsAudit:
    """Checks every new DBAPI connection of the engines it is attached to: prepare_threshold must be None (psycopg never
    prepares server-side) and autocommit must be False (normal runtime transactions). The autocommit console connection
    is NOT a runtime connection and is never attached."""

    def __init__(self):
        self.checked = 0
        self.violations: list[str] = []
        self._lock = threading.Lock()

    def attach(self, engine: Engine) -> "DriverSettingsAudit":
        event.listen(engine, "connect", self._on_connect)
        return self

    def check(self, dbapi_conn) -> list[str]:
        problems = []
        if getattr(dbapi_conn, "prepare_threshold", "missing") is not None:
            problems.append("prepare_threshold is not None")
        if getattr(dbapi_conn, "autocommit", None) is not False:
            problems.append("autocommit is not False")
        return problems

    def _on_connect(self, dbapi_conn, _record) -> None:
        problems = self.check(dbapi_conn)
        with self._lock:
            self.checked += 1
            self.violations.extend(problems)
        if problems:
            raise UnsafePooledConnection("; ".join(problems))


# ---------------------------------------------------------------- statement audit (heuristic, see limitations)
class _Scan:
    """Splits SQL into statements and masks comments and quoted text (same length, so positions line up with the raw
    text). Handles '...' with '' escapes, "...", $tag$...$tag$, -- and nested /* */ comments. E'' backslash escapes are
    not interpreted (documented limitation: the classifier is a heuristic over SQLAlchemy-issued text)."""

    DOLLAR = re.compile(r"\$[A-Za-z_][A-Za-z_0-9]*\$|\$\$")

    @classmethod
    def statements(cls, sql: str) -> list[tuple[str, str]]:
        out, raw, masked, i, n = [], [], [], 0, len(sql)

        def flush():
            r, m = "".join(raw), "".join(masked)
            if m.strip():
                out.append((r, m))
            raw.clear()
            masked.clear()

        while i < n:
            ch = sql[i]
            if ch == "-" and sql.startswith("--", i):
                j = sql.find("\n", i)
                j = n if j < 0 else j
                raw.append(" " * (j - i)), masked.append(" " * (j - i))
                i = j
            elif ch == "/" and sql.startswith("/*", i):
                depth, j = 1, i + 2
                while j < n and depth:
                    if sql.startswith("/*", j):
                        depth, j = depth + 1, j + 2
                    elif sql.startswith("*/", j):
                        depth, j = depth - 1, j + 2
                    else:
                        j += 1
                raw.append(" " * (j - i)), masked.append(" " * (j - i))
                i = j
            elif ch in ("'", '"'):
                j = i + 1
                while j < n:
                    if sql[j] == ch:
                        if j + 1 < n and sql[j + 1] == ch:
                            j += 2
                            continue
                        break
                    j += 1
                j = min(j + 1, n)
                raw.append(sql[i:j])
                masked.append(ch + "x" * max(0, j - i - 2) + (ch if j - i >= 2 else ""))
                i = j
            elif ch == "$" and cls.DOLLAR.match(sql, i):
                tag = cls.DOLLAR.match(sql, i).group(0)
                k = sql.find(tag, i + len(tag))
                j = n if k < 0 else k + len(tag)
                raw.append(sql[i:j])
                masked.append("'" + "x" * max(0, j - i - 2) + "'")
                i = j
            elif ch == ";":
                flush()
                i += 1
            else:
                raw.append(ch), masked.append(ch)
                i += 1
        flush()
        return out


def _set_config_problem(raw: str, masked: str) -> Optional[str]:
    for m in re.finditer(r"\bset_config\s*\(", masked, re.IGNORECASE):
        depth, start, args, j = 1, m.end(), [], m.end()
        while j < len(masked) and depth:
            c = masked[j]
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    args.append((start, j))
            elif c == "," and depth == 1:
                args.append((start, j))
                start = j + 1
            j += 1
        if depth or len(args) != 3:
            return "set_config not provably transaction-scoped"
        third = raw[args[2][0]:args[2][1]].strip().lower()
        if third != "true":
            return "set_config not provably transaction-scoped"
    return None


def classify_statement(sql: str) -> Optional[str]:
    """None when every statement in `sql` is allowed in a transaction-pooled runtime, else the reason (a fixed phrase,
    never the statement text).

    Prohibited: session SET/RESET/DISCARD, SET ROLE / SESSION AUTHORIZATION, set_config(..., false|0|non-literal),
    PREPARE/EXECUTE/DEALLOCATE, LISTEN/UNLISTEN/LOAD, DECLARE ... WITH HOLD, temporary objects, session advisory locks.
    Allowed: SET LOCAL, SET TRANSACTION, SET CONSTRAINTS, set_config(..., true), pg_advisory_xact_lock, FOR UPDATE,
    savepoints, BEGIN/COMMIT/ROLLBACK and ordinary DML/DDL/SELECT."""
    for raw, masked in _Scan.statements(sql or ""):
        norm = " ".join(masked.split()).upper()
        if re.match(r"SET\b", norm):
            if not re.match(r"SET (LOCAL|TRANSACTION|CONSTRAINTS)\b", norm):
                return "session-level SET"
        if re.match(r"(RESET|DISCARD)\b", norm):
            return "RESET or DISCARD"
        if re.match(r"(PREPARE|EXECUTE|DEALLOCATE)\b", norm):
            return "server-side prepared statement"
        if re.match(r"(LISTEN|UNLISTEN|LOAD)\b", norm):
            return "LISTEN, UNLISTEN or LOAD"
        if re.match(r"DECLARE\b", norm) and re.search(r"\bWITH HOLD\b", norm):
            return "WITH HOLD cursor"
        if re.search(r"\bCREATE (GLOBAL |LOCAL )?(TEMP|TEMPORARY)\b", norm) or \
                re.search(r"\bINTO (TEMP|TEMPORARY)\b", norm):
            return "temporary object"
        if re.search(r"\bPG_(TRY_)?ADVISORY_(LOCK|UNLOCK)", norm):
            return "session advisory lock"
        problem = _set_config_problem(raw, masked)
        if problem:
            return problem
    return None


def _first_keyword(sql: str) -> str:
    for _raw, masked in _Scan.statements(sql or ""):
        words = masked.split()
        return words[0].upper()[:16] if words else ""
    return ""


class StatementRecorder:
    """before_cursor_execute listener: counts statements SQLAlchemy sends and records prohibited ones as (reason, first
    keyword). Never stores statement text or parameters. It does NOT see psycopg's own transaction control, pre-ping's
    raw cursor, protocol-level Parse/Bind, or PgBouncer's server_check_query: the backend hygiene sweep covers those by
    outcome. Complementary evidence, not exhaustive monitoring."""

    def __init__(self):
        self.count = 0
        self.violations: list[tuple[str, str]] = []
        self._lock = threading.Lock()

    def attach(self, engine: Engine) -> "StatementRecorder":
        event.listen(engine, "before_cursor_execute", self._on_execute)
        return self

    def observe(self, statement: str) -> Optional[str]:
        reason = classify_statement(statement)
        with self._lock:
            self.count += 1
            if reason:
                self.violations.append((reason, _first_keyword(statement)))
        return reason

    def _on_execute(self, _conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        self.observe(statement)


# ---------------------------------------------------------------- backend hygiene sweep (server-side outcome)
HYGIENE_SQL = text(
    "SELECT pg_backend_pid() AS pid, current_setting('search_path') AS search_path, current_user::text AS cu, "
    "session_user::text AS su, (SELECT count(*) FROM pg_prepared_statements) AS prepared, "
    "(SELECT count(*) FROM pg_listening_channels()) AS listening, "
    "(pg_my_temp_schema() <> 0) AS has_temp_schema, "
    "(SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()) AS advisory, "
    "(SELECT count(*) FROM pg_cursors WHERE is_holdable) AS holdable, "
    "(SELECT coalesce(array_agg(name::text ORDER BY name), '{}') FROM pg_settings WHERE source = 'session' "
    " AND lower(name) <> ALL (CAST(:managed AS text[]))) AS session_settings")


def hygiene_problems(rows: list[dict], *, expected_search_path: str, expected_user: str = ALLOWED_BOOTSTRAP_USER,
                     expected_backends: Optional[int] = None) -> list[str]:
    """Pure check of sweep rows. Problems name the backend pid and the check, never a setting value."""
    problems = []
    pids = [r["pid"] for r in rows]
    if expected_backends is not None and len(set(pids)) != expected_backends:
        problems.append(f"expected {expected_backends} distinct backends, saw {len(set(pids))}")
    for r in rows:
        p = r["pid"]
        if r["search_path"] != expected_search_path:
            problems.append(f"pid {p}: search_path differs from the role default")
        if (r["cu"], r["su"]) != (expected_user, expected_user):
            problems.append(f"pid {p}: current_user/session_user is not the pooled login user")
        for key, what in (("prepared", "prepared statements"), ("listening", "LISTEN channels"),
                          ("advisory", "advisory locks"), ("holdable", "holdable cursors")):
            if r[key]:
                problems.append(f"pid {p}: {what} present")
        if r["has_temp_schema"]:
            problems.append(f"pid {p}: a temporary schema is in use")
        if list(r["session_settings"]):
            problems.append(f"pid {p}: session-level settings present: {', '.join(sorted(r['session_settings']))}")
    return problems


def backend_hygiene_sweep(engine: Engine, backends: int) -> list[dict]:
    """Hold `backends` overlapping transactions at once so every backend of a pool of that size is visited exactly once,
    and read its session state. Returns one row (dict) per transaction.

    HYGIENE_SQL is the ONLY statement in each transaction, so the observation never sees state the sweep itself set.
    (PostgreSQL reports a SET LOCAL value with pg_settings.source = 'session' while its transaction is open, so an
    earlier `SET LOCAL statement_timeout` here would have flagged every backend, and would have hidden a genuinely
    leaked session-level statement_timeout behind the sweep's own value.)
    Bounded without changing session state: the query reads only backend-local views (pg_settings, pg_prepared_statements,
    pg_cursors, pg_listening_channels) and pg_locks, none of which waits on a heavyweight lock; waiting for a backend
    is bounded by PgBouncer's query_wait_timeout (30 s, asserted in B0.3), connecting by connect_timeout, and a client
    QueuePool checkout by its pool_timeout.
    Observation limit: pg_settings does not display custom placeholder options (names like poc.x) unless the defining
    extension module is loaded (PostgreSQL 16, view-pg-settings), so a leaked custom placeholder is NOT detected here;
    only current_setting(name, true) for a known name reveals it (as B2 does)."""
    rows = []
    with ExitStack() as stack:
        for _ in range(backends):
            c = stack.enter_context(engine.connect())
            stack.enter_context(c.begin())
            rows.append(dict(c.execute(HYGIENE_SQL, {"managed": list(PGBOUNCER_MANAGED_PARAMETERS)}).mappings()
                             .one()))
    return rows


def direct_search_path(admin: Engine) -> str:
    with admin.connect() as c:
        return c.execute(text("SHOW search_path")).scalar_one()


# ---------------------------------------------------------------- same-database identity, per alias
IDENTITY_SQL = text("SELECT current_database(), current_user::text, pg_postmaster_start_time()::text")


def write_identity_token(admin: Engine, cp: ControlPlane) -> str:
    """A random token written by the VERIFIED direct engine into the tracked control schema (dropped with it)."""
    token = "identity_" + secrets.token_hex(12)
    with admin.begin() as c:
        c.execute(cp.workspaces.insert().values(id=token, schema_name=new_workspace_schema(), state="identity"))
    return token


def read_identity(engine: Engine, cp: ControlPlane, token: str) -> tuple:
    with engine.connect() as c:
        who = tuple(c.execute(IDENTITY_SQL).one())
        seen = c.execute(select(cp.workspaces.c.id).where(cp.workspaces.c.id == token)).first() is not None
    return (*who, seen)


def verify_alias_identity(direct_identity: tuple, engine: Engine, cp: ControlPlane, token: str, alias: str) -> tuple:
    """The alias must read back the token the direct engine wrote, and report the same database, user and postmaster
    start time. Raises UnsafeTarget naming only the alias and the component that differs."""
    got = read_identity(engine, cp, token)
    names = ("database", "user", "postmaster start time", "identity token")
    diffs = [n for n, a, b in zip(names, direct_identity, got) if a != b]
    if diffs:
        raise UnsafeTarget(f"pooled alias {alias} does not reach the verified direct database ({', '.join(diffs)} "
                           "differ). No pooled write was made.")
    return got


def direct_preflight(admin: Engine) -> str:
    """The 5.2a defence in depth, after connecting: the PoC database and user, PostgreSQL 16+, and no store tables in
    public. Returns the role's default search_path."""
    with admin.connect() as c:
        who = c.execute(text("SELECT current_database(), current_user, current_setting('server_version_num')::int"))\
            .one()
        if (who[0], who[1]) != (ALLOWED_DATABASE, ALLOWED_BOOTSTRAP_USER):
            raise UnsafeTarget("the direct connection is not the PoC database and user")
        if who[2] < 160000:
            raise UnsafeTarget("the PoC expects PostgreSQL 16")
        in_public = [t for t in metadata.tables
                     if c.execute(text("SELECT to_regclass(:n)"), {"n": f"public.{t}"}).scalar() is not None]
        if in_public:
            raise UnsafeTarget("the public schema already holds store tables. Nothing was changed.")
        return c.execute(text("SHOW search_path")).scalar_one()


# ---------------------------------------------------------------- stats-only console
CONSOLE_COMMANDS = frozenset({"SHOW VERSION", "SHOW CONFIG", "SHOW DATABASES", "SHOW POOLS", "SHOW SERVERS"})


class ConsoleError(RuntimeError):
    """The PgBouncer console refused a command or could not be reached. Never carries a driver message."""


@contextmanager
def console(curl: URL) -> Iterator[Callable[[str], list[dict]]]:
    """An autocommit, simple-query (ClientCursor) connection to the stats console. Yields show(command) -> rows as
    dicts. Only the fixed read-only SHOW commands are sent."""
    validate_pooled_url(curl, console=True)
    try:
        conn = psycopg.connect(**_libpq_kwargs(curl), autocommit=True, prepare_threshold=None,
                               cursor_factory=psycopg.ClientCursor)
    except psycopg.Error as e:
        raise ConsoleError(f"could not open the PgBouncer stats console ({safe_error(e)})") from None

    def show(command: str) -> list[dict]:
        if command not in CONSOLE_COMMANDS:
            raise ValueError("refused console command: not in the read-only allowlist")
        try:
            cur = conn.execute(command)
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]
        except psycopg.Error as e:
            raise ConsoleError(f"the PgBouncer console refused {command} ({safe_error(e)})") from None
    try:
        yield show
    finally:
        conn.close()


def console_rows(curl: URL, command: str) -> list[dict]:
    if command not in CONSOLE_COMMANDS:  # refused before connecting
        raise ValueError("refused console command: not in the read-only allowlist")
    with console(curl) as show:
        return show(command)


def config_map(rows: list[dict]) -> dict[str, str]:
    return {str(r["key"]): ("" if r["value"] is None else str(r["value"])) for r in rows}


def pool_rows(rows: list[dict], alias: str, user: str = ALLOWED_BOOTSTRAP_USER) -> list[dict]:
    """Only the rows of ONE database/user pool (excludes the console, other aliases and every direct connection)."""
    return [r for r in rows if r.get("database") == alias and r.get("user") == user]


def server_pids(show: Callable[[str], list[dict]], alias: str) -> list[int]:
    return [int(r["remote_pid"]) for r in pool_rows(show("SHOW SERVERS"), alias) if r.get("remote_pid") is not None]


def cl_waiting(show: Callable[[str], list[dict]], alias: str) -> int:
    rows = pool_rows(show("SHOW POOLS"), alias)
    return int(rows[0]["cl_waiting"]) if rows else 0


# ---------------------------------------------------------------- raw pooled connections (B6, B7)
class PooledConnectError(RuntimeError):
    pass


def raw_pooled_connection(url: URL, *, prepare_threshold: Optional[int] = None) -> psycopg.Connection:
    """A raw psycopg client connection to a validated pooled alias (outside SQLAlchemy). A prepare_threshold other than
    None is accepted ONLY for the isolated hazard alias (B7 negative control)."""
    validate_pooled_url(url)
    if prepare_threshold is not None and url.database != HAZARD_ALIAS:
        raise UnsafePooledConnection("server-side prepared statements are allowed only on the hazard alias")
    try:
        return psycopg.connect(**_libpq_kwargs(url), prepare_threshold=prepare_threshold, autocommit=False)
    except psycopg.Error as e:
        raise PooledConnectError(f"could not open a pooled connection ({safe_error(e)})") from None


# ---------------------------------------------------------------- bounded waits, threads and termination
def wait_until(predicate: Callable[[], bool], timeout: float, interval: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)


# Every database-touching worker thread the harness starts is registered here until it really ends. A thread cannot be
# killed, so a worker that outlives its test's deadline may still hold a connection or a transaction (and its locks).
# PooledTracker refuses to drop anything while any registered worker is alive, instead of racing it.
_WORKERS: set = set()
_WORKERS_LOCK = threading.Lock()


def start_worker(target: Callable[[], None], *, name: str) -> threading.Thread:
    """Start a registered daemon worker; it deregisters itself when its target returns or raises."""
    def run():
        try:
            target()
        finally:
            with _WORKERS_LOCK:
                _WORKERS.discard(threading.current_thread())
    t = threading.Thread(target=run, daemon=True, name=name)
    with _WORKERS_LOCK:
        _WORKERS.add(t)
    t.start()
    return t


def live_workers() -> list:
    with _WORKERS_LOCK:
        return [t for t in _WORKERS if t.is_alive()]


def quiesce_workers(timeout: float) -> int:
    """Wait (bounded, ONE deadline for everything) for every registered worker thread to end AND every registered
    busy probe to report idle. Returns how many are still active: live registered threads plus the operations the
    probes still count (a probe that errs or answers nonsense counts as busy). 0 is the only "quiet"."""
    deadline = time.monotonic() + timeout
    for t in live_workers():
        t.join(max(0.0, deadline - time.monotonic()))
    busy = sum(_probe_count(p, max(0.0, deadline - time.monotonic())) for _n, p in _probe_items())
    return len(live_workers()) + busy


# ---------------------------------------------------------------- busy probes (Batch 5.3c.4)
# Database work that does not run on a registered thread: production hosted resolution (HostedRuntime.drain) and
# AnyIO / executor request work counted by an OperationTracker. Each registers a PROBE: probe(timeout) waits at most
# `timeout` seconds and returns how many tracked operations are still active. quiesce_workers() includes them, so
# PooledTracker drops, rt_env/legacy cleanup and guard_engine_disposal all refuse while one is busy. A probe stays
# registered until its owner confirms it idle and unregisters it (a deferred cleanup keeps it registered).
# A probe counts ONLY outstanding resource-accessing operations. Cleanup states that involve no running work are kept
# separately and stay visible: unresolved_releases() (a hosted runtime whose close was deferred or whose owner failed
# to close) and unresolved_disposals() (a guarded engine whose disposal was refused or raised). Neither makes a probe
# busy, so neither can block its own engines' eventual disposal once the work has really ended.
_PROBES: dict = {}  # token -> (name, probe)
_PROBES_LOCK = threading.Lock()
_PROBE_TOKENS = iter(range(1, sys.maxsize))


def register_busy_probe(name: str, probe: Callable[[float], int]) -> int:
    if not callable(probe):
        raise TypeError("a busy probe must be callable")
    with _PROBES_LOCK:
        token = next(_PROBE_TOKENS)
        _PROBES[token] = (str(name), probe)
    return token


def unregister_busy_probe(token: int) -> None:
    with _PROBES_LOCK:
        _PROBES.pop(token, None)


def _probe_items() -> list:
    with _PROBES_LOCK:
        return list(_PROBES.values())


def _probe_count(probe: Callable[[float], int], timeout: float) -> int:
    """Never "idle" by accident: an exception, a bool, a non-int or a negative answer counts as one busy operation."""
    try:
        n = probe(timeout)
    except Exception:  # noqa: BLE001 - an unknown state is not quiescence
        return 1
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        return 1
    return n


def busy_probes() -> list[str]:
    """Names of registered probes that are busy (or failing) right now. Does not wait."""
    return sorted(name for name, p in _probe_items() if _probe_count(p, 0.0))


def registered_probe_names() -> list[str]:
    return sorted(name for name, _p in _probe_items())


RELEASED, OUTSTANDING, DEFERRED, OWNER_FAILED = "released", "outstanding", "deferred", "owner_failed"
_UNRESOLVED_RELEASES: dict = {}  # probe token -> (runtime name, status): every release that did not complete


@dataclass(frozen=True)
class ReleaseOutcome:
    """The result of release_hosted_runtime. Truthy ONLY for RELEASED, so `if not release(...)` keeps its meaning.
      outstanding   resource-accessing resolutions still in flight (its busy probe stays busy: cleanup refuses);
      deferred      closed to new work, none in flight, the owner not closed yet (another close() was still disposing
                    it at the deadline): retry later;
      owner_failed  the owner's close() raised (e.g. a refused engine disposal): never reported closed, never retried
                    by HostedRuntime; the engines it could not dispose stay listed in unresolved_disposals();
      released      the owner is confirmed closed and nothing is in flight: the probe is unregistered."""
    status: str
    in_flight: int = 0
    error: str = ""

    def __bool__(self) -> bool:
        return self.status == RELEASED


def release_hosted_runtime(token: int, runtime, timeout: float) -> ReleaseOutcome:
    """Close a HostedRuntime registered as a busy probe (token). Only a confirmed close with nothing in flight
    unregisters the probe; anything else is recorded in unresolved_releases() (a later successful call clears it).
    The probe itself only ever counts IN-FLIGHT resolutions: a deferred or failed release is visible here and in the
    audits, but never makes quiesce_workers() report the runtime busy, so it cannot block its own engines' eventual
    disposal once they are really idle."""
    error = ""
    try:
        closed = runtime.close(timeout) is True
    except Exception as e:  # noqa: BLE001 - an owner that failed to close is not a successful release
        closed, error = False, safe_error(e)
    left = _probe_count(runtime.drain, 0.0)
    state = getattr(runtime, "owner_state", None)
    if left:
        status = OUTSTANDING
    elif error or state == "failed":
        status = OWNER_FAILED
    elif closed:
        status = RELEASED
    else:
        status = DEFERRED
    with _PROBES_LOCK:
        name = _PROBES.get(token, (f"probe-{token}", None))[0]
        if status == RELEASED:
            _PROBES.pop(token, None)
            _UNRESOLVED_RELEASES.pop(token, None)
        else:
            _UNRESOLVED_RELEASES[token] = (name, status)
    return ReleaseOutcome(status, left, error)


def unresolved_releases() -> dict[str, str]:
    """runtime name -> status, for every hosted runtime whose release did not (yet) complete."""
    with _PROBES_LOCK:
        return {name: status for name, status in _UNRESOLVED_RELEASES.values()}


class _TrackedOperation:
    """One operation of an OperationTracker: pending (scheduled) -> running (its function entered) -> ended. Ends
    exactly once: when its function returns or raises, or, if it never started, when it is abandoned (then it can
    never start later)."""
    __slots__ = ("_tracker", "_lock", "_state")

    def __init__(self, tracker: "OperationTracker"):
        self._tracker, self._lock, self._state = tracker, threading.Lock(), "pending"

    def wrap(self, fn: Callable) -> Callable:
        def run(*args, **kwargs):
            with self._lock:
                if self._state != "pending":
                    raise RuntimeError("a tracked operation abandoned before it started never runs")
                self._state = "running"
            try:
                return fn(*args, **kwargs)
            finally:
                self._end()
        return run

    def _end(self) -> None:
        with self._lock:
            if self._state == "ended":
                return
            self._state = "ended"
        self._tracker._done()

    def abandon(self) -> None:
        """The scheduler gave up on it: if it has not started it is ended now (and never starts); if it is running,
        the thread running it ends it."""
        with self._lock:
            if self._state != "pending":
                return
            self._state = "ended"
        self._tracker._done()


class TrackerSealed(RuntimeError):
    """A tracked operation was attempted after its tracker was sealed for cleanup: it never starts."""


class OperationTracker:
    """Counts operations that may touch database resources on threads this harness does not own (AnyIO workers that
    run sync routes, dependencies and background tasks; executor jobs). An operation counts from the moment it is
    scheduled until its function returns in its thread, or until it is known never to start. wait_idle(timeout) is a
    busy probe. Counting stops nothing: it only tells cleanup whether it may proceed."""

    def __init__(self, name: str):
        self.name = name
        self._cond = threading.Condition()
        self._active = 0
        self._sealed = False

    def active(self) -> int:
        with self._cond:
            return self._active

    @property
    def sealed(self) -> bool:
        with self._cond:
            return self._sealed

    def seal(self) -> None:
        """From now on begin() refuses (TrackerSealed): once a cleanup has waited for idle, no new tracked operation
        can start behind it. Operations already counted keep running and keep being counted."""
        with self._cond:
            self._sealed = True

    def unseal(self) -> None:
        with self._cond:
            self._sealed = False

    def begin(self) -> _TrackedOperation:
        with self._cond:
            if self._sealed:
                raise TrackerSealed(f"{self.name}: cleanup has begun; no new tracked operation may start")
            self._active += 1
        return _TrackedOperation(self)

    def _done(self) -> None:
        with self._cond:
            self._active -= 1
            if self._active == 0:
                self._cond.notify_all()

    def wait_idle(self, timeout: float) -> int:
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while self._active:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            return self._active

    def threadpool(self, real: Callable) -> Callable:
        """A drop-in for starlette's run_in_threadpool that counts each call until its function has really finished
        in the worker thread, even when the awaiting task is cancelled natively and AnyIO abandons the worker."""
        async def tracked(func, *args, **kwargs):
            op = self.begin()
            try:
                return await real(op.wrap(func), *args, **kwargs)
            except BaseException:
                op.abandon()  # never started (cancelled while queued): ended now; already running: its thread ends it
                raise
        return tracked

    def submit(self, executor, fn: Callable):
        """executor.submit(fn), counted until fn has finished (or the future was cancelled before it started)."""
        op = self.begin()
        try:
            fut = executor.submit(op.wrap(fn))
        except BaseException:
            op.abandon()
            raise
        fut.add_done_callback(lambda _f: op.abandon())
        return fut


# ---------------------------------------------------------------- engine disposal guard (Batch 5.3c.4)
DISPOSAL_QUIESCE_S = 30.0  # read at call time, so a test can shorten it
DISPOSAL_DEFERRED: list = []  # (engine name, live thread names, busy probe names): diagnostics, never cleared
_UNDISPOSED: dict = {}  # id(engine) -> (name, engine): refused or failed, and not yet disposed successfully


class DisposalRefused(RuntimeError):
    """TEST-ONLY. A guarded engine was NOT disposed because tracked work was still active. Raised (never returned as
    None, which a real dispose() also returns), so an owner such as SharedEngines.close() fails instead of reporting
    the engines closed. A negative-control test expects it with pytest.raises(DisposalRefused); anywhere else it is
    an unexpected teardown failure. Until the engine is later disposed successfully it stays listed in
    unresolved_disposals(), and tracked drops (PooledTracker) refuse."""


def guard_engine_disposal(engines: Mapping[str, Engine]) -> None:
    """Wrap dispose() on each engine (idempotent): while any registered worker thread is alive or any busy probe is
    busy after ONE bounded quiesce, the engine is NOT disposed: DisposalRefused is raised and the engine is recorded
    (DISPOSAL_DEFERRED, unresolved_disposals()). Otherwise the original dispose() runs, and a success clears an earlier
    refusal (the retry once the work has really ended). Nothing is terminated or disconnected."""
    for name, engine in engines.items():
        if getattr(engine, "_poc_disposal_guarded", False):
            continue
        original = engine.dispose

        def guarded(*args, _orig=original, _name=name, _engine=engine, **kwargs):
            if quiesce_workers(DISPOSAL_QUIESCE_S):
                entry = (_name, sorted(t.name for t in live_workers()), busy_probes())
                with _PROBES_LOCK:
                    DISPOSAL_DEFERRED.append(entry)
                    _UNDISPOSED[id(_engine)] = (_name, _engine)
                raise DisposalRefused(f"engine {_name!r} NOT disposed: still active: threads {entry[1]}, probes "
                                      f"{entry[2]}")
            try:
                result = _orig(*args, **kwargs)
            except BaseException:
                with _PROBES_LOCK:
                    _UNDISPOSED[id(_engine)] = (_name, _engine)
                raise
            with _PROBES_LOCK:
                _UNDISPOSED.pop(id(_engine), None)
            return result
        engine.dispose = guarded
        engine._poc_disposal_guarded = True


def unresolved_disposals() -> list[str]:
    """Names of guarded engines whose disposal was refused (or raised) and has not since succeeded."""
    with _PROBES_LOCK:
        return sorted(name for name, _e in _UNDISPOSED.values())


def disposal_unresolved(engine) -> bool:
    with _PROBES_LOCK:
        return id(engine) in _UNDISPOSED


def bounded_race(n: int, fn: Callable[[int], object], *, timeout: float = 60.0) -> list:
    """n registered daemon threads start together (barrier), bounded by one overall deadline. Every thread must have
    terminated and none may have raised; failures report thread counts and exception types only. A thread still alive
    at the deadline stays registered (see _WORKERS), so cleanup waits for it or refuses rather than dropping under it."""
    barrier, out, errors, lock = threading.Barrier(n), [None] * n, [], threading.Lock()

    def go(i):
        try:
            barrier.wait(timeout)
            out[i] = fn(i)
        except BaseException as e:  # noqa: BLE001
            with lock:
                errors.append(safe_error(e))
    ts = []
    for i in range(n):
        ts.append(start_worker(lambda i=i: go(i), name=f"poc-race-{i}"))
    deadline = time.monotonic() + timeout
    for t in ts:
        t.join(max(0.0, deadline - time.monotonic()))
    alive = sum(t.is_alive() for t in ts)
    if alive:
        raise AssertionError(f"{alive} of {n} worker threads did not finish within {timeout}s")
    if errors:
        raise AssertionError(f"worker errors: {sorted(errors)}")
    return out


class RefusedTermination(RuntimeError):
    """pg_terminate_backend was refused because the backend's ownership could not be verified."""


ACTIVITY_SQL = text("SELECT pid, datname::text, usename::text, application_name, state, backend_type, "
                    "backend_xid IS NOT NULL AS has_xid FROM pg_stat_activity WHERE pid = :pid")


def backend_activity(admin: Engine, pid: int) -> Optional[dict]:
    with admin.connect() as c:
        row = c.execute(ACTIVITY_SQL, {"pid": pid}).mappings().first()
    return dict(row) if row else None


def terminate_verified_backend(admin: Engine, curl: URL, pid: object, *, alias: str, states: frozenset,
                               application_name: Optional[str] = None, require_xid: bool = False,
                               timeout: float = 15.0) -> None:
    """Terminate ONE backend, only after proving it is a PgBouncer server of `alias` for the PoC user and database, in
    an expected state (and, if given, carrying the transaction-scoped token as application_name). Runs on the verified
    direct engine; waits a bounded time for the backend to exit."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise RefusedTermination("refused: not a backend pid")
    if alias not in POOLED_ALIASES:
        raise RefusedTermination("refused: not a pooled alias")
    with admin.connect() as c:
        own = c.execute(select(func.pg_backend_pid())).scalar_one()
    if pid == own:
        raise RefusedTermination("refused: that is the harness's own direct connection")
    row = backend_activity(admin, pid)
    if row is None:
        raise RefusedTermination("refused: no such backend")
    checks = {
        "database": row["datname"] == ALLOWED_DATABASE,
        "user": row["usename"] == ALLOWED_BOOTSTRAP_USER,
        "backend type": row["backend_type"] == "client backend",
        "state": row["state"] in states,
        "token": application_name is None or row["application_name"] == application_name,
        "open transaction id": not require_xid or bool(row["has_xid"]),
    }
    failed = [k for k, ok in checks.items() if not ok]
    if failed:
        raise RefusedTermination(f"refused: backend ownership not verified ({', '.join(failed)})")
    with console(curl) as show:
        if server_pids(show, alias).count(pid) != 1:
            raise RefusedTermination("refused: PgBouncer does not list that backend as a server of the alias")
    with admin.connect() as c:
        ok = c.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid}).scalar_one()
        c.commit()
    if not ok:
        raise RuntimeError("pg_terminate_backend returned false")
    if not wait_until(lambda: backend_activity(admin, pid) is None, timeout):
        raise RuntimeError(f"the terminated backend did not exit within {timeout}s")


class PooledTracker(Tracker):
    """The 5.2a Tracker (unchanged, still used by the 5.2a suite) plus two guards for the pooled suites:
    1. nothing is dropped while a registered worker thread is still alive (bounded wait, then refuse and report);
    2. a workspace DROP gives up after lock_timeout instead of waiting forever behind a lock some connection holds."""

    LOCK_TIMEOUT = "15s"

    def __init__(self, engine: Engine, *, quiesce_timeout: float = 60.0):
        super().__init__(engine)
        self.quiesce_timeout = quiesce_timeout

    def _require_quiet(self) -> None:
        alive = quiesce_workers(self.quiesce_timeout)
        if alive:
            raise RefusedCleanup(f"refused: {alive} worker thread(s) or tracked operation(s) (busy probes: "
                                 f"{busy_probes()}) from a timed-out experiment are still running; nothing is dropped "
                                 "while they may be using it")
        undisposed = unresolved_disposals()  # 5.3c.4: a refused/failed disposal is never followed by silent drops
        if undisposed:
            raise RefusedCleanup(f"refused: engine disposal unresolved for {undisposed} (refused while tracked work "
                                 "was active and not disposed since); nothing is dropped until it is")

    def drop_schema(self, name: str) -> None:
        self._require_quiet()
        with self._lock:
            if name not in self.schemas:
                raise RefusedCleanup("refused: this schema was not created by this test run")
        with self.engine.begin() as c:
            c.execute(text(f"SET LOCAL lock_timeout = '{self.LOCK_TIMEOUT}'"))
            c.execute(text(f"DROP SCHEMA IF EXISTS {quote_ident(checked_workspace_schema(name))} CASCADE"))
        with self._lock:
            self.schemas.discard(name)

    def drop_role(self, role: str) -> None:
        self._require_quiet()
        super().drop_role(role)

    def drop_all(self) -> list[str]:
        try:
            self._require_quiet()
        except RefusedCleanup:
            left = len(self.schemas) + len(self.controls) + len(self.roles)
            return [f"cleanup deferred: {len(live_workers())} worker thread(s) still running, busy probes "
                    f"{busy_probes()}, unresolved disposals {unresolved_disposals()}; {left} tracked "
                    f"object(s) left in place (workspace schemas: {sorted(self.schemas)}; control schemas: "
                    f"{sorted(self.controls)}; roles: {sorted(self.roles)})"]
        return super().drop_all()


_SAFE_MESSAGE_ERRORS = (UnsafeTarget, InvalidSchemaName, UnsafeTranslateMap, RefusedCleanup, UnsafePooledConnection,
                        PooledSetupError, ConsoleError, PooledConnectError, RefusedTermination)


# ---------------------------------------------------------------- the pooled environment (fixture body)
@dataclass
class PooledEnv:
    direct_url: URL
    admin: Engine
    tracker: Tracker
    cp: ControlPlane
    console_url: URL
    expected_search_path: str
    identity: dict
    engines: dict = field(default_factory=dict)
    recorder: StatementRecorder = field(default_factory=StatementRecorder)
    driver_audit: DriverSettingsAudit = field(default_factory=DriverSettingsAudit)
    cleanup_failures: list = field(default_factory=list)

    def pooled(self, alias: str) -> URL:
        return pooled_url(self.direct_url, alias)


@contextmanager
def pooled_environment(engine_specs: Mapping[str, tuple], *, record_statements: bool = True,
                       env: Mapping[str, str] = os.environ) -> Iterator[PooledEnv]:
    """engine_specs: name -> (alias, make_pooled_engine kwargs).

    Order: validate every target (direct, all aliases, console) before connecting -> direct preflight (defence in depth)
    -> tracked control schema -> identity token written directly -> EACH of the three aliases independently reads it
    back on its own throwaway engine (reads only) -> only then the runtime engines exist. Cleanup drops tracked objects
    on the verified direct engine even if a pooled step failed; nothing is ever cleaned up through a pooled target."""
    direct = poc_database_url(env)
    if direct is None:
        raise UnsafeTarget(f"{ENV_VAR} is not set")
    if not pgbouncer_enabled(env):
        raise UnsafeTarget(f"{PGBOUNCER_ENV_VAR}=1 is required for the PgBouncer experiments")
    for alias in POOLED_ALIASES:
        pooled_url(direct, alias)
    curl = console_url(direct)
    for alias, _kw in engine_specs.values():
        pooled_url(direct, alias)
    with sanitized_setup("creating the direct admin engine"):
        admin = make_shared_engine(direct, pool_size=5, max_overflow=5, pool_timeout=30)
    tracker = PooledTracker(admin)
    engines: dict = {}
    direct_verified = False
    penv: Optional[PooledEnv] = None
    try:
        with sanitized_setup("direct preflight"):
            expected_path = direct_preflight(admin)
        direct_verified = True
        with sanitized_setup("creating the control schema and identity token"):
            cp = tracker.create_control()
            token = write_identity_token(admin, cp)
            direct_identity = read_identity(admin, cp, token)
        if direct_identity[3] is not True:
            raise UnsafeTarget("the direct engine cannot read its own identity token")
        recorder, audit = StatementRecorder(), DriverSettingsAudit()
        identity = {}
        for alias in POOLED_ALIASES:
            with sanitized_setup(f"identity probe of pooled alias {alias}"):
                probe = make_pooled_engine(pooled_url(direct, alias), nullpool=True)
                audit.attach(probe)
                if record_statements:
                    recorder.attach(probe)
                try:
                    identity[alias] = verify_alias_identity(direct_identity, probe, cp, token, alias)
                finally:
                    probe.dispose()
        for name, (alias, kw) in engine_specs.items():
            with sanitized_setup(f"creating pooled engine {name}"):
                e = make_pooled_engine(pooled_url(direct, alias), **kw)
            engines[name] = e
            audit.attach(e)
            if record_statements:
                recorder.attach(e)
        penv = PooledEnv(direct, admin, tracker, cp, curl, expected_path, identity, engines, recorder, audit)
        yield penv
    finally:
        # no drop while a worker thread from a timed-out experiment may still be using the resources (PooledTracker
        # refuses and reports instead); disposing pools does not close connections a straggler has checked out
        for e in engines.values():
            e.dispose()
        failed = tracker.drop_all() if direct_verified else []
        admin.dispose()
        if penv is not None:
            penv.cleanup_failures = failed  # the fixture asserts it is empty
        elif failed:
            # setup failed before the environment existed: keep the original exception, add the cleanup outcome to it
            in_flight = sys.exc_info()[1]
            if in_flight is not None:
                in_flight.add_note(f"cleanup could not drop: {failed}")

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
"""
from __future__ import annotations

import contextvars
import os
import re
import secrets
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Mapping, Optional

from sqlalchemy import CheckConstraint, Column, MetaData, Table, Text, create_engine, inspect, select, text, update
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.engine import URL, Connection, Engine, make_url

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

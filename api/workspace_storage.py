"""Workspace storage foundation (Batch 5.3a): engines, their owner, atomic provisioning, runtime-role checks. OWNER: Tarang.

One PostgreSQL schema per workspace (ws_<16 hex>), selected per connection by SqlStore.for_workspace with a fresh
schema_translate_map; never by search_path. Two engines with different jobs:

  runtime  serves SqlStore.for_workspace only (DML through the store methods). Intended to log in as ONE shared,
           restricted database role (no superuser, no BYPASSRLS, an empty role-level search_path, DML grants on
           provisioned workspace schemas only). That is defence in depth, NOT tenant authorization: which user may use
           which workspace is decided by verified membership (Batch 5.4) before a store is ever resolved.
  admin    provisioning, DDL and schema inspection only. Owns the workspace schemas and tables.

The role of an engine is recorded on the engine itself (an engine-level execution option set by the factories below)
and CHECKED: provisioning refuses anything but an admin engine; SqlStore.for_workspace refuses anything but a runtime
engine. SharedEngines is the only owner of both engines; workspace stores borrow the runtime engine and never dispose it.

Not here (later batches): HTTP/request context and store resolution (5.3b), authentication and membership (5.4),
the permanent workspace registry (5.4/5.5), migrations (before hosted release: create_all is NOT a migration
mechanism; an incompatible existing schema fails closed with SchemaMismatchError and is never repaired).

Dependencies are one-way: this module imports api.store_sql; api.store_sql never imports this module.
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import URL, Connection, Engine
from sqlalchemy.pool import NullPool
from sqlalchemy.sql.elements import TextClause

from api.store_sql import (ADMIN_ENGINE, ENGINE_ROLE_OPTION, RUNTIME_ENGINE, SEED, InvalidWorkspaceSchema, SqlStore,
                           UnsafeTranslateMap, WorkspaceSchema, WrongEngineRole, check_schema, engine_role,
                           mapped_workspace, metadata, normalise_url, require_engine_role)

__all__ = [
    "WorkspaceSchema", "InvalidWorkspaceSchema", "UnsafeTranslateMap", "WrongEngineRole", "mapped_workspace",
    "StorageConfigError", "UnsafeDriverSettings", "make_runtime_engine", "make_admin_engine", "SharedEngines",
    "EnginesClosed", "InvalidRoleName", "ProvisioningRefused", "provision_workspace_schema", "RUNTIME_TABLE_PRIVILEGES",
    "RuntimeRestrictionReport", "RuntimeNotRestricted", "check_runtime_restrictions", "verify_runtime_restrictions",
    "validated_role_name", "quote_identifier", "engine_role",
]


# ---------------------------------------------------------------- engines
class StorageConfigError(RuntimeError):
    """An engine could not be created. Carries the exception type only: never the URL, password or driver text."""


class UnsafeDriverSettings(RuntimeError):
    """A new DBAPI connection did not have prepare_threshold=None and autocommit off."""


def _check_driver_settings(dbapi_conn, _record) -> None:
    if getattr(dbapi_conn, "prepare_threshold", "missing") is not None:
        raise UnsafeDriverSettings("prepare_threshold is not None: server-side prepared statements are not allowed")
    if getattr(dbapi_conn, "autocommit", None) is not False:
        raise UnsafeDriverSettings("autocommit must be off for store transactions")


def _make_pg_engine(url: str | URL, role: str, *, pool_size: int, max_overflow: int, pool_timeout: float,
                    nullpool: bool, connect_timeout: Optional[int]) -> Engine:
    try:
        u = normalise_url(url)
        if u.get_backend_name() != "postgresql":
            raise StorageConfigError("workspace storage engines are PostgreSQL only")
        connect_args: dict = {"prepare_threshold": None}  # transaction poolers cannot keep prepared statements
        if connect_timeout is not None:
            connect_args["connect_timeout"] = int(connect_timeout)
        kw: dict = dict(pool_pre_ping=True, hide_parameters=True, connect_args=connect_args,
                        execution_options={ENGINE_ROLE_OPTION: role})
        if nullpool:
            kw["poolclass"] = NullPool
        else:
            kw.update(pool_size=pool_size, max_overflow=max_overflow, pool_timeout=pool_timeout)
        engine = create_engine(u.set(drivername="postgresql+psycopg"), **kw)
    except StorageConfigError:
        raise
    except Exception as e:  # noqa: BLE001 - URL parse and driver errors can quote the URL or password
        raise StorageConfigError(f"the {role} database engine could not be created ({type(e).__name__})") from None
    event.listen(engine, "connect", _check_driver_settings)
    return engine


def make_runtime_engine(url: str | URL, *, pool_size: int = 5, max_overflow: int = 5, pool_timeout: float = 30,
                        nullpool: bool = False, connect_timeout: Optional[int] = 10) -> Engine:
    """The shared engine for SqlStore.for_workspace. No connection is made here. Endpoint policy (which hosts are
    allowed) is the caller's job, not this factory's."""
    return _make_pg_engine(url, RUNTIME_ENGINE, pool_size=pool_size, max_overflow=max_overflow,
                           pool_timeout=pool_timeout, nullpool=nullpool, connect_timeout=connect_timeout)


def make_admin_engine(url: str | URL, *, pool_size: int = 2, max_overflow: int = 2, pool_timeout: float = 30,
                      nullpool: bool = False, connect_timeout: Optional[int] = 10) -> Engine:
    """The engine for provisioning, DDL and schema inspection. No connection is made here."""
    return _make_pg_engine(url, ADMIN_ENGINE, pool_size=pool_size, max_overflow=max_overflow,
                           pool_timeout=pool_timeout, nullpool=nullpool, connect_timeout=connect_timeout)


class EnginesClosed(RuntimeError):
    """SharedEngines was closed; its engines must not be handed out again."""


class SharedEngines:
    """The ONE owner of the runtime and admin engines (an application creates it at startup and closes it at
    shutdown). close() disposes both exactly once, is safe to call again, and still disposes the second engine if
    disposing the first fails. Workspace stores only borrow `runtime`."""

    def __init__(self, runtime: Engine, admin: Engine):
        require_engine_role(runtime, RUNTIME_ENGINE)
        require_engine_role(admin, ADMIN_ENGINE)
        if runtime is admin:
            raise WrongEngineRole("the runtime and admin engines must be different engines")
        self._runtime, self._admin = runtime, admin
        self._lock = threading.Lock()
        self._closed = False

    @classmethod
    def open(cls, runtime_url: str | URL, admin_url: str | URL, *, runtime_pool: Optional[dict] = None,
             admin_pool: Optional[dict] = None) -> "SharedEngines":
        """Create both engines; if the second cannot be created, the first is disposed before the error propagates."""
        runtime = make_runtime_engine(runtime_url, **(runtime_pool or {}))
        try:
            admin = make_admin_engine(admin_url, **(admin_pool or {}))
            return cls(runtime, admin)
        except BaseException:
            runtime.dispose()
            raise

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def runtime(self) -> Engine:
        if self._closed:
            raise EnginesClosed("the shared engines are closed")
        return self._runtime

    @property
    def admin(self) -> Engine:
        if self._closed:
            raise EnginesClosed("the shared engines are closed")
        return self._admin

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        errors = []
        for engine in (self._runtime, self._admin):
            try:
                engine.dispose()
            except Exception as e:  # noqa: BLE001 - keep disposing; report the type only
                errors.append(type(e).__name__)
        if errors:
            raise StorageConfigError(f"disposing the shared engines failed ({', '.join(errors)})")

    def __enter__(self) -> "SharedEngines":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


# ---------------------------------------------------------------- identifiers
ROLE_NAME_PATTERN = re.compile(r"[a-z_][a-z0-9_]{0,62}")


class InvalidRoleName(ValueError):
    """Not an acceptable runtime role name. The value is never echoed."""


def validated_role_name(name: object) -> str:
    """A plain lowercase identifier; never PUBLIC, never a pg_ predefined role."""
    if not isinstance(name, str) or not ROLE_NAME_PATTERN.fullmatch(name) or name == "public" \
            or name.startswith("pg_"):
        raise InvalidRoleName("refused runtime role name")
    return name


def quote_identifier(engine_or_conn, name: str) -> str:
    """Quote an identifier that has ALREADY been validated (workspace schema or role pattern) with the dialect's own
    quoting. Never call with unvalidated input."""
    if not re.fullmatch(r"[a-z0-9_]+", name or ""):
        raise InvalidRoleName("refused identifier")
    return engine_or_conn.dialect.identifier_preparer.quote_identifier(name)


# ---------------------------------------------------------------- provisioning
class ProvisioningRefused(RuntimeError):
    """Provisioning was refused before or during its transaction; nothing was kept."""


# Exactly what the store methods need: no DELETE (no store method deletes), no TRUNCATE, REFERENCES or TRIGGER, no
# schema CREATE, no ownership. Sequences: USAGE (nextval for the seq columns).
RUNTIME_TABLE_PRIVILEGES = ("SELECT", "INSERT", "UPDATE")
RUNTIME_SEQUENCE_PRIVILEGES = ("USAGE",)
# 5.7: append-only BY DATABASE PRIVILEGE (not only by code): the runtime role keeps SELECT + INSERT (and the sequence
# USAGE its seq column needs) but holds no UPDATE, DELETE or TRUNCATE on these tables.
APPEND_ONLY_TABLES = ("hosted_audit",)
APPEND_ONLY_PRIVILEGES = ("SELECT", "INSERT")
PROVISIONING_PHASES = ("schema_created", "schema_mapped", "tables_created", "seeded", "grants_applied",
                       "extension_done")


def _after_phase(phase: str) -> None:
    """Test seam: called after each provisioning phase. Does nothing in production."""
    return None


_TX_CONTROL = re.compile(r"\s*(COMMIT|ROLLBACK|BEGIN|START|END|ABORT|SAVEPOINT|RELEASE|PREPARE|SET|RESET|DISCARD)\b",
                         re.IGNORECASE)


class _ExtensionConnection:
    """What a trusted internal in-transaction extension receives: execute() only. No commit, rollback, close, begin or
    invalidate, and textual transaction-control or session-state statements are refused, so the extension cannot end,
    split or reconfigure the provisioning transaction."""

    def __init__(self, conn: Connection):
        self._conn = conn

    def execute(self, statement, parameters=None):
        if isinstance(statement, TextClause) and _TX_CONTROL.match(statement.text):
            raise ProvisioningRefused("an in-transaction extension may not control the transaction or session")
        return self._conn.execute(statement, parameters)


def provision_workspace_schema(admin: Engine, workspace: WorkspaceSchema, *, runtime_role: Optional[str] = None,
                               seed_path: Optional[str | Path] = SEED,
                               before_create: Optional[Callable[[_ExtensionConnection], None]] = None,
                               in_transaction: Optional[Callable[[_ExtensionConnection], None]] = None) -> None:
    """Create and fill ONE workspace schema in ONE transaction on the ADMIN engine, or leave nothing at all:

      before_create admission (optional) -> CREATE SCHEMA -> map the connection ({None: schema}, checked) ->
      explicit check_schema(c, schema) -> create_all
      + counter row -> seed (seed_path) -> runtime grants -> in_transaction(extension) -> COMMIT

    seed_path: SEED (default) loads the demo seed file; another path loads that file; None loads nothing (tables and
    the counter row only). runtime_role: the existing shared runtime role to grant RUNTIME_*_PRIVILEGES to (it must
    exist, not be a superuser or BYPASSRLS, and is never made an owner); None grants nothing.
    before_create: trusted admission code, called under the same transaction before any schema DDL.
    in_transaction: TRUSTED INTERNAL CODE ONLY (for example a later registry insert). It runs inside the same
    transaction, receives an execute-only proxy, and must not try to manage the transaction; never expose it to a
    client. Any exception anywhere rolls everything back. A concurrent provisioning of the same schema fails (the
    database's unique schema name) without touching the winner."""
    require_engine_role(admin, ADMIN_ENGINE)
    if not isinstance(workspace, WorkspaceSchema):
        raise TypeError("provisioning needs a WorkspaceSchema")
    role = validated_role_name(runtime_role) if runtime_role is not None else None
    if in_transaction is not None and not callable(in_transaction):
        raise TypeError("in_transaction must be callable")
    if before_create is not None and not callable(before_create):
        raise TypeError("before_create must be callable")
    loaded = SqlStore._load_seed(seed_path) if seed_path is not None else None  # parse before the transaction
    helper = SqlStore._detached(workspace)
    with admin.connect() as c:
        with c.begin() as tx:
            if before_create is not None:
                before_create(_ExtensionConnection(c))
                if c.get_transaction() is not tx or not tx.is_active:
                    raise ProvisioningRefused("the pre-creation extension ended the provisioning transaction")
            q_schema = quote_identifier(c, workspace.name)
            c.execute(text(f"CREATE SCHEMA {q_schema}"))
            _after_phase("schema_created")
            c.execution_options(schema_translate_map=workspace.translate_map())
            if mapped_workspace(c.get_execution_options().get("schema_translate_map")) != workspace:
                raise UnsafeTranslateMap("the provisioning connection is not mapped to the new workspace")
            check_schema(c, workspace.name)  # explicit schema; a brand-new schema has no tables and passes
            _after_phase("schema_mapped")
            helper._initialise_in(c)
            _after_phase("tables_created")
            if loaded is not None:
                helper._apply_seed(c, loaded)
            _after_phase("seeded")
            if role is not None:
                _grant_runtime(c, q_schema, role)
            _after_phase("grants_applied")
            if in_transaction is not None:
                in_transaction(_ExtensionConnection(c))
                if c.get_transaction() is not tx or not tx.is_active:
                    raise ProvisioningRefused("the in-transaction extension ended the provisioning transaction")
            _after_phase("extension_done")


def _grant_runtime(c: Connection, q_schema: str, role: str) -> None:
    row = c.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = :r"), {"r": role}).first()
    if row is None:
        raise ProvisioningRefused("the runtime role does not exist")
    if row.rolsuper or row.rolbypassrls:
        raise ProvisioningRefused("refused: the runtime role is a superuser or bypasses row security")
    q_role = quote_identifier(c, role)
    c.execute(text(f"GRANT USAGE ON SCHEMA {q_schema} TO {q_role}"))
    c.execute(text(f"GRANT {', '.join(RUNTIME_TABLE_PRIVILEGES)} ON ALL TABLES IN SCHEMA {q_schema} TO {q_role}"))
    c.execute(text(f"GRANT {', '.join(RUNTIME_SEQUENCE_PRIVILEGES)} ON ALL SEQUENCES IN SCHEMA {q_schema} "
                   f"TO {q_role}"))
    for table in APPEND_ONLY_TABLES:  # used by provisioning AND by the workspace migrations: one definition
        if c.execute(text("SELECT to_regclass(:t)"), {"t": f"{q_schema}.{table}"}).scalar() is not None:
            c.execute(text(f"REVOKE UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON {q_schema}.{table} "
                           f"FROM {q_role}"))


# ---------------------------------------------------------------- runtime restrictions
# Predefined roles whose membership would give a runtime login powers beyond its grants.
POWERFUL_PREDEFINED_ROLES = ("pg_read_all_data", "pg_write_all_data", "pg_execute_server_program",
                             "pg_read_server_files", "pg_write_server_files", "pg_signal_backend",
                             "pg_create_subscription", "pg_checkpoint", "pg_database_owner")

_FACTS_SQL = text("""
SELECT current_user::text AS cu, session_user::text AS su,
       current_setting('search_path') AS search_path,
       cardinality(current_schemas(false)) AS n_schemas,
       r.rolsuper, r.rolbypassrls, r.rolcreaterole, r.rolcreatedb, r.rolreplication,
       (SELECT coalesce(bool_or(m.rolsuper OR m.rolbypassrls OR m.rolcreaterole OR m.rolcreatedb OR m.rolreplication),
                        false)
          FROM pg_roles m WHERE m.oid <> r.oid AND pg_has_role(r.oid, m.oid, 'MEMBER')) AS member_of_privileged,
       (SELECT coalesce(array_agg(m.rolname::text ORDER BY m.rolname), '{}') FROM pg_roles m
         WHERE m.rolname = ANY (CAST(:powerful AS text[])) AND pg_has_role(r.oid, m.oid, 'MEMBER')) AS powerful,
       has_database_privilege(current_database(), 'CREATE') AS db_create,
       has_database_privilege(current_database(), 'TEMPORARY') AS db_temp,
       has_schema_privilege('public', 'CREATE') AS public_create,
       (SELECT count(*) FROM pg_namespace n WHERE n.nspowner = r.oid) AS owned_schemas,
       (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE c.relowner = r.oid AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema') AS owned_relations,
       (SELECT coalesce(array_agg(t ORDER BY t), '{}') FROM unnest(CAST(:tables AS text[])) AS t
         WHERE to_regclass('public.' || quote_ident(t)) IS NOT NULL
           AND has_table_privilege('public.' || quote_ident(t), 'SELECT')) AS public_store_tables
  FROM pg_roles r WHERE r.rolname = current_user
""")


@dataclass(frozen=True)
class RuntimeRestrictionReport:
    """What ONE runtime connection showed. A transaction pool may hand other backends out; role attributes, grants
    and role-level settings are the same for every backend of the same login, but session state is not (that is
    the pooling audit's job, not this check's)."""
    user: str
    problems: tuple = ()
    warnings: tuple = ()
    scope: str = "the checked connection (role attributes, grants and role-level settings)"


def evaluate_runtime_facts(f: dict) -> tuple[tuple, tuple]:
    """Pure: facts -> (problems, warnings). Messages name the check, never a value."""
    p, w = [], []
    if f["cu"] != f["su"]:
        p.append("current_user differs from the login role (a SET ROLE is in effect)")
    for key, what in (("rolsuper", "is a superuser"), ("rolbypassrls", "bypasses row security"),
                      ("rolcreaterole", "can create roles"), ("rolcreatedb", "can create databases"),
                      ("rolreplication", "is a replication role")):
        if f[key]:
            p.append(f"the runtime role {what}")
    if f["member_of_privileged"]:
        p.append("the runtime role is a member of a privileged role (effective capabilities beyond its grants)")
    if list(f["powerful"]):
        p.append("the runtime role is a member of powerful predefined roles: " + ", ".join(sorted(f["powerful"])))
    # SET search_path = '' is displayed as "" (one empty identifier); either spelling means empty. A path naming a
    # schema that does not exist yet is NOT accepted: it would start resolving the moment that schema appears.
    if f["search_path"] not in ("", '""') or f["n_schemas"] != 0:
        p.append("the runtime role's search_path is not empty (untranslated names could resolve)")
    if f["db_create"]:
        p.append("the runtime role can create schemas in the database")
    if f["public_create"]:
        p.append("the runtime role can create objects in the public schema")
    if f["owned_schemas"]:
        p.append("the runtime role owns schemas")
    if f["owned_relations"]:
        p.append("the runtime role owns tables or other relations")
    if list(f["public_store_tables"]):
        p.append("the runtime role can read store tables in the public schema")
    if f["db_temp"]:
        w.append("the runtime role may create temporary objects (TEMPORARY on the database; PUBLIC has it by "
                 "default and revoking it is database configuration, outside this check)")
    return tuple(p), tuple(w)


def check_runtime_restrictions(runtime: Engine) -> RuntimeRestrictionReport:
    require_engine_role(runtime, RUNTIME_ENGINE)
    with runtime.connect() as c:
        with c.begin():
            f = dict(c.execute(_FACTS_SQL, {"powerful": list(POWERFUL_PREDEFINED_ROLES),
                                            "tables": sorted(metadata.tables)}).mappings().one())
    problems, warnings = evaluate_runtime_facts(f)
    return RuntimeRestrictionReport(f["cu"], problems, warnings)


class RuntimeNotRestricted(RuntimeError):
    """The runtime login is not the restricted role this design expects. Messages name checks, never values."""


def verify_runtime_restrictions(runtime: Engine) -> RuntimeRestrictionReport:
    """Hosted startup gate: raise RuntimeNotRestricted if any problem is found; warnings are returned."""
    report = check_runtime_restrictions(runtime)
    if report.problems:
        raise RuntimeNotRestricted("the runtime database role is not restricted: " + "; ".join(report.problems))
    return report

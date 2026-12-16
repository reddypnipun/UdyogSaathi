"""Control plane: accounts, workspace directory, memberships, sessions, login throttle (Batch 5.4b). OWNER: Tarang.

One PostgreSQL schema, udyog_control, holds every authentication and directory table. It is NEVER a workspace schema
and never reached through a schema_translate_map:
  * the tables live in their own MetaData(schema="udyog_control"), separate from the store's metadata, so a {None: ws}
    translate map (which rewrites only schema-less tables) can never redirect them; and
  * every control-plane connection is refused if it carries any schema_translate_map at all.

Three database roles, three engines (all made by the api.workspace_storage factory: PostgreSQL only,
prepare_threshold=None, autocommit off, hide_parameters, role recorded on the engine and CHECKED):
  control  the restricted control-plane runtime role (ControlPlane): reads the directory, users and memberships;
           inserts/updates sessions and throttle rows; may update only users.password_hash / last_login_at /
           updated_at (CONTROL_GRANTS). No business-table, schema-creation, DDL or administrator privilege.
  admin    owns udyog_control; migrations (apply_control_migrations) and operator administration (ControlAdmin).
  runtime  the workspace runtime role: NO privilege at all on udyog_control (verified as an EFFECTIVE privilege,
           inherited roles and PUBLIC included), so it can never read a password hash or a session.

Migrations: explicit, versioned, atomic, on the direct admin connection under a transaction-scoped advisory lock;
never run by ordinary application startup (hosted startup only VERIFIES the version through the control engine).
Unknown, newer, partial or unexpected existing schemas are refused, never repaired or adopted.

Pooler safety (PgBouncer transaction pooling): every operation is ONE short explicit transaction; no session state,
no SET, no session-level advisory lock, no prepared statements; row locks (FOR UPDATE) live only inside it. Password
hashing never happens inside a transaction (api.auth does it between transactions).

Time: timestamps are the application's UTC clock (injectable for tests). Expiry decisions compare against that clock;
instances must be NTP-synchronised (seconds of skew are immaterial against 5-minute/8-hour/7-day windows).

Dependencies: api.control_plane -> api.store_sql, api.workspace_storage, api.workspace_context. Nothing imports it at
application import time except api.auth / api.auth_routes / api.auth_admin.
"""
from __future__ import annotations

import logging
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Iterator, Optional

from sqlalchemy import (BigInteger, Boolean, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, MetaData,
                        PrimaryKeyConstraint, String, Table, UniqueConstraint, and_, delete, func, inspect as sa_inspect,
                        Text, insert, or_, select, text, update)
from sqlalchemy.engine import URL, Connection, Engine

from api.store_sql import (ADMIN_ENGINE, RUNTIME_ENGINE, SCHEMA_VERSION_META_KEY, WORKSPACE_SCHEMA_VERSION,
                           InvalidWorkspaceSchema, WorkspaceSchema, engine_role, meta as workspace_meta,
                           require_engine_role)
from api.workspace_context import (ACTIVE, MEMBER, OWNER, WorkspaceConfig, WorkspaceRecord, is_valid_workspace_id)
from api.workspace_storage import (POWERFUL_PREDEFINED_ROLES, SharedEngines, StorageConfigError, WrongEngineRole,
                                   _make_pg_engine, quote_identifier, validated_role_name)

log = logging.getLogger(__name__)

CONTROL_SCHEMA = "udyog_control"
# "2" (Batch 5.5): workspace schema version, lifecycle generation, business profile and mock verification, workspace
# activity, registration throttle kinds. Version "1" (the 5.4 checkpoint) was never released: it is refused, and no
# upgrade path is manufactured for it.
CONTROL_SCHEMA_VERSION = "3"  # 5.8: + agent_jobs, quota_budgets (upgraded from "2" by apply_control_migrations)
CONTROL_ENGINE = "control"
VERSION_KEY = "schema_version"
# pg_advisory_xact_lock key for control-plane migrations ("udctl" + version family); transaction-scoped only.
MIGRATION_LOCK_KEY = 0x7564_6374_6C00_0001

WORKSPACE_KINDS = ("business", "trial")
SUSPENDED, RETIRED = "suspended", "deleted"  # "deleted" = retired: LOGICAL only, the schema and data are kept
WORKSPACE_STATES = (ACTIVE, SUSPENDED, RETIRED)
# Mock business verification for the evaluation release. It is NOT a legal or governmental verification and is never
# presented as one; trial workspaces have none.
VERIFICATION_STATES = ("not_applicable", "pending", "mock_verified", "mock_rejected")
USER_STATUSES = ("active", "suspended", "disabled")
ROLES = (OWNER, MEMBER)
REVOKE_REASONS = ("logout", "replaced", "password_reset", "status_change", "evicted")
THROTTLE_KINDS = ("user", "addr", "reg_addr", "reg_all")
GSTIN_PATTERN = r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$"  # format only; never verified against a registry
USER_ID_PATTERN = r"^usr_[0-9a-f]{32}$"
USERNAME_PATTERN = r"^[a-z0-9._-]{3,32}$"
SESSION_KEY_PATTERN = r"^[0-9a-f]{64}$"


# ---------------------------------------------------------------- errors (messages never carry values)
class ControlPlaneError(RuntimeError):
    """A control-plane operation was refused. Messages name the rule, never a value."""


class ControlPlaneMisuse(ControlPlaneError):
    """Wrong engine, a schema_translate_map on a control-plane connection, or an unsupported database."""


class ControlSchemaMismatch(ControlPlaneError):
    """The control schema is missing, partial, unexpected, of an unknown/newer version, or structurally different."""


class ControlIntegrityError(ControlPlaneError):
    """A stored row violates an invariant the database should have enforced (tampered or corrupted): refused."""


class AdminRefused(ControlPlaneError):
    """An operator command was refused (unknown user/workspace, duplicate, wrong state). Generic, value-free."""


class InsufficientPrivileges(ControlPlaneError):
    """An effective-privilege check found problems."""


# ---------------------------------------------------------------- schema
TS = DateTime(timezone=True)
control_metadata = MetaData(schema=CONTROL_SCHEMA)


def _pg(constraint):
    """A CHECK that only PostgreSQL can express (regular expressions); other dialects skip it in DDL."""
    return constraint.ddl_if(dialect="postgresql")


def _in(column: str, values: tuple) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


control_meta = Table(
    "control_meta", control_metadata,
    Column("key", String(64), nullable=False),
    Column("value", String(64), nullable=False),
    PrimaryKeyConstraint("key", name="pk_control_meta"),
)

workspaces = Table(
    "workspaces", control_metadata,
    Column("workspace_id", String(64), nullable=False),
    Column("schema_name", String(19), nullable=False),
    Column("kind", String(16), nullable=False),
    Column("state", String(16), nullable=False),
    Column("unit_name", String(200), nullable=True),
    Column("owner_phone", String(32), nullable=False),
    Column("created_at", TS, nullable=False),
    Column("updated_at", TS, nullable=False),
    # 5.5: the workspace schema version recorded with its DDL, and a generation incremented by every lifecycle change
    # or migration (process-local schema verifications are trusted only for the generation they were made at).
    Column("schema_version", Integer, nullable=False),
    Column("generation", BigInteger, nullable=False),
    # 5.5: basic business information (self-declared) and the MOCK verification outcome; none for trials.
    Column("verification", String(16), nullable=False),
    Column("city", String(80), nullable=True),
    Column("gstin", String(15), nullable=True),
    Column("declared_at", TS, nullable=True),
    Column("retired_at", TS, nullable=True),
    PrimaryKeyConstraint("workspace_id", name="pk_workspaces"),
    UniqueConstraint("schema_name", name="uq_workspaces_schema_name"),
    CheckConstraint(_in("kind", WORKSPACE_KINDS), name="ck_workspaces_kind"),
    CheckConstraint(_in("state", WORKSPACE_STATES), name="ck_workspaces_state"),
    CheckConstraint("length(workspace_id) BETWEEN 1 AND 64", name="ck_workspaces_id_length"),
    CheckConstraint("length(schema_name) = 19", name="ck_workspaces_schema_length"),
    _pg(CheckConstraint("workspace_id ~ '^[A-Za-z0-9_-]{1,64}$'", name="ck_workspaces_id_form")),
    _pg(CheckConstraint("schema_name ~ '^ws_[0-9a-f]{16}$'", name="ck_workspaces_schema_form")),
    CheckConstraint("schema_version >= 1", name="ck_workspaces_schema_version"),
    CheckConstraint("generation >= 1", name="ck_workspaces_generation"),
    CheckConstraint(_in("verification", VERIFICATION_STATES), name="ck_workspaces_verification"),
    # Never NULL-valued (a NULL CHECK passes): each side is an explicit boolean.
    CheckConstraint("(kind = 'trial') = (verification = 'not_applicable')", name="ck_workspaces_verification_kind"),
    CheckConstraint("kind = 'business' OR (gstin IS NULL AND city IS NULL AND declared_at IS NULL)",
                    name="ck_workspaces_trial_profile"),
    CheckConstraint(f"(state = '{RETIRED}') = (retired_at IS NOT NULL)", name="ck_workspaces_retired"),
    _pg(CheckConstraint(f"gstin IS NULL OR gstin ~ '{GSTIN_PATTERN}'", name="ck_workspaces_gstin_form")),
)

users = Table(
    "users", control_metadata,
    Column("user_id", String(36), nullable=False),
    Column("username", String(32), nullable=False),
    Column("password_hash", String(512), nullable=False),
    # Authentication epoch: incremented by every password change AND every status change. A session (and a login
    # in progress) is valid only for the epoch it was issued under, so a reset or suspension invalidates both.
    Column("credential_version", BigInteger, nullable=False),
    Column("status", String(16), nullable=False),
    Column("created_at", TS, nullable=False),
    Column("updated_at", TS, nullable=False),
    Column("password_changed_at", TS, nullable=False),
    Column("last_login_at", TS, nullable=True),
    PrimaryKeyConstraint("user_id", name="pk_users"),
    UniqueConstraint("username", name="uq_users_username"),
    CheckConstraint(_in("status", USER_STATUSES), name="ck_users_status"),
    CheckConstraint("credential_version >= 1", name="ck_users_credential_version"),
    CheckConstraint("length(username) BETWEEN 3 AND 32", name="ck_users_username_length"),
    CheckConstraint("length(password_hash) BETWEEN 1 AND 512", name="ck_users_password_hash_length"),
    CheckConstraint("length(user_id) = 36", name="ck_users_id_length"),
    _pg(CheckConstraint(f"user_id ~ '{USER_ID_PATTERN}'", name="ck_users_id_form")),
    _pg(CheckConstraint(f"username ~ '{USERNAME_PATTERN}'", name="ck_users_username_form")),
)

memberships = Table(
    "memberships", control_metadata,
    Column("user_id", String(36), ForeignKey(f"{CONTROL_SCHEMA}.users.user_id", ondelete="RESTRICT",
                                             name="fk_memberships_user"), nullable=False),
    Column("workspace_id", String(64), ForeignKey(f"{CONTROL_SCHEMA}.workspaces.workspace_id", ondelete="RESTRICT",
                                                  name="fk_memberships_workspace"), nullable=False),
    Column("role", String(16), nullable=False),
    Column("created_at", TS, nullable=False),
    PrimaryKeyConstraint("user_id", "workspace_id", name="pk_memberships"),
    CheckConstraint(_in("role", ROLES), name="ck_memberships_role"),
    Index("ix_memberships_workspace", "workspace_id"),
)

sessions = Table(
    "sessions", control_metadata,
    Column("session_key", String(64), nullable=False),  # SHA-256 hex of the token; the token is never stored
    Column("user_id", String(36), ForeignKey(f"{CONTROL_SCHEMA}.users.user_id", ondelete="RESTRICT",
                                             name="fk_sessions_user"), nullable=False),
    Column("credential_version", BigInteger, nullable=False),
    Column("selected_workspace_id", String(64),
           ForeignKey(f"{CONTROL_SCHEMA}.workspaces.workspace_id", ondelete="RESTRICT",
                      name="fk_sessions_workspace"), nullable=True),
    Column("created_at", TS, nullable=False),
    Column("last_seen_at", TS, nullable=False),
    Column("idle_expires_at", TS, nullable=False),
    Column("absolute_expires_at", TS, nullable=False),
    Column("revoked_at", TS, nullable=True),
    Column("revoke_reason", String(16), nullable=True),
    PrimaryKeyConstraint("session_key", name="pk_sessions"),
    CheckConstraint("length(session_key) = 64", name="ck_sessions_key_length"),
    _pg(CheckConstraint(f"session_key ~ '{SESSION_KEY_PATTERN}'", name="ck_sessions_key_form")),
    CheckConstraint("credential_version >= 1", name="ck_sessions_credential_version"),
    CheckConstraint("idle_expires_at <= absolute_expires_at", name="ck_sessions_idle_within_absolute"),
    CheckConstraint("created_at < absolute_expires_at", name="ck_sessions_absolute_after_created"),
    CheckConstraint("last_seen_at >= created_at", name="ck_sessions_seen_after_created"),
    # Written so it can never evaluate to NULL (a NULL CHECK passes): both IS [NOT] NULL tests are explicit.
    CheckConstraint("(revoked_at IS NULL AND revoke_reason IS NULL) OR "
                    "(revoked_at IS NOT NULL AND revoke_reason IS NOT NULL AND "
                    f"{_in('revoke_reason', REVOKE_REASONS)})",
                    name="ck_sessions_revocation"),
    Index("ix_sessions_user", "user_id"),
)

login_throttle = Table(
    "login_throttle", control_metadata,
    Column("bucket", String(64), nullable=False),  # SHA-256 hex of kind + canonical username / address prefix
    Column("kind", String(8), nullable=False),
    Column("attempts", Integer, nullable=False),
    Column("window_start", TS, nullable=False),
    Column("blocked_until", TS, nullable=True),
    Column("updated_at", TS, nullable=False),
    PrimaryKeyConstraint("bucket", name="pk_login_throttle"),
    CheckConstraint(_in("kind", THROTTLE_KINDS), name="ck_login_throttle_kind"),
    CheckConstraint("attempts >= 0", name="ck_login_throttle_attempts"),
    CheckConstraint("length(bucket) = 64", name="ck_login_throttle_bucket_length"),
)

# 5.5: when a workspace was last used (trial retention: 30 days of inactivity). Written by the control role at most
# once per ACTIVITY_TOUCH_INTERVAL per workspace; nothing is ever deleted automatically from it.
workspace_activity = Table(
    "workspace_activity", control_metadata,
    Column("workspace_id", String(64), ForeignKey(f"{CONTROL_SCHEMA}.workspaces.workspace_id", ondelete="RESTRICT",
                                                  name="fk_workspace_activity_workspace"), nullable=False),
    Column("last_activity_at", TS, nullable=False),
    PrimaryKeyConstraint("workspace_id", name="pk_workspace_activity"),
)

# 5.8: durable hosted agent execution. One row per admitted job; a claim increments fencing_token, and every workspace
# write of the job's worker is fenced on (token, running, unexpired lease, not cancelled) under a share lock of this row
# (api.hosted_execution). Terminal rows hold no reservation (settled) and no lease.
JOB_STATES = ("queued", "running", "succeeded", "failed", "cancelled", "interrupted")
JOB_TERMINAL = ("succeeded", "failed", "cancelled", "interrupted")
agent_jobs = Table(
    "agent_jobs", control_metadata,
    Column("job_id", String(28), nullable=False),
    Column("workspace_id", String(64), ForeignKey(f"{CONTROL_SCHEMA}.workspaces.workspace_id", ondelete="RESTRICT",
                                                  name="fk_agent_jobs_workspace"), nullable=False),
    Column("initiated_by", String(36), ForeignKey(f"{CONTROL_SCHEMA}.users.user_id", ondelete="RESTRICT",
                                                  name="fk_agent_jobs_user"), nullable=False),
    Column("idempotency_key", String(64), nullable=False),
    Column("request_digest", String(64), nullable=False),
    Column("kind", String(32), nullable=False),
    Column("payload", Text, nullable=False),
    Column("state", String(16), nullable=False),
    Column("attempts", Integer, nullable=False),
    Column("max_attempts", Integer, nullable=False),
    Column("fencing_token", BigInteger, nullable=False),
    Column("lease_owner", String(64), nullable=True),
    Column("lease_expires_at", TS, nullable=True),
    Column("cancel_requested", Boolean, nullable=False),
    Column("effects_started", Boolean, nullable=False),
    Column("quota_period", String(10), nullable=False),
    Column("quota_reserved", Integer, nullable=False),
    Column("quota_used", Integer, nullable=False),
    Column("result_run_id", String(64), nullable=True),
    Column("error", String(64), nullable=True),
    Column("created_at", TS, nullable=False),
    Column("updated_at", TS, nullable=False),
    Column("finished_at", TS, nullable=True),
    PrimaryKeyConstraint("job_id", name="pk_agent_jobs"),
    UniqueConstraint("workspace_id", "idempotency_key", name="uq_agent_jobs_idempotency"),
    CheckConstraint(_in("state", JOB_STATES), name="ck_agent_jobs_state"),
    CheckConstraint("attempts >= 0 AND max_attempts >= 1 AND attempts <= max_attempts", name="ck_agent_jobs_attempts"),
    CheckConstraint("fencing_token >= 0 AND quota_reserved >= 0 AND quota_used >= 0", name="ck_agent_jobs_counters"),
    CheckConstraint("(state = 'running') = (lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL)",
                    name="ck_agent_jobs_lease"),
    CheckConstraint(f"({_in('state', JOB_TERMINAL)}) = (finished_at IS NOT NULL)", name="ck_agent_jobs_finished"),
    CheckConstraint(f"NOT ({_in('state', JOB_TERMINAL)}) OR quota_reserved = 0", name="ck_agent_jobs_settled"),
    CheckConstraint("length(payload) <= 8000", name="ck_agent_jobs_payload_length"),
    Index("ix_agent_jobs_state", "state", "created_at"),
    Index("ix_agent_jobs_workspace", "workspace_id", "state"),
)

# 5.8: durable quota accounting, one row per (scope, UTC day): scope = a workspace id, or GLOBAL_QUOTA_SCOPE for the
# provider budget (admission limit = budget minus the configured reserve). The CHECK is the hard limit: no code path,
# however concurrent, can commit reserved + used above the limit.
quota_budgets = Table(
    "quota_budgets", control_metadata,
    Column("scope", String(64), nullable=False),
    Column("period", String(10), nullable=False),
    Column("limit_units", BigInteger, nullable=False),
    Column("reserved_units", BigInteger, nullable=False),
    Column("used_units", BigInteger, nullable=False),
    Column("updated_at", TS, nullable=False),
    PrimaryKeyConstraint("scope", "period", name="pk_quota_budgets"),
    CheckConstraint("limit_units >= 0 AND reserved_units >= 0 AND used_units >= 0", name="ck_quota_budgets_counters"),
    CheckConstraint("reserved_units + used_units <= limit_units", name="ck_quota_budgets_limit"),
)
GLOBAL_QUOTA_SCOPE = "*global*"  # never a workspace id (they are [A-Za-z0-9_-] only)

CONTROL_TABLES = ("control_meta", "workspaces", "users", "memberships", "sessions", "login_throttle",
                  "workspace_activity", "agent_jobs", "quota_budgets")
CONTROL_V2_TABLES = CONTROL_TABLES[:7]  # the 5.5/5.6 layout (control schema version 2)
assert tuple(control_metadata.tables) == tuple(f"{CONTROL_SCHEMA}.{t}" for t in CONTROL_TABLES)

# EXACT effective privileges of the control-plane runtime role (anything more or less is a problem). Table-level;
# plus column-level UPDATE on users for exactly CONTROL_USER_UPDATE_COLUMNS (needed for rehash, last login and the
# FOR UPDATE row lock that serialises a login's revalidation against a concurrent reset or suspension).
CONTROL_GRANTS = {
    "control_meta": ("SELECT",),
    "workspaces": ("SELECT",),
    "users": ("SELECT",),
    "memberships": ("SELECT",),
    "sessions": ("SELECT", "INSERT", "UPDATE"),
    "login_throttle": ("SELECT", "INSERT", "UPDATE"),
    "workspace_activity": ("SELECT", "UPDATE"),  # 5.5: the activity touch only (rows are inserted by provisioning)
    "agent_jobs": ("SELECT", "INSERT", "UPDATE"),  # 5.8: admission, claims, leases, settlement (never DELETE)
    "quota_budgets": ("SELECT", "INSERT", "UPDATE"),  # 5.8: reservation and settlement (never DELETE)
}
ACTIVITY_TOUCH_INTERVAL = timedelta(hours=1)
CONTROL_USER_UPDATE_COLUMNS = ("password_hash", "last_login_at", "updated_at")
CONTROL_WORKSPACE_UPDATE_COLUMNS = ("owner_phone", "updated_at")  # 5.6: owner contact configuration only
TABLE_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")


# ---------------------------------------------------------------- time
def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def aware(value: Optional[datetime]) -> Optional[datetime]:
    """Stored timestamps are UTC. A driver that returns them naive (SQLite in offline tests) gets UTC attached."""
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------- engines
def make_control_engine(url: str | URL, *, pool_size: int = 5, max_overflow: int = 5, pool_timeout: float = 30,
                        nullpool: bool = False, connect_timeout: Optional[int] = 10) -> Engine:
    """The engine for the restricted control-plane runtime role (same factory and safety settings as the workspace
    engines; its role is recorded and checked). No connection is made here."""
    return _make_pg_engine(url, CONTROL_ENGINE, pool_size=pool_size, max_overflow=max_overflow,
                           pool_timeout=pool_timeout, nullpool=nullpool, connect_timeout=connect_timeout)


class HostedEngines:
    """The composite owner hosted mode closes once: the accepted SharedEngines (runtime + admin, unchanged) plus the
    control-plane engine. close() closes every part exactly once, keeps going if one fails, and reports the types
    only. `runtime` is what SqlStoreResolver borrows; `control` is what the authenticator and directory borrow."""

    def __init__(self, shared: SharedEngines, control: Engine):
        if not isinstance(shared, SharedEngines):
            raise TypeError("HostedEngines needs SharedEngines")
        require_engine_role(control, CONTROL_ENGINE)
        if control is shared._runtime or control is shared._admin:  # noqa: SLF001 - identity check only
            raise WrongEngineRole("the control engine must be its own engine")
        self._shared, self._control = shared, control
        self._lock = threading.Lock()
        self._closed = False

    @classmethod
    def open(cls, runtime_url, admin_url, control_url, *, runtime_pool: Optional[dict] = None,
             admin_pool: Optional[dict] = None, control_pool: Optional[dict] = None) -> "HostedEngines":
        shared = SharedEngines.open(runtime_url, admin_url, runtime_pool=runtime_pool, admin_pool=admin_pool)
        try:
            return cls(shared, make_control_engine(control_url, **(control_pool or {})))
        except BaseException:
            shared.close()
            raise

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def runtime(self) -> Engine:
        if self._closed:
            raise ControlPlaneMisuse("the hosted engines are closed")
        return self._shared.runtime

    @property
    def control(self) -> Engine:
        if self._closed:
            raise ControlPlaneMisuse("the hosted engines are closed")
        return self._control

    @property
    def admin(self) -> Engine:
        """5.5: the provisioning engine (DIRECT connection, never the pooler), used only by
        api.workspace_lifecycle's fixed provisioning path after verify_provisioning_boundary accepted its role."""
        if self._closed:
            raise ControlPlaneMisuse("the hosted engines are closed")
        return self._shared.admin

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        errors = []
        try:
            self._control.dispose()
        except Exception as e:  # noqa: BLE001 - keep closing; report the type only
            errors.append(type(e).__name__)
        try:
            self._shared.close()
        except Exception as e:  # noqa: BLE001
            errors.append(type(e).__name__)
        if errors:
            raise StorageConfigError(f"closing the hosted engines failed ({', '.join(errors)})")


# ---------------------------------------------------------------- connections
def _require_untranslated(conn: Connection) -> None:
    if conn.get_execution_options().get("schema_translate_map"):
        raise ControlPlaneMisuse("a control-plane connection must not carry a schema_translate_map")


@contextmanager
def _transaction(engine: Engine) -> Iterator[Connection]:
    """ONE short explicit transaction on an untranslated connection (commit on success, rollback on any error)."""
    with engine.connect() as conn:
        _require_untranslated(conn)
        with conn.begin():
            yield conn


def _upsert_absent(conn: Connection, table: Table, values: dict, key: tuple):
    """INSERT ... ON CONFLICT (key) DO NOTHING for PostgreSQL (and SQLite, used by the offline tests)."""
    name = conn.dialect.name
    if name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as dialect_insert
    elif name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as dialect_insert
    else:
        raise ControlPlaneMisuse("unsupported database for the control plane")
    return conn.execute(dialect_insert(table).values(**values).on_conflict_do_nothing(index_elements=list(key)))


# ---------------------------------------------------------------- migrations
@dataclass(frozen=True)
class MigrationPlan:
    action: str  # "create" | "current" | "upgrade"
    reason: str = ""


# Released control layouts with an upgrade step to the next version: the tables each step ADDS (nothing is altered).
CONTROL_UPGRADES = {"2": ("3", ("agent_jobs", "quota_budgets"))}


def plan_control_migration(schema_exists: bool, tables: set, version: Optional[str]) -> MigrationPlan:
    """Pure decision. Three outcomes proceed: no schema at all (create version CONTROL_SCHEMA_VERSION), exactly the
    current version with every table present, or exactly a released earlier version with exactly ITS tables
    ("upgrade": add the next version's tables). Everything else is refused, never repaired or adopted."""
    expected = set(CONTROL_TABLES)
    if not schema_exists:
        return MigrationPlan("create")
    if not tables:
        raise ControlSchemaMismatch("refused: an unexpected existing control schema (no tables) is never adopted")
    if tables - expected:
        raise ControlSchemaMismatch("refused: the control schema contains unexpected tables")
    if version is None:
        raise ControlSchemaMismatch("refused: the control schema has no version record")
    if version == "1":
        raise ControlSchemaMismatch("refused: control schema version 1 (the unreleased 5.4 checkpoint) has no upgrade "
                                    "path; create a new control schema")
    if version in CONTROL_UPGRADES:
        if tables != set(CONTROL_V2_TABLES):
            raise ControlSchemaMismatch("refused: the control schema's tables do not match its recorded version")
        return MigrationPlan("upgrade", f"{version} -> {CONTROL_UPGRADES[version][0]}")
    if version != CONTROL_SCHEMA_VERSION:
        raise ControlSchemaMismatch("refused: the control schema version is unknown or newer than this code")
    if tables != expected:
        raise ControlSchemaMismatch("refused: the control schema is partially initialised")
    return MigrationPlan("current")


def _inspect_control(conn: Connection) -> tuple[bool, set, Optional[str]]:
    insp = sa_inspect(conn)
    if conn.dialect.name == "postgresql":
        exists = insp.has_schema(CONTROL_SCHEMA)
        tables = set(insp.get_table_names(schema=CONTROL_SCHEMA)) if exists else set()
    else:  # SQLite (offline tests): the attached database always "exists"; it is empty until created
        tables = set(insp.get_table_names(schema=CONTROL_SCHEMA))
        exists = bool(tables)
    version = None
    if "control_meta" in tables:
        version = conn.execute(select(control_meta.c.value).where(control_meta.c.key == VERSION_KEY)).scalar()
    return exists, tables, version


def _check_columns(conn: Connection, names: tuple = CONTROL_TABLES) -> None:
    """Every table has exactly the expected column names (types and constraints are this version's own DDL)."""
    insp = sa_inspect(conn)
    for name in names:
        have = {c["name"] for c in insp.get_columns(name, schema=CONTROL_SCHEMA)}
        if have != set(control_metadata.tables[f"{CONTROL_SCHEMA}.{name}"].columns.keys()):
            raise ControlSchemaMismatch("refused: a control table's columns differ from this version")


def _migrate_in(conn: Connection, now: datetime) -> str:
    """Inspect, decide, and (for "create") build everything inside the caller's transaction."""
    _require_untranslated(conn)
    found = _inspect_control(conn)
    plan = plan_control_migration(*found)
    if plan.action == "current":
        _check_columns(conn)
        return "current"
    if plan.action == "upgrade":
        _check_columns(conn, CONTROL_V2_TABLES)  # the recorded layout exactly, before anything is added
        target, added = CONTROL_UPGRADES[found[2]]
        for name in added:
            control_metadata.tables[f"{CONTROL_SCHEMA}.{name}"].create(conn, checkfirst=False)
        conn.execute(update(control_meta).where(control_meta.c.key == VERSION_KEY).values(value=target))
        _check_columns(conn)
        return "upgraded"
    if conn.dialect.name == "postgresql":
        conn.execute(text(f"CREATE SCHEMA {quote_identifier(conn, CONTROL_SCHEMA)}"))
        conn.execute(text(f"REVOKE ALL ON SCHEMA {quote_identifier(conn, CONTROL_SCHEMA)} FROM PUBLIC"))
    control_metadata.create_all(conn, checkfirst=False)
    conn.execute(insert(control_meta).values(key=VERSION_KEY, value=CONTROL_SCHEMA_VERSION))
    _check_columns(conn)
    return "created"


def apply_control_migrations(admin: Engine, *, clock=utc_now) -> str:
    """The ONLY way the control schema is created: an explicit operator step (api.auth_admin migrate), on the direct
    ADMIN engine (not through a transaction pooler), in ONE transaction under pg_advisory_xact_lock (released with the
    transaction, so it is safe even if a pooler were in the path). Concurrent first migrations serialise: one
    creates, the others find "current". Returns "created" or "current"; raises ControlSchemaMismatch otherwise."""
    require_engine_role(admin, ADMIN_ENGINE)
    if admin.dialect.name != "postgresql":
        raise ControlPlaneMisuse("control-plane migrations run on PostgreSQL only")
    with _transaction(admin) as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": MIGRATION_LOCK_KEY})
        return _migrate_in(conn, clock())


def verify_control_schema(engine: Engine) -> None:
    """Read-only startup check through the CONTROL engine: exactly this version's tables (none missing, none extra),
    each with exactly this version's columns, and the version record equal to this code's version: the same decision
    the migration makes (plan_control_migration must say "current"). Never creates or repairs anything (no DDL at
    application startup). 5.4f: the version record alone was not enough (a dropped or foreign table passed)."""
    require_engine_role(engine, CONTROL_ENGINE)
    try:
        with _transaction(engine) as conn:
            _require_untranslated(conn)
            plan = plan_control_migration(*_inspect_control(conn))
            if plan.action == "upgrade":
                raise ControlSchemaMismatch("refused: the control schema needs the operator upgrade (migrate)")
            if plan.action != "current":
                raise ControlSchemaMismatch("refused: the control schema does not exist")
            _check_columns(conn)
    except ControlPlaneError:
        raise
    except Exception as e:  # noqa: BLE001 - missing schema/table/privilege: type only
        raise ControlSchemaMismatch(f"refused: the control schema could not be read ({type(e).__name__})") from None


# ---------------------------------------------------------------- rows
@dataclass(frozen=True)
class LoginUser:
    user_id: str
    username: str
    password_hash: str = ""
    credential_version: int = 1
    status: str = "active"

    def __repr__(self) -> str:  # never the hash
        return f"LoginUser({self.user_id!r}, status={self.status!r})"


@dataclass(frozen=True)
class SessionState:
    """One session joined with its user (and, when asked, the membership in its selected workspace)."""
    session_key: str
    user_id: str
    username: str
    user_status: str
    session_version: int
    user_version: int
    selected_workspace_id: Optional[str]
    created_at: datetime
    last_seen_at: datetime
    idle_expires_at: datetime
    absolute_expires_at: datetime
    revoked: bool
    role: Optional[str] = None
    workspace_state: Optional[str] = None
    checked_at: Optional[datetime] = None  # the decision time, read after the row was read

    def __repr__(self) -> str:  # never the session key
        return f"SessionState(user={self.user_id!r}, revoked={self.revoked})"

    def valid(self) -> bool:
        """Valid at the time it was checked (never at a time captured before the database read)."""
        return self.checked_at is not None and self.valid_at(self.checked_at)

    def valid_at(self, now: datetime) -> bool:
        return (not self.revoked and self.user_status == "active" and self.session_version == self.user_version
                and now < self.idle_expires_at and now < self.absolute_expires_at)


@dataclass(frozen=True)
class IssuedRow:
    selected_workspace_id: Optional[str]
    evicted: int = 0


@dataclass(frozen=True)
class MembershipView:
    workspace_id: str
    role: str
    kind: str
    state: str
    unit_name: Optional[str]
    verification: str = "not_applicable"  # 5.5: the MOCK business verification outcome (never a legal verification)


@dataclass(frozen=True)
class ThrottlePolicy:
    """Attempts are RESERVED (counted) before any password verification, so concurrent requests cannot exceed a
    bucket's limit within its window; exceeding it blocks the bucket for `block` (temporary, never permanent)."""
    user_limit: int = 10
    addr_limit: int = 50
    window: timedelta = timedelta(minutes=15)
    block: timedelta = timedelta(minutes=15)

    def limit(self, kind: str) -> int:
        return self.user_limit if kind == "user" else self.addr_limit


@dataclass(frozen=True)
class Reservation:
    """The outcome of reserve_attempt. Truthy only when every bucket accepted the attempt. `at` is the latest time
    the reservation was decided at (read after its row locks were held); `buckets` the (kind, bucket, window_start)
    triples that counted it: the EXACT window each bucket counted it in (5.4 closure: one shared time could match a
    newer window of a bucket decided earlier), so a successful login releases exactly its own attempts. `retry_at`
    is set only on a refusal: the time the blocking bucket opens again (never a guess, never permanent), so the API
    can answer 429 with retry information."""
    ok: bool
    at: Optional[datetime] = None
    buckets: tuple = ()
    retry_at: Optional[datetime] = None

    def __bool__(self) -> bool:
        return self.ok


def retry_after_seconds(retry_at: Optional[datetime], now: datetime) -> Optional[int]:
    """Whole seconds a client should wait, or None when there is nothing to wait for. Rounded UP (a client told to
    wait one second never retries against a bucket that is still closed) and never below 1."""
    if not isinstance(retry_at, datetime) or not isinstance(now, datetime):
        return None
    remaining = (retry_at - now).total_seconds()
    if remaining <= 0:
        return 1
    return max(1, int(remaining) + (1 if remaining % 1 else 0))


Clock = Callable[[], datetime]


def _time(now: "datetime | Clock") -> datetime:
    """A decision time. Repository methods accept a clock and read it only AFTER the rows they decide on are locked
    (or read), so a request that waited for a pooled connection or a row lock never decides on a stale time. A plain
    datetime is accepted for tests and operator commands."""
    t = now() if callable(now) else now
    if not isinstance(t, datetime) or t.tzinfo is None:
        raise ControlPlaneMisuse("a decision time must be an aware datetime")
    return t


# ---------------------------------------------------------------- the control-plane runtime repository
class ControlPlane:
    """Everything the authenticator and the directory need, on the CONTROL engine, each method one short transaction.
    Never hashes passwords; never holds a connection between calls."""

    def __init__(self, engine: Engine):
        require_engine_role(engine, CONTROL_ENGINE)
        self._engine = engine

    @property
    def engine(self) -> Engine:
        return self._engine

    # -- throttle
    def reserve_attempt(self, buckets: list[tuple[str, str]], now: "datetime | Clock",
                        policy: ThrottlePolicy) -> Reservation:
        """Atomically reserve one login attempt in each bucket [(kind, bucket)], in the given order, in ONE
        transaction (each row locked FOR UPDATE, so concurrent reservations serialise per bucket; the decision time is
        read after the lock). If a bucket is blocked or over its limit, the transaction commits what it counted so
        far, blocks that bucket, and returns a falsy Reservation before later buckets are touched (callers pass the
        address bucket first, so a blocked address creates no username rows). Always the same bucket order
        everywhere: no lock-order deadlocks."""
        counted, at = [], None
        with _transaction(self._engine) as conn:
            for kind, bucket in buckets:
                if kind not in THROTTLE_KINDS:
                    raise ControlPlaneMisuse("unknown throttle kind")
                t0 = _time(now)
                _upsert_absent(conn, login_throttle, dict(bucket=bucket, kind=kind, attempts=0, window_start=t0,
                                                         blocked_until=None, updated_at=t0), ("bucket",))
                row = conn.execute(select(login_throttle).where(login_throttle.c.bucket == bucket)
                                   .with_for_update()).one()
                t = max(_time(now), t0)
                at = t if at is None else max(at, t)
                blocked_until = aware(row.blocked_until)
                if blocked_until is not None and blocked_until > t:
                    return Reservation(False, at, tuple(counted), retry_at=blocked_until)
                attempts, window_start = row.attempts, aware(row.window_start)
                if window_start + policy.window <= t or blocked_until is not None:
                    attempts, window_start = 0, t  # a new window (also after a block has expired)
                attempts += 1
                over = attempts > policy.limit(kind)
                conn.execute(update(login_throttle).where(login_throttle.c.bucket == bucket).values(
                    attempts=attempts, window_start=window_start, updated_at=t,
                    blocked_until=(t + policy.block) if over else None))
                if over:
                    return Reservation(False, at, tuple(counted), retry_at=t + policy.block)
                counted.append((kind, bucket, window_start))
        return Reservation(True, at, tuple(counted))

    def bucket_blocked(self, conn: Connection, bucket: str, now: datetime) -> bool:
        row = conn.execute(select(login_throttle.c.blocked_until).where(login_throttle.c.bucket == bucket)).first()
        return row is not None and row.blocked_until is not None and aware(row.blocked_until) > now

    def release_attempt(self, reservation: Reservation, now: "datetime | Clock") -> None:
        """Give back exactly the attempts this reservation counted. Used when no credential was actually checked
        (a busy hash limiter is not a password guess): a 503 must never consume a login attempt. A WRONG password
        is never released."""
        if reservation and reservation.buckets:
            with _transaction(self._engine) as conn:
                self._release(conn, reservation, _time(now))

    @staticmethod
    def _release(conn: Connection, reservation: Reservation, now: datetime) -> None:
        """Give back exactly ONE attempt per bucket this reservation counted, and only while that bucket is still in
        the very window it was counted in (same window_start) and not blocked. Attempts reserved by concurrent
        requests are never erased (no reset to zero), so a successful login cannot open a throttle bypass for parallel
        guesses. Buckets are updated in the reservation's order (address, then username): the same lock order as
        reserve_attempt."""
        for _kind, bucket, window_start in reservation.buckets:
            conn.execute(update(login_throttle).where(and_(
                login_throttle.c.bucket == bucket, login_throttle.c.attempts > 0,
                login_throttle.c.window_start == window_start, login_throttle.c.blocked_until.is_(None)))
                .values(attempts=login_throttle.c.attempts - 1, updated_at=now))

    # -- login
    def user_for_login(self, username: str) -> Optional[LoginUser]:
        with _transaction(self._engine) as conn:
            row = conn.execute(select(users.c.user_id, users.c.username, users.c.password_hash,
                                      users.c.credential_version, users.c.status)
                               .where(users.c.username == username)).first()
        return None if row is None else LoginUser(row.user_id, row.username, row.password_hash,
                                                  int(row.credential_version), row.status)

    def issue_session(self, *, user: LoginUser, session_key: str, now: "datetime | Clock", idle: timedelta,
                      absolute: timedelta, user_bucket: str, replace_key: Optional[str] = None,
                      rehash: Optional[str] = None, max_sessions: int = 10,
                      reservation: Optional[Reservation] = None) -> Optional["IssuedRow"]:
        """The login's ATOMIC revalidation and issue, after the password was verified (outside any transaction):
        lock the user row (the decision time is read after the lock); refuse (None) unless the account still exists,
        is active, has the SAME credential version (no reset or status change since verification) and neither its
        username bucket nor any bucket its reservation counted in (the address bucket) is blocked. Then, in the same
        transaction: compare-and-set the upgraded hash (only if the stored hash and version are still the verified
        ones), revoke the browser's previous session (`replace_key`, that one
        only), insert the new session, evict the least recently used active sessions beyond `max_sessions`, record the
        login and release this login's OWN throttle reservation (never other requests' reservations).
        Returns an IssuedRow (with the default selected workspace: the only active membership, else None) on success,
        None when refused."""
        with _transaction(self._engine) as conn:
            row = conn.execute(select(users.c.status, users.c.credential_version, users.c.password_hash)
                               .where(users.c.user_id == user.user_id).with_for_update()).first()
            now = _time(now)
            # The documented policy: a block that committed while the password was verified wins, for the username
            # bucket AND every bucket this login's reservation counted in (the address bucket too).
            checked = {user_bucket} | {b for _k, b, _w in (reservation.buckets if reservation is not None else ())}
            if (row is None or row.status != "active" or int(row.credential_version) != user.credential_version
                    or any(self.bucket_blocked(conn, b, now) for b in sorted(checked))):
                return None
            if rehash is not None and row.password_hash == user.password_hash:
                conn.execute(update(users).where(and_(users.c.user_id == user.user_id,
                                                      users.c.credential_version == user.credential_version,
                                                      users.c.password_hash == user.password_hash))
                             .values(password_hash=rehash, updated_at=now))
            if replace_key is not None and replace_key != session_key:
                conn.execute(update(sessions).where(and_(sessions.c.session_key == replace_key,
                                                         sessions.c.revoked_at.is_(None)))
                             .values(revoked_at=now, revoke_reason="replaced"))
            active = conn.execute(select(memberships.c.workspace_id).join(
                workspaces, workspaces.c.workspace_id == memberships.c.workspace_id).where(and_(
                    memberships.c.user_id == user.user_id, workspaces.c.state == ACTIVE))).scalars().all()
            selected = active[0] if len(active) == 1 else None
            conn.execute(insert(sessions).values(
                session_key=session_key, user_id=user.user_id, credential_version=user.credential_version,
                selected_workspace_id=selected, created_at=now, last_seen_at=now,
                idle_expires_at=min(now + idle, now + absolute), absolute_expires_at=now + absolute,
                revoked_at=None, revoke_reason=None))
            keep = conn.execute(select(sessions.c.session_key).where(and_(
                sessions.c.user_id == user.user_id, sessions.c.revoked_at.is_(None),
                sessions.c.idle_expires_at > now, sessions.c.absolute_expires_at > now))
                .order_by(sessions.c.last_seen_at.desc(), sessions.c.created_at.desc())
                .offset(max_sessions)).scalars().all()
            evict = [k for k in keep if k != session_key]
            if evict:
                conn.execute(update(sessions).where(and_(sessions.c.session_key.in_(evict),
                                                         sessions.c.revoked_at.is_(None)))
                             .values(revoked_at=now, revoke_reason="evicted"))
            conn.execute(update(users).where(users.c.user_id == user.user_id).values(last_login_at=now))
            if reservation is not None and reservation.ok:
                self._release(conn, reservation, now)
            return IssuedRow(selected, len(evict))

    # -- per request
    def session_state(self, session_key: str, now: "datetime | Clock", *, activity_interval: timedelta,
                      idle: timedelta) -> Optional[SessionState]:
        """ONE transaction: read the session joined with its user and the membership in its selected workspace (with
        that workspace's state); the decision time is read AFTER that read and returned as `checked_at` (callers use
        state.valid()). Most requests stop there (no lock, no write). If it is valid and activity is due, the SESSION
        row (only that row: FOR UPDATE OF sessions) is locked and read again, and the decision is made AGAIN on the
        locked row at a time read AFTER the lock (5.4 closure: deciding with the pre-lock time let a session that
        expired while the request waited for the lock be extended from the stale time). The idle deadline then slides:
        never past the absolute deadline, never backwards, never for a revoked or expired session (the UPDATE's WHERE
        repeats every guard). Lock order: one session row, nothing else, so it cannot deadlock with logins, resets or
        revocations (users row -> session rows). Returns None for an unknown key."""
        j = (sessions.join(users, users.c.user_id == sessions.c.user_id)
             .outerjoin(memberships, and_(memberships.c.user_id == sessions.c.user_id,
                                          memberships.c.workspace_id == sessions.c.selected_workspace_id))
             .outerjoin(workspaces, workspaces.c.workspace_id == sessions.c.selected_workspace_id))
        query = (select(
            sessions.c.session_key, sessions.c.user_id, users.c.username, users.c.status,
            sessions.c.credential_version.label("sv"), users.c.credential_version.label("uv"),
            sessions.c.selected_workspace_id, sessions.c.created_at, sessions.c.last_seen_at,
            sessions.c.idle_expires_at, sessions.c.absolute_expires_at, sessions.c.revoked_at,
            memberships.c.role, workspaces.c.state.label("wstate"))
            .select_from(j).where(sessions.c.session_key == session_key))

        def decide(row) -> tuple[SessionState, bool]:
            t = _time(now)  # read after the row was read (or locked)
            s = SessionState(
                row.session_key, row.user_id, row.username, row.status, int(row.sv), int(row.uv),
                row.selected_workspace_id, aware(row.created_at), aware(row.last_seen_at),
                aware(row.idle_expires_at), aware(row.absolute_expires_at), row.revoked_at is not None,
                row.role, row.wstate, t)
            return s, s.valid_at(t) and t - s.last_seen_at >= activity_interval

        with _transaction(self._engine) as conn:
            row = conn.execute(query).first()
            if row is None:
                return None
            state, due = decide(row)
            if not due:
                return state
            row = conn.execute(query.with_for_update(of=sessions)).first()  # may wait for a concurrent writer
            if row is None:
                return None  # pruned meanwhile
            state, due = decide(row)  # decided again: the locked row, at a time read after the lock
            if due:
                t = state.checked_at
                new_idle = min(t + idle, state.absolute_expires_at)
                conn.execute(update(sessions).where(and_(
                    sessions.c.session_key == session_key, sessions.c.revoked_at.is_(None),
                    sessions.c.idle_expires_at > t, sessions.c.absolute_expires_at > t,
                    sessions.c.last_seen_at < t, sessions.c.idle_expires_at < new_idle))
                    .values(last_seen_at=t, idle_expires_at=new_idle))
        return state

    def revoke_session(self, session_key: str, now: "datetime | Clock", reason: str = "logout") -> bool:
        if reason not in REVOKE_REASONS:
            raise ControlPlaneMisuse("unknown revocation reason")
        with _transaction(self._engine) as conn:
            n = conn.execute(update(sessions).where(and_(sessions.c.session_key == session_key,
                                                         sessions.c.revoked_at.is_(None)))
                             .values(revoked_at=_time(now), revoke_reason=reason)).rowcount
        return n == 1

    def select_workspace(self, session_key: str, user_id: str, workspace_id: str, now: "datetime | Clock") -> bool:
        """Set the session's selected workspace, in ONE transaction with the session row locked: only for a valid,
        unrevoked, unexpired session of that user whose account is active with the session's credential version, and
        only to an ACTIVE workspace the user is a member of. False = refused (nothing changed)."""
        if not is_valid_workspace_id(workspace_id):
            return False
        with _transaction(self._engine) as conn:
            s = conn.execute(select(sessions.c.user_id, sessions.c.credential_version, sessions.c.revoked_at,
                                    sessions.c.idle_expires_at, sessions.c.absolute_expires_at)
                             .where(sessions.c.session_key == session_key).with_for_update()).first()
            now = _time(now)
            if (s is None or s.user_id != user_id or s.revoked_at is not None or aware(s.idle_expires_at) <= now
                    or aware(s.absolute_expires_at) <= now):
                return False
            u = conn.execute(select(users.c.status, users.c.credential_version)
                             .where(users.c.user_id == user_id)).first()
            if u is None or u.status != "active" or int(u.credential_version) != int(s.credential_version):
                return False
            ok = conn.execute(select(memberships.c.role).join(
                workspaces, workspaces.c.workspace_id == memberships.c.workspace_id).where(and_(
                    memberships.c.user_id == user_id, memberships.c.workspace_id == workspace_id,
                    workspaces.c.state == ACTIVE))).first()
            if ok is None:
                return False
            conn.execute(update(sessions).where(sessions.c.session_key == session_key)
                         .values(selected_workspace_id=workspace_id))
        return True

    def memberships_for(self, user_id: str) -> list[MembershipView]:
        with _transaction(self._engine) as conn:
            rows = conn.execute(select(memberships.c.workspace_id, memberships.c.role, workspaces.c.kind,
                                       workspaces.c.state, workspaces.c.unit_name, workspaces.c.verification)
                                .join(workspaces, workspaces.c.workspace_id == memberships.c.workspace_id)
                                .where(memberships.c.user_id == user_id)
                                .order_by(memberships.c.workspace_id)).all()
        return [MembershipView(r.workspace_id, r.role, r.kind, r.state, r.unit_name, r.verification) for r in rows]

    def set_owner_phone(self, workspace_id: str, phone: str, now: "datetime | Clock") -> bool:
        """5.6 owner contact field only. Caller has a request-scoped owner principal; this statement also refuses a
        workspace that was suspended or retired before it obtained the row lock. Membership removal after request
        resolution is not commit-time fenced (5.7/5.8 prerequisite for stronger guarantees)."""
        if not is_valid_workspace_id(workspace_id) or not isinstance(phone, str) or len(phone) > 32:
            return False
        with _transaction(self._engine) as conn:
            return bool(conn.execute(update(workspaces).where(and_(
                workspaces.c.workspace_id == workspace_id, workspaces.c.state == ACTIVE,
                workspaces.c.kind == "business")).values(owner_phone=phone, updated_at=_time(now))).rowcount)

    def touch_workspace(self, workspace_id: str, now: "datetime | Clock") -> bool:
        """Record activity (trial retention), at most once per ACTIVITY_TOUCH_INTERVAL and never backwards. One short
        statement on the workspace's own activity row; True when it moved."""
        if not is_valid_workspace_id(workspace_id):
            return False
        with _transaction(self._engine) as conn:
            t = _time(now)
            return conn.execute(update(workspace_activity).where(and_(
                workspace_activity.c.workspace_id == workspace_id,
                workspace_activity.c.last_activity_at <= t - ACTIVITY_TOUCH_INTERVAL))
                .values(last_activity_at=t)).rowcount == 1

    # -- directory
    def workspace_record(self, workspace_id: str) -> Optional[WorkspaceRecord]:
        if not is_valid_workspace_id(workspace_id):
            return None
        with _transaction(self._engine) as conn:
            row = conn.execute(select(workspaces).where(workspaces.c.workspace_id == workspace_id)).first()
        if row is None:
            return None
        if row.workspace_id != workspace_id or row.state not in WORKSPACE_STATES:
            raise ControlIntegrityError("refused: a directory record violates its invariants")
        try:
            schema = WorkspaceSchema(row.schema_name)  # re-validated: syntax again, trust from the directory
        except InvalidWorkspaceSchema:
            log.error("directory record refused: its schema name is not a workspace schema")
            raise ControlIntegrityError("refused: a directory record violates its invariants") from None
        return WorkspaceRecord(row.workspace_id, schema,
                               WorkspaceConfig(owner_phone=row.owner_phone or "", unit_name=row.unit_name,
                                               city=row.city),
                               row.state, schema_version=int(row.schema_version), generation=int(row.generation),
                               kind=row.kind)


class ControlPlaneDirectory:
    """The persistent, READ-ONLY WorkspaceDirectory (5.4). Lookup only: provisioning inserts are 5.5."""

    def __init__(self, control: ControlPlane):
        if not isinstance(control, ControlPlane):
            raise TypeError("ControlPlaneDirectory needs a ControlPlane")
        self._control = control

    def lookup(self, workspace_id: str) -> Optional[WorkspaceRecord]:
        return self._control.workspace_record(workspace_id)


# ---------------------------------------------------------------- 5.5 directory rows (shared by the bridge and provisioning)
def directory_rows(workspace_id: str, schema: WorkspaceSchema, *, kind: str, now: datetime,
                   unit_name: Optional[str] = None, owner_phone: str = "", city: Optional[str] = None,
                   gstin: Optional[str] = None, verification: Optional[str] = None,
                   schema_version: int = WORKSPACE_SCHEMA_VERSION) -> list:
    """The INSERT statements for one new directory entry: the workspace row (generation 1) and its activity row.
    Pure (builds statements only), so provisioning can run them on its in-transaction extension connection."""
    if kind not in WORKSPACE_KINDS:
        raise AdminRefused("unknown workspace kind")
    if verification is None:
        verification = "not_applicable" if kind == "trial" else "pending"
    if verification not in VERIFICATION_STATES or (kind == "trial") != (verification == "not_applicable"):
        raise AdminRefused("refused: the verification state does not match the workspace kind")
    if kind == "trial" and (city or gstin):
        raise AdminRefused("refused: a trial workspace carries no business profile")
    if gstin is not None and not re.fullmatch(GSTIN_PATTERN, gstin):
        raise AdminRefused("refused: the GSTIN is not in the expected format")
    return [
        insert(workspaces).values(
            workspace_id=workspace_id, schema_name=schema.name, kind=kind, state=ACTIVE, unit_name=unit_name,
            owner_phone=owner_phone or "", created_at=now, updated_at=now, schema_version=int(schema_version),
            generation=1, verification=verification, city=city, gstin=gstin,
            declared_at=now if kind == "business" and (city or gstin) else None, retired_at=None),
        insert(workspace_activity).values(workspace_id=workspace_id, last_activity_at=now),
    ]


def stamp_workspace_version(conn, version: int, *, existing: str = "absent") -> None:
    """Write the workspace's own version stamp on a connection ALREADY mapped to its schema (schema_translate_map).
    existing="absent": the stamp must not exist yet (a fresh schema). existing="absent-or-equal": the bridge (an
    equal stamp is kept; a different one is refused, never overwritten). Uses execute() only."""
    found = conn.execute(select(workspace_meta.c.value)
                         .where(workspace_meta.c.key == SCHEMA_VERSION_META_KEY)).scalar()
    if found is not None:
        if existing == "absent-or-equal" and found == str(version):
            return
        raise AdminRefused("refused: the workspace already carries a different version stamp")
    conn.execute(insert(workspace_meta).values(key=SCHEMA_VERSION_META_KEY, value=str(int(version))))


# ---------------------------------------------------------------- operator administration (admin engine)
class ControlAdmin:
    """Operator-only writes on the ADMIN engine (api.auth_admin). Passwords arrive here already HASHED by api.auth
    (hashing never happens inside a transaction). Every status or password change increments the credential version
    and revokes the user's sessions in the SAME transaction as the change, with the user row locked."""

    def __init__(self, admin: Engine, *, clock=utc_now):
        require_engine_role(admin, ADMIN_ENGINE)
        self._engine, self._clock = admin, clock

    def _user(self, conn: Connection, username: str, *, lock: bool = False):
        q = select(users.c.user_id, users.c.status, users.c.credential_version).where(users.c.username == username)
        row = conn.execute(q.with_for_update() if lock else q).first()
        if row is None:
            raise AdminRefused("no such user")
        return row

    def _revoke_all(self, conn: Connection, user_id: str, now: datetime) -> int:
        return conn.execute(update(sessions).where(and_(sessions.c.user_id == user_id,
                                                        sessions.c.revoked_at.is_(None)))
                            .values(revoked_at=now, revoke_reason="password_reset")).rowcount

    def register_workspace(self, workspace_id: str, schema: WorkspaceSchema, *, kind: str,
                           unit_name: Optional[str] = None, owner_phone: str = "") -> None:
        """Record an ALREADY-provisioned workspace in the directory (the 5.4 operator bridge). 5.5 provisioning
        (api.workspace_lifecycle) creates the schema AND its directory row in one transaction instead. On PostgreSQL
        the bridge also verifies the schema is complete and stamps its version in the SAME transaction, so a bridged
        workspace is indistinguishable from a provisioned one; it never creates or repairs a table."""
        if not is_valid_workspace_id(workspace_id) or not isinstance(schema, WorkspaceSchema):
            raise AdminRefused("invalid workspace id or schema")
        if kind not in WORKSPACE_KINDS:
            raise AdminRefused("unknown workspace kind")
        now = self._clock()
        with _transaction(self._engine) as conn:
            if conn.execute(select(workspaces.c.workspace_id).where(or_(
                    workspaces.c.workspace_id == workspace_id, workspaces.c.schema_name == schema.name))).first():
                raise AdminRefused("that workspace id or schema is already registered")
            if conn.dialect.name == "postgresql":
                from api.workspace_context import verify_workspace_complete
                try:
                    verify_workspace_complete(conn, schema)  # explicit schema names; read-only
                except Exception:  # noqa: BLE001 - absent, partial or incompatible: never adopted
                    raise AdminRefused("refused: that schema is absent, partial or incompatible") from None
                mapped = conn.execution_options(schema_translate_map=schema.translate_map())
                stamp_workspace_version(mapped, WORKSPACE_SCHEMA_VERSION, existing="absent-or-equal")
            for statement in directory_rows(workspace_id, schema, kind=kind, unit_name=unit_name,
                                            owner_phone=owner_phone, now=now):
                conn.execute(statement)

    # -- 5.5 lifecycle (operator only). Every change increments the generation in the same statement, so every
    # process's cached schema verification for the workspace stops being trusted at its next request.
    def _transition(self, workspace_id: str, allowed_from: tuple, to: str) -> bool:
        """Row-locked state change. True = changed; False = already in `to` (idempotent repeat). Refused otherwise."""
        if not is_valid_workspace_id(workspace_id):
            raise AdminRefused("no such workspace")
        now = self._clock()
        with _transaction(self._engine) as conn:
            row = conn.execute(select(workspaces.c.state).where(workspaces.c.workspace_id == workspace_id)
                               .with_for_update()).first()
            if row is None:
                raise AdminRefused("no such workspace")
            if row.state == to:
                return False
            if row.state not in allowed_from:
                raise AdminRefused(f"refused: a {row.state} workspace cannot become {to}")
            values = dict(state=to, generation=workspaces.c.generation + 1, updated_at=now)
            if to == RETIRED:
                values["retired_at"] = now
            conn.execute(update(workspaces).where(workspaces.c.workspace_id == workspace_id).values(**values))
            return True

    def suspend_workspace(self, workspace_id: str) -> bool:
        """active -> suspended. Every member's next request is refused (the state is re-read per request)."""
        return self._transition(workspace_id, (ACTIVE,), SUSPENDED)

    def reactivate_workspace(self, workspace_id: str) -> bool:
        """suspended -> active. Restores ONLY the workspace state: removed memberships, disabled accounts and revoked
        sessions stay as they are. A retired workspace is never reactivated."""
        return self._transition(workspace_id, (SUSPENDED,), ACTIVE)

    def retire_workspace(self, workspace_id: str) -> bool:
        """active/suspended -> deleted (terminal, LOGICAL). The schema and its data are kept: no DROP, no purge."""
        return self._transition(workspace_id, (ACTIVE, SUSPENDED), RETIRED)

    def workspace_status(self, workspace_id: str) -> dict:
        """Operator inspection (non-secret): directory facts, member count, last activity."""
        if not is_valid_workspace_id(workspace_id):
            raise AdminRefused("no such workspace")
        with _transaction(self._engine) as conn:
            row = conn.execute(select(workspaces.c.workspace_id, workspaces.c.kind, workspaces.c.state,
                                      workspaces.c.schema_version, workspaces.c.generation,
                                      workspaces.c.verification, workspaces.c.unit_name, workspaces.c.created_at,
                                      workspaces.c.retired_at, workspace_activity.c.last_activity_at)
                               .select_from(workspaces.outerjoin(
                                   workspace_activity, workspace_activity.c.workspace_id == workspaces.c.workspace_id))
                               .where(workspaces.c.workspace_id == workspace_id)).first()
            if row is None:
                raise AdminRefused("no such workspace")
            members = conn.execute(select(func.count()).select_from(memberships)
                                   .where(memberships.c.workspace_id == workspace_id)).scalar_one()
        return {**row._asdict(), "members": int(members)}

    def inactive_trials(self, *, idle: timedelta = timedelta(days=30)) -> list[str]:
        """REPORT ONLY (the retention foundation): active or suspended trial workspaces with no recorded activity for
        `idle`. Nothing is suspended, retired or destroyed here; automatic cleanup is deliberately not implemented."""
        cutoff = self._clock() - idle
        with _transaction(self._engine) as conn:
            return list(conn.execute(
                select(workspaces.c.workspace_id).select_from(workspaces.join(
                    workspace_activity, workspace_activity.c.workspace_id == workspaces.c.workspace_id))
                .where(and_(workspaces.c.kind == "trial", workspaces.c.state != RETIRED,
                            workspace_activity.c.last_activity_at < cutoff))
                .order_by(workspaces.c.workspace_id)).scalars())

    def create_user(self, user_id: str, username: str, password_hash: str) -> None:
        now = self._clock()
        with _transaction(self._engine) as conn:
            if conn.execute(select(users.c.user_id).where(users.c.username == username)).first():
                raise AdminRefused("that username is taken")
            conn.execute(insert(users).values(
                user_id=user_id, username=username, password_hash=password_hash, credential_version=1,
                status="active", created_at=now, updated_at=now, password_changed_at=now, last_login_at=None))

    def set_password(self, username: str, password_hash: str) -> int:
        """Replace the password, increment the credential version, revoke every session. Returns sessions revoked."""
        now = self._clock()
        with _transaction(self._engine) as conn:
            u = self._user(conn, username, lock=True)
            conn.execute(update(users).where(users.c.user_id == u.user_id).values(
                password_hash=password_hash, credential_version=users.c.credential_version + 1,
                password_changed_at=now, updated_at=now))
            return self._revoke_all(conn, u.user_id, now)

    def set_status(self, username: str, status: str) -> int:
        """Change status, increment the credential version (a login verified before the change can no longer
        issue a session), and revoke every session. Returns sessions revoked."""
        if status not in USER_STATUSES:
            raise AdminRefused("unknown status")
        now = self._clock()
        with _transaction(self._engine) as conn:
            u = self._user(conn, username, lock=True)
            conn.execute(update(users).where(users.c.user_id == u.user_id).values(
                status=status, credential_version=users.c.credential_version + 1, updated_at=now))
            return conn.execute(update(sessions).where(and_(sessions.c.user_id == u.user_id,
                                                            sessions.c.revoked_at.is_(None)))
                                .values(revoked_at=now, revoke_reason="status_change")).rowcount

    def add_membership(self, username: str, workspace_id: str, role: str) -> None:
        if role not in ROLES:
            raise AdminRefused("unknown role")
        now = self._clock()
        with _transaction(self._engine) as conn:
            u = self._user(conn, username)
            ws = conn.execute(select(workspaces.c.state).where(workspaces.c.workspace_id == workspace_id)
                              .with_for_update()).first()  # serialises with a concurrent retirement
            if ws is None:
                raise AdminRefused("no such workspace")
            if ws.state == RETIRED:
                raise AdminRefused("refused: the workspace is retired")
            if conn.execute(select(memberships.c.role).where(and_(memberships.c.user_id == u.user_id,
                                                                  memberships.c.workspace_id == workspace_id))).first():
                raise AdminRefused("that membership already exists")
            conn.execute(insert(memberships).values(user_id=u.user_id, workspace_id=workspace_id, role=role,
                                                    created_at=now))

    def remove_membership(self, username: str, workspace_id: str) -> None:
        """Takes effect on the user's next request (membership is re-checked on every request). 5.7: the workspace row
        is locked FOR UPDATE first, so a removal never commits inside a consequential write's authorization fence
        (api.consequential: it holds that row FOR SHARE until the write commits)."""
        with _transaction(self._engine) as conn:
            u = self._user(conn, username)
            conn.execute(select(workspaces.c.workspace_id).where(workspaces.c.workspace_id == workspace_id)
                         .with_for_update())
            n = conn.execute(delete(memberships).where(and_(memberships.c.user_id == u.user_id,
                                                            memberships.c.workspace_id == workspace_id))).rowcount
            if n != 1:
                raise AdminRefused("no such membership")

    def clear_throttle(self, buckets: Iterable[str]) -> int:
        """Operator remedy for a stuck TEMPORARY cooldown: delete exactly the named throttle buckets (already-hashed
        bucket names). Never touches passwords, sessions or workspace data."""
        names = [b for b in buckets if isinstance(b, str) and b]
        if not names:
            return 0
        with _transaction(self._engine) as conn:
            return conn.execute(delete(login_throttle).where(login_throttle.c.bucket.in_(names))).rowcount

    def prune(self, *, keep: timedelta = timedelta(days=30)) -> tuple[int, int]:
        """Maintenance: delete sessions that ended more than `keep` ago and idle throttle rows. Returns counts."""
        now = self._clock()
        cutoff = now - keep
        with _transaction(self._engine) as conn:
            s = conn.execute(delete(sessions).where(or_(sessions.c.absolute_expires_at < cutoff,
                                                        sessions.c.revoked_at < cutoff,
                                                        sessions.c.idle_expires_at < cutoff))).rowcount
            t = conn.execute(delete(login_throttle).where(and_(
                login_throttle.c.updated_at < cutoff,
                or_(login_throttle.c.blocked_until.is_(None), login_throttle.c.blocked_until < now)))).rowcount
        return s, t


# ---------------------------------------------------------------- grants and effective privileges (PostgreSQL)
def grant_control_runtime(admin: Engine, role: str) -> None:
    """Grant the control-plane runtime role EXACTLY CONTROL_GRANTS (+ narrowly scoped column UPDATE grants). Refuses a superuser
    or BYPASSRLS role. Idempotent. Never grants anything to the workspace runtime role."""
    require_engine_role(admin, ADMIN_ENGINE)
    if admin.dialect.name != "postgresql":
        raise ControlPlaneMisuse("grants are PostgreSQL only")
    role = validated_role_name(role)
    with _transaction(admin) as conn:
        r = conn.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = :r"), {"r": role}).first()
        if r is None:
            raise AdminRefused("the control role does not exist")
        if r.rolsuper or r.rolbypassrls:
            raise AdminRefused("refused: the control role is a superuser or bypasses row security")
        q_schema, q_role = quote_identifier(conn, CONTROL_SCHEMA), quote_identifier(conn, role)
        conn.execute(text(f"GRANT USAGE ON SCHEMA {q_schema} TO {q_role}"))
        for table, privs in CONTROL_GRANTS.items():
            conn.execute(text(f"GRANT {', '.join(privs)} ON {q_schema}.{quote_identifier(conn, table)} TO {q_role}"))
        cols = ", ".join(quote_identifier(conn, c) for c in CONTROL_USER_UPDATE_COLUMNS)
        conn.execute(text(f"GRANT UPDATE ({cols}) ON {q_schema}.{quote_identifier(conn, 'users')} TO {q_role}"))
        cols = ", ".join(quote_identifier(conn, c) for c in CONTROL_WORKSPACE_UPDATE_COLUMNS)
        conn.execute(text(f"GRANT UPDATE ({cols}) ON {q_schema}.{quote_identifier(conn, 'workspaces')} TO {q_role}"))


_ROLE_FACTS_SQL = text("""
SELECT current_user::text AS cu, session_user::text AS su,
       current_setting('search_path') AS search_path,
       r.rolsuper, r.rolbypassrls, r.rolcreaterole, r.rolcreatedb, r.rolreplication,
       (SELECT coalesce(bool_or(m.rolsuper OR m.rolbypassrls OR m.rolcreaterole OR m.rolcreatedb OR m.rolreplication),
                        false)
          FROM pg_roles m WHERE m.oid <> r.oid AND pg_has_role(r.oid, m.oid, 'MEMBER')) AS member_of_privileged,
       (SELECT coalesce(array_agg(m.rolname::text ORDER BY m.rolname), '{}') FROM pg_roles m
         WHERE m.rolname = ANY (CAST(:powerful AS text[])) AND pg_has_role(r.oid, m.oid, 'MEMBER')) AS powerful,
       has_database_privilege(current_database(), 'CREATE') AS db_create,
       has_database_privilege(current_database(), 'TEMP') AS db_temp,
       has_schema_privilege('public', 'CREATE') AS public_create,
       (SELECT count(*) FROM pg_namespace n WHERE n.nspowner = r.oid) AS owned_schemas,
       (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE c.relowner = r.oid AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema') AS owned_relations,
       (SELECT count(*) FROM pg_namespace n
         WHERE n.nspname ~ '^ws_[0-9a-f]{16}$' AND has_schema_privilege(n.oid, 'USAGE')) AS workspace_usage,
       to_regnamespace(:cs) IS NOT NULL AS control_exists
  FROM pg_roles r WHERE r.rolname = current_user
""")


# Every role the login can USE: itself and every role it is a member of, directly or indirectly, whether that
# membership is inherited (privileges apply at once) or only SET-able (`SET ROLE` reaches them). has_*_privilege(role,
# ...) on each includes that role's own grants, its inherited roles' and PUBLIC's. A NOINHERIT login, or a membership
# granted WITH INHERIT FALSE, is therefore still checked: the privileges of a role one can SET ROLE to are the login's.
_REACHABLE = "FROM pg_roles m WHERE pg_has_role(current_user, m.oid, 'MEMBER')"


def _control_privilege_facts(conn: Connection) -> dict:
    """The connected role's EFFECTIVE privileges on udyog_control (has_*_privilege: inherited roles and PUBLIC
    included), and the privileges REACHABLE through any role membership (reach_*: SET-able roles included).
    Table-level privileges per table, column-level UPDATE per users column, and "any column" grants."""
    f = dict(conn.execute(_ROLE_FACTS_SQL, {"powerful": list(POWERFUL_PREDEFINED_ROLES),
                                            "cs": CONTROL_SCHEMA}).mappings().one())
    f["schema_usage"] = f["schema_create"] = f["reach_schema_usage"] = f["reach_schema_create"] = False
    f["tables"], f["any_column"], f["users_update_columns"], f["workspaces_update_columns"] = {}, {}, set(), set()
    f["reach_tables"], f["reach_any_column"], f["reach_users_update_columns"], f["reach_workspaces_update_columns"] = {}, {}, set(), set()
    f["reach_workspace_usage"] = conn.execute(text(
        f"SELECT count(*) FROM pg_namespace n WHERE n.nspname ~ '^ws_[0-9a-f]{{16}}$' AND EXISTS "
        f"(SELECT 1 {_REACHABLE} AND has_schema_privilege(m.oid, n.oid, 'USAGE'))")).scalar()
    # Database-level and public-schema creation reachable through any membership (SET-able roles included).
    f.update(conn.execute(text(
        "SELECT coalesce(bool_or(has_database_privilege(m.oid, current_database(), 'TEMP')), false) AS reach_db_temp, "
        "coalesce(bool_or(has_database_privilege(m.oid, current_database(), 'CREATE')), false) AS reach_db_create, "
        "coalesce(bool_or(has_schema_privilege(m.oid, 'public', 'CREATE')), false) AS reach_public_create "
        + _REACHABLE)).mappings().one())
    if not f["control_exists"]:
        return f

    def own(sql: str, **kw) -> bool:
        return bool(conn.execute(text(f"SELECT {sql}"), kw).scalar())

    def reach(sql: str, **kw) -> bool:
        return bool(conn.execute(text(f"SELECT coalesce(bool_or({sql}), false) {_REACHABLE}"), kw).scalar())
    s = {"s": CONTROL_SCHEMA}
    f["schema_usage"] = own("has_schema_privilege(:s, 'USAGE')", **s)
    f["schema_create"] = own("has_schema_privilege(:s, 'CREATE')", **s)
    f["reach_schema_usage"] = reach("has_schema_privilege(m.oid, :s, 'USAGE')", **s)
    f["reach_schema_create"] = reach("has_schema_privilege(m.oid, :s, 'CREATE')", **s)
    # Tables are passed by OID read from the catalogue: a 'schema.table' name would be resolved first, and PostgreSQL
    # refuses that lookup (42501) to exactly the role this must describe, one WITHOUT USAGE on the schema (5.4f).
    oids = dict(conn.execute(text("SELECT c.relname::text, c.oid FROM pg_class c JOIN pg_namespace n ON n.oid = "
                                  "c.relnamespace WHERE n.nspname = :s AND c.relkind IN ('r', 'p')"), s).all())
    for t in CONTROL_TABLES:
        if t not in oids:
            raise ControlSchemaMismatch("refused: the control schema is partially initialised")
        q = {"t": oids[t]}
        f["tables"][t] = {p for p in TABLE_PRIVILEGES if own("has_table_privilege(CAST(:t AS oid), :p)", p=p, **q)}
        f["reach_tables"][t] = {p for p in TABLE_PRIVILEGES if reach("has_table_privilege(m.oid, CAST(:t AS oid), :p)", p=p, **q)}
        cols = ("SELECT", "INSERT", "UPDATE", "REFERENCES")
        f["any_column"][t] = {p for p in cols if own("has_any_column_privilege(CAST(:t AS oid), :p)", p=p, **q)}
        f["reach_any_column"][t] = {p for p in cols if reach("has_any_column_privilege(m.oid, CAST(:t AS oid), :p)", p=p, **q)}
    for col in users.columns.keys():
        q = {"t": oids["users"], "c": col}
        if own("has_column_privilege(CAST(:t AS oid), :c, 'UPDATE')", **q):
            f["users_update_columns"].add(col)
        if reach("has_column_privilege(m.oid, CAST(:t AS oid), :c, 'UPDATE')", **q):
            f["reach_users_update_columns"].add(col)
    for col in workspaces.columns.keys():
        q = {"t": oids["workspaces"], "c": col}
        if own("has_column_privilege(CAST(:t AS oid), :c, 'UPDATE')", **q):
            f["workspaces_update_columns"].add(col)
        if reach("has_column_privilege(m.oid, CAST(:t AS oid), :c, 'UPDATE')", **q):
            f["reach_workspaces_update_columns"].add(col)
    return f


def _reach(f: dict, key: str):
    """The reachable-privilege fact, or (pure tests built before 5.4f) the login's own effective one."""
    return f.get("reach_" + key, f[key])


def _role_problems(f: dict, who: str) -> list[str]:
    p = []
    if f["cu"] != f["su"]:
        p.append(f"{who}: current_user differs from the login role (a SET ROLE is in effect)")
    for key, what in (("rolsuper", "is a superuser"), ("rolbypassrls", "bypasses row security"),
                      ("rolcreaterole", "can create roles"), ("rolcreatedb", "can create databases"),
                      ("rolreplication", "is a replication role")):
        if f[key]:
            p.append(f"{who} {what}")
    if f["member_of_privileged"]:
        p.append(f"{who} is a member of a privileged role")
    if list(f["powerful"]):
        p.append(f"{who} is a member of powerful predefined roles: " + ", ".join(sorted(f["powerful"])))
    if f["db_create"] or f.get("reach_db_create"):
        p.append(f"{who} can create schemas in the database")
    # 5.4 closure: a temporary relation lives in pg_temp, which PostgreSQL searches even with an empty search_path, so
    # it could shadow an unqualified name. PUBLIC holds TEMP by default: it must be revoked. db_temp is required.
    if f["db_temp"] or f.get("reach_db_temp"):
        p.append(f"{who} can create temporary objects in the database (TEMP)")
    if f["public_create"] or f.get("reach_public_create"):
        p.append(f"{who} can create objects in the public schema")
    if f["owned_schemas"]:
        p.append(f"{who} owns schemas")
    if f["owned_relations"]:
        p.append(f"{who} owns tables or other relations")
    return p


def evaluate_control_role(f: dict) -> tuple:
    """Pure: the control-plane runtime role's facts -> problems. EXACT privileges: missing or extra are problems."""
    p = _role_problems(f, "the control role")
    if f["search_path"] not in ("", '""'):
        p.append("the control role's search_path is not empty")
    if f["workspace_usage"] or f.get("reach_workspace_usage"):
        p.append("the control role can use workspace (business) schemas")
    if not f["control_exists"]:
        return tuple(p + ["the control schema does not exist"])
    if not f["schema_usage"]:
        p.append("the control role cannot use the control schema")
    if _reach(f, "schema_create"):
        p.append("the control role can create objects in the control schema")
    for t in CONTROL_TABLES:
        want, have, reachable = set(CONTROL_GRANTS[t]), f["tables"].get(t, set()), _reach(f, "tables").get(t, set())
        if reachable - want:  # extra: anything reachable, through any membership
            p.append(f"the control role has extra privileges on {t}: " + ", ".join(sorted(reachable - want)))
        if want - have:  # missing: what the login itself does not have at once
            p.append(f"the control role lacks privileges on {t}: " + ", ".join(sorted(want - have)))
        col_want = set(want) & {"SELECT", "INSERT", "UPDATE", "REFERENCES"}
        if t == "users":
            col_want |= {"UPDATE"}
        if t == "workspaces":
            col_want |= {"UPDATE"}
        extra_cols = _reach(f, "any_column").get(t, set()) - col_want
        if extra_cols:
            p.append(f"the control role has extra column privileges on {t}: " + ", ".join(sorted(extra_cols)))
    if (f["users_update_columns"] != set(CONTROL_USER_UPDATE_COLUMNS)
            or _reach(f, "users_update_columns") != set(CONTROL_USER_UPDATE_COLUMNS)):
        p.append("the control role's column UPDATE privileges on users are not exactly the expected columns")
    if (f["workspaces_update_columns"] != set(CONTROL_WORKSPACE_UPDATE_COLUMNS)
            or _reach(f, "workspaces_update_columns") != set(CONTROL_WORKSPACE_UPDATE_COLUMNS)):
        p.append("the control role's column UPDATE privileges on workspaces are not exactly the expected columns")
    return tuple(p)


def evaluate_runtime_exclusion(f: dict) -> tuple:
    """Pure: the WORKSPACE runtime role's facts -> problems. It must have no effective privilege on the control
    schema or any control table (password hashes, sessions)."""
    p = []
    if not f["control_exists"]:
        return ()
    if f["schema_usage"] or f["schema_create"] or _reach(f, "schema_usage") or _reach(f, "schema_create"):
        p.append("the workspace runtime role can use the control schema")
    for t in CONTROL_TABLES:
        if (f["tables"].get(t) or f["any_column"].get(t) or _reach(f, "tables").get(t)
                or _reach(f, "any_column").get(t)):
            p.append(f"the workspace runtime role has privileges on control table {t}")
    if (f["users_update_columns"] or _reach(f, "users_update_columns") or f["workspaces_update_columns"]
            or _reach(f, "workspaces_update_columns")):
        p.append("the workspace runtime role can update control columns")
    return tuple(p)


def check_control_role(control: Engine) -> tuple:
    require_engine_role(control, CONTROL_ENGINE)
    with _transaction(control) as conn:
        return evaluate_control_role(_control_privilege_facts(conn))


def check_runtime_exclusion(runtime: Engine) -> tuple:
    require_engine_role(runtime, RUNTIME_ENGINE)
    with _transaction(runtime) as conn:
        return evaluate_runtime_exclusion(_control_privilege_facts(conn))


def verify_control_privileges(control: Engine, runtime: Engine) -> None:
    """Hosted startup gate (with verify_control_schema): raise InsufficientPrivileges if either check finds a
    problem. Messages name checks, never values."""
    problems = list(check_control_role(control)) + list(check_runtime_exclusion(runtime))
    if problems:
        raise InsufficientPrivileges("control-plane privileges are not as required: " + "; ".join(problems))


# ---------------------------------------------------------------- 5.5: the provisioning (registration) boundary
_PROVISIONER_FACTS_SQL = text("""
SELECT current_user::text AS cu, session_user::text AS su,
       r.rolsuper, r.rolbypassrls, r.rolcreaterole, r.rolcreatedb, r.rolreplication,
       (SELECT coalesce(bool_or(m.rolsuper OR m.rolbypassrls OR m.rolcreaterole OR m.rolcreatedb OR m.rolreplication),
                        false)
          FROM pg_roles m WHERE m.oid <> r.oid AND pg_has_role(r.oid, m.oid, 'MEMBER')) AS member_of_privileged,
       (SELECT coalesce(array_agg(m.rolname::text ORDER BY m.rolname), '{}') FROM pg_roles m
         WHERE m.rolname = ANY (CAST(:powerful AS text[])) AND pg_has_role(r.oid, m.oid, 'MEMBER')) AS powerful,
       (SELECT count(*) FROM pg_roles m WHERE m.oid <> r.oid AND pg_has_role(r.oid, m.oid, 'MEMBER')) AS memberships,
       has_database_privilege(current_database(), 'CREATE') AS db_create,
       has_database_privilege(current_database(), 'TEMPORARY') AS db_temp,
       has_schema_privilege('public', 'CREATE') AS public_create,
       (SELECT pg_get_userbyid(n.nspowner)::text FROM pg_namespace n WHERE n.nspname = :cs) AS control_owner
  FROM pg_roles r WHERE r.rolname = current_user
""")


def evaluate_provisioning_role(f: dict) -> tuple:
    """Pure: may this role run SELF-SERVICE provisioning (public registration)? It needs exactly what creating a
    workspace needs (CREATE on the database, ownership of the control schema) and must hold NOTHING cluster-wide:
    not a superuser, no CREATEROLE / CREATEDB / REPLICATION / BYPASSRLS, no membership in any other role (so no
    powerful predefined role and nothing SET-able). Messages name checks, never values."""
    p = []
    if f["cu"] != f["su"]:
        p.append("the provisioning role is not the login role (a SET ROLE is in effect)")
    for key, what in (("rolsuper", "is a superuser"), ("rolbypassrls", "bypasses row security"),
                      ("rolcreaterole", "can create roles"), ("rolcreatedb", "can create databases"),
                      ("rolreplication", "is a replication role")):
        if f[key]:
            p.append(f"the provisioning role {what}")
    if f["member_of_privileged"] or list(f["powerful"]) or f["memberships"]:
        p.append("the provisioning role is a member of another role")
    if not f["db_create"]:
        p.append("the provisioning role cannot create schemas in the database")
    if f["db_temp"]:
        p.append("the provisioning role can create temporary tables")
    if f["public_create"]:
        p.append("the provisioning role can create in the public schema")
    if f["control_owner"] != f["cu"]:
        p.append("the provisioning role does not own the control schema")
    return tuple(p)


def verify_provisioning_boundary(admin: Engine) -> None:
    """Required before public registration is enabled (api.workspace_lifecycle.Registration). A superuser
    administrator is accepted for OPERATOR provisioning (the CLI) but never for self-service registration."""
    require_engine_role(admin, ADMIN_ENGINE)
    if admin.dialect.name != "postgresql":
        raise InsufficientPrivileges("self-service provisioning is PostgreSQL only")
    with _transaction(admin) as conn:
        f = dict(conn.execute(_PROVISIONER_FACTS_SQL, {"powerful": list(POWERFUL_PREDEFINED_ROLES),
                                                       "cs": CONTROL_SCHEMA}).mappings().one())
    problems = evaluate_provisioning_role(f)
    if problems:
        raise InsufficientPrivileges("the provisioning role is not as required: " + "; ".join(problems))


__all__ = [
    "CONTROL_SCHEMA", "CONTROL_SCHEMA_VERSION", "CONTROL_ENGINE", "CONTROL_TABLES", "CONTROL_GRANTS",
    "CONTROL_USER_UPDATE_COLUMNS", "control_metadata", "workspaces", "users", "memberships", "sessions",
    "login_throttle", "control_meta", "make_control_engine", "HostedEngines", "ControlPlane", "ControlPlaneDirectory",
    "ControlAdmin", "ThrottlePolicy", "Reservation", "retry_after_seconds", "LoginUser", "SessionState", "IssuedRow",
    "MembershipView",
    "MigrationPlan",
    "plan_control_migration", "apply_control_migrations", "verify_control_schema", "grant_control_runtime",
    "evaluate_control_role", "evaluate_runtime_exclusion", "check_control_role", "check_runtime_exclusion",
    "verify_control_privileges", "ControlPlaneError", "ControlPlaneMisuse", "ControlSchemaMismatch",
    "ControlIntegrityError", "AdminRefused", "InsufficientPrivileges", "utc_now", "aware", "engine_role",
    "workspace_activity", "directory_rows", "stamp_workspace_version", "evaluate_provisioning_role",
    "verify_provisioning_boundary", "SUSPENDED", "RETIRED", "VERIFICATION_STATES", "GSTIN_PATTERN",
]

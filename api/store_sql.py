"""SqlStore: the AgentStore protocol on a database (T2.3). OWNER: Tarang.

SQLAlchemy 2.0 Core on a database URL: SQLite locally (a file), PostgreSQL on Supabase. api.deps.get_store() opens
it when DATABASE_URL is set (T3.1).
Same behaviour as agent.store.InMemoryStore for every protocol method: insertion order, filters, return values,
case-insensitive material lookup, add_rate setting the id on the object it is given, None stays None.

How it stays correct
- Every method opens its own short transaction and commits before it returns; nothing is held open across a send
  or an agent run. Returned models are fresh copies: changing one does not change the database.
- SQLite write transactions start with BEGIN IMMEDIATE, so two writers (threads, store instances or processes on
  the same file) queue on the file lock instead of failing half-way; busy_timeout = 15 s.
- Money and weights are exact: unconstrained NUMERIC on PostgreSQL, the Decimal's own text on SQLite (SQLite's
  NUMERIC would turn them into floating point). Timestamps are ISO-8601 text so naive and timezone-aware values
  come back exactly as they went in. args/payload/lists are JSON (order kept); a value JSON cannot hold
  (Decimal, datetime, ...) is refused with TypeError, never converted.
- Ids: one counter row, `UPDATE ... SET value = value + 1 RETURNING value`, gives prefix_N like InMemoryStore.
  Any stored id ending in _N moves the counter past N, so a generated id never repeats an explicit one.
  A rate id names one rate only, material or freight (rate_ids table).
- decide_rate and decide_approval are one guarded UPDATE each: exactly one awaiting -> confirmed/rejected (rate)
  or pending -> approved/rejected (approval) transition can win, and it is committed before the method returns.
  A CHECK on rates and freight_rates refuses "confirmed AND rejected" even for a direct database write.
- The owner's number is configuration (constructor owner_phone, from OWNER_PHONE): settings() adds it,
  save_settings never stores it.
- seed() runs in one transaction, holds the counter row lock, writes a marker, and never overwrites a row.

The schema is created with metadata.create_all (no migrations: a prototype). Opening a database whose existing
tables have an older layout raises SchemaMismatchError and changes nothing; moving to a new layout means a new
database (or deliberately moving the old one aside), never an automatic reset.
"""
from __future__ import annotations

import json
import re
import secrets
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from pathlib import Path
from typing import Any, Iterator, Optional

from pydantic import BaseModel
from sqlalchemy import (JSON, BigInteger, Boolean, CheckConstraint, Column, Date, Integer, MetaData, String, Table, Text,
                        UniqueConstraint, create_engine, event, inspect, not_, select, update)
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.dialects import sqlite as sqlite_d
from sqlalchemy.engine import URL, Connection, make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool
from sqlalchemy.types import Numeric, TypeDecorator

from agent.store import (DELIVERY_FIELDS, InMemoryStore, RateDecision, check_rate_decision, decision_target,
                         delivery_move_allowed, seed_price_history, status_value)
from shared.models import (AgentRun, AgentStep, ApprovalRequest, ApprovalStatus, DeliveryStatus, Enquiry,
                           EnquiryResult, FreightRate, MemoryNote, Party, RawInput, Rate, Recipe, Settings)

SEED = Path(__file__).resolve().parent.parent / "engine" / "seed" / "steel_brackets.json"


def _aware_utc(value: Optional[datetime]) -> Optional[datetime]:
    """Sort-key normalization matching api.control_plane.aware: stored timestamps are UTC; a naive value
    (agent-created rows use datetime.now()) gets UTC attached for COMPARISON ONLY. Records are not rewritten."""
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
COUNTER = "ids"
_ID_NUMBER = re.compile(r"_(\d{1,18})$")


# ---------------------------------------------------------------- column types
class ExactDecimal(TypeDecorator):
    """Decimal with every digit kept. PostgreSQL: NUMERIC (no precision/scale, so 84.20 stays 84.20).
    SQLite: the Decimal's text. A float is refused: it has already lost precision."""
    impl = Text
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            return dialect.type_descriptor(Numeric(asdecimal=True))
        return dialect.type_descriptor(Text())

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, (float, bool)) or not isinstance(value, (Decimal, int, str)):
            raise TypeError(f"ExactDecimal takes Decimal, int or str, not {type(value).__name__}")
        try:
            d = value if isinstance(value, Decimal) else Decimal(value)
        except InvalidOperation as e:
            raise ValueError(f"not a decimal number: {value!r}") from e
        if not d.is_finite():
            raise ValueError("NaN and infinity are not stored")
        return d if dialect.name == "postgresql" else str(d)

    def process_result_value(self, value, dialect):
        if value is None or isinstance(value, Decimal):
            return value
        return Decimal(str(value))


class IsoDateTime(TypeDecorator):
    """datetime as ISO-8601 text: exact microseconds, and a UTC offset when the value had one."""
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if not isinstance(value, datetime):
            raise TypeError(f"IsoDateTime takes datetime, not {type(value).__name__}")
        return value.isoformat()

    def process_result_value(self, value, dialect):
        return None if value is None else datetime.fromisoformat(value)


DEC = ExactDecimal
TS = IsoDateTime
INT = BigInteger
SEQ_TYPE = BigInteger().with_variant(Integer(), "sqlite")  # INTEGER PRIMARY KEY = SQLite rowid (autoincrement)


def _seq() -> Column:
    return Column("seq", SEQ_TYPE, primary_key=True, autoincrement=True)  # insertion order, like a Python list


def _decision_flags(table: str) -> list:
    """The owner-decision flags and the database rule behind the model validator: never both true.
    A plain boolean expression, valid on SQLite (0/1) and PostgreSQL (boolean)."""
    return [Column("confirmed_by_owner", Boolean, nullable=False), Column("rejected_by_owner", Boolean, nullable=False),
            CheckConstraint("NOT (confirmed_by_owner AND rejected_by_owner)", name=f"ck_{table}_one_decision")]


# ---------------------------------------------------------------- schema: one table per model
metadata = MetaData()

parties = Table(
    "parties", metadata, _seq(),
    Column("id", Text, nullable=False, unique=True),
    Column("name", Text, nullable=False),
    Column("type", Text, nullable=False),
    Column("phone", Text, nullable=False, index=True),  # not unique: InMemoryStore allows a repeated number
    Column("city", Text),
    Column("distance_km", DEC),
    Column("is_new", Boolean, nullable=False),
    Column("reliability", DEC),
)

raw_inputs = Table(
    "raw_inputs", metadata, _seq(),
    Column("id", Text, nullable=False, unique=True),
    Column("party_id", Text, index=True),
    Column("channel", Text, nullable=False),
    Column("text", Text),
    Column("media_id", Text),
    Column("media_url", Text),
    Column("received_at", TS, nullable=False),
)

rate_ids = Table(  # one id, one rate: material or freight. Makes get_rate unambiguous.
    "rate_ids", metadata,
    Column("id", Text, primary_key=True),
    Column("kind", Text, nullable=False),
)

rates = Table(
    "rates", metadata, _seq(),
    Column("id", Text, nullable=False, unique=True),
    Column("material_key", Text, nullable=False, index=True),  # material.lower(), Python's lower like InMemoryStore
    Column("party_id", Text, nullable=False, index=True),
    Column("material", Text, nullable=False),
    Column("rate_per_kg_ex_gst", DEC, nullable=False),
    Column("gst_pct", DEC),
    Column("gst_claimable", Boolean, nullable=False),
    Column("basis", Text, nullable=False),
    Column("freight_per_kg", DEC),
    Column("loading_per_kg", DEC, nullable=False),
    Column("terms_days", INT),
    Column("quoted_on", Date, nullable=False),
    Column("valid_until", Date, nullable=False),
    Column("validity_assumed", Boolean, nullable=False),
    Column("is_firm", Boolean, nullable=False),
    Column("is_volatile", Boolean, nullable=False),
    *_decision_flags("rates"),
    Column("raw_input_id", Text),
)

freight_rates = Table(
    "freight_rates", metadata, _seq(),
    Column("id", Text, nullable=False, unique=True),
    Column("party_id", Text, nullable=False, index=True),
    Column("route_from", Text, nullable=False),
    Column("route_to", Text, nullable=False),
    Column("trip_rate", DEC, nullable=False),
    Column("loading", DEC, nullable=False),
    Column("unloading", DEC, nullable=False),
    Column("waiting", DEC, nullable=False),
    Column("capacity_kg", DEC, nullable=False),
    Column("is_verbal", Boolean, nullable=False),
    Column("quoted_on", Date, nullable=False),
    Column("valid_until", Date, nullable=False),
    *_decision_flags("freight_rates"),
    Column("raw_input_id", Text),
)

recipes = Table(
    "recipes", metadata,
    Column("product", Text, primary_key=True),
    Column("material", Text, nullable=False),
    Column("kg_per_piece", DEC, nullable=False),
    Column("conversion_cost_per_piece", DEC, nullable=False),
    Column("confidence", Text, nullable=False),
)

# Settings added after T3.1 live in `meta` (key "settings.<field>"), not as settings columns, so databases created
# before them (Supabase included) open unchanged; a missing key = the model's default.
META_SETTINGS = ("price_move_threshold_pct",)
SETTINGS_FIELDS = [f for f in Settings.model_fields  # identity fields: config, never stored
                   if f not in ("owner_phone", "workshop_city") and f not in META_SETTINGS]
settings_t = Table(
    "settings", metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),  # one row, id = 1
    *[Column(f, DEC, nullable=False) for f in SETTINGS_FIELDS],
)

enquiries = Table(
    "enquiries", metadata, _seq(),
    Column("id", Text, nullable=False, unique=True),
    Column("buyer_id", Text, index=True),
    Column("product", Text, nullable=False),
    Column("qty", INT, nullable=False),
    Column("spec", Text),
    Column("deadline", Date),
    Column("place", Text),
    Column("freight_payer", Text, nullable=False),
    Column("outbound_freight_per_piece", DEC),
    Column("buyer_price", DEC),
    Column("created_at", TS, nullable=False),
)

enquiry_results = Table(  # no foreign key: InMemoryStore accepts a result for any enquiry id
    "enquiry_results", metadata, _seq(),
    Column("enquiry_id", Text, nullable=False, unique=True),
    Column("expected_cost", DEC, nullable=False),
    Column("worst_cost", DEC, nullable=False),
    Column("breakdown", JSON, nullable=False),
    Column("best_supplier_id", Text),
    Column("best_transporter_id", Text),
    Column("price_points", JSON, nullable=False),
    Column("walk_away", DEC, nullable=False),
    Column("light_at_buyer_price", Text),
    Column("reasons", JSON, nullable=False),
    Column("options", JSON, nullable=False),
    Column("stale_rate_ids", JSON, nullable=False),
    Column("warnings", JSON, nullable=False),
)

agent_runs = Table(
    "agent_runs", metadata, _seq(),
    Column("id", Text, nullable=False, unique=True),
    Column("event_id", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("steps", INT, nullable=False),
    Column("input_tokens", INT, nullable=False),
    Column("output_tokens", INT, nullable=False),
    Column("started_at", TS, nullable=False, index=True),
    Column("ended_at", TS),
    Column("final_text", Text),
)

agent_steps = Table(
    "agent_steps", metadata, _seq(),
    Column("run_id", Text, nullable=False, index=True),
    Column("idx", INT, nullable=False),
    Column("type", Text, nullable=False),
    Column("name", Text),
    Column("summary", Text, nullable=False),
    Column("payload", JSON, nullable=False),
    Column("at", TS, nullable=False),
)

approvals = Table(
    "approvals", metadata, _seq(),
    Column("id", Text, nullable=False, unique=True),
    Column("run_id", Text, nullable=False, index=True),
    Column("action", Text, nullable=False),
    Column("args", JSON, nullable=False),
    Column("preview_text", Text, nullable=False),
    Column("to_party_id", Text),
    Column("status", Text, nullable=False, index=True),
    Column("created_at", TS, nullable=False),
    Column("decided_at", TS),
    Column("decided_by", Text),
    Column("owner_note", Text),
)

approval_deliveries = Table(  # T3.4. A new table (create_all adds it); approvals rows are never altered by it
    "approval_deliveries", metadata,
    Column("approval_id", Text, primary_key=True),  # one record per approval: the PK makes the send claim atomic
    Column("delivery_status", Text, nullable=False),
    Column("delivery_message_id", Text),
    Column("delivery_error", Text),
    Column("delivery_updated_at", TS, nullable=False),
)

# Batch 5.7: HOSTED-ONLY workspace tables (workspace schema version 2). They live in their own MetaData so a legacy
# single-database SqlStore (local mode) never creates, inspects or depends on them: its create_all, check_schema and
# table set are exactly as before. Workspace provisioning, verification and the v1 -> v2 migration use
# WORKSPACE_TABLES (both sets). Existing party, approval and run rows are never altered by them.
hosted_metadata = MetaData()
MANUAL_STATES = ("awaiting_manual_send", "owner_confirmed_sent", "invalidated")
hosted_contact_permissions = Table(
    "hosted_contact_permissions", hosted_metadata,
    Column("party_id", Text, primary_key=True),
    Column("phone", Text, nullable=False),  # the canonical WhatsApp id the owner attested (or "" when withdrawn)
    Column("contact_revision", String(64), nullable=False),  # the contact revision the attestation was made for
    Column("attested_by", Text, nullable=False),
    Column("attested_at", TS, nullable=False),
    Column("active", Boolean, nullable=False),
    Column("generation", INT, nullable=False),  # +1 on every attestation or withdrawal
    CheckConstraint("generation >= 1", name="ck_hosted_permissions_generation"),
    CheckConstraint("active = false OR length(phone) > 0", name="ck_hosted_permissions_phone"),
)
hosted_approval_bindings = Table(
    "hosted_approval_bindings", hosted_metadata,
    Column("approval_id", Text, primary_key=True),  # ONE authorization per approval, ever (no duplicate)
    Column("review_revision", String(64), nullable=False),
    Column("action", Text, nullable=False),
    Column("party_id", Text, nullable=False),
    Column("phone", Text, nullable=False),
    Column("contact_revision", String(64), nullable=False),
    Column("permission_generation", INT, nullable=False),
    Column("preview_text", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("decided_by", Text, nullable=False),
    Column("decided_at", TS, nullable=False),
    Column("opened_at", TS),
    Column("confirmed_at", TS),
    CheckConstraint("status IN ('awaiting_manual_send', 'owner_confirmed_sent', 'invalidated')",
                    name="ck_hosted_bindings_status"),
    CheckConstraint("(status = 'owner_confirmed_sent') = (confirmed_at IS NOT NULL)",
                    name="ck_hosted_bindings_confirmed"),
    CheckConstraint("confirmed_at IS NULL OR opened_at IS NOT NULL", name="ck_hosted_bindings_opened"),
)
hosted_audit = Table(  # append-only by the application (never updated or deleted by any code path)
    "hosted_audit", hosted_metadata,
    Column("seq", SEQ_TYPE, primary_key=True, autoincrement=True),
    Column("at", TS, nullable=False),
    Column("actor", Text, nullable=False),  # the user id that performed it (never a name or phone)
    Column("event", Text, nullable=False),
    Column("subject", Text, nullable=False),  # approval or party id
    Column("detail", JSON, nullable=False),  # non-secret facts: revisions, generations, masked phone suffix
)
HOSTED_TABLES = tuple(hosted_metadata.tables)


def workspace_tables() -> dict:
    """Every table of a HOSTED workspace schema (legacy store tables + hosted-only tables)."""
    return {**metadata.tables, **hosted_metadata.tables}

memory_notes = Table(
    "memory_notes", metadata, _seq(),
    Column("id", Text, nullable=False, index=True),  # not unique: InMemoryStore appends notes as given
    Column("party_id", Text, nullable=False, index=True),
    Column("text", Text, nullable=False),
    Column("source_run_id", Text),
    Column("created_at", TS, nullable=False),
)

owner_outbox = Table(
    "owner_outbox", metadata, _seq(),
    Column("text", Text, nullable=False),
    Column("run_id", Text),  # the protocol passes a str; the column does not refuse what InMemoryStore accepts
    Column("created_at", TS, nullable=False),
)

price_history = Table(  # T3.5. A new table: create_all adds it to an existing database, nothing else changes
    "price_history", metadata, _seq(),
    Column("material", Text, nullable=False),
    Column("month", Text, nullable=False),  # "YYYY-MM", as written in the source
    Column("avg_rate_per_kg", DEC, nullable=False),
    Column("source", Text, nullable=False),
    UniqueConstraint("material", "month", "source", name="uq_price_history_row"),
)

id_counter = Table(
    "id_counter", metadata,
    Column("name", Text, primary_key=True),
    Column("value", BigInteger, nullable=False),
)

meta = Table(
    "meta", metadata,
    Column("key", Text, primary_key=True),
    Column("value", Text, nullable=False),
)


# ---------------------------------------------------------------- model <-> row
def _json_checked(value: Any) -> Any:
    """Refuse what JSON cannot hold exactly (Decimal, datetime, NaN, ...) instead of converting it."""
    json.dumps(value, allow_nan=False)
    return value


def _values(model: BaseModel, *, exclude: tuple[str, ...] = ()) -> dict[str, Any]:
    out = {}
    for name in type(model).model_fields:
        if name in exclude:
            continue
        v = getattr(model, name)
        out[name] = v.value if isinstance(v, Enum) else v
    return out


def _model(cls, row, **extra):
    m = row._mapping
    return cls.model_validate({**{k: m[k] for k in cls.model_fields if k in m}, **extra})


def _rate_values(rate: Rate | FreightRate, rid: str) -> dict[str, Any]:
    v = _values(rate)
    v["id"] = rid
    if isinstance(rate, Rate):
        v["material_key"] = rate.material.lower()
    return v


def _result_values(r: EnquiryResult) -> dict[str, Any]:
    v = _values(r)
    v["breakdown"] = [x.model_dump(mode="json") for x in r.breakdown]  # read back through the model: exact
    v["price_points"] = [x.model_dump(mode="json") for x in r.price_points]
    for f in ("reasons", "options", "stale_rate_ids", "warnings"):
        v[f] = _json_checked(list(v[f]))
    return v


def _approval_from_row(row) -> ApprovalRequest:
    return _model(ApprovalRequest, row)


def _approval_select():
    """Approvals with their delivery record (outer join: no record = None fields)."""
    d = approval_deliveries
    return (select(approvals, d.c.delivery_status, d.c.delivery_message_id, d.c.delivery_error,
                   d.c.delivery_updated_at)
            .select_from(approvals.outerjoin(d, d.c.approval_id == approvals.c.id)))


def decide_statement(table: Table, rate_id: str, confirm: bool):
    """The only way an owner decision is written: changes the rate only while it is still awaiting."""
    flag = "confirmed_by_owner" if confirm else "rejected_by_owner"
    return (update(table)
            .where(table.c.id == rate_id, not_(table.c.confirmed_by_owner), not_(table.c.rejected_by_owner))
            .values({flag: True}))


def _eq(col, value):
    return col.is_(None) if value is None else col == value


# ---------------------------------------------------------------- engine
def normalise_url(url: str | URL) -> URL:
    """postgres:// and postgresql:// use the psycopg 3 driver (requirements.txt). Other URLs are unchanged."""
    u = make_url(url)
    if u.drivername in ("postgres", "postgresql"):
        u = u.set(drivername="postgresql+psycopg")
    return u


def _make_engine(url: str | URL):
    u = normalise_url(url)
    backend = u.get_backend_name()
    if backend == "sqlite":
        kw: dict[str, Any] = {"connect_args": {"check_same_thread": False, "timeout": 15}}
        in_memory = u.database in (None, "", ":memory:")
        if in_memory:
            kw["poolclass"] = StaticPool  # one shared connection, or every connection gets its own empty database
        engine = create_engine(u, **kw)

        @event.listens_for(engine, "connect")
        def _on_connect(dbapi_conn, _record):
            dbapi_conn.isolation_level = None  # the driver stops issuing its own BEGIN; _on_begin does it
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA busy_timeout = 15000")
            if not in_memory:
                cur.execute("PRAGMA journal_mode = WAL")  # readers do not wait for the writer
            cur.close()

        @event.listens_for(engine, "begin")
        def _on_begin(conn):
            conn.exec_driver_sql("BEGIN IMMEDIATE" if conn.get_execution_options().get("store_write") else "BEGIN")
        return engine
    if backend == "postgresql":
        # prepare_threshold=None: psycopg never creates server-side prepared statements, which a transaction pooler
        # (Supabase, port 6543) cannot keep across connections. Harmless on a direct connection.
        return create_engine(u, pool_pre_ping=True, connect_args={"prepare_threshold": None})
    raise ValueError(f"SqlStore supports sqlite and postgresql, not {backend!r}")


class SchemaMismatchError(RuntimeError):
    """The database has tables from an older (or different) SqlStore layout. Nothing was changed."""


# ---------------------------------------------------------------- workspace identity (Batch 5.3a)
# One PostgreSQL schema per workspace, selected per connection with schema_translate_map (never search_path).
# These types live here, not in api.workspace_storage, so the dependency is one-way: workspace_storage -> store_sql.
WORKSPACE_SCHEMA_PATTERN = re.compile(r"ws_[0-9a-f]{16}")
SQLALCHEMY_NONE_ALIAS = "_none"  # SQLAlchemy 2.x writes this key into the map it renders with (compiler.py)
ENGINE_ROLE_OPTION = "udyog_engine_role"  # engine-level execution option set by the api.workspace_storage factories
RUNTIME_ENGINE, ADMIN_ENGINE = "runtime", "admin"
# Batch 5.5: the HOSTED workspace schema version (the layout of `metadata` above, as provisioned by
# api.workspace_lifecycle). The authoritative version is the control-plane directory row; this key in the workspace's
# own `meta` table is a cross-check written in the same transaction. Legacy single-database stores never write it.
WORKSPACE_SCHEMA_VERSION = 2
SCHEMA_VERSION_META_KEY = "udyog.workspace_schema_version"


class InvalidWorkspaceSchema(ValueError):
    """Not a syntactically valid workspace schema name. The value is never echoed."""


class UnsafeTranslateMap(RuntimeError):
    """A connection's schema_translate_map is missing or is not exactly one workspace mapping. Values never echoed."""


class WrongEngineRole(RuntimeError):
    """An engine was used for a responsibility it was not created for (runtime vs administrative)."""


@dataclass(frozen=True)
class WorkspaceSchema:
    """An immutable, syntactically validated workspace schema name (ws_ + 16 lowercase hex digits).

    Syntax is NOT authority: a valid-looking name proves nothing about who may use it. Names come only from
    WorkspaceSchema.generate() (server-side, secrets module) when a workspace is provisioned, and afterwards only from a
    trusted server-side record of that provisioning, never from a client."""

    name: str

    def __post_init__(self):
        if not isinstance(self.name, str) or not WORKSPACE_SCHEMA_PATTERN.fullmatch(self.name):
            raise InvalidWorkspaceSchema("refused workspace schema name: it does not match the server-generated form")

    @classmethod
    def generate(cls) -> "WorkspaceSchema":
        return cls("ws_" + secrets.token_hex(8))

    def translate_map(self) -> dict:
        """A NEW {None: name} on every call. SQLAlchemy writes its "_none" alias into the dict it renders with, so a
        map is never shared between connections, stores or threads."""
        return {None: self.name}


def mapped_workspace(mapping: object) -> WorkspaceSchema:
    """The workspace a schema_translate_map selects. Accepts ONLY {None: ws} or {None: ws, "_none": ws}; anything else
    (no map, other keys that could redirect another schema, a non-workspace target, a conflicting alias) raises."""
    if not isinstance(mapping, dict) or None not in mapping:
        raise UnsafeTranslateMap("no workspace translate map")
    if set(mapping) - {None, SQLALCHEMY_NONE_ALIAS}:
        raise UnsafeTranslateMap("the translate map has unexpected schema mappings")
    try:
        schema = WorkspaceSchema(mapping[None])
    except InvalidWorkspaceSchema:
        raise UnsafeTranslateMap("the translate map does not target a workspace schema") from None
    if SQLALCHEMY_NONE_ALIAS in mapping and mapping[SQLALCHEMY_NONE_ALIAS] != schema.name:
        raise UnsafeTranslateMap("the translate map's internal alias conflicts with its workspace")
    return schema


def engine_role(engine) -> Optional[str]:
    try:
        return engine.get_execution_options().get(ENGINE_ROLE_OPTION)
    except AttributeError:
        return None


def require_engine_role(engine, role: str) -> None:
    """Refuse an engine not created by the api.workspace_storage factory for `role` (checked, not just named)."""
    if engine_role(engine) != role:
        raise WrongEngineRole(f"this operation needs the {role} engine")


def check_schema(engine, schema: Optional[str] = None) -> None:
    """Refuse a database whose existing store tables do not match this version: a missing column, or a rates /
    freight_rates table without its one-decision CHECK. Tables that do not exist yet are fine (create_all adds
    them). Never alters, drops or recreates anything; there is no migration framework (prototype).

    schema=None (every existing caller): the connection's default schema, exactly as before. schema=<workspace name>:
    every Inspector call names that schema explicitly (the Inspector ignores schema_translate_map)."""
    if schema is not None:
        schema = WorkspaceSchema(schema).name
    insp = inspect(engine)
    existing = set(insp.get_table_names(schema=schema))
    problems = []
    # Legacy (schema=None): exactly the legacy tables, as before. A workspace schema: also the 5.7 hosted tables.
    tables = metadata.tables if schema is None else workspace_tables()
    for name, table in tables.items():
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
        if schema is not None:
            raise SchemaMismatchError(f"workspace schema {schema} does not match this SqlStore ("
                                      + "; ".join(problems) + "). Nothing was changed.")
        raise SchemaMismatchError(
            "database schema does not match this SqlStore (" + "; ".join(problems) + "). Nothing was changed. "
            "Point DATABASE_URL at a new database, or move the old one aside deliberately; it is never reset here.")


# ---------------------------------------------------------------- the store
class SqlStore:
    """AgentStore on SQLite or PostgreSQL. owner_phone comes from configuration and is never written to the
    database (settings() fills it in), so the owner's number cannot be changed through stored data."""

    # Batch 5.3a: legacy stores own their engine and have no workspace; for_workspace() stores borrow a shared engine.
    workspace: Optional[WorkspaceSchema] = None
    schema: Optional[str] = None  # the workspace schema name (str), or None for a legacy single-database store
    _owns_engine = True

    def __init__(self, url: str, owner_phone: str = "", workshop_city: str | None = None):
        self.url = url
        self._owner_phone = owner_phone
        self._workshop_city = workshop_city
        self.engine = _make_engine(url)  # an unknown driver or bad URL fails here, loudly; no fallback to memory
        dialect = self.engine.dialect.name
        self._insert = pg.insert if dialect == "postgresql" else sqlite_d.insert
        try:
            check_schema(self.engine)  # an older layout is reported, never changed
            metadata.create_all(self.engine)  # adds only tables that do not exist yet
            with self._write() as c:
                self._init_counter_in(c)
        except BaseException:
            self.engine.dispose()  # a store that failed to open holds no connection or file
            raise

    @classmethod
    def for_workspace(cls, engine, workspace: WorkspaceSchema, owner_phone: str = "",
                      workshop_city: str | None = None) -> "SqlStore":
        """A store for ONE workspace schema on a SHARED runtime engine (PostgreSQL). Borrows the engine: no connection,
        no DDL, no initialisation, no seeding here (that is api.workspace_storage.provision_workspace_schema, on the
        admin engine), and close() never disposes it. Every connection gets a fresh {None: schema} translate map."""
        if not isinstance(workspace, WorkspaceSchema):
            raise TypeError("for_workspace needs a WorkspaceSchema")
        if getattr(getattr(engine, "dialect", None), "name", None) != "postgresql":
            raise ValueError("workspace stores are PostgreSQL only")
        require_engine_role(engine, RUNTIME_ENGINE)
        store = cls.__new__(cls)
        store.url = None  # never holds a URL
        store.engine = engine
        store._owner_phone = owner_phone
        store._workshop_city = workshop_city
        store._insert = pg.insert
        store._owns_engine = False
        store.workspace, store.schema = workspace, workspace.name
        return store

    @classmethod
    def _detached(cls, workspace: WorkspaceSchema) -> "SqlStore":
        """For the connection-taking helpers only (_init_counter_in, _initialise_in, _seed_in) during provisioning:
        no engine at all, so it cannot open, commit or close anything by itself."""
        store = cls.__new__(cls)
        store.url, store.engine, store._owner_phone, store._insert = None, None, "", pg.insert
        store._workshop_city = None
        store._owns_engine = False
        store.workspace, store.schema = workspace, workspace.name
        return store

    def close(self) -> None:
        if self._owns_engine:  # a workspace store never disposes the shared engine it borrowed
            self.engine.dispose()

    # -------------------------------------------------- transactions
    def _map_connection(self, c: Connection) -> None:
        """Workspace stores only: a NEW translate map for this connection, then a semantic check (never dict
        equality: SQLAlchemy adds its "_none" alias once a statement has been rendered)."""
        if self.workspace is not None:
            c.execution_options(schema_translate_map=self.workspace.translate_map())
            if mapped_workspace(c.get_execution_options().get("schema_translate_map")) != self.workspace:
                raise UnsafeTranslateMap("the connection is not mapped to this store's workspace")

    @contextmanager
    def _write(self, isolation_level: Optional[str] = None) -> Iterator[Connection]:
        """One short write transaction, committed on normal exit, rolled back on any exception. isolation_level
        (5.7, PostgreSQL only): "REPEATABLE READ" gives the whole transaction ONE snapshot (set before BEGIN; the
        pool resets it when the connection is returned)."""
        with self.engine.connect() as c:
            c.execution_options(store_write=True)
            if isolation_level is not None and c.dialect.name == "postgresql":
                if isolation_level not in ("REPEATABLE READ",):
                    raise ValueError("unsupported isolation level")
                c.execution_options(isolation_level=isolation_level)
            self._map_connection(c)
            with c.begin():
                yield c

    @contextmanager
    def _read(self) -> Iterator[Connection]:
        with self.engine.connect() as c:
            self._map_connection(c)
            with c.begin():
                yield c

    # -------------------------------------------------- caller-owned initialisation (Batch 5.3a)
    # These run on a connection and transaction the CALLER owns: they never commit, roll back, close or replace it.
    def _init_counter_in(self, c: Connection) -> None:
        c.execute(self._insert(id_counter).values(name=COUNTER, value=0)
                  .on_conflict_do_nothing(index_elements=["name"]))

    def _initialise_in(self, c: Connection) -> None:
        """create_all + the counter row, on the caller's (workspace-mapped) connection. create_all adds only missing
        tables; an incompatible existing layout must already have been refused with check_schema. A workspace store
        (provisioning) also creates the hosted-only tables; a legacy store never does."""
        metadata.create_all(c)
        if self.workspace is not None:
            hosted_metadata.create_all(c)
        self._init_counter_in(c)

    def _upsert(self, c: Connection, table: Table, values: dict[str, Any], key: str) -> None:
        stmt = self._insert(table).values(**values)
        stmt = stmt.on_conflict_do_update(index_elements=[key],
                                          set_={k: stmt.excluded[k] for k in values if k != key})
        c.execute(stmt)

    def _insert_ignore(self, c: Connection, table: Table, values: dict[str, Any], key: str) -> None:
        c.execute(self._insert(table).values(**values).on_conflict_do_nothing(index_elements=[key]))

    # -------------------------------------------------- ids
    @staticmethod
    def _next_id(c: Connection, prefix: str) -> str:
        n = c.execute(update(id_counter).where(id_counter.c.name == COUNTER)
                      .values(value=id_counter.c.value + 1).returning(id_counter.c.value)).scalar_one()
        return f"{prefix}_{n}"

    @staticmethod
    def _note_id(c: Connection, any_id: Optional[str]) -> None:
        """A stored id ending in _N moves the counter to at least N, so new_id never hands it out again."""
        m = _ID_NUMBER.search(any_id or "")
        if m:
            n = int(m.group(1))
            c.execute(update(id_counter).where(id_counter.c.name == COUNTER, id_counter.c.value < n)
                      .values(value=n))

    def new_id(self, prefix: str) -> str:
        with self._write() as c:
            return self._next_id(c, prefix)

    # -------------------------------------------------- parties and inputs
    def get_party(self, party_id):
        with self._read() as c:
            row = c.execute(select(parties).where(parties.c.id == party_id)).first()
        return _model(Party, row) if row else None

    def get_party_by_phone(self, phone):
        with self._read() as c:
            row = c.execute(select(parties).where(_eq(parties.c.phone, phone)).order_by(parties.c.seq)
                            .limit(1)).first()
        return _model(Party, row) if row else None

    def list_parties(self):
        return [_model(Party, r) for r in self._rows(parties)]

    def get_raw_input(self, raw_id):
        with self._read() as c:
            row = c.execute(select(raw_inputs).where(raw_inputs.c.id == raw_id)).first()
        return _model(RawInput, row) if row else None

    def recent_messages(self, party_id, limit=10):
        with self._read() as c:
            rows = c.execute(select(raw_inputs).where(_eq(raw_inputs.c.party_id, party_id))
                             .order_by(raw_inputs.c.seq)).all()
        return [_model(RawInput, r) for r in rows][-limit:]  # same slice as InMemoryStore, limit=0 included

    def save_raw_input(self, raw: RawInput) -> None:
        """Insert, or replace the input with the same id in place (it keeps its position in recent_messages)."""
        with self._write() as c:
            self._upsert(c, raw_inputs, _values(raw), "id")
            self._note_id(c, raw.id)

    # -------------------------------------------------- rate book
    def _insert_rate(self, c: Connection, rate: Rate | FreightRate) -> str:
        check_rate_decision(rate)  # before anything is written or an id is taken; the CHECK backs it up
        freight = isinstance(rate, FreightRate)
        rid = rate.id or self._next_id(c, "rate")
        values = _rate_values(rate, rid)
        try:  # a duplicate aborts the whole transaction: nothing of this rate is kept
            c.execute(rate_ids.insert().values(id=rid, kind="freight" if freight else "material"))
        except IntegrityError as e:
            raise ValueError(f"rate id {rid!r} is already used by another rate") from e
        c.execute((freight_rates if freight else rates).insert().values(**values))
        self._note_id(c, rid)
        return rid

    def add_rate(self, rate):
        with self._write() as c:
            rid = self._insert_rate(c, rate)
        rate.id = rid  # like InMemoryStore; set only after the commit, so a failed add leaves the object as it was
        return rid

    def _rows(self, table: Table, *where) -> list:
        with self._read() as c:
            return c.execute(select(table).where(*where).order_by(table.c.seq)).all()

    def rates_for(self, material, include_unconfirmed=False, include_rejected=False):
        found = [_model(Rate, r) for r in self._rows(rates, rates.c.material_key == material.lower())]
        return [r for r in found if InMemoryStore._listed(r, include_unconfirmed, include_rejected)]

    def freight_rates(self, include_unconfirmed=False, include_rejected=False):
        found = [_model(FreightRate, r) for r in self._rows(freight_rates)]
        return [f for f in found if InMemoryStore._listed(f, include_unconfirmed, include_rejected)]

    def get_rate(self, rate_id):
        with self._read() as c:
            for table, cls in ((rates, Rate), (freight_rates, FreightRate)):
                row = c.execute(select(table).where(table.c.id == rate_id)).first()
                if row:
                    return _model(cls, row)
        return None

    def decide_rate(self, rate_id, confirm) -> RateDecision:
        with self._write() as c:
            for table in (rates, freight_rates):
                if c.execute(decide_statement(table, rate_id, confirm)).rowcount == 1:
                    return "confirmed" if confirm else "rejected"  # committed as the block exits
            for table in (rates, freight_rates):
                row = c.execute(select(table.c.confirmed_by_owner, table.c.rejected_by_owner)
                                .where(table.c.id == rate_id)).first()
                if row is None:
                    continue
                if row.confirmed_by_owner:
                    return "already_confirmed" if confirm else "conflict"
                if row.rejected_by_owner:
                    return "conflict" if confirm else "already_rejected"
                raise RuntimeError(f"rate {rate_id} is awaiting but the guarded update did not apply")
        return "not_found"

    def set_gst_claimable(self, rate_id, claimable):
        with self._write() as c:
            row = c.execute(select(rates.c.gst_claimable).where(rates.c.id == rate_id)).first()
            if row is None:
                return None
            previous = bool(row.gst_claimable)
            c.execute(update(rates).where(rates.c.id == rate_id)
                      .values(gst_claimable=bool(claimable)))
            return previous

    def recipe_for(self, product):
        with self._read() as c:
            row = c.execute(select(recipes).where(recipes.c.product == product)).first()
        return _model(Recipe, row) if row else None

    def list_recipes(self):  # recipes are keyed by product (no seq column): order by product for stability
        with self._read() as c:
            return [_model(Recipe, r) for r in c.execute(select(recipes).order_by(recipes.c.product)).all()]

    def save_recipe(self, recipe):
        with self._write() as c:
            self._upsert(c, recipes, _values(recipe), "product")

    def _settings_in(self, c: Connection, lock: bool = False) -> Settings:
        q = select(settings_t).where(settings_t.c.id == 1)
        row = c.execute(q.with_for_update() if lock else q).first()  # FOR UPDATE: PostgreSQL row lock; SQLite: no-op
        extra = {r.key.removeprefix("settings."): Decimal(r.value) for r in c.execute(
            select(meta).where(meta.c.key.in_([f"settings.{f}" for f in META_SETTINGS]))).all()}
        city_row = c.execute(select(meta.c.value).where(meta.c.key == "settings.workshop_city")).first()
        city = (city_row.value or None) if city_row is not None else self._workshop_city
        if row is None:
            return Settings(owner_phone=self._owner_phone, workshop_city=city, **extra)
        return _model(Settings, row, owner_phone=self._owner_phone, workshop_city=city, **extra)

    def settings(self):
        with self._read() as c:
            return self._settings_in(c)

    def _write_settings(self, c: Connection, settings: Settings) -> None:
        self._upsert(c, settings_t, {"id": 1, **_values(settings, exclude=("owner_phone", "workshop_city", *META_SETTINGS))}, "id")
        for f in META_SETTINGS:
            self._upsert(c, meta, {"key": f"settings.{f}", "value": str(getattr(settings, f))}, "key")
        self._upsert(c, meta, {"key": "settings.workshop_city", "value": settings.workshop_city or ""}, "key")

    def save_settings(self, settings: Settings) -> None:
        """The business settings, row id 1 (+ META_SETTINGS in meta). settings.owner_phone is ignored: the owner
        number is configuration."""
        with self._write() as c:
            self._write_settings(c, settings)

    def save_settings_and_results(self, expected, settings, results) -> bool:
        """One write transaction: compare the stored settings with `expected` (owner_phone not compared), then
        write the settings and every result, or nothing. SQLite: BEGIN IMMEDIATE (one writer at a time);
        PostgreSQL: the settings row is locked FOR UPDATE until commit, so two of these run one after the other."""
        values = [_result_values(r) for r in results]  # a bad result fails before anything is written
        blank = {"owner_phone": ""}
        with self._write() as c:
            if self._settings_in(c, lock=True).model_copy(update=blank) != expected.model_copy(update=blank):
                return False
            for v in values:
                self._upsert(c, enquiry_results, v, "enquiry_id")
            self._write_settings(c, settings)
        return True

    def materials(self):
        with self._read() as c:
            rows = c.execute(select(rates.c.material_key, rates.c.material).order_by(rates.c.seq)).all()
        first: dict[str, str] = {}
        for key, name in rows:
            first.setdefault(key, name)
        return [first[k] for k in sorted(first)]

    def price_history(self):
        with self._read() as c:
            rows = c.execute(select(price_history).order_by(price_history.c.month, price_history.c.seq)).all()
        return [{"material": r.material, "month": r.month, "avg_rate_per_kg": Decimal(r.avg_rate_per_kg),
                 "source": r.source} for r in rows]

    # -------------------------------------------------- enquiries
    def add_enquiry(self, e):
        with self._write() as c:
            self._upsert(c, enquiries, _values(e), "id")
            self._note_id(c, e.id)
        return e.id

    def get_enquiry(self, eid):
        with self._read() as c:
            row = c.execute(select(enquiries).where(enquiries.c.id == eid)).first()
        return _model(Enquiry, row) if row else None

    def list_enquiries(self):  # created_at sort keys normalized via _aware_utc (see below)
        found = [_model(Enquiry, r) for r in reversed(self._rows(enquiries))]  # later stored first, then a stable
        # Mixed naive/aware created_at values exist in live data (agent-created rows carry naive local stamps,
        # hosted direct creates carry aware UTC). Normalize the KEY only (naive = UTC, as control_plane.aware);
        # stored records are never rewritten by a read.
        return sorted(found, key=lambda e: _aware_utc(e.created_at), reverse=True)  # same order as InMemoryStore

    def save_result(self, r):
        values = _result_values(r)
        with self._write() as c:
            self._upsert(c, enquiry_results, values, "enquiry_id")

    def get_result(self, eid):
        with self._read() as c:
            row = c.execute(select(enquiry_results).where(enquiry_results.c.enquiry_id == eid)).first()
        return _model(EnquiryResult, row) if row else None

    # -------------------------------------------------- memory
    def notes_for(self, party_id):
        return [_model(MemoryNote, r) for r in self._rows(memory_notes, _eq(memory_notes.c.party_id, party_id))]

    def add_note(self, note):
        with self._write() as c:
            c.execute(memory_notes.insert().values(**_values(note)))
            self._note_id(c, note.id)

    # -------------------------------------------------- agent trace + approvals
    def save_run(self, run):
        with self._write() as c:
            self._upsert(c, agent_runs, _values(run), "id")
            self._note_id(c, run.id)

    def list_runs(self):
        runs = [_model(AgentRun, r) for r in self._rows(agent_runs)]  # saved order, then a stable sort:
        return sorted(runs, key=lambda r: _aware_utc(r.started_at), reverse=True)  # same order as InMemoryStore, exactly

    def add_step(self, step):
        values = _values(step)
        values["payload"] = _json_checked(values["payload"])
        with self._write() as c:
            c.execute(agent_steps.insert().values(**values))

    def steps_for(self, run_id):
        return [_model(AgentStep, r) for r in self._rows(agent_steps, _eq(agent_steps.c.run_id, run_id))]

    def add_approval(self, a):
        """Insert-only. The UNIQUE id constraint decides atomically: a second insert with the same id (pending or
        decided, from this or any other store instance) fails, its transaction rolls back, and the stored approval,
        decision fields included, is unchanged. A revised message needs a new approval id."""
        values = _values(a, exclude=DELIVERY_FIELDS)  # delivery: only record_delivery writes it
        values["args"] = _json_checked(values["args"])
        try:
            with self._write() as c:
                c.execute(approvals.insert().values(**values))
                self._note_id(c, a.id)
        except IntegrityError as e:
            raise ValueError(f"approval {a.id} already exists; a revised message needs a new approval id") from e
        return a.id

    def get_approval(self, approval_id):
        with self._read() as c:
            row = c.execute(_approval_select().where(approvals.c.id == approval_id)).first()
        return _approval_from_row(row) if row else None

    def list_approvals(self, status=None):
        q = _approval_select().order_by(approvals.c.seq)
        if status is not None:
            q = q.where(approvals.c.status == status_value(status))
        with self._read() as c:
            return [_approval_from_row(r) for r in c.execute(q).all()]

    def record_delivery(self, approval_id, status, message_id=None, error=None) -> bool:
        """One write transaction: read the approval's decision and delivery record, apply the one-way rule
        (agent.store.delivery_move_allowed), write. The first record is an INSERT on the approval_id primary key
        (a concurrent second claim conflicts and changes nothing); later ones are UPDATEs guarded on the status read
        in this transaction (compare-and-set: a concurrent change makes it update nothing)."""
        status = DeliveryStatus(status)
        d = approval_deliveries
        with self._write() as c:
            row = c.execute(select(approvals.c.status).where(approvals.c.id == approval_id)).first()
            current = c.execute(select(d.c.delivery_status).where(d.c.approval_id == approval_id)).scalar()
            if row is None or not delivery_move_allowed(row.status, current, status):
                return False
            values = {"delivery_status": status.value, "delivery_message_id": message_id,
                      "delivery_error": error, "delivery_updated_at": datetime.now()}
            if current is None:
                # RETURNING, not rowcount: SQLAlchemy closes an INSERT's cursor before reading rowcount and psycopg
                # then reports -1, so the claim was always "lost" on PostgreSQL (found live). A returned row = this
                # call inserted it; a conflict returns no row.
                inserted = c.execute(self._insert(d).values(approval_id=approval_id, **values)
                                     .on_conflict_do_nothing(index_elements=["approval_id"])
                                     .returning(d.c.approval_id)).first()
                done = 1 if inserted is not None else 0
            else:
                done = c.execute(update(d).where(d.c.approval_id == approval_id,
                                                 d.c.delivery_status == current)
                                 .values(**values)).rowcount
            return done == 1

    def decide_approval(self, approval_id, status, by, note=None):
        """One guarded UPDATE: only a pending approval moves, with all four decision fields at once. The winner
        reads the decided row back in the same transaction, which commits before this returns."""
        target = decision_target(status)
        with self._write() as c:
            moved = c.execute(update(approvals)
                              .where(approvals.c.id == approval_id,
                                     approvals.c.status == ApprovalStatus.pending.value)
                              .values(status=target.value, decided_at=datetime.now(), decided_by=by,
                                      owner_note=note)).rowcount
            if moved != 1:
                return None  # missing, or already decided by someone else
            return _approval_from_row(c.execute(_approval_select().where(approvals.c.id == approval_id)).one())

    def outbox_owner(self, text, run_id):
        with self._write() as c:
            c.execute(owner_outbox.insert().values(text=text, run_id=run_id, created_at=datetime.now()))

    def owner_messages(self, limit=50):
        if limit <= 0:
            return []
        with self._read() as c:
            latest = c.execute(select(owner_outbox.c.text).order_by(owner_outbox.c.seq.desc()).limit(limit)).all()
        return [r.text for r in reversed(latest)]

    # -------------------------------------------------- seed
    def seed(self, path: str | Path = SEED) -> None:
        """Load the demo seed once. One transaction: all of it or none of it. Rows that already exist (same id,
        product or settings row) are kept as they are, decisions included. A marker row makes a second call,
        from this or any other store on the same database, a no-op. The counter row is locked first, so two
        stores seeding at once queue (SQLite: BEGIN IMMEDIATE; PostgreSQL: SELECT ... FOR UPDATE).
        price_history (T3.5) has its own marker, so a database seeded before it existed (Supabase included) gets the
        seed's history once on its next start, without anything else being re-seeded. Not loaded: deliveries."""
        loaded = self._load_seed(path)  # parsed and validated before the transaction opens, as before
        with self._write() as c:
            self._apply_seed(c, loaded)

    def _seed_in(self, c: Connection, path: str | Path = SEED) -> None:
        """seed() on the caller's connection and transaction: never commits, rolls back, closes or replaces it."""
        self._apply_seed(c, self._load_seed(path))

    @staticmethod
    def _load_seed(path: str | Path) -> dict:
        path = Path(path)
        data = json.loads(path.read_text(encoding="utf-8"))
        clean = lambda row: {k: v for k, v in row.items() if not k.startswith("_")}  # noqa: E731
        return {
            "parties": [Party(**clean(p)) for p in data["parties"]],
            "recipes": [Recipe(**r) for r in data["recipes"]],
            "settings": Settings(**data["settings"]),
            "rates": [Rate(**clean(r)) for r in data["rates"]],
            "freight": [FreightRate(**clean(f)) for f in data["freight_rates"]],
            "history": seed_price_history(data.get("price_history", []), f"seed:{path.name}"),
            "marker": f"seed:{path.name}", "history_marker": f"seed_price_history:{path.name}",
        }

    def _apply_seed(self, c: Connection, s: dict) -> None:
        c.execute(select(id_counter.c.value).where(id_counter.c.name == COUNTER).with_for_update()).scalar_one()
        done = lambda key: c.execute(select(meta.c.key).where(meta.c.key == key)).first() is not None  # noqa: E731
        if not done(s["marker"]):
            for p in s["parties"]:
                self._insert_ignore(c, parties, _values(p), "id")
            for r in s["recipes"]:
                self._insert_ignore(c, recipes, _values(r), "product")
            self._insert_ignore(c, settings_t, {"id": 1, **_values(
                s["settings"], exclude=("owner_phone", "workshop_city", *META_SETTINGS))}, "id")
            self._seed_rates(c, s["rates"])
            self._seed_freight(c, s["freight"])
            c.execute(meta.insert().values(key=s["marker"], value=datetime.now().isoformat()))
        if not done(s["history_marker"]):
            for h in s["history"]:  # a row already there (same material, month, source) is kept as it is
                c.execute(self._insert(price_history).values(**h).on_conflict_do_nothing(
                    index_elements=["material", "month", "source"]))
            c.execute(meta.insert().values(key=s["history_marker"], value=datetime.now().isoformat()))

    def _seed_rates(self, c: Connection, items: list[Rate]) -> None:
        for r in items:
            self._insert_rate(c, r)

    def _seed_freight(self, c: Connection, items: list[FreightRate]) -> None:
        for f in items:
            self._insert_rate(c, f)

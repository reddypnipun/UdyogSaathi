"""Request-scoped workspace storage and the hosted security boundary (Batch 5.3b). OWNER: Tarang.

Two execution modes, chosen by STORAGE_MODE (process configuration, read where it is needed; never per request input):

  local   (default; unset or "local")  today's behaviour exactly: one process-wide store (api.deps.get_store()).
  hosted  ("hosted")                   one workspace per request: authenticated membership -> trusted directory record
                                       -> production SqlStore.for_workspace on the shared runtime engine.
  anything else                        InvalidExecutionMode: never a silent fallback to local.

HOSTED IS NOT AVAILABLE. Ordinary startup (api.main.lifespan) refuses STORAGE_MODE=hosted, and the only other way in,
activate_hosted(), is closed by HOSTED_ACTIVATION_ENABLED = False: a code constant (not configuration) that stays
closed until every entry of HOSTED_ACTIVATION_REQUIREMENTS is met (5.12). Controlled tests open it explicitly, on
their own isolated runtime. Neither a resolver object nor anything a client sends can open it.

Request flow in hosted mode (WorkspaceContextMiddleware, pure ASGI, so the context is visible to sync and async routes,
run_in_threadpool, BackgroundTasks and explicitly copied contexts):
  1. no active HostedRuntime on this app (startup not done, failed, or shut down) -> 503, nothing runs;
  2. the route must be in ROUTE_POLICY (deny by default): public (/health, /auth/login), authenticated (the other
     /auth routes: a PrincipalScope, no workspace) or workspace + capability (the read-only routes that depend only
     on the workspace store, READ). Anything else -> 403 before the route runs;
  3. MembershipResolver.resolve(request) -> a WorkspaceRef carrying the authenticated Principal (5.4: api.auth.
     SessionAuth: session cookie -> active account -> the session's server-side selected workspace, which must equal
     the request's declared intended workspace -> membership row -> role). open_scope requires the principal to be a
     member of exactly that workspace with the route's capability. The client never names a schema;
  4. WorkspaceDirectory.lookup(workspace_id) -> a trusted WorkspaceRecord (schema, owner phone, unit name); unknown,
     inactive or mismatched -> 403; the directory never provisions or seeds;
  5. StoreResolver.store_for(record) -> the store (production: SqlStoreResolver; schema checked on first use,
     incompatible -> refused, never repaired);
  6. a WorkspaceScope is set in a ContextVar for the request and ALWAYS reset (success, error, cancellation), then
     closed, so a task or thread that copied the context loses its authority when the request ends.
Steps 3-5 run in a worker thread (run_in_threadpool). Cancellation (Batch 5.3c.4): AnyIO cancellation waits for that
worker; a NATIVE asyncio cancellation (task.cancel(), asyncio.wait_for / timeout) does not: the request unwinds while
the worker keeps resolving. Two safeguards cover that:
  * _ScopeHandoff gives a scope exactly one owner: the request once it has taken it, otherwise the worker, which closes
    it (a scope produced for a request that has gone is closed and never installed anywhere);
  * HostedRuntime counts every resolution from before it touches a resolver until it has returned or raised, refuses
    new ones once close() has begun, and close() closes the shared engines only after a bounded drain finds none.
Route code that already holds a store is NOT covered by that drain (general request-worker shutdown: Batch 5.8).
api.deps.get_store() in hosted mode returns the scope's store or raises WorkspaceContextMissing: never the local
singleton, never DATABASE_URL.

Defence in depth: refuse_in_hosted(feature) guards the side-effecting entry points that still use process-global state
(agent runs and the LLM, WhatsApp webhook and sends, manual contacts and links, assisted imports), so they refuse even
if reached by a path other than an HTTP route.

Dependencies: api.workspace_context -> api.store_sql (types) only. api.deps, api.main and the routers import this
module; it imports none of them.
"""
from __future__ import annotations

import contextvars
import enum
import logging
import os
import re
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Optional, Protocol, runtime_checkable

from sqlalchemy import inspect as sa_inspect, select
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from api.store_sql import (RUNTIME_ENGINE, SCHEMA_VERSION_META_KEY, WORKSPACE_SCHEMA_VERSION, SchemaMismatchError,
                           SqlStore, WorkspaceSchema, check_schema, meta, metadata, require_engine_role,
                           workspace_tables)

log = logging.getLogger(__name__)

MODE_ENV = "STORAGE_MODE"

# Closed until 5.12 (every HOSTED_ACTIVATION_REQUIREMENTS entry). A code constant on purpose: no environment variable,
# file or request can open it. Tests that need a hosted app patch it for their own isolated runtime.
HOSTED_ACTIVATION_ENABLED = False

# MANDATORY before this gate may be opened for real (recorded here because hosted activation is enforced here). Each
# entry names the batch that owns it. Local PoCs and the 5.3 acceptance runs do NOT complete any of them.
HOSTED_ACTIVATION_REQUIREMENTS = (
    "5.4: persistent account authentication and verified workspace membership authorization (MembershipResolver). "
    "Implemented in 5.4b-e (api.auth, api.control_plane) and accepted LOCALLY: api/tests/test_auth_pg.py passed on a "
    "disposable local PostgreSQL 16 server, directly and through a local PgBouncer in transaction mode. Still "
    "outstanding for activation: the deployment prerequisites below, the managed-database and production-pooler "
    "validation (5.11), and acceptance on the hosted environment (5.12)",
    "5.4 (deployment prerequisite): authentication is accepted for ONE application instance with NTP-synchronised UTC; "
    "several instances need their own review (decisions use the application clock; inter-instance skew is "
    "unverified)",
    "5.4 (deployment prerequisite): the control role has NO effective or reachable TEMP or CREATE privilege on the "
    "database (REVOKE TEMPORARY ON DATABASE ... FROM PUBLIC) and exactly its grants; build_hosted_runtime refuses "
    "otherwise",
    "5.4 (deployment decision): the 10-character password minimum (an explicit project decision) is below the NIST "
    "SP 800-63B-4 single-factor minimum of 15; revisit before any deployment beyond a supervised trial",
    "5.4/5.5: a persistent WorkspaceDirectory (control-plane registry): read-only lookup in 5.4 "
    "(api.control_plane.ControlPlaneDirectory); provisioning inserts and the workspace lifecycle are 5.5",
    "5.4 (deployment prerequisite): Argon2id parameters benchmarked on the hosted instance class, the exact public "
    "origin(s) configured, and the reverse proxy's trusted forwarded-address configuration",
    "5.5: workspace provisioning, lifecycle, onboarding and versioned workspace-schema migrations. Implemented "
    "(api.workspace_lifecycle, control schema version 2) and accepted LOCALLY on the disposable PostgreSQL 16 + "
    "PgBouncer environment (api/tests/test_lifecycle_pg.py); not accepted for any hosted environment",
    "5.5 (deployment prerequisite): self-service registration stays disabled (REGISTRATION_KINDS unset) unless the "
    "admin engine's role passes verify_provisioning_boundary (a NON-superuser owner of the control and workspace "
    "schemas: CONNECT + CREATE on the database only, no TEMP or public-schema CREATE, no role attributes or "
    "memberships, DIRECT connection) and every "
    "registration cap is set explicitly; the caps are an operator decision, not derived from the 5.2 PoC",
    "5.5 (known limitation): a workspace schema altered OUTSIDE the lifecycle operations keeps its cached verification "
    "until the directory generation changes; such damage is caught by the failing statement",
    "5.5 (deferred): trial retention is a REPORT (inactive-trials); automatic suspension, retirement or physical "
    "deletion of trial data does not exist and needs its own reviewed design",
    "5.8/5.10 (mandatory before an incompatible migration): request draining; agent jobs are fenced (5.8) but directory "
    "row locks and generation changes do not drain ordinary requests already running in a workspace",
    "5.7: owner approvals and the MANUAL WhatsApp Click-to-Chat flow (api.hosted_approvals; owner-attested recipient "
    "permission, recipient/message/contact-revision binding, durable hosted_audit; trial workspaces never send "
    "outbound messages and never get an attestation or an authorization; api.approvals.decide refuses in hosted "
    "mode). Implemented and accepted LOCALLY on the disposable PostgreSQL 16 + PgBouncer environment "
    "(api/tests/test_hosted_pg.py); not accepted for any hosted environment. Opening a link is not proof of sending "
    "and the owner's confirmation is not provider-verified; there is no automatic outbound",
    "5.7/5.8 (architectural correction, accepted LOCALLY): on PostgreSQL every consequential hosted write (recipient "
    "permission, approval decision, Click-to-Chat link, manual-sent confirmation, every agent write) runs the "
    "authority check, its row locks and the workspace write in ONE transaction through the udyog_authz SECURITY "
    "DEFINER functions (api.authorization_sql: owned by the NON-superuser control-schema owner, search_path pinned, "
    "EXECUTE for the workspace runtime role only, verified exactly before the first consequential write; the runtime "
    "role still has no privilege on the control schema). Deployment prerequisite: the operator installs them "
    "(auth_admin install-authorization, as the control-schema owner) after every control migration; until they "
    "verify, every consequential write is refused; the verification must pass against the FINAL deployment "
    "database (local acceptance does not cover it). The functions are a consistency fence, not a boundary: a "
    "compromise of the runtime credentials is outside the application authorization guarantee. The older TWO transactions fence (AuthorizationUnconfirmed + restrictive "
    "compensation) remains only for the offline SQLite tests; admission and cancellation are one control transaction",
    "5.7 (known limitation): a Click-to-Chat link already disclosed to the owner cannot be retracted, and nothing "
    "after WhatsApp opens is controlled or observed by the application; a later invalidation stops new links only, "
    "and an owner's report of a send after it is recorded and flagged (after_invalidation)",
    "5.7 (deployment prerequisite): every existing workspace is migrated to workspace schema version 2 "
    "(auth_admin migrate-workspace --runtime-role, offline: suspend first). hosted_audit is append-only BY DATABASE "
    "PRIVILEGE (runtime role: SELECT, INSERT and sequence USAGE only) for schemas provisioned or migrated by this "
    "code; grants changed outside those operations must be re-applied by the same migration path",    "5.8: durable agent execution (api.hosted_execution: agent_jobs with leases, fencing tokens, effects marker, "
    "restart recovery without blind replay; atomic per-workspace and global LLM-call quota with a reserve) and "
    "single-flight cold verification. Execution stays OFF unless AGENT_EXECUTION_ENABLED=1 and every budget is configured explicitly (no "
    "production value is derived here); the budgets are an operator decision",
    "5.8 (deployment prerequisite): control schema version 3 (operator: auth_admin migrate upgrades 2 -> 3, then "
    "grant_control_runtime again for agent_jobs and quota_budgets); one application instance with NTP-synchronised UTC "
    "(leases and quota periods use the application clock)",
    "5.8 (hosted provider boundary): hosted jobs run ONLY reviewed tools. An unreviewed tool is neither offered "
    "nor run. The configured HRC-STEEL market tool shares the hosted benchmark's one-hour cache and daily refresh "
    "cap; voice transcription has a separate daily cap and requires review before a durable agent job. Imported "
    "messages retain sender and spoken/written channel. Meta webhook intake and automatic Cloud API sending remain "
    "UNAVAILABLE in hosted execution; approved business messages use owner Click-to-Chat. Local mode is unchanged",
    "5.7/5.8 (consistency guarantee, NOT full serializability): decisions and links read ONE snapshot "
    "(REPEATABLE READ, not SERIALIZABLE); a business-value "
    "change committed after that snapshot is ordered after the decision or link, and a later link re-derives "
    "everything and invalidates a changed authorization; a concurrent change to a row they lock fails them "
    "(409, review again). Contact edits and other ordinary workspace writes are request-authorized, not fenced: they "
    "only ever narrow outbound eligibility (a contact edit invalidates awaiting authorizations in its transaction)",
    "5.8 (known limitation): a provider call that was in flight when its lease was lost is charged in full and the job "
    "is marked interrupted (never replayed); bounded statement execution covers the fences (lock_timeout and "
    "statement_timeout), not every route; HTTP request deadlines and driver/network interruption remain 5.10/5.11",
    "5.8: request-worker shutdown safety beyond workspace resolution and agent workers: HostedRuntime.close() stops "
    "and joins agent workers and drains resolutions; ordinary route code that already holds a store can keep using it "
    "after a native cancellation",    "5.10: deployment-level graceful shutdown (stop accepting and drain requests before HostedRuntime.close())",
    "5.11: managed PostgreSQL and production pooler compatibility, including restricted-role authentication through "
    "the production pooler (the local PgBouncer experiments are not proof)",
    "5.11: effective hosted runtime privileges: the runtime role has NO effective TEMPORARY privilege on the database "
    "(PUBLIC's default TEMPORARY revoked): a temporary relation lives in pg_temp, which is searched implicitly even "
    "with an empty search_path, so it could shadow an untranslated name; the 5.3a TEMPORARY *warning* is not "
    "sufficient; and verify_runtime_restrictions() passes with no problems at hosted startup",
    "5.12: final hosted activation acceptance; until then HOSTED_ACTIVATION_ENABLED stays False",
)


# ---------------------------------------------------------------- errors (messages never carry values)
class InvalidExecutionMode(RuntimeError):
    """STORAGE_MODE is set to something other than local or hosted. The value is never echoed."""


class HostedModeUnavailable(RuntimeError):
    """Hosted mode cannot be activated (yet), or is not active on this application."""


class HostedOperationRefused(RuntimeError):
    """This operation still depends on process-global state or later safeguards and is refused in hosted mode."""


class WorkspaceAccessRefused(RuntimeError):
    """No usable workspace for this request (no membership, unknown or inactive workspace). Deliberately generic."""


class WorkspaceUnavailable(RuntimeError):
    """The workspace exists but cannot be served (incompatible schema, store could not be created)."""


class WorkspaceContextMissing(RuntimeError):
    """Hosted code ran without a workspace context: refused, never a fallback to a global store."""


class WorkspaceContextClosed(RuntimeError):
    """The request that owned this workspace context has finished; its authority ended with it."""


class WorkspaceContextConflict(RuntimeError):
    """A workspace context was found where none may exist, or a nested scope would switch workspace."""


# Batch 5.4: authentication refusals. Subclasses of WorkspaceAccessRefused, so any code that refuses on the base class
# still refuses; the middleware maps each to its own generic status. Messages never carry a value.
class AuthenticationRequired(WorkspaceAccessRefused):
    """No valid session (missing, malformed, unknown, expired, revoked, or the account is no longer active)."""


class AmbiguousRequest(WorkspaceAccessRefused):
    """A security-critical header or the session cookie appears more than once: refused, never guessed."""


class RequestForgeryRefused(WorkspaceAccessRefused):
    """An unsafe request without an exact trusted Origin or a valid session-bound CSRF token."""


class WorkspaceSelectionConflict(WorkspaceAccessRefused):
    """The request's intended workspace is missing or differs from the session's selected workspace (another tab
    switched it): refused instead of silently serving another workspace."""


# ---------------------------------------------------------------- execution mode
class ExecutionMode(enum.Enum):
    LOCAL = "local"
    HOSTED = "hosted"


def execution_mode(env=os.environ) -> ExecutionMode:
    """STORAGE_MODE unset -> local; exactly "local" -> local; exactly "hosted" -> hosted (still behind the closed
    activation gate). Anything else raises, including an explicitly empty or whitespace-only value and any variation
    in case or surrounding spaces: a typo or a blanked setting must never quietly mean local."""
    raw = env.get(MODE_ENV)
    if raw is None:
        return ExecutionMode.LOCAL
    for mode in ExecutionMode:
        if raw == mode.value:
            return mode
    raise InvalidExecutionMode(f"{MODE_ENV} must be unset, 'local' or 'hosted'; the server refuses to guess")


def is_hosted() -> bool:
    return execution_mode() is ExecutionMode.HOSTED


def refuse_in_hosted(feature: str) -> None:
    """Guard for side-effecting entry points that still use process-global state. No-op in local mode."""
    if execution_mode() is ExecutionMode.HOSTED:
        raise HostedOperationRefused(f"{feature} is not available in hosted mode yet")


# ---------------------------------------------------------------- trusted workspace identity
_WORKSPACE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def is_valid_workspace_id(value: object) -> bool:
    return isinstance(value, str) and _WORKSPACE_ID_RE.fullmatch(value) is not None


# ---------------------------------------------------------------- principal and capabilities (Batch 5.4)
READ, OPERATE, DECIDE, CONFIGURE, MANAGE_MEMBERS = "read", "operate", "decide", "configure", "manage_members"
OWNER, MEMBER = "owner", "member"
# The ONE mapping from a membership role to what it may do. Only READ is exercised by a hosted route in 5.4; the
# others exist so later batches open routes explicitly (a route never derives a capability from authentication alone).
ROLE_CAPABILITIES = {
    OWNER: frozenset({READ, OPERATE, DECIDE, CONFIGURE, MANAGE_MEMBERS}),
    MEMBER: frozenset({READ, OPERATE}),
}


@dataclass(frozen=True)
class Principal:
    """The authenticated account for ONE request, built server-side by the authenticator from the session row, the
    user row and (on workspace routes) the membership row. Never built from client input.

    workspace_id: the workspace this request is authorized for (None on authenticated-only routes); role and
    capabilities belong to that workspace. selected_workspace_id: the session's server-side selection.
    session_key (digest of the session token) and csrf_token are request-scoped secrets: never in repr or logs."""
    user_id: str
    username: str
    workspace_id: Optional[str] = None
    role: Optional[str] = None
    selected_workspace_id: Optional[str] = None
    session_key: Optional[str] = field(default=None, repr=False, compare=False)
    csrf_token: Optional[str] = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        if not isinstance(self.user_id, str) or not self.user_id or not isinstance(self.username, str):
            raise TypeError("a principal needs a user id and a username")
        if self.workspace_id is not None:
            if not is_valid_workspace_id(self.workspace_id) or self.role not in ROLE_CAPABILITIES:
                raise TypeError("a workspace principal needs a valid workspace id and a known role")
        elif self.role is not None:
            raise TypeError("a role exists only for a workspace")

    @property
    def capabilities(self) -> frozenset:
        """Derived from the role, never stored separately (so they cannot disagree)."""
        return ROLE_CAPABILITIES[self.role] if self.workspace_id is not None else frozenset()

    def has(self, capability: str) -> bool:
        return capability in self.capabilities


@dataclass(frozen=True)
class WorkspaceRef:
    """A workspace id produced by the MEMBERSHIP resolver for an authenticated principal (5.4). Never parsed from a
    client-chosen header, query, cookie or body by this module. principal: the authenticated account that is a
    verified member of workspace_id (HostedRuntime.open_scope refuses a ref without one, or with one for another
    workspace or without the route's capability)."""
    workspace_id: str
    principal: Optional[Principal] = None

    def __post_init__(self):
        if not isinstance(self.workspace_id, str) or not _WORKSPACE_ID_RE.fullmatch(self.workspace_id):
            raise WorkspaceAccessRefused("workspace access refused")
        if self.principal is not None and not isinstance(self.principal, Principal):
            raise WorkspaceAccessRefused("workspace access refused")


@dataclass(frozen=True)
class WorkspaceConfig:
    """Per-workspace business identity. Immutable; never shared mutable state; never read from the process env in
    hosted mode. Owner PRIVILEGES in hosted mode come from authentication (5.4), never from matching this phone."""
    owner_phone: str = ""
    unit_name: Optional[str] = None
    city: Optional[str] = None  # self-declared workshop city from the directory row (never from the client)


ACTIVE = "active"


@dataclass(frozen=True)
class WorkspaceRecord:
    """What the trusted server-side directory knows about one workspace. schema must already be a WorkspaceSchema
    (validated syntax); being in the directory is what makes it trusted, not its spelling."""
    workspace_id: str
    schema: WorkspaceSchema
    config: WorkspaceConfig = WorkspaceConfig()
    state: str = ACTIVE
    # Batch 5.5 (the persistent directory fills them; 5.3-style in-memory directories leave them None):
    # schema_version = the workspace schema version recorded with its DDL; generation = a counter the directory
    # increments on EVERY lifecycle change or migration, so a cached verification is never trusted across one.
    schema_version: Optional[int] = None
    generation: Optional[int] = None
    kind: Optional[str] = None

    def __post_init__(self):
        if not isinstance(self.workspace_id, str) or not _WORKSPACE_ID_RE.fullmatch(self.workspace_id):
            raise TypeError("invalid workspace id in a directory record")
        if not isinstance(self.schema, WorkspaceSchema):
            raise TypeError("a directory record needs a WorkspaceSchema, not a string")
        if not isinstance(self.config, WorkspaceConfig):
            raise TypeError("a directory record needs a WorkspaceConfig")
        for value in (self.schema_version, self.generation):
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 1):
                raise TypeError("a directory record's schema version and generation are positive integers")


@dataclass(frozen=True)
class HostedRequest:
    """The read-only request facts a resolver may use (5.4: the session cookie, the CSRF and intended-workspace
    headers). Built by the middleware only. capability: what the matched ROUTE POLICY demands (server-side, from the
    policy table; never from the client). The body is never part of it."""
    method: str
    path: str
    headers: tuple
    capability: str = READ


@runtime_checkable
class MembershipResolver(Protocol):
    """5.4: authenticate the request and return the workspace the principal is a verified member of (a WorkspaceRef
    carrying that Principal), or None / raise a WorkspaceAccessRefused subclass."""

    def resolve(self, request: HostedRequest) -> Optional[WorkspaceRef]: ...


@runtime_checkable
class PrincipalResolver(Protocol):
    """5.4: authenticate the request for a route that needs an account but no workspace (the /auth routes). Returns
    the Principal (workspace_id None) or None / raises a WorkspaceAccessRefused subclass."""

    def authenticate(self, request: HostedRequest) -> Optional[Principal]: ...


@runtime_checkable
class WorkspaceDirectory(Protocol):
    """Trusted server-side workspace records (5.4/5.5: a control-plane table). Lookup only: never provisions."""

    def lookup(self, workspace_id: str) -> Optional[WorkspaceRecord]: ...


@runtime_checkable
class StoreResolver(Protocol):
    def store_for(self, record: WorkspaceRecord) -> Any: ...


def verify_workspace_complete(engine, workspace: WorkspaceSchema) -> None:
    """Request-time check that a workspace is ALREADY provisioned, complete and compatible. Read-only catalogue
    inspection with the schema named explicitly; it never creates, initialises, seeds, repairs or migrates anything.

    check_schema() alone is not enough here: for initialisation it deliberately accepts tables that do not exist yet,
    so a missing schema, an empty schema or a schema missing a table would all pass it. Raises WorkspaceUnavailable
    (missing schema or tables) or SchemaMismatchError (an existing table with missing columns or CHECKs)."""
    if not isinstance(workspace, WorkspaceSchema):
        raise TypeError("verify_workspace_complete needs a WorkspaceSchema")
    insp = sa_inspect(engine)
    if not insp.has_schema(workspace.name):
        raise WorkspaceUnavailable("workspace unavailable")
    missing = set(workspace_tables()) - set(insp.get_table_names(schema=workspace.name))
    if missing:
        raise WorkspaceUnavailable("workspace unavailable")
    check_schema(engine, workspace.name)  # every table now exists: columns and CHECK constraints, explicit schema


VERIFY_WAIT_S = 30.0  # bound on waiting for another request's cold verification of the same schema


class SqlStoreResolver:
    """Production store resolution: SqlStore.for_workspace on the shared RUNTIME engine (never the admin engine).
    Before first use each schema must pass verify_workspace_complete (exists, every store table present, compatible);
    otherwise WorkspaceUnavailable, and nothing is ever created or repaired. No connection is held between requests.

    A verification is remembered per schema TOGETHER with the record's (schema_version, generation) and is trusted
    only while the directory still reports exactly that pair (Batch 5.5): every migration and lifecycle change
    increments the directory's generation, so every process re-verifies on its next request after one. Records from
    5.3-style in-memory directories carry (None, None): unchanged behaviour (verified once per resolver).

    require_version=True (hosted production, api.auth.build_hosted_runtime): the record must carry this code's
    WORKSPACE_SCHEMA_VERSION and a generation, and the schema's own version stamp (its meta row, written in the same
    transaction as its DDL) must equal it. KNOWN LIMITATION: a schema altered OUTSIDE the lifecycle operations (no
    generation change) is only caught by the failing statement itself."""

    def __init__(self, runtime_engine, *, verify: Optional[Callable[[Any, WorkspaceSchema], None]] = None,
                 require_version: bool = False):
        require_engine_role(runtime_engine, RUNTIME_ENGINE)
        self._engine = runtime_engine
        self._verify = verify or verify_workspace_complete
        self._require_version = bool(require_version)
        self._verified: dict = {}  # WorkspaceSchema -> (schema_version, generation) it was verified at
        self._flights: dict = {}  # WorkspaceSchema -> the lock its cold verification runs under (single flight)
        self._lock = threading.Lock()
        self.verifications = 0  # how many verifications actually ran (observability and tests)

    def _stamp(self, ws: WorkspaceSchema) -> Optional[str]:
        """The schema's own version stamp, read through the runtime role on a workspace-mapped connection."""
        with SqlStore.for_workspace(self._engine, ws)._read() as c:  # noqa: SLF001 - the store's own mapped read
            return c.execute(select(meta.c.value).where(meta.c.key == SCHEMA_VERSION_META_KEY)).scalar()

    def store_for(self, record: WorkspaceRecord):
        ws, key = record.schema, (record.schema_version, record.generation)
        if self._require_version and (record.schema_version != WORKSPACE_SCHEMA_VERSION or record.generation is None):
            log.error("workspace %s refused: its schema version is not this code's", record.workspace_id)
            raise WorkspaceUnavailable("workspace unavailable")
        with self._lock:
            known = self._verified.get(ws) == key
            gate = None if known else self._flights.setdefault(ws, threading.Lock())
        if not known:
            # 5.8 single flight: concurrent cold requests for ONE schema verify it once; the others wait (bounded) and
            # then reuse the result. A failed verification records nothing, so the next request verifies again.
            if not gate.acquire(timeout=VERIFY_WAIT_S):
                raise WorkspaceUnavailable("workspace unavailable")
            try:
                with self._lock:
                    known = self._verified.get(ws) == key
                if not known:
                    self._verify_once(record, ws)
                    with self._lock:
                        self._verified[ws] = key
            finally:
                gate.release()
        return SqlStore.for_workspace(self._engine, ws, owner_phone=record.config.owner_phone,
                                      workshop_city=record.config.city)

    def _verify_once(self, record: WorkspaceRecord, ws: WorkspaceSchema) -> None:
        self.verifications += 1
        try:
            self._verify(self._engine, ws)
            if self._require_version and self._stamp(ws) != str(record.schema_version):
                log.error("workspace %s refused: its schema stamp differs from the directory", record.workspace_id)
                raise WorkspaceUnavailable("workspace unavailable")
        except SchemaMismatchError:
            log.error("workspace %s refused: its schema does not match this version", record.workspace_id)
            raise WorkspaceUnavailable("workspace unavailable") from None


# ---------------------------------------------------------------- the request-scoped context
class WorkspaceScope:
    """One request's workspace: fixed identity, one store, its config, and (5.4) the authenticated principal that is a
    verified member of it. Closed when the request ends."""
    __slots__ = ("workspace_id", "schema", "store", "config", "principal", "kind", "_open")

    def __init__(self, workspace_id: str, schema: WorkspaceSchema, store, config: WorkspaceConfig,
                 principal: Optional[Principal] = None, kind: Optional[str] = None):
        self.workspace_id, self.schema, self.store, self.config = workspace_id, schema, store, config
        self.principal = principal
        self.kind = kind
        self._open = True

    @property
    def active(self) -> bool:
        return self._open

    def close(self) -> None:
        self._open = False

    def __repr__(self) -> str:  # never the store or the phone number
        return f"WorkspaceScope({self.workspace_id!r}, active={self._open})"


_CURRENT: contextvars.ContextVar[Optional[WorkspaceScope]] = contextvars.ContextVar("udyog_workspace_scope",
                                                                                   default=None)


def current_scope() -> Optional[WorkspaceScope]:
    return _CURRENT.get()


def require_scope() -> WorkspaceScope:
    s = _CURRENT.get()
    if s is None:
        raise WorkspaceContextMissing("no workspace context for this operation")
    if not s.active:
        raise WorkspaceContextClosed("the request that owned this workspace context has ended")
    return s


def current_config() -> WorkspaceConfig:
    return require_scope().config


class PrincipalScope:
    """One request's authenticated principal on a route that has no workspace (and, alongside the WorkspaceScope, on
    workspace routes). Closeable like a WorkspaceScope: once the request ends it grants nothing."""
    __slots__ = ("principal", "_open")

    def __init__(self, principal: Principal):
        if not isinstance(principal, Principal):
            raise TypeError("PrincipalScope needs a Principal")
        self.principal = principal
        self._open = True

    @property
    def active(self) -> bool:
        return self._open

    def close(self) -> None:
        self._open = False

    def __repr__(self) -> str:  # never the session key or CSRF token
        return f"PrincipalScope(active={self._open})"


_PRINCIPAL: contextvars.ContextVar[Optional[PrincipalScope]] = contextvars.ContextVar("udyog_principal_scope",
                                                                                     default=None)


def current_principal() -> Optional[Principal]:
    s = _PRINCIPAL.get()
    return s.principal if s is not None and s.active else None


def require_principal() -> Principal:
    s = _PRINCIPAL.get()
    if s is None:
        raise AuthenticationRequired("authentication required")
    if not s.active:
        raise WorkspaceContextClosed("the request that owned this principal has ended")
    return s.principal


@contextmanager
def workspace_scope(scope: WorkspaceScope, *, allow_switch: bool = False) -> Iterator[WorkspaceScope]:
    """Set `scope` for the block and always restore the previous one (token reset in finally). Nesting another
    workspace is refused unless allow_switch (trusted internal code only)."""
    if not isinstance(scope, WorkspaceScope):
        raise TypeError("workspace_scope needs a WorkspaceScope")
    outer = _CURRENT.get()
    if outer is not None and outer.workspace_id != scope.workspace_id and not allow_switch:
        raise WorkspaceContextConflict("a nested scope may not switch workspace")
    token = _CURRENT.set(scope)
    try:
        yield scope
    finally:
        _CURRENT.reset(token)


class _ScopeHandoff:
    """One request's resolution result, with exactly ONE owner responsible for closing it (Batch 5.3c.4).

    The worker thread calls resolve(); the awaiting request then calls take() (it owns the scope: the middleware's
    finally closes it) or, if its await ended without a result (cancellation, error), abandon(). The lock decides the
    race between the worker publishing a scope and the request giving up:
      abandoned before resolution starts  -> resolve() touches nothing and returns None;
      abandoned during resolution         -> the worker closes the scope it produced; nobody else ever sees it;
      abandoned after it was published    -> abandon() closes it;
      taken                               -> abandon() is never called; the request owns it.
    A closed scope grants nothing (require_scope refuses it), and an abandoned one was never installed anywhere."""
    __slots__ = ("_lock", "_scope", "_abandoned")

    def __init__(self):
        self._lock = threading.Lock()
        self._scope: Optional[WorkspaceScope] = None
        self._abandoned = False

    def resolve(self, runtime: "HostedRuntime", request: "HostedRequest",
                opener: Optional[Callable[["HostedRequest"], Any]] = None) -> Optional[WorkspaceScope]:
        """opener: runtime.open_scope by default (looked up at call time); runtime.open_principal for authenticated-
        only routes. Whatever it returns has close() and is owned exactly as described above."""
        with self._lock:
            if self._abandoned:
                return None
        scope = (opener or runtime.open_scope)(request)
        with self._lock:
            if not self._abandoned:
                self._scope = scope
                return scope
        scope.close()  # the request has gone: this worker is the owner
        return None

    def take(self) -> Optional[WorkspaceScope]:
        with self._lock:
            scope, self._scope = self._scope, None
        return scope

    def abandon(self) -> None:
        with self._lock:
            self._abandoned = True
            scope, self._scope = self._scope, None
        if scope is not None:
            scope.close()


def bind_to_current_context(fn: Callable) -> Callable:
    """For a worker thread or executor: run `fn` in a COPY of the caller's context (the workspace scope included).
    A plain thread or ThreadPoolExecutor does not inherit it, and then hosted get_store() refuses."""
    ctx = contextvars.copy_context()
    return lambda *a, **kw: ctx.run(fn, *a, **kw)


# ---------------------------------------------------------------- hosted runtime and activation
DRAIN_TIMEOUT_S = 30.0  # default bound for HostedRuntime.close()'s wait for in-flight resolutions
_OWNER_OPEN, _OWNER_CLOSING, _OWNER_CLOSED, _OWNER_FAILED = "open", "closing", "closed", "failed"


class HostedRuntime:
    """Everything hosted request handling needs, owned in one place. `owner` (production: api.workspace_storage.
    SharedEngines) is closed at most once, by close(). The admin engine is never reachable from here: stores only
    receive the runtime engine.

    Lifecycle (Batch 5.3c.4). Every open_scope() is counted from BEFORE it touches the membership resolver, directory
    or store resolver until it has returned or raised; those resolvers are synchronous and hold no connection once
    they return, so a finished resolution can no longer reach a database resource. close():
      1. stops new resolutions at once (open_scope refuses; a resolution scheduled on a worker but not started yet is
         refused when it starts, before touching anything);
      2. waits for in-flight resolutions with ONE monotonic deadline (DRAIN_TIMEOUT_S by default);
      3. only when none is left, closes the owner, outside the lock, exactly once even under concurrent close() calls;
         returns True only when the owner really closed (or there is none).
    A drain that times out returns False and leaves the owner OPEN for a later close() (nothing is disposed under a
    running resolution). It terminates nothing: the AnyIO worker thread that ran a resolution may still exist (and be
    reused); what the drain establishes is that no counted resolution is still running. An owner whose close() raised
    is reported as failed (the exception propagates once; later close() calls return False) and never as closed."""

    def __init__(self, *, membership: MembershipResolver, directory: WorkspaceDirectory, stores: StoreResolver,
                 owner=None, authenticator: Optional[PrincipalResolver] = None, onboarding: Any = None,
                 execution: Any = None):
        for obj, proto, what in ((membership, MembershipResolver, "membership resolver"),
                                 (directory, WorkspaceDirectory, "workspace directory"),
                                 (stores, StoreResolver, "store resolver")):
            if not isinstance(obj, proto):
                raise TypeError(f"HostedRuntime needs a {what}")
        if authenticator is not None and not isinstance(authenticator, PrincipalResolver):
            raise TypeError("HostedRuntime needs a principal resolver (or none)")
        self._membership, self._directory, self._stores, self._owner = membership, directory, stores, owner
        self._authenticator = authenticator
        self._onboarding = onboarding  # 5.5: api.workspace_lifecycle.Registration, or None (registration refused)
        self._execution = execution  # 5.8: api.hosted_execution.HostedExecution, or None (agent routes refused)
        if execution is not None and hasattr(execution, "attach"):
            execution.attach(self)  # every claim and run is counted as an operation of THIS runtime
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._closed = False  # closed to new resolutions (set by the first close())
        self._in_flight = 0
        self._owner_state = _OWNER_OPEN if owner is not None else _OWNER_CLOSED

    @classmethod
    def build(cls, open_engines: Callable[[], Any], *, membership: MembershipResolver, directory: WorkspaceDirectory,
              store_resolver: Callable[[Any], StoreResolver] = SqlStoreResolver) -> "HostedRuntime":
        """open_engines() -> an owner with .runtime and .close() (SharedEngines.open). If anything after it fails, the
        engines are closed before the error propagates."""
        engines = open_engines()
        try:
            return cls(membership=membership, directory=directory, stores=store_resolver(engines.runtime),
                       owner=engines)
        except BaseException:
            engines.close()
            raise

    @property
    def closed(self) -> bool:
        """Closed to new resolutions (close() has begun). See owner_closed for the engines."""
        return self._closed

    @property
    def authenticator(self) -> Optional[PrincipalResolver]:
        """The 5.4 authenticator (production: api.auth.SessionAuth), or None: authenticated routes are then refused."""
        return self._authenticator

    @property
    def onboarding(self):
        """5.5: the self-service registration service (api.workspace_lifecycle.Registration), or None: the
        onboarding routes then answer "registration closed"."""
        return self._onboarding

    @property
    def execution(self):
        """5.8: the durable agent execution service, or None (agent job routes answer "unavailable")."""
        return self._execution

    @property
    def owner_closed(self) -> bool:
        """True only once the owner's close() has returned normally (always True without an owner)."""
        with self._lock:
            return self._owner_state == _OWNER_CLOSED

    @property
    def owner_state(self) -> str:
        """"open" | "closing" (one close() is disposing it now) | "closed" | "failed" (its close() raised: never
        reported closed, never closed again). Read-only; for shutdown reporting."""
        with self._lock:
            return self._owner_state

    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight

    def drain(self, timeout: float) -> int:
        """Wait at most `timeout` seconds (one monotonic deadline) for in-flight resolutions to end; return how many
        are still running (0 = none). Waiting never stops anything."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._changed:
            while self._in_flight:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._changed.wait(remaining)
            return self._in_flight

    def close(self, timeout: Optional[float] = None) -> bool:
        """Stop new resolutions, drain (bounded), then close the owner once. True = the owner is closed (or there is
        none); False = not yet (resolutions still running at the deadline, another close() still disposing within
        it, or an earlier owner close failed). Never holds the lock while the owner is closed."""
        deadline = time.monotonic() + max(0.0, DRAIN_TIMEOUT_S if timeout is None else timeout)
        with self._changed:
            self._closed = True
        if self._execution is not None:
            # 5.8: no new claims; running attempts stop before their next LLM call. Their database work is counted
            # as operations. Join workers before engine disposal, including workers between claims.
            self._execution.request_stop()
            if not self._execution.shutdown(max(0.0, deadline - time.monotonic())):
                log.error("hosted runtime close deferred: agent worker(s) still alive; engines left open")
                return False
        with self._changed:
            while True:
                if self._owner_state == _OWNER_FAILED:
                    return False
                if self._in_flight == 0:
                    if self._owner_state == _OWNER_CLOSED:
                        return True
                    if self._owner_state == _OWNER_OPEN:
                        self._owner_state = _OWNER_CLOSING  # this call closes the owner; others wait for it
                        break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if self._in_flight:
                        log.error("hosted runtime close deferred: %d workspace resolution(s) still in flight; the "
                                  "shared engines were left open", self._in_flight)
                    return False
                self._changed.wait(remaining)
        try:
            self._owner.close()
        except BaseException:
            with self._changed:
                self._owner_state = _OWNER_FAILED
                self._changed.notify_all()
            log.error("hosted runtime: closing the shared engines failed; they are not reported closed")
            raise
        with self._changed:
            self._owner_state = _OWNER_CLOSED
            self._changed.notify_all()
        return True

    def _begin_resolution(self) -> None:
        with self._lock:
            if self._closed:
                raise HostedModeUnavailable("hosted mode is not active")
            self._in_flight += 1

    def _end_resolution(self) -> None:
        with self._changed:
            self._in_flight -= 1
            if self._in_flight == 0:
                self._changed.notify_all()

    @contextmanager
    def operation(self) -> Iterator[None]:
        """Count a block of database work that is not a resolution (5.4: login, logout, session view and workspace
        selection on the control-plane engine) exactly like one: refused once close() has begun, and close() never
        disposes the engines while it runs. Enter it INSIDE the worker thread that does the work (not around an
        await): a cancelled request may leave its worker running, and the count must follow the worker."""
        self._begin_resolution()
        try:
            yield
        finally:
            self._end_resolution()

    def open_scope(self, request: HostedRequest) -> WorkspaceScope:
        """membership -> directory -> store. Blocking (5.4/5.5 resolvers may query a database): run it off the event
        loop. Every failure is WorkspaceAccessRefused (or a 5.4 subclass) / WorkspaceUnavailable with a generic
        message. 5.4: the ref must carry the Principal that is a member of exactly that workspace and holds the
        capability the route policy demands (request.capability); anything else is refused. Counted as in flight
        from before the first resolver call until it returns or raises (close() drains on that count); refused once
        close() has begun, and no scope is handed out if close() began while it was resolving."""
        self._begin_resolution()
        try:
            ref = self._membership.resolve(request)
            if not isinstance(ref, WorkspaceRef):
                raise WorkspaceAccessRefused("workspace access refused")
            principal = ref.principal
            if (not isinstance(principal, Principal) or principal.workspace_id != ref.workspace_id
                    or not principal.has(request.capability)):
                raise WorkspaceAccessRefused("workspace access refused")
            record = self._directory.lookup(ref.workspace_id)
            if (not isinstance(record, WorkspaceRecord) or record.workspace_id != ref.workspace_id
                    or record.state != ACTIVE):
                raise WorkspaceAccessRefused("workspace access refused")
            store = self._stores.store_for(record)
            if store is None:
                raise WorkspaceUnavailable("workspace unavailable")
            if self._closed:  # closing began meanwhile: its engines are about to close, so no store is handed out
                raise HostedModeUnavailable("hosted mode is not active")
            return WorkspaceScope(record.workspace_id, record.schema, store, record.config, principal, record.kind)
        finally:
            self._end_resolution()

    def open_principal(self, request: HostedRequest) -> PrincipalScope:
        """Authenticated-only routes: the authenticator -> a PrincipalScope with NO workspace (none is fabricated).
        Counted, refused and closed exactly like open_scope."""
        self._begin_resolution()
        try:
            if self._authenticator is None:
                raise AuthenticationRequired("authentication required")
            principal = self._authenticator.authenticate(request)
            if not isinstance(principal, Principal) or principal.workspace_id is not None:
                raise AuthenticationRequired("authentication required")
            if self._closed:
                raise HostedModeUnavailable("hosted mode is not active")
            return PrincipalScope(principal)
        finally:
            self._end_resolution()


_APP_STATE_KEY = "udyog_hosted_runtime"


def require_hosted_activation() -> None:
    if not HOSTED_ACTIVATION_ENABLED:
        raise HostedModeUnavailable("hosted mode is not available until hosted activation is accepted")
    if execution_mode() is not ExecutionMode.HOSTED:
        raise HostedModeUnavailable(f"hosted activation needs {MODE_ENV}=hosted")


def activate_hosted(app, runtime: HostedRuntime) -> None:
    require_hosted_activation()
    if not isinstance(runtime, HostedRuntime) or runtime.closed:
        raise HostedModeUnavailable("an open HostedRuntime is required")
    if getattr(app.state, _APP_STATE_KEY, None) is not None:
        raise HostedModeUnavailable("hosted mode is already active on this application")
    setattr(app.state, _APP_STATE_KEY, runtime)


def deactivate_hosted(app) -> Optional[HostedRuntime]:
    runtime = getattr(app.state, _APP_STATE_KEY, None)
    setattr(app.state, _APP_STATE_KEY, None)
    return runtime


def active_runtime(app) -> Optional[HostedRuntime]:
    runtime = getattr(getattr(app, "state", None), _APP_STATE_KEY, None) if app is not None else None
    return runtime if isinstance(runtime, HostedRuntime) and not runtime.closed else None


@asynccontextmanager
async def hosted_lifespan(app, build: Callable[[], HostedRuntime]):
    """The hosted half of an application lifespan (for 5.4's api.main, and isolated tests now): gate FIRST (nothing
    is created when hosted is unavailable), build, activate, serve, then deactivate and close exactly once. A failure
    while building or activating closes whatever was built. If resolutions are still in flight after the bounded
    drain, the engines are left open (logged), never disposed under them; deployment-level drain is Batch 5.10."""
    require_hosted_activation()
    runtime = None
    try:
        runtime = build()
        activate_hosted(app, runtime)
        yield runtime
    finally:
        if runtime is not None and active_runtime(app) is runtime:
            deactivate_hosted(app)
        if runtime is not None and not runtime.close():
            log.error("hosted shutdown: the shared engines were not closed (resolutions still in flight or an "
                      "earlier close failed)")


def refuse_hosted_startup() -> None:
    """api.main's normal startup in hosted mode: always unavailable until 5.12, whatever the test gate says."""
    raise HostedModeUnavailable("STORAGE_MODE=hosted is not available yet: hosted activation has not been accepted "
                                "(see HOSTED_ACTIVATION_REQUIREMENTS). Unset STORAGE_MODE to run locally.")


# ---------------------------------------------------------------- hosted route policy (deny by default)
_SEG = r"[^/]+"


# Batch 5.4: the policy behind each admitted route. Deny by default: a route that is not in the policy table is refused
# (403) before it runs, whatever the caller presents. Authentication alone never admits a route: a workspace route
# names the capability it needs, checked against the principal's role in that workspace.
PUBLIC, AUTHENTICATED, WORKSPACE = "public", "authenticated", "workspace"


@dataclass(frozen=True)
class RouteAccess:
    kind: str
    capability: Optional[str] = None

    def __post_init__(self):
        if self.kind == WORKSPACE:
            if self.capability not in {c for caps in ROLE_CAPABILITIES.values() for c in caps}:
                raise ValueError("a workspace route needs a known capability")
        elif self.kind in (PUBLIC, AUTHENTICATED):
            if self.capability is not None:
                raise ValueError("only workspace routes carry a capability")
        else:
            raise ValueError("unknown route access kind")


PUBLIC_ACCESS, AUTHENTICATED_ACCESS = RouteAccess(PUBLIC), RouteAccess(AUTHENTICATED)
WORKSPACE_READ = RouteAccess(WORKSPACE, READ)
WORKSPACE_CONFIGURE = RouteAccess(WORKSPACE, CONFIGURE)
WORKSPACE_DECIDE = RouteAccess(WORKSPACE, DECIDE)  # 5.7
WORKSPACE_OPERATE = RouteAccess(WORKSPACE, OPERATE)  # 5.8


def _access(value) -> RouteAccess:
    """Legacy spec values: True = a workspace route that needs READ, False = public. RouteAccess passes through."""
    if isinstance(value, RouteAccess):
        return value
    if isinstance(value, bool):
        return WORKSPACE_READ if value else PUBLIC_ACCESS
    raise TypeError("a route policy entry needs a RouteAccess (or the legacy needs_workspace bool)")


def compile_routes(spec) -> tuple:
    """[(method, path regex, RouteAccess | needs_workspace bool)] -> the compiled policy form."""
    return tuple((m, re.compile(p), _access(a)) for m, p, a in spec)


# Read-only routes whose only dependency is the workspace store (and the pure engine); each needs READ in the
# request's workspace (5.4). Everything else is refused in hosted mode before the route runs: agent runs, provider
# calls (LLM, STT, market), WhatsApp webhook and sends, manual links and contacts, approvals and settlement, assisted
# imports, simulation, capabilities (process-global switches), settings changes and rate decisions.
HOSTED_ROUTES: tuple = compile_routes([
    ("GET", r"/health", PUBLIC_ACCESS),
    ("GET", r"/rates", WORKSPACE_READ),
    ("POST", rf"/hosted/rates/{_SEG}/confirm", WORKSPACE_DECIDE),
    ("POST", rf"/hosted/rates/{_SEG}/reject", WORKSPACE_DECIDE),
    ("POST", rf"/hosted/rates/{_SEG}/gst-treatment", WORKSPACE_DECIDE),
    ("GET", r"/freight-rates", WORKSPACE_READ),
    ("GET", r"/parties", WORKSPACE_READ),
    ("GET", r"/contacts", WORKSPACE_CONFIGURE),
    ("GET", r"/contacts/owner", WORKSPACE_CONFIGURE),
    ("GET", rf"/contacts/{_SEG}", WORKSPACE_CONFIGURE),
    ("POST", r"/contacts", WORKSPACE_CONFIGURE),
    ("PATCH", r"/contacts/owner", WORKSPACE_CONFIGURE),
    ("PATCH", rf"/contacts/{_SEG}", WORKSPACE_CONFIGURE),
    ("PUT", rf"/contacts/{_SEG}/permission", WORKSPACE_CONFIGURE),
    ("GET", r"/enquiries", WORKSPACE_READ),
    ("GET", rf"/enquiries/{_SEG}/result", WORKSPACE_READ),
    ("GET", rf"/enquiries/{_SEG}/price", WORKSPACE_DECIDE),
    ("GET", rf"/enquiries/{_SEG}/costing-diagnosis", WORKSPACE_READ),
    ("POST", rf"/enquiries/{_SEG}/recost", WORKSPACE_DECIDE),
    ("GET", r"/runs", WORKSPACE_READ),
    ("GET", rf"/runs/{_SEG}/steps", WORKSPACE_READ),
    ("GET", r"/owner/outbox", WORKSPACE_DECIDE),
    ("GET", r"/settings", WORKSPACE_DECIDE),
    ("PUT", r"/settings", WORKSPACE_DECIDE),
    ("GET", r"/alerts", WORKSPACE_READ),
    ("GET", r"/approvals", WORKSPACE_DECIDE),
    # 5.7 hosted approvals and manual delivery: owner-only (DECIDE), re-validated inside each committing transaction
    ("GET", rf"/hosted/approvals/{_SEG}/review", WORKSPACE_DECIDE),
    ("GET", rf"/hosted/approvals/{_SEG}/audit", WORKSPACE_DECIDE),
    ("POST", rf"/hosted/approvals/{_SEG}/decide", WORKSPACE_DECIDE),
    ("POST", rf"/hosted/approvals/{_SEG}/whatsapp-link", WORKSPACE_DECIDE),
    ("POST", rf"/hosted/approvals/{_SEG}/manual-sent", WORKSPACE_DECIDE),
    # 5.8 durable agent execution: members may run the agent (OPERATE); status reads are pure reads
    ("POST", r"/hosted/agent/jobs", WORKSPACE_OPERATE),
    ("POST", r"/hosted/agent/import", WORKSPACE_DECIDE),
    ("POST", r"/hosted/enquiries", WORKSPACE_DECIDE),
    ("GET", r"/hosted/recipes", WORKSPACE_DECIDE),
    ("POST", r"/hosted/recipes", WORKSPACE_DECIDE),
    ("GET", rf"/hosted/agent/jobs/{_SEG}", WORKSPACE_READ),
    ("POST", rf"/hosted/agent/jobs/{_SEG}/cancel", WORKSPACE_OPERATE),
    ("GET", r"/quotes", WORKSPACE_DECIDE),
    ("POST", r"/hosted/voice/transcribe", WORKSPACE_OPERATE),
    ("GET", r"/hosted/market", WORKSPACE_READ),
    ("GET", r"/hosted/provider-capabilities", WORKSPACE_READ),
])

# The 5.4 authentication endpoints (api.auth_routes). Login is public (it checks the exact Origin itself and is
# throttled); the others need a valid session (the authenticator checks Origin + CSRF on unsafe methods) and NO
# workspace. Nothing else is added: authentication opens no business mutation, provider, agent or delivery route.
AUTH_ROUTES: tuple = compile_routes([
    ("POST", r"/auth/login", PUBLIC_ACCESS),
    ("POST", r"/auth/logout", AUTHENTICATED_ACCESS),
    ("GET", r"/auth/session", AUTHENTICATED_ACCESS),
    ("POST", r"/auth/workspace", AUTHENTICATED_ACCESS),
])
# Batch 5.5 onboarding (api.auth_routes): public, exact-Origin, throttled, bounded, and disabled unless the operator
# configured registration. Registration creates an account and its OWN new workspace; it opens no business route, no
# workspace of anybody else and no lifecycle operation (those are operator-only, api.auth_admin).
ONBOARDING_ROUTES: tuple = compile_routes([
    ("GET", r"/auth/registration", PUBLIC_ACCESS),
    ("POST", r"/auth/register", PUBLIC_ACCESS),
])
ROUTE_POLICY: tuple = HOSTED_ROUTES + AUTH_ROUTES + ONBOARDING_ROUTES  # what the production middleware admits


def route_access(method: str, path: str, routes: tuple = ROUTE_POLICY) -> Optional[RouteAccess]:
    """None = refused in hosted mode; otherwise the route's access policy. Exact method and full-path match."""
    for m, rx, access in routes:
        if m == method and rx.fullmatch(path):
            return _access(access)
    return None


def hosted_route(method: str, path: str, routes: tuple = ROUTE_POLICY) -> Optional[bool]:
    """Legacy view of route_access: None = refused in hosted mode; otherwise whether the route needs a workspace."""
    access = route_access(method, path, routes)
    return None if access is None else access.kind == WORKSPACE


# ---------------------------------------------------------------- the middleware
async def _reply(scope, receive, send, status: int, detail: str) -> None:
    if scope["type"] == "websocket":
        await send({"type": "websocket.close", "code": 1008})
        return
    await JSONResponse({"detail": detail}, status_code=status)(scope, receive, send)


UNAVAILABLE = "Hosted mode is not available on this server."
NOT_IN_HOSTED = "This operation is not available in hosted mode yet."
ACCESS_REFUSED = "Workspace access refused."
WORKSPACE_UNAVAILABLE = "This workspace is temporarily unavailable."
MISCONFIGURED = "The server's storage mode is misconfigured."
AUTH_REQUIRED = "Authentication required."
REQUEST_REFUSED = "Request refused."
AMBIGUOUS_REQUEST = "Ambiguous request."
SELECTION_CONFLICT = "The selected workspace has changed. Reload and choose a workspace."


def _refusal(exc: BaseException) -> tuple:
    """(status, detail) for a refusal raised while resolving. Most specific first; all generic."""
    if isinstance(exc, AuthenticationRequired):
        return 401, AUTH_REQUIRED
    if isinstance(exc, AmbiguousRequest):
        return 400, AMBIGUOUS_REQUEST
    if isinstance(exc, RequestForgeryRefused):
        return 403, REQUEST_REFUSED
    if isinstance(exc, WorkspaceSelectionConflict):
        return 409, SELECTION_CONFLICT
    return 403, ACCESS_REFUSED  # WorkspaceAccessRefused, HostedModeUnavailable


_HOSTED_RESPONSE_HEADERS = ((b"cache-control", b"no-store"), (b"x-content-type-options", b"nosniff"))


def _no_store(send):
    """Wrap `send` so every hosted HTTP response carries exactly Cache-Control: no-store and X-Content-Type-Options:
    nosniff. Any value a route set for those headers (a conflicting cache policy included) is REPLACED, never kept:
    hosted responses carry account and tenant data and must never be stored by a browser or an intermediary."""
    forced = {k for k, _v in _HOSTED_RESPONSE_HEADERS}

    async def wrapped(message):
        if message.get("type") == "http.response.start":
            headers = [(k, v) for k, v in (message.get("headers") or ()) if bytes(k).lower() not in forced]
            message = {**message, "headers": headers + list(_HOSTED_RESPONSE_HEADERS)}
        await send(message)
    return wrapped


class WorkspaceContextMiddleware:
    """Pure ASGI. Local mode: passes every request through untouched (and refuses a stray workspace context).
    Hosted mode: the flow in the module docstring, by ROUTE POLICY (5.4): public routes run with no context;
    authenticated routes get a PrincipalScope (no workspace); workspace routes get a WorkspaceScope whose principal
    holds the route's capability, plus its PrincipalScope. Both are reset and closed in `finally`, so success, errors
    and cancellation all end the request's authority. Every hosted response is Cache-Control: no-store. No database
    connection is held by either scope."""

    def __init__(self, app, *, routes: Optional[tuple] = None):
        self.app = app
        self.routes = ROUTE_POLICY if routes is None else tuple(routes)  # api.main uses the default

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)  # lifespan: the app's own startup decides
        try:
            mode = execution_mode()
        except InvalidExecutionMode:
            log.error("request refused: %s is misconfigured", MODE_ENV)
            return await _reply(scope, receive, send, 500, MISCONFIGURED)
        if mode is ExecutionMode.LOCAL:
            if _CURRENT.get() is not None:
                log.error("request refused: a workspace context exists in local mode")
                return await _reply(scope, receive, send, 500, MISCONFIGURED)
            return await self.app(scope, receive, send)
        runtime = active_runtime(scope.get("app"))
        if runtime is None:
            return await _reply(scope, receive, send, 503, UNAVAILABLE)
        if scope["type"] != "http":
            return await _reply(scope, receive, send, 403, NOT_IN_HOSTED)
        send = _no_store(send)
        access = route_access(scope.get("method", ""), scope.get("path", ""), self.routes)
        if access is None:
            return await _reply(scope, receive, send, 403, NOT_IN_HOSTED)
        if _CURRENT.get() is not None or _PRINCIPAL.get() is not None:  # only this middleware sets them
            log.error("request refused: an inherited workspace or principal context was found")
            return await _reply(scope, receive, send, 500, MISCONFIGURED)
        if access.kind == PUBLIC:
            return await self.app(scope, receive, send)
        request = HostedRequest(scope.get("method", ""), scope.get("path", ""), tuple(scope.get("headers") or ()),
                                access.capability or READ)
        opener = runtime.open_principal if access.kind == AUTHENTICATED else None
        handoff = _ScopeHandoff()
        try:
            try:
                await run_in_threadpool(handoff.resolve, runtime, request, opener)
            except BaseException:
                handoff.abandon()  # no result taken (cancelled or failed): a scope produced for us is closed
                raise
        except (WorkspaceAccessRefused, HostedModeUnavailable) as e:
            status, detail = _refusal(e)
            return await _reply(scope, receive, send, status, detail)
        except WorkspaceUnavailable:
            return await _reply(scope, receive, send, 503, WORKSPACE_UNAVAILABLE)
        except Exception as e:  # noqa: BLE001 - resolver errors may quote identities or SQL: type only
            log.error("workspace resolution failed (%s)", type(e).__name__)
            return await _reply(scope, receive, send, 503, WORKSPACE_UNAVAILABLE)
        resolved = handoff.take()  # no await since the resolution returned: nothing can cancel us before this
        if resolved is None:
            log.error("workspace resolution returned no scope")
            return await _reply(scope, receive, send, 503, WORKSPACE_UNAVAILABLE)
        if isinstance(resolved, PrincipalScope):
            ws_scope, p_scope = None, resolved
        else:
            ws_scope = resolved
            p_scope = PrincipalScope(ws_scope.principal) if isinstance(ws_scope.principal, Principal) else None
        ws_token = _CURRENT.set(ws_scope) if ws_scope is not None else None
        p_token = _PRINCIPAL.set(p_scope) if p_scope is not None else None
        try:
            await self.app(scope, receive, send)
        finally:
            if p_token is not None:
                _PRINCIPAL.reset(p_token)
            if ws_token is not None:
                _CURRENT.reset(ws_token)
            if p_scope is not None:
                p_scope.close()
            if ws_scope is not None:
                ws_scope.close()


# ---------------------------------------------------------------- error responses (sanitized)
def register_error_handlers(app) -> None:
    """Our own messages only; never a value, schema name, phone number or provider text."""

    async def refused(_request, exc):
        return JSONResponse({"detail": NOT_IN_HOSTED}, status_code=403)

    async def no_context(_request, exc):
        log.error("workspace context error (%s)", type(exc).__name__)
        return JSONResponse({"detail": WORKSPACE_UNAVAILABLE}, status_code=503)

    async def bad_mode(_request, exc):
        return JSONResponse({"detail": MISCONFIGURED}, status_code=500)

    async def access_refused(_request, exc):
        status, detail = _refusal(exc)
        return JSONResponse({"detail": detail}, status_code=status, headers={"Cache-Control": "no-store"})

    app.add_exception_handler(WorkspaceAccessRefused, access_refused)  # subclasses (5.4) included
    app.add_exception_handler(HostedOperationRefused, refused)
    for exc in (WorkspaceContextMissing, WorkspaceContextClosed, WorkspaceContextConflict, HostedModeUnavailable):
        app.add_exception_handler(exc, no_context)
    app.add_exception_handler(InvalidExecutionMode, bad_mode)

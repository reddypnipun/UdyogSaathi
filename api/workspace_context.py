"""Request-scoped workspace storage and the hosted security boundary (Batch 5.3b). OWNER: Tarang.

Two execution modes, chosen by STORAGE_MODE (process configuration, read where it is needed; never per request input):

  local   (default; unset or "local")  today's behaviour exactly: one process-wide store (api.deps.get_store()).
  hosted  ("hosted")                   one workspace per request: authenticated membership -> trusted directory record
                                       -> production SqlStore.for_workspace on the shared runtime engine.
  anything else                        InvalidExecutionMode: never a silent fallback to local.

HOSTED IS NOT AVAILABLE in this batch. Ordinary startup (api.main.lifespan) refuses STORAGE_MODE=hosted, and the only
other way in, activate_hosted(), is closed by HOSTED_ACTIVATION_ENABLED = False: a code constant (not configuration)
that Batch 5.4 opens once authentication and membership enforcement exist. Controlled tests open it explicitly, on
their own isolated runtime. Neither a resolver object nor anything a client sends can open it.

Request flow in hosted mode (WorkspaceContextMiddleware, pure ASGI, so the context is visible to sync and async routes,
run_in_threadpool, BackgroundTasks and explicitly copied contexts):
  1. no active HostedRuntime on this app (startup not done, failed, or shut down) -> 503, nothing runs;
  2. the route must be on HOSTED_ROUTES (read-only routes that depend only on the workspace store) -> else 403 before
     the route runs, so nothing that needs global state, authentication, contacts or delivery safeguards can start;
  3. MembershipResolver.resolve(request) -> a WorkspaceRef (5.4: the authenticated principal's workspace). The client
     never names a schema; a workspace id in a header or query means nothing here;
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
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Optional, Protocol, runtime_checkable

from sqlalchemy import inspect as sa_inspect
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from api.store_sql import (RUNTIME_ENGINE, SchemaMismatchError, SqlStore, WorkspaceSchema, check_schema, metadata,
                           require_engine_role)

log = logging.getLogger(__name__)

MODE_ENV = "STORAGE_MODE"

# Closed until Batch 5.4 (authentication + membership enforcement). A code constant on purpose: no environment
# variable, file or request can open it. Tests that need a hosted app patch it for their own isolated runtime.
HOSTED_ACTIVATION_ENABLED = False

# MANDATORY before this gate may be opened for real (recorded here because hosted activation is enforced here). Each
# entry names the batch that owns it. Local PoCs and the 5.3 acceptance runs do NOT complete any of them.
HOSTED_ACTIVATION_REQUIREMENTS = (
    "5.4: persistent account authentication and verified workspace membership authorization (MembershipResolver)",
    "5.4/5.5: a persistent WorkspaceDirectory (control-plane registry)",
    "5.5: versioned migrations for workspace schemas (create_all is not a migration mechanism), the workspace "
    "lifecycle, and invalidation of SqlStoreResolver's per-process verified-schema cache",
    "5.7: atomic approvals, recipient binding and delivery safeguards, approval settlement and concurrency",
    "5.7 (mandatory): an independent hosted guard in api.approvals.decide. It is unreachable in hosted mode today (not "
    "on HOSTED_ROUTES, the WhatsApp button path refuses, no scope means WorkspaceContextMissing), but if it were "
    "reached inside a hosted scope in cloud mode it would commit the decision and a 'sending' delivery claim before "
    "the send itself is refused",
    "5.8: trusted production agent identity binding (workspace-scoped business identity for agent runs and owner "
    "notifications) before agent routes open",
    "5.8: single-flight cold workspace-schema verification",
    "5.8: bounded statement execution, end-to-end request deadlines, driver/network interruption handling",
    "5.8: request-worker shutdown safety beyond workspace resolution: HostedRuntime.close() drains resolutions only; "
    "route code that already holds a store can keep using it after a native cancellation",
    "5.8: durable execution and restart recovery",
    "5.10: deployment-level graceful shutdown (stop accepting and drain requests before HostedRuntime.close())",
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


@dataclass(frozen=True)
class WorkspaceRef:
    """A workspace id produced by the MEMBERSHIP resolver for an authenticated principal (5.4). Never parsed from a
    client-chosen header, query, cookie or body by this module."""
    workspace_id: str

    def __post_init__(self):
        if not isinstance(self.workspace_id, str) or not _WORKSPACE_ID_RE.fullmatch(self.workspace_id):
            raise WorkspaceAccessRefused("workspace access refused")


@dataclass(frozen=True)
class WorkspaceConfig:
    """Per-workspace business identity. Immutable; never shared mutable state; never read from the process env in
    hosted mode. Owner PRIVILEGES in hosted mode come from authentication (5.4), never from matching this phone."""
    owner_phone: str = ""
    unit_name: Optional[str] = None


ACTIVE = "active"


@dataclass(frozen=True)
class WorkspaceRecord:
    """What the trusted server-side directory knows about one workspace. schema must already be a WorkspaceSchema
    (validated syntax); being in the directory is what makes it trusted, not its spelling."""
    workspace_id: str
    schema: WorkspaceSchema
    config: WorkspaceConfig = WorkspaceConfig()
    state: str = ACTIVE

    def __post_init__(self):
        if not isinstance(self.workspace_id, str) or not _WORKSPACE_ID_RE.fullmatch(self.workspace_id):
            raise TypeError("invalid workspace id in a directory record")
        if not isinstance(self.schema, WorkspaceSchema):
            raise TypeError("a directory record needs a WorkspaceSchema, not a string")
        if not isinstance(self.config, WorkspaceConfig):
            raise TypeError("a directory record needs a WorkspaceConfig")


@dataclass(frozen=True)
class HostedRequest:
    """The read-only request facts a membership resolver may use (5.4: session cookie / bearer verification)."""
    method: str
    path: str
    headers: tuple


@runtime_checkable
class MembershipResolver(Protocol):
    """5.4: authenticate the request and return the workspace the principal is a verified member of, or None."""

    def resolve(self, request: HostedRequest) -> Optional[WorkspaceRef]: ...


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
    missing = set(metadata.tables) - set(insp.get_table_names(schema=workspace.name))
    if missing:
        raise WorkspaceUnavailable("workspace unavailable")
    check_schema(engine, workspace.name)  # every table now exists: columns and CHECK constraints, explicit schema


class SqlStoreResolver:
    """Production store resolution: SqlStore.for_workspace on the shared RUNTIME engine (never the admin engine).
    Before first use each schema must pass verify_workspace_complete (exists, every store table present, compatible);
    otherwise WorkspaceUnavailable, and nothing is ever created or repaired. No connection is held between requests.

    KNOWN LIMITATION (until versioned migrations, D3): a schema that passed is remembered for the life of this
    resolver (per process) and not re-checked, so a schema changed or dropped later is only caught by the failing
    statement itself. A migration mechanism must invalidate this cache (or version-stamp workspaces)."""

    def __init__(self, runtime_engine, *, verify: Optional[Callable[[Any, WorkspaceSchema], None]] = None):
        require_engine_role(runtime_engine, RUNTIME_ENGINE)
        self._engine = runtime_engine
        self._verify = verify or verify_workspace_complete
        self._verified: set = set()
        self._lock = threading.Lock()

    def store_for(self, record: WorkspaceRecord):
        ws = record.schema
        with self._lock:
            known = ws in self._verified
        if not known:
            try:
                self._verify(self._engine, ws)
            except SchemaMismatchError:
                log.error("workspace %s refused: its schema does not match this version", record.workspace_id)
                raise WorkspaceUnavailable("workspace unavailable") from None
            with self._lock:
                self._verified.add(ws)
        return SqlStore.for_workspace(self._engine, ws, owner_phone=record.config.owner_phone)


# ---------------------------------------------------------------- the request-scoped context
class WorkspaceScope:
    """One request's workspace: fixed identity, one store, its config. Closed when the request ends."""
    __slots__ = ("workspace_id", "schema", "store", "config", "_open")

    def __init__(self, workspace_id: str, schema: WorkspaceSchema, store, config: WorkspaceConfig):
        self.workspace_id, self.schema, self.store, self.config = workspace_id, schema, store, config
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

    def resolve(self, runtime: "HostedRuntime", request: "HostedRequest") -> Optional[WorkspaceScope]:
        with self._lock:
            if self._abandoned:
                return None
        scope = runtime.open_scope(request)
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
                 owner=None):
        for obj, proto, what in ((membership, MembershipResolver, "membership resolver"),
                                 (directory, WorkspaceDirectory, "workspace directory"),
                                 (stores, StoreResolver, "store resolver")):
            if not isinstance(obj, proto):
                raise TypeError(f"HostedRuntime needs a {what}")
        self._membership, self._directory, self._stores, self._owner = membership, directory, stores, owner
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

    def open_scope(self, request: HostedRequest) -> WorkspaceScope:
        """membership -> directory -> store. Blocking (5.4/5.5 resolvers may query a database): run it off the event
        loop. Every failure is WorkspaceAccessRefused / WorkspaceUnavailable with a generic message. Counted as in
        flight from before the first resolver call until it returns or raises (close() drains on that count); refused
        once close() has begun, and no scope is handed out if close() began while it was resolving."""
        self._begin_resolution()
        try:
            ref = self._membership.resolve(request)
            if not isinstance(ref, WorkspaceRef):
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
            return WorkspaceScope(record.workspace_id, record.schema, store, record.config)
        finally:
            self._end_resolution()


_APP_STATE_KEY = "udyog_hosted_runtime"


def require_hosted_activation() -> None:
    if not HOSTED_ACTIVATION_ENABLED:
        raise HostedModeUnavailable("hosted mode is not available until authentication and workspace membership "
                                    "are implemented")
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
    """api.main's normal startup in hosted mode: always unavailable in this batch, whatever the test gate says."""
    raise HostedModeUnavailable("STORAGE_MODE=hosted is not available yet: hosted mode needs authentication and "
                                "workspace membership (Batch 5.4). Unset STORAGE_MODE to run locally.")


# ---------------------------------------------------------------- hosted route allowlist
_SEG = r"[^/]+"
# (method, path regex, needs_workspace). Read-only routes whose only dependency is the workspace store (and the pure
# engine). Everything else is refused in hosted mode before the route runs: agent runs, provider calls (LLM, STT,
# market), WhatsApp webhook and sends, manual links and contacts, approvals and settlement, assisted imports,
# simulation, capabilities (process-global switches), settings and rate decisions (need 5.4 owner authorization).
HOSTED_ROUTES: tuple = tuple((m, re.compile(p), ws) for m, p, ws in (
    ("GET", r"/health", False),
    ("GET", r"/rates", True),
    ("GET", r"/parties", True),
    ("GET", r"/enquiries", True),
    ("GET", rf"/enquiries/{_SEG}/result", True),
    ("GET", rf"/enquiries/{_SEG}/price", True),
    ("GET", r"/runs", True),
    ("GET", rf"/runs/{_SEG}/steps", True),
    ("GET", r"/owner/outbox", True),
    ("GET", r"/settings", True),
    ("GET", r"/alerts", True),
    ("GET", r"/approvals", True),
    ("GET", r"/quotes", True),
))


def compile_routes(spec) -> tuple:
    """[(method, path regex, needs_workspace)] -> the compiled form HOSTED_ROUTES uses."""
    return tuple((m, re.compile(p), bool(ws)) for m, p, ws in spec)


def hosted_route(method: str, path: str, routes: tuple = HOSTED_ROUTES) -> Optional[bool]:
    """None = refused in hosted mode; otherwise whether the route needs a workspace."""
    for m, rx, needs_ws in routes:
        if m == method and rx.fullmatch(path):
            return needs_ws
    return None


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


class WorkspaceContextMiddleware:
    """Pure ASGI. Local mode: passes every request through untouched (and refuses a stray workspace context).
    Hosted mode: the flow in the module docstring; the scope is reset and closed in `finally`, so success, errors and
    cancellation all end the request's workspace authority. No database connection is held by the scope itself."""

    def __init__(self, app, *, routes: Optional[tuple] = None):
        self.app = app
        self.routes = HOSTED_ROUTES if routes is None else tuple(routes)  # api.main uses the default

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
        needs_ws = hosted_route(scope.get("method", ""), scope.get("path", ""), self.routes)
        if needs_ws is None:
            return await _reply(scope, receive, send, 403, NOT_IN_HOSTED)
        if _CURRENT.get() is not None:  # a context can only come from this middleware; one must never be inherited
            log.error("request refused: an inherited workspace context was found")
            return await _reply(scope, receive, send, 500, MISCONFIGURED)
        if not needs_ws:
            return await self.app(scope, receive, send)
        request = HostedRequest(scope.get("method", ""), scope.get("path", ""), tuple(scope.get("headers") or ()))
        handoff = _ScopeHandoff()
        try:
            try:
                await run_in_threadpool(handoff.resolve, runtime, request)
            except BaseException:
                handoff.abandon()  # no result taken (cancelled or failed): a scope produced for us is closed
                raise
        except (WorkspaceAccessRefused, HostedModeUnavailable):
            return await _reply(scope, receive, send, 403, ACCESS_REFUSED)
        except WorkspaceUnavailable:
            return await _reply(scope, receive, send, 503, WORKSPACE_UNAVAILABLE)
        except Exception as e:  # noqa: BLE001 - resolver errors may quote identities or SQL: type only
            log.error("workspace resolution failed (%s)", type(e).__name__)
            return await _reply(scope, receive, send, 503, WORKSPACE_UNAVAILABLE)
        ws_scope = handoff.take()  # no await since the resolution returned: nothing can cancel us before this
        if ws_scope is None:
            log.error("workspace resolution returned no scope")
            return await _reply(scope, receive, send, 503, WORKSPACE_UNAVAILABLE)
        token = _CURRENT.set(ws_scope)
        try:
            await self.app(scope, receive, send)
        finally:
            _CURRENT.reset(token)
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

    app.add_exception_handler(HostedOperationRefused, refused)
    for exc in (WorkspaceContextMissing, WorkspaceContextClosed, WorkspaceContextConflict, HostedModeUnavailable):
        app.add_exception_handler(exc, no_context)
    app.add_exception_handler(InvalidExecutionMode, bad_mode)

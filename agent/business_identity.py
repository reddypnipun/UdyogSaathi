"""The business identity (unit name) written in messages to buyers and suppliers. OWNER: Tarang (Batch 5.3c.2, agent-side
work done on Pallavi's behalf with permission).

Local execution keeps today's behaviour exactly: UNIT_NAME is read from the environment on every use, with the same
normalisation and the same error texts as before.

Workspace (hosted) execution must name the business of the workspace it runs for. The trusted invocation that runs the
agent for a workspace binds that workspace's identity with bind_business_identity() (or run_with_business_identity(),
which also refuses to START without a usable identity). A bound identity is authoritative: the environment is never
consulted while one is bound, even if it is missing or invalid (then the action is refused, fail closed).

An UNBOUND identity is NOT taken as proof of local execution. The environment is used only when all of these hold:
  1. no binding exists in this context (a binding that has ended is never "no binding": it refuses);
  2. the store the tool writes to is not a workspace store (a store whose `schema` names a workspace, as
     api.store_sql.SqlStore.for_workspace stores do: duck-typed, so the agent never imports the API);
  3. the process is in local mode: STORAGE_MODE unset or exactly "local" (the same strict rule as
     api.workspace_context.execution_mode; "hosted" or anything else refuses the fallback).
So a workspace store, or a hosted / misconfigured process, without a binding fails closed instead of silently writing
the process-global UNIT_NAME into a workspace's messages.

Scope: a binding lives in a ContextVar, restored with its token (normal exit, exception, nesting). Threads and tasks see
only their own context: a plain thread sees no binding; contextvars.copy_context() (or
api.workspace_context.bind_to_current_context) carries it explicitly. When the binding's block ends the binding is
CLOSED, so a copied context used afterwards (detached work) refuses instead of keeping the name.

This module does not authorise anything. It only makes sure that a run which was given a workspace's identity cannot
use another one, or the process-wide one. Who may run the agent for a workspace is decided by the hosted boundary
(authentication and membership, Batch 5.4), which stays closed (api.workspace_context.HOSTED_ACTIVATION_ENABLED).
Nothing here writes os.environ.
"""
from __future__ import annotations

import contextvars
import os
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Iterator, Optional, TypeVar

UNIT_NAME_ENV = "UNIT_NAME"
UNIT_NAME_MAX = 80
MODE_ENV = "STORAGE_MODE"  # api.workspace_context.MODE_ENV (the agent does not import the API)

# Local (environment) texts: unchanged from action_tools.unit_name before Batch 5.3c.2.
LOCAL_MISSING = ("UNIT_NAME (the business name written in messages to buyers and suppliers) is not configured; "
                 "ask the owner to set it in the server configuration")
LOCAL_INVALID = (f"UNIT_NAME is not a usable business name (one line, at most {UNIT_NAME_MAX} characters, no "
                 "control characters); ask the owner to fix the server configuration")
# Workspace texts: never point at the server configuration (a workspace never uses it).
WORKSPACE_MISSING = ("the business name for this workspace (written in messages to buyers and suppliers) is not "
                     "configured; ask the owner to set it for this workspace")
WORKSPACE_INVALID = (f"the business name for this workspace is not usable (one line, at most {UNIT_NAME_MAX} "
                     "characters, no control characters); ask the owner to fix it for this workspace")
ENDED = ("the business name given to this run is no longer valid here (this work runs after its run ended); "
         "nothing is drafted")
MISMATCH = "the business name given to this run belongs to another workspace; nothing is drafted"
UNBOUND_WORKSPACE = "no business name was given to this workspace run; nothing is drafted"
UNBOUND_NOT_LOCAL = ("no business name was given to this run, and outside local mode the server configuration is "
                     "never used for it; nothing is drafted")

T = TypeVar("T")


class BusinessIdentityError(RuntimeError):
    """Base class. Messages never carry the name or the workspace."""


class BusinessIdentityUnavailable(BusinessIdentityError):
    """run_with_business_identity: the identity is missing or unusable, so the run is not started."""


class BusinessIdentityConflict(BusinessIdentityError):
    """A nested binding would switch to another workspace."""


@dataclass(frozen=True)
class BusinessIdentity:
    """One workspace's trusted business identity. `workspace` is the trusted workspace key the identity belongs to (the
    workspace schema name, as the trusted directory record holds it); `unit_name` is the name written in messages
    (None or blank = not configured). Built by trusted server code, never from client input."""
    workspace: str
    unit_name: Optional[str] = None
    city: Optional[str] = None  # the workshop's self-declared city (inbound-freight route matching)


class _Binding:
    """One bind_business_identity() block. Closed when the block ends; a context copied earlier still holds the object
    but sees it closed."""
    __slots__ = ("identity", "_open")

    def __init__(self, identity: BusinessIdentity):
        self.identity, self._open = identity, True

    @property
    def open(self) -> bool:
        return self._open

    def close(self) -> None:
        self._open = False


_BINDING: contextvars.ContextVar[Optional[_Binding]] = contextvars.ContextVar("udyog_business_identity", default=None)


def _checked(raw) -> tuple[Optional[str], Optional[str]]:
    """(name, None), or (None, "missing" | "invalid"). The rule UNIT_NAME always had: stripped, non-empty, one line,
    at most UNIT_NAME_MAX characters, no control or line/paragraph separator characters."""
    v = (raw if isinstance(raw, str) else "").strip()
    if not v:
        return None, "missing"
    if len(v) > UNIT_NAME_MAX or any(unicodedata.category(c)[0] == "C" or unicodedata.category(c) in ("Zl", "Zp")
                                     for c in v):
        return None, "invalid"
    return v, None


def _workspace_ok(key) -> bool:
    return isinstance(key, str) and bool(key) and key == key.strip()


def local_mode(env=None) -> bool:
    """STORAGE_MODE unset or exactly "local". Anything else (hosted, blank, a typo) is not local."""
    raw = (os.environ if env is None else env).get(MODE_ENV)
    return raw is None or raw == "local"


def store_workspace(store) -> Optional[str]:
    """The workspace a store writes to (a workspace store's `schema`), or None for a local store."""
    ws = getattr(store, "schema", None) if store is not None else None
    return ws if isinstance(ws, str) and ws else None


def current_identity() -> Optional[BusinessIdentity]:
    """The identity bound in this context and still open, else None (for inspection and tests)."""
    b = _BINDING.get()
    return b.identity if b is not None and b.open else None


def current_unit_name(store=None) -> tuple[Optional[str], Optional[str]]:
    """(the business name, None) or (None, why it cannot be used): the contract of action_tools.unit_name().
    `store`: the store the caller is about to write to or verify against (checked against the binding)."""
    binding = _BINDING.get()
    ws = store_workspace(store)
    if binding is not None:  # authoritative: the environment is never consulted
        if not binding.open:
            return None, ENDED
        identity = binding.identity
        if not _workspace_ok(identity.workspace) or (ws is not None and identity.workspace != ws):
            return None, MISMATCH
        name, problem = _checked(identity.unit_name)
        if problem:
            return None, WORKSPACE_MISSING if problem == "missing" else WORKSPACE_INVALID
        return name, None
    if ws is not None:
        return None, UNBOUND_WORKSPACE
    if not local_mode():
        return None, UNBOUND_NOT_LOCAL
    name, problem = _checked(os.getenv(UNIT_NAME_ENV))  # local: exactly the pre-5.3c.2 behaviour
    if problem:
        return None, LOCAL_MISSING if problem == "missing" else LOCAL_INVALID
    return name, None


@contextmanager
def bind_business_identity(identity: BusinessIdentity, *, allow_switch: bool = False) -> Iterator[BusinessIdentity]:
    """Bind `identity` for the block; always restore the previous binding (token reset in finally) and close this one.
    Nesting another workspace is refused unless allow_switch (trusted internal code only). A missing or invalid name
    may be bound: every use then refuses (fail closed), it never falls back to the environment."""
    if not isinstance(identity, BusinessIdentity):
        raise TypeError("bind_business_identity needs a BusinessIdentity")
    outer = _BINDING.get()
    if (outer is not None and outer.open and outer.identity.workspace != identity.workspace
            and not allow_switch):
        raise BusinessIdentityConflict("a nested business identity may not switch workspace")
    binding = _Binding(identity)
    token = _BINDING.set(binding)
    try:
        yield identity
    finally:
        binding.close()
        _BINDING.reset(token)


def run_with_business_identity(identity: BusinessIdentity, fn: Callable[..., T], /, *args, **kwargs) -> T:
    """The explicit boundary for a workspace agent run: refuses to START (BusinessIdentityUnavailable, nothing has
    run) unless `identity` is a BusinessIdentity with a workspace key and a usable name; then runs fn(*args, **kwargs)
    with it bound, and unbinds it however fn ends."""
    if not isinstance(identity, BusinessIdentity) or not _workspace_ok(identity.workspace) \
            or _checked(identity.unit_name)[1]:
        raise BusinessIdentityUnavailable("this workspace has no usable business name; the run was not started")
    with bind_business_identity(identity):
        return fn(*args, **kwargs)

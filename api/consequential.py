"""Authorization for hosted consequential writes (Batch 5.7/5.8). OWNER: Tarang.

PRODUCTION PATH (PostgreSQL): authorized_write -> api.authorization_sql. The authority check, its row locks and the
workspace write are ONE PostgreSQL transaction (see that module). Everything below describes the TWO-transaction
fence, which remains only for (a) control-schema writes that use fence.conn directly (agent admission and
cancellation: genuinely one control transaction) and (b) the offline SQLite test databases, where the control plane
and the workspace are separate files and one transaction is impossible. Hosted mode never runs on SQLite.

--- the two-transaction fence (offline / control-only use) ---

A consequential workspace write (an owner decision, a recipient attestation, a manual-delivery transition, an agent
job's write) must not commit after the authority behind it was withdrawn. HTTP-time authentication alone cannot promise
that: a revocation can commit between the check and the write.

TWO TRANSACTIONS, NOT ONE. The authority lives in the control schema (control role); the write goes to a workspace
schema (runtime role). Neither role may touch the other's tables, so this is NOT a single atomic transaction:

    control transaction (control role):  users -> sessions -> workspaces rows locked FOR SHARE, membership read,
                                         authority checked; its transaction identity recorded
        workspace transaction (runtime role):  ... writes ...
            held()   PRE-COMMIT:  the SAME control transaction is still open (fail -> workspace ROLLBACK, refused)
        COMMIT (workspace)
        held()       POST-COMMIT: the SAME control transaction is STILL open
    control transaction ends (it wrote nothing; rolled back)

Row locks are released only when their transaction ends. If the same control transaction (same txid) answers after the
workspace COMMIT, its locks were held continuously from the authority check through that COMMIT: every revocation path
takes a conflicting lock on one of those rows (a password reset or status change locks `users` FOR UPDATE and updates
`sessions`; logout updates `sessions`; suspension, retirement and membership removal lock `workspaces` FOR UPDATE), so
it either committed before the check (refused) or waited until after the workspace COMMIT. That is the guarantee, and
it is verified per write, not assumed.

If the control connection is lost (server-side termination, a pooler or network failure, an idle-in-transaction
timeout) its locks vanish and a revocation can commit while the workspace transaction is still open:
  * lost before the pre-commit check: the workspace write rolls back (ConsequentialRefused);
  * lost in the short window between the pre-commit check and the end of the post-commit check: the write HAS
    committed and the ordering against a concurrent revocation is unknown. This is reported, never hidden:
    AuthorizationUnconfirmed (a ConsequentialRefused) is raised and the callers compensate in the restrictive direction
    (an authorization is invalidated, an attestation withdrawn, a link withheld, an agent attempt stopped). Closing that
    window entirely needs the authority and the write in ONE transaction (an architectural change: escalated, see
    HOSTED_ACTIVATION_REQUIREMENTS).

Lock order is fixed (users, sessions, workspaces); admin writers lock users before sessions, and workspaces alone, so no
cycle exists. Waits are bounded on PostgreSQL (SET LOCAL lock_timeout / statement_timeout); a timeout, deadlock, lost
connection or any database error before the workspace commit is fail-closed (ConsequentialRefused, nothing written).
No network, provider or LLM call may run inside the fence (it is a short database critical section only).
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Callable, Iterator, Optional

from sqlalchemy import and_, select, text
from sqlalchemy.exc import SQLAlchemyError

from api import control_plane as cp
from api import workspace_context as wc

log = logging.getLogger(__name__)
LOCK_TIMEOUT_MS = 2000
STATEMENT_TIMEOUT_MS = 5000


class ConsequentialRefused(Exception):
    """Generic: the reason (revoked, suspended, lock timeout, database error) is never reflected to the client."""


class ConcurrentChange(ConsequentialRefused):
    """A concurrent change to a row this write reads or locks (serialization failure / deadlock): NOTHING was
    written; the owner reviews again and retries."""


class AuthorizationUnconfirmed(ConsequentialRefused):
    """The workspace write COMMITTED but the control transaction holding the authority could not be shown to have
    survived that commit. Callers must compensate restrictively and report it; it is never a success."""


def bound_waits(conn) -> None:
    """PostgreSQL: bound every lock wait and statement in this transaction (SET LOCAL: transaction-scoped, so it is
    safe through a transaction-mode pooler). Other dialects (offline SQLite) have nothing to bound."""
    if conn.dialect.name == "postgresql":
        conn.execute(text(f"SET LOCAL lock_timeout = {int(LOCK_TIMEOUT_MS)}"))
        conn.execute(text(f"SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}"))


def _share(q, conn):
    return q.with_for_update(read=True) if conn.dialect.name == "postgresql" else q


def _identity(conn):
    """The open control transaction's identity: PostgreSQL txid (assigned here; the transaction writes nothing).
    Through a transaction-mode pooler the server connection is pinned for the whole transaction, so the same txid
    answering later proves the same transaction, and therefore its locks, is still alive."""
    if conn.dialect.name == "postgresql":
        return conn.execute(text("SELECT txid_current()")).scalar_one()
    return conn.execute(text("SELECT 1")).scalar_one()


class Fence:
    """The open control transaction of one fenced write. held() proves it (and its locks) is still alive."""

    def __init__(self, conn, identity):
        self.conn, self._identity = conn, identity
        self.workspace_committed = False

    def held(self) -> None:
        try:
            alive = _identity(self.conn) == self._identity
        except SQLAlchemyError:
            alive = False
        if not alive:
            raise ConsequentialRefused("authorization unavailable")


@contextmanager
def owner_fence(control: cp.ControlPlane, scope: wc.WorkspaceScope, *, capability: str = wc.DECIDE,
                clock: Callable = cp.utc_now) -> Iterator[Fence]:
    """Hold the principal's authority (account, session, workspace state and kind, membership role/capability) locked
    for the duration of the block. Use fenced_write for a workspace write; a control-schema write may use fence.conn
    directly (then it IS one transaction with the authority check)."""
    if not isinstance(control, cp.ControlPlane) or not isinstance(scope, wc.WorkspaceScope) or not scope.active:
        raise ConsequentialRefused("authorization unavailable")
    p = scope.principal
    if (p is None or p.workspace_id != scope.workspace_id or not p.session_key or not p.has(capability)):
        raise ConsequentialRefused("authorization unavailable")
    try:
        conn = control.engine.connect()
    except SQLAlchemyError:
        raise ConsequentialRefused("authorization unavailable") from None
    try:
        try:
            conn.begin()
            bound_waits(conn)
            u = conn.execute(_share(select(cp.users.c.status, cp.users.c.credential_version)
                                    .where(cp.users.c.user_id == p.user_id), conn)).first()
            s = conn.execute(_share(select(cp.sessions.c.user_id, cp.sessions.c.credential_version,
                                           cp.sessions.c.selected_workspace_id, cp.sessions.c.revoked_at,
                                           cp.sessions.c.idle_expires_at, cp.sessions.c.absolute_expires_at)
                                    .where(cp.sessions.c.session_key == p.session_key), conn)).first()
            w = conn.execute(_share(select(cp.workspaces.c.state, cp.workspaces.c.kind, cp.workspaces.c.schema_name,
                                           cp.workspaces.c.schema_version)
                                    .where(cp.workspaces.c.workspace_id == scope.workspace_id), conn)).first()
            m = conn.execute(select(cp.memberships.c.role).where(and_(
                cp.memberships.c.user_id == p.user_id, cp.memberships.c.workspace_id == scope.workspace_id))).first()
            now = clock()  # read AFTER the locks are held (a wait never decides on a stale time)
            if not _authorized(u, s, w, m, p.user_id, scope, capability, now):
                raise ConsequentialRefused("authorization changed")
            fence = Fence(conn, _identity(conn))
        except SQLAlchemyError:
            raise ConsequentialRefused("authorization unavailable") from None
        try:
            yield fence
        except SQLAlchemyError:
            raise ConsequentialRefused("authorization unavailable") from None
    finally:
        _end(conn)


def _end(conn) -> None:
    """End the control transaction (it wrote nothing): rollback and return the connection. A failure here changes
    nothing that was already decided (the outcome was confirmed, or refused, before)."""
    try:
        conn.close()
    except Exception as exc:  # noqa: BLE001 - type only; the connection is discarded by the pool
        log.warning("control transaction could not be closed cleanly (%s)", type(exc).__name__)


@contextmanager
def fenced_write(fence: Fence, store) -> Iterator:
    """One workspace write transaction under an open fence: pre-commit held() (else rollback), COMMIT, post-commit
    held() (else AuthorizationUnconfirmed: the write stands and the caller must compensate)."""
    with store._write() as conn:  # noqa: SLF001 - the store's own mapped transaction
        yield conn
        fence.held()  # PRE-COMMIT: raising here rolls the workspace transaction back
    fence.workspace_committed = True
    try:
        fence.held()  # POST-COMMIT: the same control transaction (and its locks) outlived the workspace COMMIT
    except ConsequentialRefused:
        log.error("a fenced workspace write committed but its authorization could not be confirmed")
        raise AuthorizationUnconfirmed("authorization unconfirmed") from None


_ISOLATION = (None, "REPEATABLE READ")


@contextmanager
def authorized_write(control: cp.ControlPlane, scope: wc.WorkspaceScope, store, *, capability: str,
                     clock: Callable = cp.utc_now, isolation: Optional[str] = None) -> Iterator:
    """ONE consequential workspace write transaction that commits only under valid authority.

    PostgreSQL: the FIRST statement is udyog_authz.owner_write (locks the account, session and workspace rows for the
    rest of THIS transaction and checks the membership role); refused -> nothing written; the write commits with the
    locks. `now` is the application clock read immediately before the call (lock waits are bounded to
    LOCK_TIMEOUT_MS). isolation="REPEATABLE READ": every read of the transaction sees one snapshot.
    Other dialects (offline tests only): the verified two-transaction fence (owner_fence + fenced_write)."""
    if isolation not in _ISOLATION:
        raise ValueError("unsupported isolation level")
    if not isinstance(scope, wc.WorkspaceScope) or not scope.active:
        raise ConsequentialRefused("authorization unavailable")
    p = scope.principal
    if (p is None or p.workspace_id != scope.workspace_id or not p.session_key or not p.has(capability)):
        raise ConsequentialRefused("authorization unavailable")
    if store.engine.dialect.name != "postgresql":
        with owner_fence(control, scope, capability=capability, clock=clock) as fence, \
                fenced_write(fence, store) as conn:
            yield conn
        return
    from api import authorization_sql as az
    try:
        az.ensure_ready(store.engine)
    except (az.AuthorizationUnavailable, SQLAlchemyError):
        log.error("hosted consequential writes refused: atomic authorization is not installed as required")
        raise ConsequentialRefused("authorization unavailable") from None
    try:
        with store._write(isolation_level=isolation) as conn:  # noqa: SLF001 - the store's own mapped transaction
            bound_waits(conn)
            if not az.owner_write(conn, user_id=p.user_id, session_key=p.session_key,
                                  workspace_id=scope.workspace_id, schema_name=scope.schema.name, kind=scope.kind,
                                  capability=capability, now=clock()):
                raise ConsequentialRefused("authorization changed")
            yield conn
    except SQLAlchemyError as e:
        if getattr(getattr(e, "orig", None), "sqlstate", None) in _CONFLICT_STATES:
            raise ConcurrentChange("changed concurrently") from None
        raise ConsequentialRefused("authorization unavailable") from None


_CONFLICT_STATES = ("40001", "40P01")  # serialization failure (REPEATABLE READ), deadlock: rolled back, retry


def _authorized(u, s, w, m, user_id: str, scope: wc.WorkspaceScope, capability: str, now) -> bool:
    if u is None or s is None or w is None or m is None:
        return False
    return (u.status == "active" and s.user_id == user_id and s.credential_version == u.credential_version
            and s.selected_workspace_id == scope.workspace_id and s.revoked_at is None
            and cp.aware(s.idle_expires_at) > now and cp.aware(s.absolute_expires_at) > now
            and w.state == cp.ACTIVE and w.kind == scope.kind and w.schema_name == scope.schema.name
            and w.schema_version == cp.WORKSPACE_SCHEMA_VERSION
            and capability in wc.ROLE_CAPABILITIES.get(m.role, frozenset()))


def clock_of(authenticator) -> Callable:
    """The authenticator's decision clock when it has one (tests pin it), else UTC now."""
    c: Optional[Callable] = getattr(authenticator, "_clock", None)
    return c if callable(c) else cp.utc_now

"""Atomic hosted authorization: authority locks and the consequential workspace write in ONE PostgreSQL transaction.
OWNER: Tarang. Batch 5.7/5.8 architectural correction (replaces the two-transaction fence for PostgreSQL).

The control schema (accounts, sessions, memberships, workspaces, agent jobs) and every workspace schema live in the
same database, but the workspace RUNTIME role has no privilege on the control schema (verified at startup by
api.control_plane.check_runtime_exclusion) and must not get any. The authority check therefore runs through two
narrowly defined SECURITY DEFINER functions in a separate schema, `udyog_authz`:

    workspace transaction (runtime role, one PostgreSQL transaction)
        SELECT udyog_authz.owner_write(...)  or  udyog_authz.job_write(...)    <- FIRST statement
            (as the control-schema owner: users -> sessions -> workspaces, or users -> workspaces -> agent_jobs,
             rows locked FOR SHARE,
             membership read, every condition checked; returns only a boolean / a fixed verdict word)
        ... the consequential workspace writes ...
    COMMIT   (the authority row locks are released HERE, with the write, and not before)

Row locks taken inside a function belong to the calling TRANSACTION, whatever role the function runs as. Every
revocation path takes a conflicting lock on one of the locked rows (password reset / status change: users FOR
UPDATE; logout: UPDATE sessions; suspension, retirement, membership removal: workspaces FOR UPDATE; job takeover,
recovery, cancellation: agent_jobs FOR UPDATE), so a revocation either committed before the check (the check fails,
nothing is written) or waits until this transaction has committed or rolled back. A lost connection ends the whole
transaction: the locks and the uncommitted write go together. There is no second transaction and no window.

EVERY authority row the functions read is locked FOR SHARE, the membership row included. This is what makes the check
correct at both isolation levels: at READ COMMITTED each statement of the function takes a fresh snapshot (so a
statement after a lock wait sees what the waited-for revocation committed); at REPEATABLE READ (approval decisions and
links) the snapshot is fixed at the first statement, but locking a row that was updated or deleted after that snapshot
raises a serialization failure (40001 -> ConcurrentChange, nothing written). An authority fact is therefore either
current or the write fails; a stale unlocked read cannot authorize anything.

Hardening (verified exactly by verify_authorization, run by ensure_ready before the first consequential write on a
runtime engine; any drift = every consequential write refused):
  * owner: the owner of the control schema, which must NOT be a superuser or BYPASSRLS (install refuses otherwise);
  * SECURITY DEFINER with `SET search_path = pg_catalog, pg_temp`; every relation schema-qualified; static SQL only
    (no EXECUTE, no dynamic identifiers); arguments are compared by equality, never interpolated;
  * the function bodies are fixed text in this module and compared character for character with pg_proc.prosrc;
  * EXECUTE revoked from PUBLIC and granted to the workspace runtime role only; schema USAGE likewise; nobody but the
    owner may CREATE in `udyog_authz`; the runtime role still has NO privilege on `udyog_control`;
  * outputs are a boolean (owner_write) or one of ok / lease / cancelled / authority / effects (job_write): no
    password hash, session, membership or other control data is ever returned.

What it is NOT: a boundary against someone holding the runtime role's credentials (they can write workspace tables
directly). It is the consistency fence that makes the APPLICATION's consequential writes commit only under valid
authority. Inputs come from trusted server state (the session-resolved principal, the directory record, the claim);
the function re-verifies each against the locked control rows and trusts none of them.

Versioning: AUTHZ_VERSION is recorded as each function's comment (the schema comment is left to the operator); install_authorization (operator, idempotent, one
transaction) creates or replaces exactly this version; verify_authorization refuses any other definition.
"""
from __future__ import annotations

import threading
import weakref
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from api import control_plane as cp

AUTHZ_SCHEMA = "udyog_authz"
AUTHZ_VERSION = "1"
AUTHZ_MARKER = f"udyogsaathi authorization v{AUTHZ_VERSION}"
INSTALL_LOCK_KEY = 7_202_605_708
SEARCH_PATH_CONFIG = "search_path=pg_catalog, pg_temp"
JOB_VERDICTS = ("ok", "lease", "cancelled", "authority", "effects")

OWNER_WRITE_ARGS = ("p_user_id text, p_session_key text, p_workspace_id text, p_schema_name text, p_kind text, "
                    "p_schema_version integer, p_roles text[], p_now timestamp with time zone")
OWNER_WRITE_BODY = """
DECLARE
    u_status text;
    u_version bigint;
    s_user text;
    s_version bigint;
    s_selected text;
    s_revoked timestamptz;
    s_idle timestamptz;
    s_absolute timestamptz;
    w_state text;
    w_kind text;
    w_schema text;
    w_version integer;
    m_role text;
BEGIN
    IF p_user_id IS NULL OR p_session_key IS NULL OR p_workspace_id IS NULL OR p_schema_name IS NULL
            OR p_kind IS NULL OR p_schema_version IS NULL OR p_roles IS NULL OR p_now IS NULL THEN
        RETURN false;
    END IF;
    SELECT u.status, u.credential_version INTO u_status, u_version
      FROM udyog_control.users u WHERE u.user_id = p_user_id FOR SHARE;
    IF NOT FOUND THEN RETURN false; END IF;
    SELECT s.user_id, s.credential_version, s.selected_workspace_id, s.revoked_at, s.idle_expires_at,
           s.absolute_expires_at
      INTO s_user, s_version, s_selected, s_revoked, s_idle, s_absolute
      FROM udyog_control.sessions s WHERE s.session_key = p_session_key FOR SHARE;
    IF NOT FOUND THEN RETURN false; END IF;
    SELECT w.state, w.kind, w.schema_name, w.schema_version INTO w_state, w_kind, w_schema, w_version
      FROM udyog_control.workspaces w WHERE w.workspace_id = p_workspace_id FOR SHARE;
    IF NOT FOUND THEN RETURN false; END IF;
    SELECT m.role INTO m_role FROM udyog_control.memberships m
     WHERE m.user_id = p_user_id AND m.workspace_id = p_workspace_id FOR SHARE;
    IF NOT FOUND THEN RETURN false; END IF;
    RETURN u_status = 'active' AND s_user = p_user_id AND s_version = u_version
       AND s_selected = p_workspace_id AND s_revoked IS NULL AND s_idle > p_now AND s_absolute > p_now
       AND w_state = 'active' AND w_kind = p_kind AND w_schema = p_schema_name AND w_version = p_schema_version
       AND m_role = ANY (p_roles);
END
"""

JOB_WRITE_ARGS = ("p_job_id text, p_token bigint, p_user_id text, p_workspace_id text, p_schema_name text, "
                  "p_schema_version integer, p_roles text[], p_now timestamp with time zone")
JOB_WRITE_BODY = """
DECLARE
    u_status text;
    j_workspace text;
    j_initiator text;
    j_token bigint;
    j_state text;
    j_lease timestamptz;
    j_cancel boolean;
    j_effects boolean;
    w_state text;
    w_schema text;
    w_version integer;
    m_role text;
BEGIN
    IF p_job_id IS NULL OR p_token IS NULL OR p_user_id IS NULL OR p_workspace_id IS NULL OR p_schema_name IS NULL
            OR p_schema_version IS NULL OR p_roles IS NULL OR p_now IS NULL THEN
        RETURN 'authority';
    END IF;
    SELECT u.status INTO u_status FROM udyog_control.users u WHERE u.user_id = p_user_id FOR SHARE;
    SELECT w.state, w.schema_name, w.schema_version INTO w_state, w_schema, w_version
      FROM udyog_control.workspaces w WHERE w.workspace_id = p_workspace_id FOR SHARE;
    SELECT j.workspace_id, j.initiated_by, j.fencing_token, j.state, j.lease_expires_at, j.cancel_requested,
           j.effects_started
      INTO j_workspace, j_initiator, j_token, j_state, j_lease, j_cancel, j_effects
      FROM udyog_control.agent_jobs j WHERE j.job_id = p_job_id FOR SHARE;
    IF NOT FOUND OR j_workspace <> p_workspace_id OR j_initiator <> p_user_id OR j_token <> p_token
            OR j_state <> 'running' OR j_lease IS NULL OR j_lease <= p_now THEN
        RETURN 'lease';
    END IF;
    IF j_cancel THEN RETURN 'cancelled'; END IF;
    SELECT m.role INTO m_role FROM udyog_control.memberships m
     WHERE m.user_id = p_user_id AND m.workspace_id = p_workspace_id FOR SHARE;
    IF u_status IS DISTINCT FROM 'active' OR w_state IS DISTINCT FROM 'active' OR w_schema IS DISTINCT FROM p_schema_name
            OR w_version IS DISTINCT FROM p_schema_version OR m_role IS NULL OR NOT (m_role = ANY (p_roles)) THEN
        RETURN 'authority';
    END IF;
    IF NOT j_effects THEN RETURN 'effects'; END IF;
    RETURN 'ok';
END
"""

FUNCTIONS = {"owner_write": (OWNER_WRITE_ARGS, "boolean", OWNER_WRITE_BODY),
             "job_write": (JOB_WRITE_ARGS, "text", JOB_WRITE_BODY)}
# Lock order (one order everywhere, no cycle with the admin writers): owner_write users -> sessions -> workspaces ->
# memberships; job_write users -> workspaces -> agent_jobs -> memberships (= JobRepository.fence + the membership
# lock). Admin writers lock users then sessions, workspaces then memberships, agent_jobs alone (claims, recovery and
# cancellation take agent_jobs and then quota rows, never users or workspaces). A deadlock is still detected by
# PostgreSQL (40P01 -> ConcurrentChange, nothing written) and every wait is bounded by bound_waits.


class AuthorizationUnavailable(RuntimeError):
    """The atomic authorization functions are missing, altered, mis-owned or mis-granted. Never a value in messages."""



def _proc_sql(name: str) -> str:
    return f"{AUTHZ_SCHEMA}.{name}({FUNCTIONS[name][0]})"


# ---------------------------------------------------------------- operator installation
def install_authorization(admin: Engine, runtime_role: str) -> str:
    """Create or replace exactly AUTHZ_VERSION in ONE transaction, as the control-schema owner (direct engine).
    Refuses a superuser or BYPASSRLS installer (a SECURITY DEFINER function must never run with those powers) and an
    installer that does not own the control schema. Grants EXECUTE and schema USAGE to `runtime_role` only."""
    from api.workspace_storage import ADMIN_ENGINE, require_engine_role, validated_role_name
    require_engine_role(admin, ADMIN_ENGINE)
    if admin.dialect.name != "postgresql":
        raise AuthorizationUnavailable("atomic authorization is PostgreSQL only")
    role = validated_role_name(runtime_role)
    with admin.connect() as c, c.begin():
        c.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": INSTALL_LOCK_KEY})
        me = c.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")).one()
        if me.rolsuper or me.rolbypassrls:
            raise AuthorizationUnavailable("refused: install as the NON-superuser control-schema owner")
        owner = c.execute(text("SELECT pg_get_userbyid(nspowner)::text FROM pg_namespace WHERE nspname = :s"),
                          {"s": cp.CONTROL_SCHEMA}).scalar()
        if owner is None or owner != c.execute(text("SELECT current_user::text")).scalar():
            raise AuthorizationUnavailable("refused: the installer must own the control schema")
        r = c.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = :r"), {"r": role}).first()
        if r is None or r.rolsuper or r.rolbypassrls:
            raise AuthorizationUnavailable("refused: the runtime role is missing, a superuser or bypasses RLS")
        existing = c.execute(text("SELECT pg_get_userbyid(nspowner)::text FROM pg_namespace WHERE nspname = :s"),
                             {"s": AUTHZ_SCHEMA}).scalar()
        if existing is not None and existing != owner:
            raise AuthorizationUnavailable("refused: an authorization schema owned by another role exists")
        q_role = _quote(c, role)
        outcome = "current" if existing is not None else "created"
        if existing is None:
            c.execute(text(f"CREATE SCHEMA {AUTHZ_SCHEMA}"))
        c.execute(text(f"REVOKE ALL ON SCHEMA {AUTHZ_SCHEMA} FROM PUBLIC"))
        for name, (args, returns, body) in FUNCTIONS.items():
            c.execute(text(
                f"CREATE OR REPLACE FUNCTION {AUTHZ_SCHEMA}.{name}({args}) RETURNS {returns} LANGUAGE plpgsql "
                f"VOLATILE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $authz${body}$authz$"))
            c.execute(text(f"REVOKE ALL ON FUNCTION {_proc_sql(name)} FROM PUBLIC"))
            c.execute(text(f"GRANT EXECUTE ON FUNCTION {_proc_sql(name)} TO {q_role}"))
            c.execute(text(f"COMMENT ON FUNCTION {_proc_sql(name)} IS '{AUTHZ_MARKER}'"))
        c.execute(text(f"GRANT USAGE ON SCHEMA {AUTHZ_SCHEMA} TO {q_role}"))
        _verify_in(c, role)
        return outcome


def _quote(c: Connection, name: str) -> str:
    return c.dialect.identifier_preparer.quote(name)


# ---------------------------------------------------------------- startup verification (exact)
_FACTS = text("""
SELECT p.proname::text AS name, pg_get_function_identity_arguments(p.oid) AS args,
       pg_get_function_result(p.oid) AS returns, p.prosrc AS body, p.prosecdef AS definer,
       l.lanname::text AS lang, p.proconfig AS config, p.proowner = n.nspowner AS owner_is_schema_owner,
       pg_get_userbyid(p.proowner)::text AS owner,
       coalesce((SELECT array_agg(a.grantee::regrole::text || ':' || a.privilege_type ORDER BY 1, 2)
                   FROM aclexplode(p.proacl) a WHERE a.grantee <> p.proowner), '{}') AS grants,
       p.proacl IS NULL AS default_acl, obj_description(p.oid, 'pg_proc') AS marker
  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace JOIN pg_language l ON l.oid = p.prolang
 WHERE n.nspname = :s
""")
_SCHEMA_FACTS = text("""
SELECT pg_get_userbyid(n.nspowner)::text AS owner,
       (SELECT pg_get_userbyid(c.nspowner)::text FROM pg_namespace c WHERE c.nspname = :cs) AS control_owner,
       (SELECT r.rolsuper OR r.rolbypassrls FROM pg_roles r WHERE r.oid = n.nspowner) AS owner_privileged,
       coalesce((SELECT array_agg(CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END
                                  || ':' || a.privilege_type ORDER BY 1)
                   FROM aclexplode(n.nspacl) a WHERE a.grantee <> n.nspowner), '{}') AS grants,
       (SELECT count(*) FROM pg_class k WHERE k.relnamespace = n.oid) AS relations,
       (SELECT count(*) FROM pg_type t WHERE t.typnamespace = n.oid AND t.typtype NOT IN ('c', 'b')) AS types
  FROM pg_namespace n WHERE n.nspname = :s
""")


def authorization_problems(c: Connection, runtime_role: str) -> list[str]:
    """Every deviation from exactly AUTHZ_VERSION as installed by install_authorization. Names checks, never values."""
    p: list[str] = []
    s = c.execute(_SCHEMA_FACTS, {"s": AUTHZ_SCHEMA, "cs": cp.CONTROL_SCHEMA}).mappings().first()
    if s is None:
        return ["the authorization schema does not exist"]
    if s["owner"] != s["control_owner"]:
        p.append("the authorization schema is not owned by the control-schema owner")
    if s["owner_privileged"]:
        p.append("the authorization owner is a superuser or bypasses row security")

    if sorted(s["grants"]) != [f"{runtime_role}:USAGE"]:
        p.append("the authorization schema's privileges are not exactly USAGE for the runtime role")
    if s["relations"] or s["types"]:
        p.append("the authorization schema contains unexpected objects")
    rows = {r["name"]: r for r in c.execute(_FACTS, {"s": AUTHZ_SCHEMA}).mappings()}
    if set(rows) != set(FUNCTIONS) or len(rows) != len(FUNCTIONS):
        p.append("the authorization functions are not exactly the expected set")
    for name, (args, returns, body) in FUNCTIONS.items():
        r = rows.get(name)
        if r is None:
            continue
        if r["args"] != args or r["returns"] != returns or r["lang"] != "plpgsql":
            p.append(f"{name}: signature differs")
        if r["body"] != body or r["marker"] != AUTHZ_MARKER:
            p.append(f"{name}: definition differs from this version")
        if not r["definer"] or list(r["config"] or []) != [SEARCH_PATH_CONFIG]:
            p.append(f"{name}: not SECURITY DEFINER with the pinned search_path")
        if not r["owner_is_schema_owner"]:
            p.append(f"{name}: not owned by the authorization schema owner")
        if r["default_acl"] or list(r["grants"]) != [f"{runtime_role}:EXECUTE"]:
            p.append(f"{name}: EXECUTE is not granted to exactly the runtime role (PUBLIC must not have it)")
    return p


def _verify_in(c: Connection, runtime_role: str) -> None:
    problems = authorization_problems(c, runtime_role)
    if problems:
        raise AuthorizationUnavailable("atomic authorization is not as required: " + "; ".join(problems))


def verify_authorization(runtime: Engine) -> None:
    """Hosted startup gate, through the RUNTIME engine (the role that will call the functions)."""
    with runtime.connect() as c, c.begin():
        role = c.execute(text("SELECT current_user::text")).scalar()
        _verify_in(c, role)
        if not c.execute(text(f"SELECT has_function_privilege('{AUTHZ_SCHEMA}.owner_write({OWNER_WRITE_ARGS_TYPES})',"
                              " 'EXECUTE')")).scalar():
            raise AuthorizationUnavailable("the runtime role cannot execute the authorization functions")


OWNER_WRITE_ARGS_TYPES = "text, text, text, text, text, integer, text[], timestamp with time zone"


# ---------------------------------------------------------------- the calls (first statement of the write)
def roles_with(capability: str) -> list[str]:
    from api import workspace_context as wc
    return sorted(r for r, caps in wc.ROLE_CAPABILITIES.items() if capability in caps)


def owner_write(conn: Connection, *, user_id: str, session_key: str, workspace_id: str, schema_name: str, kind: str,
                capability: str, now: datetime) -> bool:
    return bool(conn.execute(text(
        f"SELECT {AUTHZ_SCHEMA}.owner_write(:u, :s, :w, :n, :k, :v, CAST(:roles AS text[]), :now)"),
        {"u": user_id, "s": session_key, "w": workspace_id, "n": schema_name, "k": kind,
         "v": int(cp.WORKSPACE_SCHEMA_VERSION), "roles": roles_with(capability), "now": now}).scalar())


def job_write(conn: Connection, *, job_id: str, token: int, user_id: str, workspace_id: str, schema_name: str,
              capability: str, now: datetime) -> str:
    verdict = conn.execute(text(
        f"SELECT {AUTHZ_SCHEMA}.job_write(:j, :t, :u, :w, :n, :v, CAST(:roles AS text[]), :now)"),
        {"j": job_id, "t": int(token), "u": user_id, "w": workspace_id, "n": schema_name,
         "v": int(cp.WORKSPACE_SCHEMA_VERSION), "roles": roles_with(capability), "now": now}).scalar()
    return verdict if verdict in JOB_VERDICTS else "authority"


_VERIFIED: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_VERIFY_LOCK = threading.Lock()


def ensure_ready(runtime: Engine) -> None:
    """Fail closed at the write boundary: the first consequential write on a runtime engine verifies the installed
    functions exactly (verify_authorization, its own short read-only transaction, BEFORE the write transaction opens);
    success is remembered for that engine, a failure is not (each later write re-checks and stays refused)."""
    with _VERIFY_LOCK:
        if _VERIFIED.get(runtime):
            return
    verify_authorization(runtime)
    with _VERIFY_LOCK:
        _VERIFIED[runtime] = True


@dataclass(frozen=True)
class AuthorizationStatus:
    ready: bool
    reason: Optional[str] = None


def status(runtime: Engine) -> AuthorizationStatus:
    """Never raises: whether consequential hosted writes may run on this runtime engine (and why not)."""
    if runtime.dialect.name != "postgresql":
        return AuthorizationStatus(False, "atomic authorization is PostgreSQL only")
    try:
        verify_authorization(runtime)
    except AuthorizationUnavailable as e:
        return AuthorizationStatus(False, str(e))
    except Exception as e:  # noqa: BLE001 - type only
        return AuthorizationStatus(False, f"authorization check failed ({type(e).__name__})")
    return AuthorizationStatus(True)


__all__ = ["AUTHZ_SCHEMA", "AUTHZ_VERSION", "AUTHZ_MARKER", "FUNCTIONS", "JOB_VERDICTS", "AuthorizationUnavailable",
           "AuthorizationStatus", "install_authorization", "verify_authorization", "authorization_problems",
           "owner_write", "job_write", "roles_with", "status", "ensure_ready"]

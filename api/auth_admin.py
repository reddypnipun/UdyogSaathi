"""Operator administration for the control plane (Batch 5.4e). OWNER: Tarang.

    python -m api.auth_admin <command> [options]

  migrate                                      create / verify the control schema (explicit; never at app startup)
  grant-control-role --role NAME               grant the control-plane runtime role exactly its privileges
  install-authorization --runtime-role NAME    5.7/5.8: install / restore the atomic-authorization functions
                                               (udyog_authz, api.authorization_sql) as the NON-superuser
                                               control-schema owner; EXECUTE for the workspace runtime role only
  check-privileges                             verify the control role's EXACT effective privileges and the workspace
                                               runtime role's exclusion (reads CONTROL_RUNTIME_DATABASE_URL and
                                               WORKSPACE_RUNTIME_DATABASE_URL)
  register-workspace --workspace-id ID --schema ws_<16 hex> --kind business|trial [--unit-name N] [--owner-phone P]
                                               record an ALREADY-provisioned, complete workspace (bridge until 5.5)
  create-user --username U                     new account; password from a secure prompt (or --password-stdin)
  reset-password --username U                  replace the password, revoke every session of the account
  set-status --username U --status active|suspended|disabled   (revokes every session of the account)
  add-membership --username U --workspace-id ID --role owner|member
  remove-membership --username U --workspace-id ID
  clear-throttle --username U [--address IP]     clear a stuck TEMPORARY login/registration cooldown (never a
                                                password, session or data change); no arguments = nothing
  prune                                        delete long-ended sessions and idle throttle rows
  5.5 workspace lifecycle (admin engine, DIRECT connection):
  provision-workspace --kind business|trial --runtime-role R [--unit-name N] [--city C] [--gstin G] [--owner U]
                                               create a workspace atomically (schema, tables, grants, directory row,
                                               version stamp[, owner membership]); a team workspace = no --owner, then
                                               add-membership for each member (no names are built in)
  suspend-workspace / reactivate-workspace --workspace-id ID     (idempotent; reactivation restores the state only)
  retire-workspace --workspace-id ID --confirm ID                logical deletion: terminal, schema and data KEPT
  workspace-status --workspace-id ID                             non-secret directory facts
  migrate-workspace --workspace-id ID [--runtime-role R]         apply released workspace-schema migrations
  inactive-trials [--days 30]                                    REPORT only (no automatic cleanup exists)

The admin connection comes from CONTROL_ADMIN_DATABASE_URL (the role that owns udyog_control); it is never printed.
Passwords: NEVER a command-line argument (no such option exists), never printed, never written to a file. Interactive
input uses getpass (no echo) and asks twice; --password-stdin reads exactly one line from standard input (for a
secrets manager pipe), never from argv. The new password must pass api.auth.check_new_password. Output names users and
workspaces only (owner phone numbers masked to the last four digits).

No public registration or self-service recovery exists in 5.4: recovery is this operator's reset-password, which sets
a final replacement password (there is no temporary-password / must-change flow yet) and revokes all sessions.
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys
from datetime import timedelta
from typing import Callable, Optional, TextIO

from api.auth import CredentialHasher, PolicyViolation, canonical_username, check_new_password, new_user_id
from api.control_plane import (AdminRefused, ControlAdmin, ControlPlaneError, apply_control_migrations,
                               check_control_role, check_runtime_exclusion, grant_control_runtime,
                               make_control_engine, WORKSPACE_KINDS, ROLES, USER_STATUSES)
from api.store_sql import InvalidWorkspaceSchema, WorkspaceSchema
from api.workspace_context import is_valid_workspace_id

ADMIN_URL_ENV = "CONTROL_ADMIN_DATABASE_URL"
CONTROL_URL_ENV = "CONTROL_RUNTIME_DATABASE_URL"
RUNTIME_URL_ENV = "WORKSPACE_RUNTIME_DATABASE_URL"


class CommandRefused(Exception):
    """A generic, value-free refusal for the operator."""


def _mask(phone: str) -> str:
    digits = "".join(ch for ch in phone if ch.isdigit())
    return ("*" * max(0, len(digits) - 4) + digits[-4:]) if digits else ""


def _env_url(name: str) -> str:
    url = os.environ.get(name, "")
    if not url:
        raise CommandRefused(f"{name} is not set")
    return url


def _default_admin_engine():
    from api.workspace_storage import make_admin_engine
    return make_admin_engine(_env_url(ADMIN_URL_ENV), nullpool=True)


def _read_new_password(args, username: str, read_password: Callable[[str], str], stdin: TextIO) -> str:
    if args.password_stdin:
        line = stdin.readline()
        raw = line[:-1] if line.endswith("\n") else line
        raw = raw[:-1] if raw.endswith("\r") else raw
    else:
        raw = read_password("New password: ")
        if read_password("Repeat the new password: ") != raw:
            raise CommandRefused("the two passwords differ; nothing was changed")
    try:
        return check_new_password(raw, username)
    except PolicyViolation as e:
        raise CommandRefused(str(e)) from None


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m api.auth_admin", description="UdyogSaathi control-plane administration")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate")
    g = sub.add_parser("grant-control-role")
    g.add_argument("--role", required=True)
    z = sub.add_parser("install-authorization")
    z.add_argument("--runtime-role", required=True, help="the existing workspace runtime role")
    sub.add_parser("check-privileges")
    r = sub.add_parser("register-workspace")
    r.add_argument("--workspace-id", required=True)
    r.add_argument("--schema", required=True)
    r.add_argument("--kind", required=True, choices=WORKSPACE_KINDS)
    r.add_argument("--unit-name")
    r.add_argument("--owner-phone", default="")
    for name in ("create-user", "reset-password"):
        c = sub.add_parser(name)
        c.add_argument("--username", required=True)
        c.add_argument("--password-stdin", action="store_true",
                       help="read the new password from ONE line of standard input instead of a prompt")
    s = sub.add_parser("set-status")
    s.add_argument("--username", required=True)
    s.add_argument("--status", required=True, choices=USER_STATUSES)
    a = sub.add_parser("add-membership")
    a.add_argument("--username", required=True)
    a.add_argument("--workspace-id", required=True)
    a.add_argument("--role", required=True, choices=ROLES)
    d = sub.add_parser("remove-membership")
    d.add_argument("--username", required=True)
    d.add_argument("--workspace-id", required=True)
    c = sub.add_parser("clear-throttle")
    c.add_argument("--username")
    c.add_argument("--address", help="the client IP the throttle bucket was keyed by")
    sub.add_parser("prune")
    # 5.5 lifecycle
    v = sub.add_parser("provision-workspace")
    v.add_argument("--kind", required=True, choices=WORKSPACE_KINDS)
    v.add_argument("--runtime-role", required=True, help="the existing workspace runtime role to grant")
    v.add_argument("--unit-name")
    v.add_argument("--city")
    v.add_argument("--gstin")
    v.add_argument("--owner", dest="owner_username", help="an EXISTING active account to make owner")
    for name in ("suspend-workspace", "reactivate-workspace", "retire-workspace", "workspace-status",
                 "migrate-workspace"):
        w = sub.add_parser(name)
        w.add_argument("--workspace-id", required=True)
        if name == "retire-workspace":
            w.add_argument("--confirm", required=True, help="repeat the workspace id")
        if name == "migrate-workspace":
            w.add_argument("--runtime-role", help="the workspace runtime role (required by steps that add tables)")
    i = sub.add_parser("inactive-trials")
    i.add_argument("--days", type=int, default=30)
    return p


def run(argv: Optional[list] = None, *, admin_engine_factory: Callable = _default_admin_engine,
        read_password: Callable[[str], str] = getpass.getpass, stdin: TextIO = sys.stdin,
        out: TextIO = sys.stdout, hasher: Optional[CredentialHasher] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return _dispatch(args, admin_engine_factory, read_password, stdin, out, hasher)
    except (CommandRefused, AdminRefused, ControlPlaneError, PolicyViolation) as e:
        print(f"refused: {e}", file=out)
        return 2


def _dispatch(args, admin_engine_factory, read_password, stdin, out, hasher) -> int:
    if args.command == "check-privileges":
        from api.workspace_storage import make_runtime_engine
        control = make_control_engine(_env_url(CONTROL_URL_ENV), nullpool=True)
        runtime = make_runtime_engine(_env_url(RUNTIME_URL_ENV), nullpool=True)
        try:
            problems = list(check_control_role(control)) + list(check_runtime_exclusion(runtime))
        finally:
            control.dispose()
            runtime.dispose()
        for p in problems:
            print(f"problem: {p}", file=out)
        print("privileges: ok" if not problems else f"privileges: {len(problems)} problem(s)", file=out)
        return 0 if not problems else 1

    username = canonical_username(args.username) if getattr(args, "username", None) else None
    new_password = None
    if args.command in ("create-user", "reset-password"):
        new_password = _read_new_password(args, username, read_password, stdin)  # before any connection is made
    engine = admin_engine_factory()
    try:
        admin = ControlAdmin(engine)
        if args.command == "migrate":
            print(f"control schema: {apply_control_migrations(engine)}", file=out)
        elif args.command == "grant-control-role":
            grant_control_runtime(engine, args.role)
            print("control role: granted", file=out)
        elif args.command == "install-authorization":
            from api.authorization_sql import AuthorizationUnavailable, install_authorization
            try:
                print(f"authorization functions: {install_authorization(engine, args.runtime_role)}", file=out)
            except AuthorizationUnavailable as e:
                raise CommandRefused(str(e)) from None
        elif args.command == "register-workspace":
            if not is_valid_workspace_id(args.workspace_id):
                raise CommandRefused("invalid workspace id")
            try:
                schema = WorkspaceSchema(args.schema)
            except InvalidWorkspaceSchema:
                raise CommandRefused("invalid workspace schema name") from None
            from api.workspace_context import WorkspaceUnavailable, verify_workspace_complete
            if engine.dialect.name == "postgresql":
                try:
                    verify_workspace_complete(engine, schema)  # already provisioned and complete; never created here
                except WorkspaceUnavailable:
                    raise CommandRefused("that workspace schema is not provisioned and complete") from None
            admin.register_workspace(args.workspace_id, schema, kind=args.kind, unit_name=args.unit_name,
                                     owner_phone=args.owner_phone)
            print(f"workspace {args.workspace_id}: registered ({args.kind}"
                  f"{', owner ' + _mask(args.owner_phone) if args.owner_phone else ''})", file=out)
        elif args.command == "create-user":
            h = hasher or CredentialHasher()
            user_id = new_user_id()
            admin.create_user(user_id, username, h.hash(new_password))
            print(f"user {username}: created ({user_id})", file=out)
        elif args.command == "reset-password":
            h = hasher or CredentialHasher()
            revoked = admin.set_password(username, h.hash(new_password))
            print(f"user {username}: password replaced; {revoked} session(s) revoked", file=out)
        elif args.command == "set-status":
            revoked = admin.set_status(username, args.status)
            print(f"user {username}: {args.status}; {revoked} session(s) revoked", file=out)
        elif args.command == "add-membership":
            if not is_valid_workspace_id(args.workspace_id):
                raise CommandRefused("invalid workspace id")
            admin.add_membership(username, args.workspace_id, args.role)
            print(f"user {username}: {args.role} of {args.workspace_id}", file=out)
        elif args.command == "remove-membership":
            admin.remove_membership(username, args.workspace_id)
            print(f"user {username}: no longer a member of {args.workspace_id}", file=out)
        elif args.command == "clear-throttle":
            from api.auth import _bucket, address_bucket_value
            if not args.username and not args.address:
                raise CommandRefused("clear-throttle needs --username and/or --address")
            buckets = [_bucket("user", username)] if username else []
            if args.address:
                address = address_bucket_value(args.address)
                if address == "unknown":
                    raise CommandRefused("--address must be a plain IP address")
                buckets += [_bucket("addr", address), _bucket("reg_addr", address)]
            print(f"throttle: {admin.clear_throttle(buckets)} row(s) cleared", file=out)
        elif args.command == "prune":
            s, t = admin.prune()
            print(f"pruned: {s} session(s), {t} throttle row(s)", file=out)
        elif args.command in LIFECYCLE_COMMANDS:
            return _lifecycle(args, engine, admin, out)
        return 0
    finally:
        engine.dispose()


LIFECYCLE_COMMANDS = ("provision-workspace", "suspend-workspace", "reactivate-workspace", "retire-workspace",
                      "workspace-status", "migrate-workspace", "inactive-trials")


def _lifecycle(args, engine, admin: ControlAdmin, out: TextIO) -> int:
    """5.5 operator lifecycle. Output: ids, kinds, states and counts only."""
    from api import workspace_lifecycle as wl
    if args.command == "inactive-trials":
        ids = admin.inactive_trials(idle=timedelta(days=max(1, args.days)))
        for wid in ids:
            print(f"inactive trial: {wid}", file=out)
        print(f"inactive trials: {len(ids)} (report only; nothing was changed)", file=out)
        return 0
    if args.command == "provision-workspace":
        if engine.dialect.name != "postgresql":
            raise CommandRefused("workspace provisioning is PostgreSQL only")
        try:
            profile = None
            if args.kind == "business" and (args.city or args.gstin or args.unit_name):
                profile = wl.BusinessProfile.parse({"unit_name": args.unit_name, "city": args.city,
                                                    "gstin": args.gstin})
            elif args.kind == "trial" and (args.city or args.gstin or args.unit_name):
                raise CommandRefused("a trial workspace takes no business information")
            owner = canonical_username(args.owner_username) if args.owner_username else None
            done = wl.WorkspaceProvisioner(engine, runtime_role=args.runtime_role).provision(
                kind=args.kind, profile=profile, owner_username=owner)
        except wl.LifecycleError as e:
            raise CommandRefused(str(e)) from None
        print(f"workspace {done.workspace_id}: provisioned ({done.kind}, schema version {done.schema_version}, "
              f"verification {done.verification}{', owner ' + owner if owner else ', no members yet'})", file=out)
        return 0
    if not is_valid_workspace_id(args.workspace_id):
        raise CommandRefused("invalid workspace id")
    wid = args.workspace_id
    if args.command == "workspace-status":
        s = admin.workspace_status(wid)
        print(f"workspace {wid}: {s['kind']} {s['state']} schema_version={s['schema_version']} "
              f"generation={s['generation']} verification={s['verification']} members={s['members']} "
              f"last_activity={s['last_activity_at']}", file=out)
    elif args.command == "migrate-workspace":
        try:
            n = wl.migrate_workspace(engine, wid, runtime_role=args.runtime_role)
        except wl.MigrationRefused as e:
            raise CommandRefused(str(e)) from None
        print(f"workspace {wid}: {n} migration step(s) applied" if n else f"workspace {wid}: already current",
              file=out)
    else:
        if args.command == "retire-workspace" and args.confirm != wid:
            raise CommandRefused("--confirm must repeat the workspace id")
        op = {"suspend-workspace": (admin.suspend_workspace, "suspended"),
              "reactivate-workspace": (admin.reactivate_workspace, "active"),
              "retire-workspace": (admin.retire_workspace, "retired (logical; schema and data kept)")}[args.command]
        changed = op[0](wid)
        print(f"workspace {wid}: {op[1]}" + ("" if changed else " (already)"), file=out)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(run())

"""Batch 5.4e: the operator CLI (api.auth_admin). OFFLINE. OWNER: Tarang.

Production api.auth_admin.run() with the admin engine factory pointed at a temporary SQLite control database and the
password prompt replaced by a scripted reader. Passwords never appear in argv (no such option), output or files.
"""
from __future__ import annotations

import io

import pytest
from sqlalchemy import select

import api.auth as auth
import api.auth_admin as cli
import api.control_plane as cp
from api.tests.control_sqlite import control_engines

PW = "correct horse battery staple"


@pytest.fixture
def env(tmp_path):
    control, admin = control_engines(tmp_path)
    from api.tests.control_sqlite import sqlite_engine
    from api.store_sql import ADMIN_ENGINE
    ns = type("Env", (), {})()
    ns.control, ns.admin, ns.tmp = control, admin, tmp_path
    ns.factory = lambda: sqlite_engine(tmp_path, ADMIN_ENGINE)  # a fresh engine each command (disposed by run)
    ns.hasher = auth.CredentialHasher()

    def run(*argv, answers=(), stdin=""):
        out, it = io.StringIO(), iter(answers)
        code = cli.run(list(argv), admin_engine_factory=ns.factory, read_password=lambda prompt: next(it),
                       stdin=io.StringIO(stdin), out=out, hasher=ns.hasher)
        return code, out.getvalue()
    ns.run = run
    yield ns
    control.dispose()
    admin.dispose()


def test_operator_lifecycle_from_workspace_to_reset(env):
    assert env.run("register-workspace", "--workspace-id", "wsA", "--schema", "ws_aaaaaaaaaaaaaaaa",
                   "--kind", "business", "--unit-name", "Alpha Fab", "--owner-phone", "910000001111") == \
        (0, "workspace wsA: registered (business, owner ********1111)\n")
    code, out = env.run("create-user", "--username", "Asha", answers=[PW, PW])
    assert code == 0 and out.startswith("user asha: created (usr_") and PW not in out
    assert env.run("add-membership", "--username", "asha", "--workspace-id", "wsA", "--role", "owner")[0] == 0
    ctl = cp.ControlPlane(env.control)
    stored = ctl.user_for_login("asha")
    assert stored.password_hash.startswith("$argon2id$") and env.hasher.verify(stored.password_hash, PW)[0]
    sa = auth.SessionAuth(ctl, origins=auth.OriginPolicy(["https://app.example.test"]), hasher=env.hasher)
    token = sa.login("asha", PW).token
    new_pw = "another fine long passphrase"
    code, out = env.run("reset-password", "--username", "asha", "--password-stdin", stdin=new_pw + "\r\n")
    assert (code, out) == (0, "user asha: password replaced; 1 session(s) revoked\n")
    from api.tests.test_auth import req
    import api.workspace_context as wc
    with pytest.raises(wc.AuthenticationRequired):
        sa.authenticate(req(token))
    with pytest.raises(auth.AuthFailed):
        sa.login("asha", PW)
    assert sa.login("asha", new_pw).token
    assert env.run("set-status", "--username", "asha", "--status", "suspended") == \
        (0, "user asha: suspended; 1 session(s) revoked\n")
    assert env.run("remove-membership", "--username", "asha", "--workspace-id", "wsA")[0] == 0
    assert env.run("prune")[1].startswith("pruned: ")


def test_clear_throttle_removes_only_the_named_temporary_buckets(env):
    """The operator remedy for a stuck cooldown: it deletes temporary counters, never a password or session."""
    from datetime import timedelta
    assert env.run("create-user", "--username", "asha", answers=[PW, PW])[0] == 0
    ctl = cp.ControlPlane(env.control)
    pol = cp.ThrottlePolicy(user_limit=1, addr_limit=1, window=timedelta(minutes=15), block=timedelta(minutes=15))
    ub, ab = auth._bucket("user", "asha"), auth._bucket("addr", "203.0.113.5")
    assert ctl.reserve_attempt([("addr", ab), ("user", ub)], cp.utc_now, pol)
    assert not ctl.reserve_attempt([("addr", ab), ("user", ub)], cp.utc_now, pol)  # the address bucket is blocked
    assert env.run("clear-throttle") == (2, "refused: clear-throttle needs --username and/or --address\n")
    assert env.run("clear-throttle", "--address", "not-an-ip") == \
        (2, "refused: --address must be a plain IP address\n")
    assert env.run("clear-throttle", "--username", "asha")[1] == "throttle: 1 row(s) cleared\n"
    assert env.run("clear-throttle", "--address", "203.0.113.5")[1] == "throttle: 1 row(s) cleared\n"


def test_passwords_are_never_accepted_as_arguments():
    parser = cli.build_parser()
    for command in ("create-user", "reset-password"):
        with pytest.raises(SystemExit):
            parser.parse_args([command, "--username", "asha", "--password", PW])
    help_text = io.StringIO()
    for action in parser._subparsers._group_actions[0].choices.values():
        help_text.write(action.format_help())
    assert "--password " not in help_text.getvalue() and "--password=" not in help_text.getvalue()


def test_mismatched_or_weak_passwords_change_nothing(env):
    assert env.run("create-user", "--username", "asha", answers=[PW, PW + "x"]) == \
        (2, "refused: the two passwords differ; nothing was changed\n")
    code, out = env.run("create-user", "--username", "asha", answers=["password123", "password123"])
    assert code == 2 and "password123" not in out and out.startswith("refused: that password is too common")
    code, out = env.run("create-user", "--username", "asha", answers=["asha-asha-2026", "asha-asha-2026"])
    assert code == 2 and "derived from the username" in out
    with env.admin.connect() as c:
        assert list(c.execute(select(cp.users.c.user_id))) == []


def test_refusals_are_generic_and_exit_nonzero(env):
    assert env.run("set-status", "--username", "nobody", "--status", "active") == (2, "refused: no such user\n")
    assert env.run("add-membership", "--username", "nobody", "--workspace-id", "wsA", "--role", "owner")[0] == 2
    assert env.run("register-workspace", "--workspace-id", "bad id", "--schema", "ws_aaaaaaaaaaaaaaaa",
                   "--kind", "business")[0] == 2
    assert env.run("register-workspace", "--workspace-id", "wsA", "--schema", "public",
                   "--kind", "business") == (2, "refused: invalid workspace schema name\n")
    assert env.run("create-user", "--username", "ä-bad", answers=[PW, PW])[0] == 2
    assert env.run("migrate") == (2, "refused: control-plane migrations run on PostgreSQL only\n")


def test_privilege_check_needs_its_own_urls(env, monkeypatch):
    monkeypatch.delenv(cli.CONTROL_URL_ENV, raising=False)
    assert env.run("check-privileges") == (2, f"refused: {cli.CONTROL_URL_ENV} is not set\n")

"""Batch 5.4f: provision, run, inspect and tear down the DISPOSABLE authentication test environment. OWNER: Tarang.

NOT PRODUCTION CODE and not a test module (pytest does not collect it). Run from the repository root:

    .venv\\Scripts\\python.exe -m api.tests.auth_pg_provision preflight   read-only checks; creates nothing
    .venv\\Scripts\\python.exe -m api.tests.auth_pg_provision up          provision (refuses if anything exists)
    .venv\\Scripts\\python.exe -m api.tests.auth_pg_provision run [--pooled] [--suite auth|lifecycle] [pytest args...]
    .venv\\Scripts\\python.exe -m api.tests.auth_pg_provision status      non-secret state
    .venv\\Scripts\\python.exe -m api.tests.auth_pg_provision teardown    gated removal + evidence preservation

Resources (all labelled udyogsaathi.experiment=batch-5.4f and udyogsaathi.auth.instance=<instance>):
  network udyog-auth-net; containers udyogsaathi-pg-auth (127.0.0.1:55434, data on tmpfs, no volume) and
  udyogsaathi-pgbouncer-auth (127.0.0.1:56434); credential directory %LOCALAPPDATA%\\udyog-auth (inheritance removed,
  one FullControl entry for the current user); evidence %LOCALAPPDATA%\\udyog-auth-evidence (non-secret only).
Images: the locally present pinned digests (never pulled). The 5.2 PoC containers, their network, volume and
credentials are never touched; their identity is recorded before and compared after.

Secrets: passwords are 64 random hex characters written straight into the protected directory. The administrator's
reaches PostgreSQL only through a read-only bind mount (POSTGRES_PASSWORD_FILE); the control and runtime passwords
reach it only as SCRAM-SHA-256 verifiers computed here (api.tests.rt_scram_tool.verifier, the RFC 7677-tested
composition) and piped into psql's stdin with logging and echo off. Nothing secret is ever an argument, printed,
logged or put in the evidence. Output lines are fixed texts and non-secret facts.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

from api.tests import auth_pg_env as ae
from api.tests import rt_scram_tool

PG_IMAGE = "postgres@sha256:ce81150802644ddfac1db4da9e63be6f2a3818aa6ee98a7a28838aeea65dc37a"
PGB_IMAGE = "edoburu/pgbouncer@sha256:488422e38cff912895d0d65d8963fcd306e6ac589a724398b6eb8e294e94d624"
PG_CT, PGB_CT, NET = "udyogsaathi-pg-auth", "udyogsaathi-pgbouncer-auth", "udyog-auth-net"
POC_CONTAINERS = ("udyogsaathi-pg-poc", "udyogsaathi-pgbouncer-poc")
LABEL_EXP, LABEL_INST = "udyogsaathi.experiment", "udyogsaathi.auth.instance"
REPO = Path(__file__).resolve().parents[2]
LOCAL = Path(os.environ.get("LOCALAPPDATA", ""))
DIR = LOCAL / ae.CREDENTIAL_DIR_NAME
EVIDENCE = LOCAL / "udyog-auth-evidence"
SECRET_FILES = ("admin.pw", "control.pw", "runtime.pw", "owner.pw", *ae.PASSFILES.values(), "userlist.txt")
SUITES = {"auth": "api/tests/test_auth_pg.py", "lifecycle": "api/tests/test_lifecycle_pg.py",
          "contacts": "api/tests/test_contacts_pg.py", "hosted": "api/tests/test_hosted_pg.py",
          "browser": "api/tests/test_browser_pg.py",
          "azure-benchmark": "api/tests/test_azure_benchmark_pg.py"}  # one per fresh run
USERLIST_RE = re.compile(r'"(udyog_auth_control|udyog_auth_runtime)" "SCRAM-SHA-256\$4096:[A-Za-z0-9+/=]+\$'
                         r'[A-Za-z0-9+/=]+:[A-Za-z0-9+/=]+"')


class Stop(Exception):
    """A gate failed. The message is a fixed, value-free text."""


def say(msg: str) -> None:
    print(msg, flush=True)
    log = DIR / "provision.log"
    if DIR.is_dir():
        with open(log, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime()) + msg + "\n")


def sh(args: list[str], *, input: str | None = None, check: bool = True, what: str = "command") -> str:
    """Run a command with captured output (never echoed). Returns stdout; Stop on failure (no output shown)."""
    r = subprocess.run(args, input=input, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise Stop(f"{what} failed (exit {r.returncode}); output withheld")
    return r.stdout


def psql(sql: str, *, what: str, at: bool = True) -> str:
    args = ["docker", "exec", "-i", PG_CT, "psql", "-X", "-w", "-q", "-v", "ON_ERROR_STOP=1", "-U", ae.ADMIN,
            "-d", ae.DATABASE] + (["-At"] if at else [])
    return sh(args, input="\\set VERBOSITY terse\n" + sql, what=what).strip()


# ---------------------------------------------------------------- inspection helpers
def exists(kind: str, name: str) -> bool:
    if kind == "container":
        return bool(sh(["docker", "ps", "-aq", "--filter", f"name=^/{name}$"], what="docker ps").strip())
    return bool(sh(["docker", "network", "ls", "-q", "--filter", f"name=^{name}$"], what="docker network ls").strip())


def labels_ok(kind: str, name: str, instance: str) -> bool:
    out = sh(["docker", kind, "inspect", "-f", "{{json .Config.Labels}}" if kind == "container" else
              "{{json .Labels}}", name], what="inspect", check=False).strip()
    try:
        labels = json.loads(out)
    except ValueError:
        return False
    return labels.get(LABEL_EXP) == ae.EXPERIMENT and labels.get(LABEL_INST) == instance


def port_free(port: int) -> bool:
    s = socket.socket()
    try:
        s.bind((ae.HOST, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def poc_identity() -> list[str]:
    out = []
    for c in POC_CONTAINERS:
        out.append(sh(["docker", "inspect", "-f", "{{.Name}} {{.Id}} {{.State.StartedAt}} {{.RestartCount}} "
                       "{{.State.Running}}", c], what="PoC inspect", check=False).strip() or f"{c} absent")
    return out


def user_sid() -> str:
    out = sh(["whoami", "/user", "/fo", "csv", "/nh"], what="whoami")
    sid = out.strip().split(",")[-1].strip('"')
    if not re.fullmatch(r"S-1-[0-9-]+", sid):
        raise Stop("could not determine the current user's SID")
    return sid


ACL_CHECK = r"""
$p = $args[0]; $sid = $args[1]
$a = Get-Acl -LiteralPath $p; $r = @($a.Access)
if (-not $a.AreAccessRulesProtected) { exit 11 }
if ($r.Count -ne 1) { exit 12 }
if ($r[0].IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value -ne $sid) { exit 13 }
if ($r[0].FileSystemRights -ne 'FullControl') { exit 14 }
if ($r[0].AccessControlType -ne 'Allow') { exit 15 }
if ((Get-Item -LiteralPath $p -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { exit 18 }
exit 0
"""


def acl_ok(path: Path, sid: str) -> bool:
    """Exactly one Allow FullControl entry for the current user, inheritance removed (the directory), or inherited
    from it only (files: they carry the same single entry)."""
    script = ACL_CHECK if path.is_dir() else ACL_CHECK.replace("if (-not $a.AreAccessRulesProtected) { exit 11 }", "")
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        "& { " + script + " }", str(path), sid], capture_output=True, text=True)
    return r.returncode == 0


def instance_id() -> str:
    i = (DIR / ae.INSTANCE_FILE).read_text(encoding="ascii").strip()
    if not ae.HEX16.fullmatch(i):
        raise Stop("instance.id malformed")
    return i


# ---------------------------------------------------------------- preflight (read-only)
def preflight() -> None:
    sh(["docker", "version", "--format", "{{.Server.Version}}"], what="docker version")
    for img in (PG_IMAGE, PGB_IMAGE):
        sh(["docker", "image", "inspect", "-f", "{{.Id}}", img], what="pinned image not present locally (no pull)")
    v = sh(["docker", "run", "--rm", "--pull=never", "--network", "none", "--entrypoint", "postgres", PG_IMAGE,
            "--version"], what="postgres --version")
    if not v.startswith("postgres (PostgreSQL) 16."):
        raise Stop("the pinned PostgreSQL image is not PostgreSQL 16")
    v = sh(["docker", "run", "--rm", "--pull=never", "--network", "none", "--entrypoint", "/usr/bin/pgbouncer",
            PGB_IMAGE, "--version"], what="pgbouncer --version")
    if "PgBouncer 1.26.1" not in v:
        raise Stop("the pinned PgBouncer image is not 1.26.1")
    for c in (PG_CT, PGB_CT):
        if exists("container", c):
            raise Stop(f"container {c} already exists: never adopted")
    if exists("network", NET):
        raise Stop(f"network {NET} already exists: never adopted")
    for p in (ae.DIRECT_PORT, ae.POOLED_PORT):
        if sh(["docker", "ps", "-aq", "--filter", f"publish={p}"], what="docker ps").strip() or not port_free(p):
            raise Stop(f"port {p} is in use")
    if DIR.exists():
        raise Stop("the credential directory already exists: never adopted")
    if not ae.INI_PATH.is_file():
        raise Stop("run from the repository root (pgbouncer_auth.ini missing)")
    print("PREFLIGHT-OK pg=16 pgbouncer=1.26.1 names, network, ports and directory free", flush=True)


# ---------------------------------------------------------------- provisioning
def up() -> None:
    preflight()
    sid = user_sid()
    poc_before = poc_identity()
    DIR.mkdir()
    sh(["icacls", str(DIR), "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F"], what="icacls")
    if not acl_ok(DIR, sid):
        raise Stop("the credential directory ACL is not exactly: inheritance removed, one FullControl entry (you)")
    (DIR / "archive").mkdir()
    say("G1 credential directory secured")
    pw = {k: secrets.token_hex(32) for k in ("admin", "control", "runtime", "owner")}
    if len(set(pw.values())) != 4:
        raise Stop("secrets not distinct")
    instance = secrets.token_hex(8)
    for k, v in pw.items():
        (DIR / f"{k}.pw").write_text(v + "\n", encoding="ascii")
    (DIR / ae.INSTANCE_FILE).write_text(instance + "\n", encoding="ascii")
    h, d = ae.HOST, ae.DATABASE
    (DIR / "admin.pgpass").write_text(f"{h}:{ae.DIRECT_PORT}:{d}:{ae.ADMIN}:{pw['admin']}\n", encoding="ascii")
    (DIR / "owner.pgpass").write_text(f"{h}:{ae.DIRECT_PORT}:{d}:{ae.OWNER}:{pw['owner']}\n", encoding="ascii")
    for kind, role in (("control", ae.CONTROL), ("runtime", ae.RUNTIME)):
        lines = [f"{h}:{ae.DIRECT_PORT}:{d}:{role}:{pw[kind]}"] + \
                [f"{h}:{ae.POOLED_PORT}:{alias}:{role}:{pw[kind]}" for alias in ae.POOL_ALIASES]
        (DIR / f"{kind}.pgpass").write_text("\n".join(lines) + "\n", encoding="ascii")
    for f in ("admin.pw", "control.pw", "runtime.pw", "owner.pw", ae.INSTANCE_FILE, *ae.PASSFILES.values()):
        if not acl_ok(DIR / f, sid):
            raise Stop(f"{f}: ACL is not the directory's single entry")
    pw.clear()
    say(f"G2 credentials generated instance={instance}")
    (DIR / "poc-before.txt").write_text("\n".join(poc_before) + "\n", encoding="utf-8")

    lab = ["--label", f"{LABEL_EXP}={ae.EXPERIMENT}", "--label", f"{LABEL_INST}={instance}"]
    sh(["docker", "network", "create", "--driver", "bridge", *lab, NET], what="network create")
    sh(["docker", "run", "-d", "--pull=never", "--name", PG_CT, *lab, "--network", NET,
        "-p", f"127.0.0.1:{ae.DIRECT_PORT}:5432", "--tmpfs", "/var/lib/postgresql/data:rw,size=1g",
        "--security-opt", "no-new-privileges", "-e", f"POSTGRES_USER={ae.ADMIN}", "-e", f"POSTGRES_DB={d}",
        "-e", "POSTGRES_PASSWORD_FILE=/run/auth/admin.pw", "-e", "POSTGRES_HOST_AUTH_METHOD=scram-sha-256",
        "-e", "POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256",
        "-v", f"{DIR / 'admin.pw'}:/run/auth/admin.pw:ro", PG_IMAGE, "postgres", "-c", "max_connections=200"],
       what="docker run postgres")
    if not (labels_ok("container", PG_CT, instance) and labels_ok("network", NET, instance)):
        raise Stop("labels")
    for _ in range(60):
        if subprocess.run(["docker", "exec", PG_CT, "pg_isready", "-q", "-h", "127.0.0.1", "-p", "5432", "-U",
                           ae.ADMIN, "-d", d], capture_output=True).returncode == 0:
            break
        time.sleep(1)
    else:
        raise Stop("PostgreSQL not ready after 60 s")
    shape = json.loads(sh(["docker", "inspect", PG_CT], what="inspect"))[0]
    hc = shape["HostConfig"]
    if (hc["PortBindings"] != {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(ae.DIRECT_PORT)}]}
            or hc["Tmpfs"] != {"/var/lib/postgresql/data": "rw,size=1g"}
            or [m["Destination"] for m in shape["Mounts"]] != ["/run/auth/admin.pw"]
            or any(m["RW"] for m in shape["Mounts"]) or list(shape["NetworkSettings"]["Networks"]) != [NET]):
        raise Stop("PostgreSQL container shape (ports, tmpfs, mounts, network)")
    got = psql("SELECT current_setting('server_version_num')::int / 10000, current_setting('password_encryption'), "
               "(SELECT count(*) FROM pg_hba_file_rules WHERE error IS NOT NULL), "
               "(SELECT count(*) FROM pg_hba_file_rules WHERE type LIKE 'host%' AND auth_method <> 'scram-sha-256'), "
               "(SELECT string_agg(DISTINCT auth_method, ',') FROM pg_hba_file_rules WHERE type = 'local'), "
               "(SELECT string_agg(rolname::text, ',' ORDER BY rolname) FROM pg_roles WHERE rolname !~ '^pg_'), "
               "coalesce(shobj_description((SELECT oid FROM pg_database WHERE datname = current_database()), "
               "'pg_database'), '<none>');", what="server gate")
    if got != f"16|scram-sha-256|0|0|trust|{ae.ADMIN}|<none>":
        raise Stop("server gate (version, password_encryption, HBA, roles or an existing marker)")
    say("G3 PostgreSQL 16 ready: SCRAM-only TCP, loopback port, tmpfs data, one read-only secret mount")

    marker = ae.expected_marker(instance)
    psql(f"""BEGIN;
COMMENT ON DATABASE {d} IS '{marker}';
REVOKE ALL ON DATABASE {d} FROM PUBLIC;
REVOKE ALL ON DATABASE postgres FROM PUBLIC;
REVOKE ALL ON DATABASE template1 FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
CREATE ROLE {ae.CONTROL} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 60;
CREATE ROLE {ae.RUNTIME} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 60;
CREATE ROLE {ae.LEAKY} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
CREATE ROLE {ae.OWNER} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 30;
ALTER ROLE {ae.CONTROL} IN DATABASE {d} SET search_path = '';
ALTER ROLE {ae.RUNTIME} IN DATABASE {d} SET search_path = '';
ALTER ROLE {ae.OWNER} IN DATABASE {d} SET search_path = '';
GRANT CONNECT ON DATABASE {d} TO {ae.CONTROL}, {ae.RUNTIME}, {ae.OWNER};
GRANT CREATE ON DATABASE {d} TO {ae.OWNER};
COMMIT;""", what="roles and revocations (rolled back on error)", at=False)
    for kind, role in (("control", ae.CONTROL), ("runtime", ae.RUNTIME), ("owner", ae.OWNER)):
        password = rt_scram_tool.read_password_file(str(DIR / f"{kind}.pw"))
        v = rt_scram_tool.verifier(password)
        if not rt_scram_tool.VERIFIER_RE.fullmatch(v):
            raise Stop("verifier format")
        psql("\\set QUIET on\n\\set ECHO none\nSET log_statement = 'none';\nSET log_min_error_statement = panic;\n"
             f"SET log_min_duration_statement = -1;\nALTER ROLE {role} PASSWORD '{v}';\n",
             what=f"setting the {kind} verifier", at=False)
        del password, v
    got = psql(f"SELECT string_agg(rolname || ':' || (rolpassword ~ '^SCRAM-SHA-256\\$4096:'), ',' ORDER BY rolname) "
               f"FROM pg_authid WHERE rolname IN ('{ae.CONTROL}', '{ae.OWNER}', '{ae.RUNTIME}');",
               what="verifier gate")
    if got != f"{ae.CONTROL}:true,{ae.OWNER}:true,{ae.RUNTIME}:true":
        raise Stop("verifier gate")
    (DIR / "control.pw").unlink()
    (DIR / "runtime.pw").unlink()
    (DIR / "owner.pw").unlink()
    say("G4 roles created; control/runtime/owner verifiers set from client-side SCRAM (plaintext never sent); "
        "owner = NOSUPERUSER with CONNECT + CREATE on the database only, direct connection only")

    q = (f"SELECT format('\"%s\" \"%s\"', rolname, rolpassword) FROM pg_authid "
         f"WHERE rolname IN ('{ae.CONTROL}', '{ae.RUNTIME}') ORDER BY rolname;")
    first, second = psql(q, what="userlist extract"), psql(q, what="userlist re-extract")
    lines = first.splitlines()
    if first != second or len(lines) != 2 or not all(USERLIST_RE.fullmatch(x) for x in lines) or ae.ADMIN in first:
        raise Stop("userlist: exactly the control and runtime SCRAM verifiers (no administrator)")
    (DIR / "userlist.txt").write_text(first + "\n", encoding="ascii")
    del first, second, lines
    if not acl_ok(DIR / "userlist.txt", sid):
        raise Stop("userlist ACL")
    sh(["docker", "run", "-d", "--pull=never", "--name", PGB_CT, *lab, "--network", NET,
        "-p", f"127.0.0.1:{ae.POOLED_PORT}:6432", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "-v", f"{ae.INI_PATH}:/etc/pgbouncer/pgbouncer.ini:ro", "-v", f"{DIR / 'userlist.txt'}:/etc/pgbouncer/userlist.txt:ro",
        "--entrypoint", "/usr/bin/pgbouncer", PGB_IMAGE, "/etc/pgbouncer/pgbouncer.ini"], what="docker run pgbouncer")
    if not labels_ok("container", PGB_CT, instance):
        raise Stop("PgBouncer labels")
    for _ in range(30):
        st = sh(["docker", "inspect", "-f", "{{.State.Running}}|{{.RestartCount}}", PGB_CT], what="inspect").strip()
        if st != "true|0":
            raise Stop("PgBouncer not running or restarted")
        try:
            socket.create_connection((ae.HOST, ae.POOLED_PORT), 2).close()
            break
        except OSError:
            time.sleep(1)
    else:
        raise Stop("PgBouncer did not accept TCP within 30 s")
    shape = json.loads(sh(["docker", "inspect", PGB_CT], what="inspect"))[0]
    if (shape["HostConfig"]["PortBindings"] != {"6432/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(ae.POOLED_PORT)}]}
            or sorted(m["Destination"] for m in shape["Mounts"]) != ["/etc/pgbouncer/pgbouncer.ini",
                                                                     "/etc/pgbouncer/userlist.txt"]
            or any(m["RW"] for m in shape["Mounts"])):
        raise Stop("PgBouncer container shape (port, exactly two read-only mounts)")
    logs = subprocess.run(["docker", "logs", PGB_CT], capture_output=True, text=True, errors="replace")
    if re.search(r"FATAL|ERROR|WARNING", logs.stdout + logs.stderr):
        raise Stop("errors or warnings in the PgBouncer log (not shown)")
    say("G5 PgBouncer 1.26.1 ready: transaction pooling, SCRAM pass-through, no administrator in the userlist")
    say(f"UP-OK instance={instance}")


# ---------------------------------------------------------------- run wrapper
def run(argv: list[str]) -> int:
    """One validated pytest invocation of api/tests/test_auth_pg.py. The previous invocation must have produced a
    CLEAN cleanup report (the environment is verifiably fresh again) - otherwise: recovery review, no new run."""
    pooled = "--pooled" in argv
    argv = [a for a in argv if a != "--pooled"]
    suite = "auth"
    if argv[:1] == ["--suite"] and len(argv) >= 2:
        suite, argv = argv[1], argv[2:]
    if suite not in SUITES:
        raise Stop("unknown suite (auth, lifecycle, contacts, hosted or browser)")
    instance = instance_id()
    if not (labels_ok("container", PG_CT, instance) and labels_ok("container", PGB_CT, instance)):
        raise Stop("containers are not this instance's")
    run_file, report = DIR / ae.RUN_FILE, DIR / ae.CLEANUP_REPORT_FILE
    if run_file.exists():
        prev = run_file.read_text(encoding="ascii").strip()
        try:
            r = json.loads(report.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise Stop(f"previous run {prev} left no readable cleanup report: recovery review") from None
        if r.get("status") != "clean" or r.get("run_id") != prev:
            raise Stop(f"previous run {prev} cleanup was not clean: recovery review (report kept)")
        target = DIR / "archive" / f"cleanup-report.{prev}.json"
        if target.exists():
            raise Stop("archive collision")
        report.replace(target)
    run_id = secrets.token_hex(8)
    tmp = DIR / (ae.RUN_FILE + ".tmp")
    tmp.write_text(run_id + "\n", encoding="ascii")
    tmp.replace(run_file)
    env = {k: v for k, v in os.environ.items() if k not in ae.FORBIDDEN_ENV}
    env.update({ae.ENABLE_VAR: "1", ae.DIR_VAR: str(DIR), ae.INSTANCE_VAR: instance, ae.RUN_VAR: run_id,
                "WHATSAPP_DRY_RUN": "1", "PYTHONUTF8": "1"})
    env.pop(ae.POOLED_VAR, None)
    if pooled:
        env[ae.POOLED_VAR] = "1"
    say(f"RUN {run_id} suite={suite} pooled={int(pooled)} args={' '.join(argv) or '-'}")
    out_path = DIR / "archive" / f"pytest.{run_id}.txt"
    cmd = [sys.executable, "-X", "faulthandler", "-m", "pytest", "-q", "-rA", "-p", "no:cacheprovider",
           "-o", "faulthandler_timeout=900", SUITES[suite], *argv]
    with open(out_path, "w", encoding="utf-8") as out:
        p = subprocess.Popen(cmd, cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             encoding="utf-8", errors="replace")
        for line in p.stdout:
            sys.stdout.write(line)
            out.write(line)
        rc = p.wait()
    (DIR / "archive" / f"exit.{run_id}").write_text(f"{rc}\n", encoding="ascii")
    say(f"RUN {run_id} exit {rc}")
    return rc


# ---------------------------------------------------------------- status and teardown
def status() -> None:
    if not DIR.exists():
        print("no credential directory", flush=True)
        return
    instance = instance_id()
    print(f"instance={instance} pg={'ours' if labels_ok('container', PG_CT, instance) else 'absent/foreign'} "
          f"pgbouncer={'ours' if labels_ok('container', PGB_CT, instance) else 'absent/foreign'}", flush=True)
    for f in sorted((DIR / "archive").glob("exit.*")):
        print(f"{f.name} = {f.read_text(encoding='ascii').strip()}", flush=True)
    rp = DIR / ae.CLEANUP_REPORT_FILE
    if rp.exists():
        r = json.loads(rp.read_text(encoding="utf-8"))
        print(f"latest cleanup report: run={r.get('run_id')} status={r.get('status')}", flush=True)


def teardown() -> None:
    instance = instance_id()
    run_file, report = DIR / ae.RUN_FILE, DIR / ae.CLEANUP_REPORT_FILE
    if run_file.exists():
        prev = run_file.read_text(encoding="ascii").strip()
        r = json.loads(report.read_text(encoding="utf-8")) if report.exists() else {}
        if r.get("status") != "clean" or r.get("run_id") != prev:
            raise Stop("the last run's cleanup is not clean: environment preserved for recovery review")
    procs = sh(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                "@(Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.CommandLine "
                "-match 'test_auth_pg|test_lifecycle_pg|test_contacts_pg|test_hosted_pg' }).Count"], what="process inspection").strip()
    if procs != "0":
        raise Stop("a test_auth_pg pytest process is still running")
    for kind, name in (("container", PG_CT), ("container", PGB_CT), ("network", NET)):
        if exists(kind, name) and not labels_ok(kind, name, instance):
            raise Stop(f"{name} is not this instance's: nothing removed")
    left = psql("SELECT (SELECT count(*) FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname NOT IN "
                "('public','information_schema')) + (SELECT count(*) FROM pg_stat_activity WHERE backend_type = "
                "'client backend' AND pid <> pg_backend_pid() AND state <> 'idle') + (SELECT count(*) FROM "
                "pg_prepared_xacts);", what="leftover check") if exists("container", PG_CT) else "0"
    if left != "0":
        raise Stop("schemas, busy backends or prepared transactions remain: environment preserved")
    dest = EVIDENCE / f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{instance}"
    dest.mkdir(parents=True)
    for f in (DIR / "archive").iterdir():
        shutil.copy2(f, dest / f.name)
    for name in (ae.CLEANUP_REPORT_FILE, "provision.log", "poc-before.txt", ae.INSTANCE_FILE, ae.RUN_FILE):
        if (DIR / name).exists():
            shutil.copy2(DIR / name, dest / name)
    for f in dest.iterdir():  # evidence must never hold a secret
        if f.name in SECRET_FILES or "SCRAM-SHA-256$" in f.read_text(encoding="utf-8", errors="replace"):
            raise Stop("a secret reached the evidence directory: stopped before removal")
    say(f"T1 evidence preserved ({len(list(dest.iterdir()))} files)")
    for c in (PGB_CT, PG_CT):
        if exists("container", c):
            sh(["docker", "rm", "-f", c], what=f"remove {c}")
    if exists("network", NET):
        sh(["docker", "network", "rm", NET], what="network rm")
    if exists("container", PG_CT) or exists("container", PGB_CT) or exists("network", NET):
        raise Stop("containers or network still present")
    say("T2 containers and network removed")
    poc_after = poc_identity()
    poc_before = (DIR / "poc-before.txt").read_text(encoding="utf-8").splitlines()
    (dest / "poc-after.txt").write_text("\n".join(poc_after) + "\n", encoding="utf-8")
    for name in SECRET_FILES:
        p = DIR / name
        if p.exists():
            p.unlink()
    shutil.rmtree(DIR)
    if DIR.exists():
        raise Stop("credential directory still present")
    print("T3 credential directory removed", flush=True)
    if poc_after != poc_before:
        raise Stop("the 5.2 PoC containers' identity changed (see poc-before/poc-after in the evidence)")
    print(f"TEARDOWN-OK evidence={dest}", flush=True)


def main(argv: list[str]) -> int:
    try:
        if not argv or argv[0] not in ("preflight", "up", "run", "status", "teardown"):
            print("usage: auth_pg_provision {preflight|up|run [--pooled] [pytest args]|status|teardown}")
            return 2
        cmd = argv[0]
        if cmd == "preflight":
            preflight()
        elif cmd == "up":
            up()
        elif cmd == "run":
            return run(argv[1:])
        elif cmd == "status":
            status()
        else:
            teardown()
        return 0
    except Stop as e:
        print(f"STOP: {e}", flush=True)
        try:
            say(f"STOP: {e}")
        except OSError:
            pass
        return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

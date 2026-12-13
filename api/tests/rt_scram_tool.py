"""Batch 5.3c.3a: client-side SCRAM-SHA-256 verifier for the DISPOSABLE restricted-runtime experiment. OWNER: Tarang.

NOT PRODUCTION CODE and not a test module (pytest does not collect it). Used only by the provisioning runbook:

    python -I api/tests/rt_scram_tool.py <password file> <role> | docker exec -i udyogsaathi-pg-rt psql ...

It reads ONE generated password file (exactly 64 lowercase hex characters plus an optional newline), computes a
PostgreSQL SCRAM-SHA-256 verifier locally (RFC 5802 / RFC 7677: PBKDF2-HMAC-SHA-256 = Hi(), 4096 iterations, a random
16-byte salt), and writes a psql script that sets it with ALTER ROLE. PostgreSQL stores a pre-computed verifier as given,
so the plaintext password never reaches the server, a server log or pg_stat_activity.

Secret handling:
  * The verifier-bearing script is written ONLY to a pipe: if stdout is a terminal the tool refuses and prints nothing.
  * Role names come from a fixed allowlist; the password file must be the generated form. Every refusal prints one
    fixed line to stderr (never a path, a value, a password, a verifier or a traceback) and exits 2.
  * The script makes psql and the server quiet about it: QUIET, ECHO none, VERBOSITY terse (no statement excerpt in a
    psql error), SHOW_CONTEXT never, ON_ERROR_STOP, and session settings log_statement = none,
    log_min_error_statement = panic (a failing statement's text is never logged), log_min_duration_statement = -1.
    Those SETs run in the provisioning admin's own psql session (superuser), never on a runtime or pooled connection.

The standard library implements the primitives (hashlib.pbkdf2_hmac, hmac, hashlib.sha256); the composition below is
checked against the RFC 7677 test vector (stored key AND server key) in test_restricted_runtime_targets.py.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import sys
from pathlib import Path

# Never a bootstrap administrator. udyog_legacy_app: the Batch 5.3c.3b legacy-compatibility application role.
ALLOWED_ROLES = ("udyog_rt_runtime", "udyog_rt_stats", "udyog_legacy_app")
ITERATIONS = 4096
SALT_BYTES = 16
PASSWORD_RE = re.compile(r"[0-9a-f]{64}")
MAX_FILE_BYTES = 66  # 64 hex + CRLF at most


class Refused(Exception):
    """A fixed, value-free reason."""


def salted_password(password: bytes, salt: bytes, iterations: int) -> bytes:
    """RFC 5802 Hi(): PBKDF2 with HMAC-SHA-256, one block."""
    return hashlib.pbkdf2_hmac("sha256", password, salt, iterations)


def scram_keys(password: bytes, salt: bytes, iterations: int) -> tuple[bytes, bytes, bytes]:
    """(ClientKey, StoredKey, ServerKey) as RFC 5802 / RFC 7677 define them."""
    sp = salted_password(password, salt, iterations)
    client_key = hmac.new(sp, b"Client Key", hashlib.sha256).digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(sp, b"Server Key", hashlib.sha256).digest()
    return client_key, stored_key, server_key


def verifier(password: bytes, *, salt: bytes | None = None, iterations: int = ITERATIONS) -> str:
    """PostgreSQL's stored form: SCRAM-SHA-256$<iterations>:<salt b64>$<StoredKey b64>:<ServerKey b64>."""
    salt = secrets.token_bytes(SALT_BYTES) if salt is None else salt
    _ck, stored_key, server_key = scram_keys(password, salt, iterations)
    b64 = lambda b: base64.b64encode(b).decode("ascii")  # noqa: E731
    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


VERIFIER_RE = re.compile(r"SCRAM-SHA-256\$4096:[A-Za-z0-9+/]{22}==\$[A-Za-z0-9+/]{43}=:[A-Za-z0-9+/]{43}=")


def read_password_file(path: str) -> bytes:
    p = Path(path)
    try:
        if not p.is_absolute() or p.is_symlink() or not p.is_file():
            raise Refused("refused: the password file is not an absolute path to a regular file")
        raw = p.read_bytes()
    except Refused:
        raise
    except OSError:
        raise Refused("refused: the password file could not be read") from None
    if len(raw) > MAX_FILE_BYTES:
        raise Refused("refused: the password file is not in the generated form")
    text = raw.decode("ascii", errors="replace").rstrip("\r\n")
    if not PASSWORD_RE.fullmatch(text):
        raise Refused("refused: the password file is not in the generated form")
    return text.encode("ascii")


def script(role: str, password: bytes) -> str:
    if role not in ALLOWED_ROLES:
        raise Refused("refused: role not in the allowlist")
    v = verifier(password)
    if not VERIFIER_RE.fullmatch(v):  # never emit anything but the exact expected shape
        raise Refused("refused: internal verifier format check failed")
    return "\n".join((
        "\\set ON_ERROR_STOP on",
        "\\set QUIET on",
        "\\set ECHO none",
        "\\set ECHO_HIDDEN off",
        "\\set VERBOSITY terse",
        "\\set SHOW_CONTEXT never",
        "SET log_statement = 'none';",
        "SET log_min_error_statement = panic;",
        "SET log_min_duration_statement = -1;",
        f"ALTER ROLE {role} PASSWORD '{v}';",
        "",
    ))


def main(argv: list[str], stdout=None, stderr=None) -> int:
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    try:
        if len(argv) != 2:
            raise Refused("usage: rt_scram_tool.py <password file> <role>  (stdout must be a pipe)")
        if stdout.isatty():
            raise Refused("refused: stdout is a terminal; pipe the output straight into psql")
        out = script(argv[1], read_password_file(argv[0]))
    except Refused as e:
        print(str(e), file=stderr)
        return 2
    except Exception:  # noqa: BLE001 - never a traceback (frames could hold the password)
        print("refused: unexpected failure", file=stderr)
        return 2
    stdout.write(out)
    stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

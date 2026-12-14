"""Fail if a tracked file looks like a committed secret. Standard library only. Used by CI (docs/CI.md).

    python .github/scripts/secret_scan.py               # scan every file tracked by git
    python .github/scripts/secret_scan.py PATH [PATH]   # scan these files instead
    python .github/scripts/secret_scan.py --self-test   # prove each rule fires (synthetic values built at run time)

Findings print the file, line and rule, never the matched value. A line that is a deliberate, fake example can end
with the marker `secret-scan: allow` (and should say why). This is a guard rail for the formats this project uses,
not a full scanner: it does not replace keeping keys in .env / the host's secret store.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ALLOW_MARK = "secret-scan: allow"
MAX_BYTES = 2_000_000

# Placeholders that are fine as the password part of a database URL.
_PLACEHOLDER = re.compile(r"^(\$\{?[A-Z_]+\}?|<[^>]*>|\[[^\]]*\]|PASSWORD|password|pass|USER:PASSWORD|x+|\*+|\.\.\.|"
                          r"\$\{[A-Z_]+(:[?-][^}]*)?\})$")

RULES: list[tuple[str, re.Pattern]] = [
    ("private key block", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED |PGP )?PRIVATE KEY(?: BLOCK)?-----")),
    ("Google / Gemini API key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})\b")),
    ("Meta / WhatsApp access token", re.compile(r"\bEAA[A-Za-z0-9]{90,}\b")),
    ("Groq API key", re.compile(r"\bgsk_[A-Za-z0-9]{40,}\b")),
    ("Anthropic / OpenAI API key", re.compile(r"\bsk-(?:ant-|proj-)[A-Za-z0-9_\-]{20,}")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{20,}")),
    ("AWS access key id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
]
DB_URL = re.compile(r"\b(?:postgres(?:ql)?(?:\+\w+)?|mysql|mongodb(?:\+srv)?)://([^:/\s@'\"]+):([^@\s'\"]+)@([^/\s'\"]+)")
# Hosts where an inline password can only be a local or fake one: loopback, Compose service names, and the
# RFC 2606 / 6761 reserved names (example.*, *.example, *.invalid, *.test, *.localhost) that tests use.
LOCAL_DB_HOSTS = re.compile(r"^(localhost|127\.0\.0\.1|db|postgres|HOST|host|"
                            r"([\w.-]+\.)?example(\.(com|org|net))?|[\w.-]+\.(invalid|test|localhost))(:\d+)?$")


def env_file_problem(rel: str) -> str | None:
    name = rel.rsplit("/", 1)[-1]
    if name == ".env" or (name.startswith(".env.") and name not in (".env.example", ".env.sample", ".env.template")):
        return "environment file committed (keep .env files out of git)"
    return None


def scan_text(rel: str, text: str) -> list[tuple[str, int, str]]:
    found = []
    for n, line in enumerate(text.splitlines(), 1):
        if ALLOW_MARK in line:
            continue
        for name, rx in RULES:
            if rx.search(line):
                found.append((rel, n, name))
        for m in DB_URL.finditer(line):
            password, host = m.group(2), m.group(3)
            if not _PLACEHOLDER.match(password) and not LOCAL_DB_HOSTS.match(host):
                found.append((rel, n, "database URL with an inline password"))
    return found


def tracked_files() -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout
    return [p for p in out.decode("utf-8", "replace").split("\0") if p]


def scan(paths: list[str]) -> list[tuple[str, int, str]]:
    findings = []
    for rel in paths:
        rel = rel.replace("\\", "/")
        why = env_file_problem(rel)
        if why:
            findings.append((rel, 0, why))
        p = ROOT / rel if not Path(rel).is_absolute() else Path(rel)
        try:
            data = p.read_bytes()[:MAX_BYTES]
        except (FileNotFoundError, IsADirectoryError, PermissionError):
            continue
        if b"\0" in data[:8192]:  # binary
            continue
        findings.extend(scan_text(rel, data.decode("utf-8", "replace")))
    return findings


def self_test() -> int:
    """Every rule must fire on a synthetic sample and stay quiet on the safe ones. Samples are assembled here so
    this file itself holds no secret-shaped string."""
    a = "A" * 40
    hits = {
        "private key block": "-----BEGIN " + "RSA PRIVATE KEY-----",
        "Google / Gemini API key": "key=" + "AI" + "za" + "B" * 35,
        "GitHub token": "gh" + "p_" + a,
        "Meta / WhatsApp access token": "EA" + "A" + "b" * 120,
        "Groq API key": "gs" + "k_" + a,
        "Anthropic / OpenAI API key": "sk-" + "ant-" + a,
        "Slack token": "xo" + "xb-" + "1" * 24,
        "AWS access key id": "AK" + "IA" + "Z" * 16,
        "database URL with an inline password": "postgresql://u" + ":s3cretValue@" + "db.abcd.supabase.co:5432/postgres",
    }
    safe = [
        "DATABASE_URL=postgresql://USER:PASSWORD@HOST:6543/postgres",
        "postgresql://udyog:${UDYOG_PG_PASSWORD:?set it}@db:5432/udyogsaathi",
        "postgresql://u:p@localhost:5432/test",
        "postgresql://app_user:fakeValue@db.example.invalid:6543/postgres",
        "postgres://u:fakeValue@db.example:5432/app",
        "GEMINI_API_KEY=",
        "token = 'gh" + "p_" + a + "'  # " + ALLOW_MARK + " (fake, used by a test)",
    ]
    ok = True
    for rule, sample in hits.items():
        got = {r for _, _, r in scan_text("sample", sample)}
        if rule not in got:
            print(f"self-test FAIL: rule '{rule}' did not fire")
            ok = False
    for sample in safe:
        got = scan_text("sample", sample)
        if got:
            print(f"self-test FAIL: safe sample flagged as {got[0][2]}")
            ok = False
    for rel, expect in ((".env", True), ("web/.env.local", True), (".env.example", False), ("x/env.py", False)):
        if bool(env_file_problem(rel)) != expect:
            print(f"self-test FAIL: env-file rule wrong for {rel}")
            ok = False
    print("secret-scan self-test: " + ("ok" if ok else "FAILED"))
    return 0 if ok else 1


def main(argv: list[str]) -> int:
    if argv[:1] == ["--self-test"]:
        return self_test()
    paths = argv or tracked_files()
    findings = scan(paths)
    for rel, line, rule in findings:
        print(f"{rel}:{line}: {rule}" if line else f"{rel}: {rule}")
    print(f"secret-scan: {len(paths)} files, {len(findings)} finding(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

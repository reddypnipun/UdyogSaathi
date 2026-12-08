"""Demo launcher (T4.2/T4.5): a fresh demo database and a localhost-only API, every time. OWNER: Tarang.

    python -m scripts.demo_server --live              # real Gemini, fake STT, simulated WhatsApp (the demo)
    python -m scripts.demo_server --offline           # scripted FakeLLM, no API key (UI work, smoke tests)
    python -m scripts.demo_server --live --port 8001  # another port; an occupied port is reported, never freed

Each run creates a NEW SQLite file in .demo-db/ (unique name, created exclusively) and seeds it with the existing
SqlStore.seed(). That is the reset: no database is ever deleted, overwritten or truncated, and DATABASE_URL from .env
or the shell is never used. Old demo files stay for troubleshooting (no automatic cleanup).

Forced for this process whatever .env or the shell says: WHATSAPP_DRY_RUN=1, SIMULATE_ENABLED=1, STT_PROVIDER=fake,
LOCAL_MEDIA_ENABLED=0, USE_FAKE_LLM by mode, the demo owner number and unit name. The API binds 127.0.0.1 only, one
worker, no reload: /simulate has no login and must never be public. Stop it with Ctrl+C.
"""
from __future__ import annotations

import argparse
import os
import socket
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import MutableMapping, Optional

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
DEMO_DIR = ROOT / ".demo-db"
HOST = "127.0.0.1"
DEFAULT_PORT = 8000
DEMO_OWNER_PHONE = "910000000099"  # fake number used by the simulate fixtures; web/.env.local must match it
DEMO_UNIT_NAME = "Shree Ganesh Fabricators"


class LauncherError(RuntimeError):
    """A clear reason the demo did not start. Never contains a secret."""


@dataclass
class Launch:
    mode: str  # "live" | "offline"
    port: int
    db_path: Path
    database_url: str

    @property
    def url(self) -> str:
        return f"http://{HOST}:{self.port}"


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m scripts.demo_server", description="Start the local demo API.")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", dest="mode", action="store_const", const="live",
                      help="real Gemini (GEMINI_API_KEY from .env), fake STT, simulated WhatsApp")
    mode.add_argument("--offline", dest="mode", action="store_const", const="offline",
                      help="scripted FakeLLM, no API key needed")
    p.add_argument("--port", type=_port, default=DEFAULT_PORT, help=f"localhost port (default {DEFAULT_PORT})")
    return p.parse_args(argv)


def _port(text: str) -> int:
    try:
        n = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"port must be a whole number, got {text!r}") from None
    if not 1024 <= n <= 65535:
        raise argparse.ArgumentTypeError(f"port must be between 1024 and 65535, got {n}")
    return n


def load_env(environ: MutableMapping[str, str], env_file: Path = ENV_FILE) -> None:
    """Values from .env fill only what the shell has not set (like load_dotenv). .env is only read."""
    if env_file.is_file():
        for k, v in dotenv_values(env_file, encoding="utf-8").items():
            if v is not None and k not in environ:
                environ[k] = v


def safety_env(mode: str, database_url: str) -> dict[str, str]:
    return {"WHATSAPP_DRY_RUN": "1", "SIMULATE_ENABLED": "1", "STT_PROVIDER": "fake", "LOCAL_MEDIA_ENABLED": "0",
            "USE_FAKE_LLM": "1" if mode == "offline" else "0", "OWNER_PHONE": DEMO_OWNER_PHONE,
            "UNIT_NAME": DEMO_UNIT_NAME, "DATABASE_URL": database_url}


def require_live_key(environ: MutableMapping[str, str]) -> None:
    if not (environ.get("GEMINI_API_KEY") or "").strip():
        raise LauncherError("Live mode needs GEMINI_API_KEY in .env (it is missing or blank). Add it, or start "
                            "with --offline for a scripted run. There is no automatic fallback.")


def port_in_use(port: int, host: str = HOST) -> bool:
    """True if something already answers on host:port or the port cannot be bound. Nothing is stopped."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as c:
        c.settimeout(0.5)
        if c.connect_ex((host, port)) == 0:
            return True
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as b:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows: do not share a port another socket holds
            b.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            b.bind((host, port))
        except OSError:
            return True
    return False


def new_db_path(demo_dir: Path = DEMO_DIR, now: Optional[datetime] = None) -> Path:
    """Create a new, empty, uniquely named file (exclusive create: an existing file is never reused or touched)."""
    demo_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    for _ in range(10):
        path = demo_dir / f"demo-{stamp}-{uuid.uuid4().hex[:8]}.db"
        try:
            with open(path, "x", encoding="utf-8"):
                pass
            return path
        except FileExistsError:
            continue
    raise LauncherError(f"could not create a new demo database file in {demo_dir}")


def sqlite_url(path: Path) -> str:
    return "sqlite:///" + path.resolve().as_posix()  # Windows: sqlite:///C:/...; POSIX: sqlite:////home/...


def init_store(database_url: str) -> dict:
    """Open and seed the new database with the existing SqlStore (as the API will), then report its contents."""
    from api.store_sql import SqlStore
    s = SqlStore(database_url, owner_phone=DEMO_OWNER_PHONE)
    try:
        s.seed()
        return {"parties": len(s.list_parties()), "enquiries": len(s.list_enquiries()),
                "approvals": len(s.list_approvals()), "runs": len(s.list_runs()),
                "owner_messages": len(s.owner_messages())}
    finally:
        s.close()


def prepare(mode: str, port: int, environ: MutableMapping[str, str], env_file: Path = ENV_FILE,
            demo_dir: Path = DEMO_DIR) -> Launch:
    """Everything before the server starts; raises LauncherError before creating anything when it cannot run."""
    load_env(environ, env_file)
    if mode == "live":
        require_live_key(environ)
    if port_in_use(port):
        raise LauncherError(f"Port {port} on {HOST} is already in use. Stop the program using it yourself, or start "
                            f"with --port <another port> (and point NEXT_PUBLIC_API_URL at it).")
    db = new_db_path(demo_dir)
    url = sqlite_url(db)
    environ.update(safety_env(mode, url))
    return Launch(mode=mode, port=port, db_path=db, database_url=url)


def summary(launch: Launch, counts: dict) -> str:
    llm = "live Gemini" if launch.mode == "live" else "offline FakeLLM (scripted, no API key)"
    return "\n".join([
        "UdyogSaathi demo API",
        f"  mode:      {llm}; speech-to-text: fake transcript",
        f"  WhatsApp:  SIMULATED (dry run): nothing is sent; see GET /simulate/outbox",
        f"  API:       {launch.url}   (localhost only; health: {launch.url}/health)",
        f"  database:  NEW {launch.db_path}",
        f"             seeded: {counts['parties']} parties; {counts['enquiries']} enquiries, "
        f"{counts['approvals']} approvals, {counts['runs']} runs, {counts['owner_messages']} owner messages",
        f"  web/.env.local: NEXT_PUBLIC_API_URL={launch.url}  NEXT_PUBLIC_USE_MOCKS=0  "
        f"NEXT_PUBLIC_SIM_OWNER_PHONE={DEMO_OWNER_PHONE}",
        "  Stop: Ctrl+C. Fresh run: start this command again (a new database each time).",
    ])


def main(argv: Optional[list[str]] = None, environ: Optional[MutableMapping[str, str]] = None,
         env_file: Path = ENV_FILE, demo_dir: Path = DEMO_DIR) -> int:
    args = parse_args(argv)
    environ = os.environ if environ is None else environ
    try:
        launch = prepare(args.mode, args.port, environ, env_file, demo_dir)
        counts = init_store(launch.database_url)
    except LauncherError as e:
        print(f"Demo not started: {e}", file=sys.stderr)
        return 2
    print(summary(launch, counts), flush=True)
    import uvicorn
    uvicorn.run("api.main:app", host=HOST, port=launch.port, workers=1, reload=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())

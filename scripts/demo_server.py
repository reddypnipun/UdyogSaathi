"""Demo launcher (T4.2/T4.5): a fresh demo database and a localhost-only API, every time. OWNER: Tarang.

    python -m scripts.demo_server --live              # real Gemini, fake STT, simulated WhatsApp (the demo)
    python -m scripts.demo_server --offline           # scripted FakeLLM, no API key (UI work, smoke tests)
    python -m scripts.demo_server --live --port 8001  # another port; an occupied port is reported, never freed
    python -m scripts.demo_server --manual            # Assisted WhatsApp: real Gemini, imports on, manual sending

--manual (Assisted WhatsApp): live Gemini, ASSISTED_ENABLED=1, WHATSAPP_OUTBOUND_MODE=manual, SIMULATE_ENABLED=0. The
app sends nothing; the owner sends approved messages from their own WhatsApp through Click-to-Chat links, only to
consenting contacts registered in MANUAL_WHATSAPP_CONTACTS (.env; checked at start, numbers never printed). The links
hold real numbers and quotes: keep it on this computer, never behind a public tunnel. Voice-note imports (batch 4)
are on only when .env sets STT_PROVIDER=groq with a non-empty STT_API_KEY: then real speech-to-text is kept for
--manual; otherwise STT is forced to fake and voice-note import is off (text imports work either way).

Each run creates a NEW SQLite file in .demo-db/ (unique name, created exclusively) and seeds it with the existing
SqlStore.seed(). That is the reset: no database is ever deleted, overwritten or truncated, and DATABASE_URL from .env
or the shell is never used. Old demo files stay for troubleshooting (no automatic cleanup).

Forced for this process whatever .env or the shell says: WHATSAPP_DRY_RUN=1, STT_PROVIDER=fake (--manual: groq if
configured, above), LOCAL_MEDIA_ENABLED=0,
USE_FAKE_LLM by mode, the demo owner number and unit name; --live / --offline: SIMULATE_ENABLED=1 and
WHATSAPP_OUTBOUND_MODE=cloud (simulated WhatsApp, as before); --manual: the settings above. The API binds 127.0.0.1 only, one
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
    contacts: tuple = ()  # --manual: registered party ids (never numbers)
    audio_import: bool = False  # --manual with real STT configured: voice-note imports on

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
    mode.add_argument("--manual", dest="mode", action="store_const", const="manual",
                      help="Assisted WhatsApp: real Gemini, text imports, owner sends approved messages by hand")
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


def real_stt_configured(environ: MutableMapping[str, str]) -> bool:
    """--manual only: .env (or the shell) asks for real speech-to-text, STT_PROVIDER=groq with a non-empty
    STT_API_KEY. Configured, not verified: nothing is sent to the provider here. The key is never printed."""
    return environ.get("STT_PROVIDER") == "groq" and bool((environ.get("STT_API_KEY") or "").strip())


def safety_env(mode: str, database_url: str, real_stt: bool = False) -> dict[str, str]:
    env = {"WHATSAPP_DRY_RUN": "1", "SIMULATE_ENABLED": "1", "STT_PROVIDER": "fake", "LOCAL_MEDIA_ENABLED": "0",
           "USE_FAKE_LLM": "1" if mode == "offline" else "0", "OWNER_PHONE": DEMO_OWNER_PHONE,
           "UNIT_NAME": DEMO_UNIT_NAME, "DATABASE_URL": database_url, "WHATSAPP_OUTBOUND_MODE": "cloud"}
    if mode == "manual":  # no simulated identities next to real recipients; dry run stays on as a second guard
        env |= {"SIMULATE_ENABLED": "0", "ASSISTED_ENABLED": "1", "WHATSAPP_OUTBOUND_MODE": "manual"}
        if real_stt:  # voice-note imports (batch 4): the real provider, never fake (fake turns them off)
            env["STT_PROVIDER"] = "groq"
    return env


def check_manual_contacts(environ: MutableMapping[str, str]) -> list[str]:
    """--manual: the registered contacts must be valid against the seed's party book (api.manual rules), else the
    demo does not start and nothing is created. Returns the registered party ids (never numbers)."""
    import json
    from api.deps import SEED
    from api.manual import ContactsError, check_contacts, parse_contacts, seed_numbers
    from shared.models import Party
    parties = [Party(**{k: v for k, v in p.items() if not k.startswith("_")})
               for p in json.loads(SEED.read_text(encoding="utf-8"))["parties"]]
    try:
        contacts = parse_contacts(environ.get("MANUAL_WHATSAPP_CONTACTS"))
        check_contacts(contacts, parties, DEMO_OWNER_PHONE, seed_numbers())
    except ContactsError as e:
        raise LauncherError(f"MANUAL_WHATSAPP_CONTACTS is not valid ({e}). Fix it in .env; no WhatsApp link "
                            "would be made with it.") from None
    return sorted(contacts)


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
    if mode in ("live", "manual"):
        require_live_key(environ)
    contacts = check_manual_contacts(environ) if mode == "manual" else []
    if port_in_use(port):
        raise LauncherError(f"Port {port} on {HOST} is already in use. Stop the program using it yourself, or start "
                            f"with --port <another port> (and point NEXT_PUBLIC_API_URL at it).")
    real_stt = mode == "manual" and real_stt_configured(environ)
    db = new_db_path(demo_dir)
    url = sqlite_url(db)
    environ.update(safety_env(mode, url, real_stt))
    return Launch(mode=mode, port=port, db_path=db, database_url=url, contacts=tuple(contacts), audio_import=real_stt)


def summary(launch: Launch, counts: dict) -> str:
    llm = "offline FakeLLM (scripted, no API key)" if launch.mode == "offline" else "live Gemini"
    if launch.mode == "manual":
        whatsapp = [
            "  WhatsApp:  MANUAL (Assisted): the app sends nothing. Approved messages open in your own WhatsApp",
            "             (Click-to-Chat) and you press Send. Simulation is off; text imports are on.",
            f"             registered contacts: {', '.join(launch.contacts) or 'none (no WhatsApp link can be made)'}",
            "             Real numbers and quotes: keep this on this computer, never behind a public tunnel.",
            "  voice-note import: " + ("ON (real transcription by Groq; the key is configured, not yet verified)"
                                       if launch.audio_import else
                                       "off (set STT_PROVIDER=groq and STT_API_KEY in .env to turn it on)"),
        ]
    else:
        whatsapp = ["  WhatsApp:  SIMULATED (dry run): nothing is sent; see GET /simulate/outbox"]
    stt = "Groq (real)" if launch.audio_import else "fake transcript"
    return "\n".join([
        "UdyogSaathi demo API",
        f"  mode:      {llm}; speech-to-text: {stt}",
        *whatsapp,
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

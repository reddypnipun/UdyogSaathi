"""T4.2/T4.5 demo launcher and non-destructive reset (scripts/demo_server.py). OWNER: Tarang.

Every test uses a temporary .env, a temporary demo directory and a plain dict as the environment, so os.environ and
the real .env are never read or changed. uvicorn.run is replaced (no server starts) and outbound network is blocked.
"""
from __future__ import annotations

import hashlib
import socket
from datetime import datetime
from pathlib import Path

import pytest

from scripts import demo_server as ds

SECRET_KEY = "AIza-test-secret-do-not-print-123"
PG_URL = "postgresql://team_user:pg-secret-pw@db.example.invalid:6543/postgres"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    real_connect_ex = socket.socket.connect_ex

    def local_only(self, address):  # the launcher's own port probe on 127.0.0.1 is the only connection allowed
        if address[0] != "127.0.0.1":
            raise AssertionError(f"network call attempted to {address[0]}")
        return real_connect_ex(self, address)
    monkeypatch.setattr(socket.socket, "connect_ex", local_only)
    monkeypatch.setattr(socket.socket, "connect", lambda self, a: (_ for _ in ()).throw(AssertionError("network")))


@pytest.fixture
def ran(monkeypatch):
    calls = []
    import uvicorn
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: calls.append((a, k)))
    return calls


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def env_file(tmp_path: Path, **values) -> Path:
    p = tmp_path / ".env"
    p.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    return p


def launch(tmp_path, argv, environ, envf=None):
    envf = envf or env_file(tmp_path)
    return ds.main([*argv, "--port", str(free_port())], environ=environ, env_file=envf, demo_dir=tmp_path / "demo")


def digest(p: Path) -> tuple:
    return p.stat().st_size, p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest()


# ---------------------------------------------------------------- safety configuration
def test_safety_settings_override_shell_and_env_file(tmp_path, ran):
    envf = env_file(tmp_path, WHATSAPP_DRY_RUN="0", SIMULATE_ENABLED="0", STT_PROVIDER="groq",
                    LOCAL_MEDIA_ENABLED="1", OWNER_PHONE="919812345678", UNIT_NAME="Other Unit",
                    DATABASE_URL=PG_URL, GEMINI_API_KEY=SECRET_KEY)
    environ = {"WHATSAPP_DRY_RUN": "0", "USE_FAKE_LLM": "1", "STT_PROVIDER": "openai", "LOCAL_MEDIA_ENABLED": "1",
               "DATABASE_URL": "sqlite:///shared.db"}
    assert launch(tmp_path, ["--live"], environ, envf) == 0
    assert {k: environ[k] for k in ("WHATSAPP_DRY_RUN", "SIMULATE_ENABLED", "STT_PROVIDER", "LOCAL_MEDIA_ENABLED",
                                    "USE_FAKE_LLM", "OWNER_PHONE", "UNIT_NAME")} == {
        "WHATSAPP_DRY_RUN": "1", "SIMULATE_ENABLED": "1", "STT_PROVIDER": "fake", "LOCAL_MEDIA_ENABLED": "0",
        "USE_FAKE_LLM": "0", "OWNER_PHONE": "910000000099", "UNIT_NAME": "Shree Ganesh Fabricators"}
    assert environ["DATABASE_URL"].startswith("sqlite:///") and "/demo/demo-" in environ["DATABASE_URL"]


def test_offline_mode_sets_fake_llm_and_needs_no_key(tmp_path, ran):
    environ = {"USE_FAKE_LLM": "0"}
    assert launch(tmp_path, ["--offline"], environ) == 0
    assert environ["USE_FAKE_LLM"] == "1" and "GEMINI_API_KEY" not in environ
    assert len(ran) == 1


@pytest.mark.parametrize("key", [None, "", "   "], ids=["missing", "empty", "blank"])
def test_live_mode_without_key_fails_clearly_and_creates_nothing(tmp_path, ran, capsys, key):
    environ = {} if key is None else {"GEMINI_API_KEY": key}
    assert launch(tmp_path, ["--live"], environ) == 2
    err = capsys.readouterr().err
    assert "GEMINI_API_KEY" in err and "--offline" in err
    assert ran == [] and not (tmp_path / "demo").exists()
    assert environ.get("USE_FAKE_LLM") is None  # no silent fallback to FakeLLM


def test_mode_is_required():
    with pytest.raises(SystemExit):
        ds.parse_args([])


# ---------------------------------------------------------------- the demo database
def test_configured_databases_are_never_used_or_touched(tmp_path, ran):
    from api.store_sql import SqlStore
    shared = tmp_path / "shared.db"
    s = SqlStore(f"sqlite:///{shared.as_posix()}", owner_phone="910000000099")
    s.seed()
    s.close()
    old_demo = tmp_path / "demo" / "demo-20261208-100000-deadbeef.db"
    old_demo.parent.mkdir()
    old_demo.write_bytes(b"older demo run")
    before = digest(shared), digest(old_demo)
    environ = {"DATABASE_URL": f"sqlite:///{shared.as_posix()}"}
    envf = env_file(tmp_path, DATABASE_URL=PG_URL)
    assert launch(tmp_path, ["--offline"], environ, envf) == 0
    assert shared.as_posix() not in environ["DATABASE_URL"] and "postgresql" not in environ["DATABASE_URL"]
    assert (digest(shared), digest(old_demo)) == before
    assert len(list((tmp_path / "demo").glob("*.db"))) == 2  # the old one, untouched, and the new one


def test_two_launches_in_the_same_second_get_different_new_files(tmp_path):
    now = datetime(2026, 12, 8, 10, 0, 0)
    a, b = ds.new_db_path(tmp_path, now), ds.new_db_path(tmp_path, now)
    assert a != b and a.exists() and b.exists() and a.parent == b.parent == tmp_path
    assert a.name.startswith("demo-20261208-100000-") and a.suffix == ".db"


def test_an_existing_file_is_never_reused(tmp_path, monkeypatch):
    taken = tmp_path / "demo-20261208-100000-aaaaaaaa.db"
    taken.write_bytes(b"keep me")
    hexes = iter(["a" * 32, "b" * 32])
    monkeypatch.setattr(ds.uuid, "uuid4", lambda: type("U", (), {"hex": next(hexes)})())
    p = ds.new_db_path(tmp_path, datetime(2026, 12, 8, 10, 0, 0))
    assert p.name == "demo-20261208-100000-bbbbbbbb.db" and taken.read_bytes() == b"keep me"


def test_sqlite_url_is_absolute_with_forward_slashes(tmp_path):
    url = ds.sqlite_url(tmp_path / "demo" / "x.db")
    assert url.startswith("sqlite:///") and "\\" not in url and url.endswith("/demo/x.db")


def test_new_database_is_seeded_and_has_no_old_state(tmp_path):
    """A used database (an enquiry, approval, run and owner message) must not leak into the next launch."""
    from api.store_sql import SqlStore
    from shared.models import AgentRun, ApprovalRequest, Enquiry
    first = ds.sqlite_url(ds.new_db_path(tmp_path))
    ds.init_store(first)
    s = SqlStore(first, owner_phone="910000000099")
    s.add_enquiry(Enquiry(id="enq_old", buyer_id="b_auto", product="bracket", qty=500, created_at=datetime.now()))
    s.add_approval(ApprovalRequest(id="appr_old", run_id="run_old", action="send_quote", to_party_id="b_auto",
                                   preview_text="old", args={}, created_at=datetime.now()))
    s.save_run(AgentRun(id="run_old", event_id="ev_old", status="done", started_at=datetime.now()))
    s.outbox_owner("old message", "run_old")
    s.close()

    second = ds.sqlite_url(ds.new_db_path(tmp_path))
    counts = ds.init_store(second)
    assert counts["parties"] > 0
    assert {k: counts[k] for k in ("enquiries", "approvals", "runs", "owner_messages")} == {
        "enquiries": 0, "approvals": 0, "runs": 0, "owner_messages": 0}
    s2 = SqlStore(second, owner_phone="910000000099")
    try:
        assert s2.rates_for("MS angle") and s2.settings().owner_phone == "910000000099"
    finally:
        s2.close()
    s1 = SqlStore(first, owner_phone="910000000099")
    try:
        assert s1.get_enquiry("enq_old") is not None  # the earlier run's database is kept as it was
    finally:
        s1.close()


# ---------------------------------------------------------------- server binding and output
def test_server_binds_localhost_one_worker_no_reload(tmp_path, ran):
    assert launch(tmp_path, ["--offline"], {}) == 0
    ((args, kwargs),) = ran
    assert args == ("api.main:app",)
    assert kwargs["host"] == "127.0.0.1" and kwargs["workers"] == 1 and kwargs["reload"] is False


@pytest.mark.parametrize("bad", ["0", "80", "65536", "abc", "-1"])
def test_invalid_port_is_refused(bad):
    with pytest.raises(SystemExit):
        ds.parse_args(["--offline", "--port", bad])


def test_occupied_port_is_reported_and_nothing_is_stopped_or_created(tmp_path, ran, capsys):
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        port = busy.getsockname()[1]
        rc = ds.main(["--offline", "--port", str(port)], environ={}, env_file=env_file(tmp_path),
                     demo_dir=tmp_path / "demo")
        assert busy.fileno() != -1  # our listener is still open: nothing was killed
    assert rc == 2 and ran == [] and not (tmp_path / "demo").exists()
    assert f"Port {port}" in capsys.readouterr().err


def test_startup_output_has_no_secrets(tmp_path, ran, capsys):
    envf = env_file(tmp_path, GEMINI_API_KEY=SECRET_KEY, DATABASE_URL=PG_URL, WHATSAPP_TOKEN="wa-secret-token",
                    COMMODITY_PRICE_API_KEY="cp-secret", OWNER_PHONE="919812345678")
    assert launch(tmp_path, ["--live"], {}, envf) == 0
    out = capsys.readouterr()
    text = out.out + out.err
    for secret in (SECRET_KEY, "pg-secret-pw", "team_user", "wa-secret-token", "cp-secret", "919812345678"):
        assert secret not in text
    assert "live Gemini" in text and "SIMULATED" in text and "127.0.0.1" in text and "NEW " in text


def test_env_file_is_only_read(tmp_path, ran):
    envf = env_file(tmp_path, GEMINI_API_KEY=SECRET_KEY, WHATSAPP_DRY_RUN="0")
    before = digest(envf)
    assert launch(tmp_path, ["--live"], {}, envf) == 0
    assert digest(envf) == before

"""Genuine HTTPS browser -> Next /api -> hosted API -> restricted PgBouncer acceptance.

Run only through auth_pg_provision run --pooled --suite browser after a hosted web build.
The accepted disposable environment owns all database identities and cleanup decisions.
"""
from __future__ import annotations

import http.client
import os
from pathlib import Path
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import urlopen

import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from api import auth, control_plane as cp, workspace_context as wc
from api.tests import auth_pg_env as ae
from api.tests.test_hosted_pg import seed_rate_request
from api.tests.test_lifecycle_pg import _guarded, _module_isolation, adopt_all, env, ready  # noqa: F401
from agent.business_identity import BusinessIdentity, bind_business_identity
from agent.registry import ToolContext
from agent.tools.action_tools import DraftQuoteIn, draft_quote, check_quote_approval
from shared.models import AgentEvent, EventKind
from sqlalchemy import text


pytestmark = pytest.mark.skipif(not ae.requested(), reason="opt-in: disposable hosted browser environment")
ROOT = Path(__file__).resolve().parents[2]
API_PORT, WEB_PORT, TLS_PORT = 18005, 13005, 13445


def _free(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _certificate(directory: Path) -> tuple[Path, Path]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
            .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
            .sign(key, hashes.SHA256()))
    key_path, cert_path = directory / "local.key", directory / "local.crt"
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return key_path, cert_path


class _HttpsProxy(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def _forward(self):
        size = int(self.headers.get("Content-Length", "0"))
        if size > 65536:
            self.send_error(413)
            return
        body = self.rfile.read(size) if size else None
        conn = http.client.HTTPConnection("127.0.0.1", WEB_PORT, timeout=35)
        try:
            headers = {k: v for k, v in self.headers.items() if k.lower() not in
                       {"connection", "transfer-encoding", "content-length"}}
            headers["X-Forwarded-Proto"] = "https"
            conn.request(self.command, self.path, body=body, headers=headers)
            response = conn.getresponse()
            data = response.read()
            self.send_response(response.status)
            for k, v in response.getheaders():
                if k.lower() not in {"connection", "transfer-encoding", "content-length"}:
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionAbortedError):
                    pass  # a browser navigation can cancel an already forwarded asset
        finally:
            conn.close()

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = _forward


def _await_http(url: str, *, context=None, timeout=45):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            with urlopen(url, timeout=3, context=context) as response:
                if response.status == 200:
                    return
        except Exception:
            time.sleep(0.3)
    pytest.fail("local acceptance server did not become ready")


def test_real_browser_through_restricted_pooler(env, monkeypatch):
    assert env.pooled, "browser acceptance requires the transaction-mode pooler"
    assert all(_free(p) for p in (API_PORT, WEB_PORT, TLS_PORT)), "acceptance ports must be free"
    assert (ROOT / "web/.next/BUILD_ID").is_file(), "build hosted frontend first"
    ready(env)
    settings = {
        "STORAGE_MODE": "hosted", "UDYOG_DISPOSABLE_HOSTED_TEST": "I_UNDERSTAND_THIS_IS_TEST_ONLY",
        "UDYOG_PUBLIC_ORIGINS": f"https://localhost:{TLS_PORT}", "USE_FAKE_LLM": "1", "WHATSAPP_DRY_RUN": "1",
        "WHATSAPP_OUTBOUND_MODE": "manual", "REGISTRATION_KINDS": "business,trial",
        "REGISTRATION_MAX_ACCOUNTS": "20", "REGISTRATION_MAX_WORKSPACES": "20",
        "REGISTRATION_MAX_TRIAL_WORKSPACES": "10", "AGENT_EXECUTION_ENABLED": "1",
        "AGENT_PROVIDER_BUDGET_UNITS": "100", "AGENT_WORKSPACE_BUDGET_UNITS": "30",
        "AGENT_TRIAL_BUDGET_UNITS": "10", "AGENT_UNITS_PER_JOB": "3", "AGENT_MAX_CONCURRENT": "1",
        "AGENT_MAX_CONCURRENT_PER_WORKSPACE": "1", "AGENT_MAX_QUEUED_PER_WORKSPACE": "10",
        "CONTROL_ADMIN_DATABASE_URL": str(ae.url_for(env.cfg, "owner")),
        "CONTROL_RUNTIME_DATABASE_URL": str(ae.url_for(env.cfg, "control-pooled", "udyog_auth")),
        "WORKSPACE_RUNTIME_DATABASE_URL": str(ae.url_for(env.cfg, "runtime-pooled", "udyog_auth")),
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    from api.tests.hosted_test_server import app
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=API_PORT,
                                           access_log=False, log_level="warning"))
    api_thread = threading.Thread(target=server.run, name="acceptance-api")
    web = None
    proxy = None
    tls_thread = None
    seeded = threading.Event()
    member_ready = threading.Event()
    seed_stop = threading.Event()
    seed_error = []

    def seed_review():
        try:
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline and not seed_stop.is_set():
                runtime = wc.active_runtime(app)
                if runtime is not None:
                    with env.owner.connect() as conn:
                        wid = conn.execute(text("SELECT workspace_id FROM udyog_control.workspaces "
                                                "WHERE unit_name = 'Fictional Fasteners Works'")).scalar()
                    if wid:
                        admin = cp.ControlAdmin(env.owner)
                        record = runtime._directory.lookup(wid)
                        store = runtime._stores.store_for(record)
                        party = next((p for p in store.list_parties() if p.name == "Fictional Supplier"), None)
                        if party is not None:
                            store.seed()  # fictional rate book and recipe for live costing and slider checks
                            seed_rate_request(store, party.model_dump(), "appr_browser_1", "Fictional Fasteners Works")
                            seeded.set()
                            admin.create_user(auth.new_user_id(), "fictionalmember510",
                                              auth.CredentialHasher().hash(auth.check_new_password(
                                                  "SilverTrain-Window-8246", "fictionalmember510")))
                            admin.add_membership("fictionalmember510", wid, "member")
                            break
                seed_stop.wait(0.25)
            while time.monotonic() < deadline and not seed_stop.is_set():
                with env.owner.connect() as conn:
                    trial = conn.execute(text("SELECT workspace_id FROM udyog_control.workspaces "
                                              "WHERE kind = 'trial' LIMIT 1")).scalar()
                if trial:
                    cp.ControlAdmin(env.owner).add_membership("fictionalmember510", trial, "member")
                    member_ready.set()
                    return
                seed_stop.wait(0.25)
        except BaseException as error:
            seed_error.append(type(error).__name__)

    seed_thread = threading.Thread(target=seed_review, name="acceptance-seed")
    try:
        api_thread.start()
        _await_http(f"http://127.0.0.1:{API_PORT}/health")
        seed_thread.start()
        with tempfile.TemporaryDirectory(prefix="acceptance-", dir=ROOT / "web/.next") as temporary:
            key, cert = _certificate(Path(temporary))
            web_env = {k: v for k, v in os.environ.items() if k not in ae.FORBIDDEN_ENV}
            web_env.update({"NODE_ENV": "production", "NEXT_PUBLIC_HOSTED_MODE": "1", "NEXT_PUBLIC_API_URL": "/api",
                            "NEXT_PUBLIC_USE_MOCKS": "0", "UDYOG_API_INTERNAL_URL": f"http://127.0.0.1:{API_PORT}/"})
            web = subprocess.Popen(["node", "node_modules/next/dist/bin/next", "start", "-H", "127.0.0.1",
                                    "-p", str(WEB_PORT)], cwd=ROOT / "web", env=web_env,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _await_http(f"http://127.0.0.1:{WEB_PORT}/api/health")
            proxy = ThreadingHTTPServer(("127.0.0.1", TLS_PORT), _HttpsProxy)
            ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ssl_context.load_cert_chain(cert, key)
            proxy.socket = ssl_context.wrap_socket(proxy.socket, server_side=True)
            tls_thread = threading.Thread(target=proxy.serve_forever, name="acceptance-tls")
            tls_thread.start()
            _await_http(f"https://localhost:{TLS_PORT}/api/health", context=ssl._create_unverified_context())
            result = subprocess.run(["node", "tests/hosted-browser.mjs"], cwd=ROOT / "web",
                                    env={**web_env, "UDYOG_ACCEPTANCE_ORIGIN": f"https://localhost:{TLS_PORT}"},
                                    capture_output=True, text=True, timeout=180)
            assert result.returncode == 0, f"browser acceptance failed: {result.stdout[-2000:]} {result.stderr[-2000:]}"
            assert seeded.is_set() and not seed_error, f"test approval fixture failed: {seed_error}"
            assert member_ready.is_set(), "test member workspace fixture did not finish"
            with env.owner.connect() as conn:
                wid = conn.execute(text("SELECT workspace_id FROM udyog_control.workspaces "
                                        "WHERE unit_name = 'Fictional Fasteners Works'")).scalar_one()
            record = wc.active_runtime(app)._directory.lookup(wid)
            store = wc.active_runtime(app)._stores.store_for(record)
            enquiry = next(e for e in store.list_enquiries() if e.product == "steel bracket" and e.qty == 100)
            costing = store.get_result(enquiry.id)
            suggested = next(p.price for p in costing.price_points if p.name == "suggested")
            ctx = ToolContext(run_id="browser_quote", event=AgentEvent(id="browser_quote", kind=EventKind.owner_message,
                               created_at=datetime.now(timezone.utc)), store=store, llm=None,
                               settings=store.settings(), seen_numbers=set())
            with bind_business_identity(BusinessIdentity(store.schema, record.config.unit_name,
                                                         store.settings().workshop_city)):
                low = draft_quote(DraftQuoteIn(enquiry_id=enquiry.id,
                                               price_per_piece=costing.walk_away - Decimal("1")), ctx)
                assert not low.ok and "G5" in (low.error or "")
                quote = draft_quote(DraftQuoteIn(enquiry_id=enquiry.id, price_per_piece=suggested), ctx)
                assert quote.ok, quote.error
                approval = store.get_approval(quote.pending_approval_id)
                assert approval.action == "send_quote" and approval.status == "pending"
                assert check_quote_approval(store, approval) is None
    finally:
        seed_stop.set()
        if seed_thread.ident is not None:
            seed_thread.join(10)
        if proxy is not None:
            proxy.shutdown()
            proxy.server_close()
        if tls_thread is not None:
            tls_thread.join(5)
        if web is not None:
            web.terminate()
            web.wait(timeout=10)
        server.should_exit = True
        api_thread.join(40)
        assert not api_thread.is_alive(), "API did not complete bounded shutdown"
        assert wc.active_runtime(app) is None, "hosted runtime leaked"
        assert not any(t.name.startswith("udyog-agent-") for t in threading.enumerate()), "worker leaked"
        adopt_all(env)

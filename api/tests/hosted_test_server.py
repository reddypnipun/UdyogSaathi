"""Disposable HTTP acceptance entry point. Deliberately excluded from the API image.

The production api.main:app lifespan always refuses hosted mode. This module can run only
inside the dedicated test process with FakeLLM and a loopback public origin.
"""
from contextlib import asynccontextmanager
import os
from urllib.parse import urlsplit

from api import main, workspace_context as wc
from api.hosted_bootstrap import build_from_environment


@asynccontextmanager
async def test_lifespan(app):
    origin = os.environ.get("UDYOG_PUBLIC_ORIGINS", "")
    parsed = urlsplit(origin)
    if (os.environ.get("UDYOG_DISPOSABLE_HOSTED_TEST") != "I_UNDERSTAND_THIS_IS_TEST_ONLY"
            or os.environ.get("USE_FAKE_LLM") != "1"
            or os.environ.get("WHATSAPP_DRY_RUN") != "1"
            or os.environ.get("STORAGE_MODE") != "hosted"
            or parsed.scheme != "https" or parsed.path or parsed.query or parsed.fragment
            or parsed.hostname not in {"localhost", "127.0.0.1"}
            or parsed.port is None
            or not all(os.environ.get(key) for key in
                       ("CONTROL_ADMIN_DATABASE_URL", "CONTROL_RUNTIME_DATABASE_URL", "WORKSPACE_RUNTIME_DATABASE_URL"))):
        raise RuntimeError("disposable hosted test server configuration refused")
    wc.HOSTED_ACTIVATION_ENABLED = True
    try:
        async with wc.hosted_lifespan(app, build_from_environment):
            yield
    finally:
        wc.HOSTED_ACTIVATION_ENABLED = False


app = main.app
app.router.lifespan_context = test_lifespan

"""Dormant hosted runtime assembly. Normal activation remains guarded by workspace_context's code constant.

Runtime credentials are separate: a non-superuser owner on a DIRECT connection for optional registration,
restricted control and workspace roles on the transaction pooler. Operator superuser credentials never enter
this process. No migration runs here; startup verifies versions, grants and the authorization functions.
"""
from __future__ import annotations

import os

from api import auth, authorization_sql as az, control_plane as cp, hosted_execution as hx, workspace_lifecycle as wl
from api import workspace_storage as ws
from agent.llm import FakeLLM, GeminiLLM


def build_from_environment(*, start_workers: bool = True):
    names = ("CONTROL_ADMIN_DATABASE_URL", "CONTROL_RUNTIME_DATABASE_URL", "WORKSPACE_RUNTIME_DATABASE_URL")
    urls = [os.environ.get(name, "") for name in names]
    if not all(urls) or len(set(urls)) != len(urls):
        raise ValueError("three distinct hosted database credentials are required")
    origins = auth.OriginPolicy.from_env(os.environ)
    registration = wl.RegistrationPolicy.from_env(os.environ)
    execution = hx.ExecutionPolicy.from_env(os.environ)
    llm_factory = None
    if execution is not None:
        fake = os.environ.get("USE_FAKE_LLM") == "1"
        if not fake and not (os.environ.get("GEMINI_API_KEY") or "").strip():
            raise ValueError("hosted agent credentials are required when FakeLLM is off")
        llm_factory = (lambda: FakeLLM([{"text": "Noted."}])) if fake else (lambda: GeminiLLM(retries=False))

    def engines():
        runtime = ws.make_runtime_engine(urls[2])
        try:
            admin = ws.make_admin_engine(urls[0], nullpool=True)
            try:
                control = cp.make_control_engine(urls[1])
                try:
                    return cp.HostedEngines(ws.SharedEngines(runtime, admin), control)
                except BaseException:
                    control.dispose()
                    raise
            except BaseException:
                admin.dispose()
                raise
        except BaseException:
            runtime.dispose()
            raise

    runtime = auth.build_hosted_runtime(engines, origins=origins,
                                        registration=registration if registration.enabled else None,
                                        execution=execution, llm_factory=llm_factory)
    try:
        az.ensure_ready(runtime._owner.runtime)
        if execution is not None and start_workers:
            runtime.execution.start(execution.max_concurrent)
    except BaseException:
        runtime.close()
        raise
    return runtime

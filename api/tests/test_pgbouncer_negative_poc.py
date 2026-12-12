"""Batch 5.2b: PgBouncer transaction pooling, NEGATIVE controls (B2 mandatory, B7 optional). OWNER: Tarang.

OPT-IN, same gate as the positive suite: TEST_POSTGRES_URL (validated as in 5.2a) and TEST_PGBOUNCER_ENABLED=1. B7 also
needs POC_PREPARED_NEGATIVE=1.

These tests DELIBERATELY leave session state on a pooled backend to show what transaction pooling does with it. They run
ONLY on the isolated alias udyog_poc_hazard (its own PgBouncer pool, pool_size=1), with their own engines and no
statement recorder, never shared with the positive suite. Same-database identity of all three aliases is established
(by pooled_environment) before anything here runs. Every contaminated backend is terminated afterwards, but only after
its ownership is verified on the direct engine (pg_stat_activity) AND on the stats console (SHOW SERVERS remote_pid);
recovery is then confirmed on a fresh backend.
"""
from __future__ import annotations

import os
import secrets

import psycopg
import pytest
from sqlalchemy import text

from api.tests import workspace_poc as poc

pytestmark = pytest.mark.skipif(
    not (os.environ.get(poc.ENV_VAR) or "").strip() or not poc.pgbouncer_enabled(),
    reason="opt-in PgBouncer experiment: needs TEST_POSTGRES_URL and TEST_PGBOUNCER_ENABLED=1 (Batch 5.2b)")

HZ = poc.HAZARD_ALIAS
ENGINE_SPECS = {
    "hazard": (HZ, {"nullpool": True}),  # every connect() is a different client of the one hazard backend
    "positive_probe": ("udyog_poc", {"pool_size": 5, "max_overflow": 0, "pool_timeout": 30}),  # read-only sweep
}
ANY_IDLE = frozenset({"idle", "idle in transaction", "idle in transaction (aborted)"})
STATE_SQL = text("SELECT pg_backend_pid() AS pid, current_setting('search_path') AS search_path, "
                 "current_setting('poc.hazard', true) AS hazard, current_setting('poc.hazard_local', true) AS hlocal, "
                 "current_setting('statement_timeout') AS statement_timeout, "
                 "current_setting('lock_timeout') AS lock_timeout")


@pytest.fixture(scope="module")
def hz():
    contaminated: set[int] = set()
    problems: list[str] = []
    with poc.pooled_environment(ENGINE_SPECS, record_statements=False) as e:
        try:
            yield e, contaminated
        finally:
            # guaranteed cleanup: terminate whatever a failed test left contaminated, ownership verified first
            for pid in sorted(contaminated):
                if poc.backend_activity(e.admin, pid) is None:
                    continue
                try:
                    poc.terminate_verified_backend(e.admin, e.console_url, pid, alias=HZ, states=ANY_IDLE)
                except Exception as ex:  # noqa: BLE001
                    problems.append(poc.safe_error(ex))
    assert not e.cleanup_failures, f"cleanup could not drop: {e.cleanup_failures}"
    assert not problems, f"a contaminated hazard backend could not be terminated: {problems}"


def _state(eng):
    with eng.connect() as c:
        with c.begin():
            return dict(c.execute(STATE_SQL).mappings().one())


def _direct_timeouts(admin):
    with admin.connect() as c:
        return tuple(c.execute(text("SELECT current_setting('statement_timeout'), current_setting('lock_timeout')"))
                     .one())


def _terminate_and_confirm_recovery(e, contaminated, pid, *, token):
    poc.terminate_verified_backend(e.admin, e.console_url, pid, alias=HZ, states=frozenset({"idle"}))
    contaminated.discard(pid)
    with poc.console(e.console_url) as show:
        assert poc.wait_until(lambda: pid not in poc.server_pids(show, HZ), 15), "PgBouncer still lists the backend"
    fresh = _state(e.engines["hazard"])
    assert fresh["pid"] != pid
    assert fresh["search_path"] == e.expected_search_path and fresh["hazard"] != token
    rows = poc.backend_hygiene_sweep(e.engines["hazard"], 1)
    assert poc.hygiene_problems(rows, expected_search_path=e.expected_search_path, expected_backends=1) == []


def test_b2_session_state_leaks_to_the_next_client_and_transaction_scoped_state_does_not(hz):
    e, contaminated = hz
    eng = e.engines["hazard"]
    marker = "poc_hazard_" + secrets.token_hex(8)
    q = poc.quote_ident(marker)
    token = "hz-" + secrets.token_hex(8)
    default_statement_timeout, default_lock_timeout = _direct_timeouts(e.admin)
    assert default_statement_timeout != "4321ms" and default_lock_timeout != "1234ms"

    # the audit classifier flags exactly the session-level forms used here, and allows the transaction-scoped ones
    assert poc.classify_statement(f"SET search_path = {q}") == "session-level SET"
    assert poc.classify_statement("SET statement_timeout = '4321ms'") == "session-level SET"
    assert poc.classify_statement("SELECT set_config('poc.hazard', %(t)s, false)") is not None
    assert poc.classify_statement("SET LOCAL lock_timeout = '1234ms'") is None
    assert poc.classify_statement("SELECT set_config('poc.hazard_local', %(t)s, true)") is None

    with eng.connect() as c:  # client X
        with c.begin():
            c.execute(text(f"SET search_path = {q}"))
            c.execute(text("SET statement_timeout = '4321ms'"))  # session level: the leak the sweep must detect
            c.execute(text("SELECT set_config('poc.hazard', :t, false)"), {"t": token})
            c.execute(text("SET LOCAL lock_timeout = '1234ms'"))
            c.execute(text("SELECT set_config('poc.hazard_local', :t, true)"), {"t": token})
            pid = c.execute(text("SELECT pg_backend_pid()")).scalar_one()
    contaminated.add(pid)

    y = _state(eng)  # client Y: a different client connection, the same (only) backend
    assert y["pid"] == pid
    assert y["search_path"].strip('"') == marker, "expected the session-level search_path to leak (hazard)"
    assert y["statement_timeout"] == "4321ms", "expected the session-level statement_timeout to leak (hazard)"
    assert y["hazard"] == token, "expected the session-level set_config to leak (hazard)"
    assert y["hlocal"] != token and y["lock_timeout"] == default_lock_timeout  # transaction-scoped: did not leak

    # the hygiene sweep (which itself sets nothing) reports this backend, statement_timeout included.
    # Observation limit: pg_settings does not display custom placeholder options (e.g. poc.hazard) unless the defining
    # extension module is loaded (PostgreSQL 16 docs, view-pg-settings), so the sweep cannot be expected to list
    # poc.hazard; its leak is proven by the current_setting() assertions above instead.
    problems = poc.hygiene_problems(poc.backend_hygiene_sweep(eng, 1), expected_search_path=e.expected_search_path,
                                    expected_backends=1)
    assert any("search_path differs" in p for p in problems)
    settings_problem = [p for p in problems if "session-level settings present" in p]
    assert settings_problem and "statement_timeout" in settings_problem[0]
    assert "lock_timeout" not in settings_problem[0]

    _terminate_and_confirm_recovery(e, contaminated, pid, token=token)


def test_b2_the_positive_pool_was_never_touched_by_the_hazard_pool(hz):
    e, _ = hz
    n = poc.ALIAS_POOL_SIZE["udyog_poc"]
    rows = poc.backend_hygiene_sweep(e.engines["positive_probe"], n)
    assert poc.hygiene_problems(rows, expected_search_path=e.expected_search_path, expected_backends=n) == []


@pytest.mark.skipif((os.environ.get("POC_PREPARED_NEGATIVE") or "").strip() != "1",
                    reason="optional B7: set POC_PREPARED_NEGATIVE=1")
def test_b7_server_side_prepared_statements_collide_across_clients_without_pooler_tracking(hz):
    """max_prepared_statements=0: PgBouncer does not track protocol-level prepared statements. Two clients that each
    prepare their first statement (psycopg names it _pg3_0) on the same backend collide. prepare_threshold=0 is used
    ONLY here, only on the hazard alias, on raw connections (raw_pooled_connection refuses it elsewhere)."""
    e, contaminated = hz
    url = e.pooled(HZ)
    first = poc.raw_pooled_connection(url, prepare_threshold=0)
    try:
        pid = first.execute("SELECT pg_backend_pid() AS p_first").fetchone()[0]
        first.commit()
    finally:
        first.close()
    contaminated.add(pid)

    second = poc.raw_pooled_connection(url, prepare_threshold=0)
    try:
        with pytest.raises(psycopg.errors.DuplicatePreparedStatement):
            second.execute("SELECT 2 AS q_second")
        second.rollback()
    finally:
        second.close()

    problems = poc.hygiene_problems(poc.backend_hygiene_sweep(e.engines["hazard"], 1),
                                    expected_search_path=e.expected_search_path, expected_backends=1)
    assert any("prepared statements present" in p for p in problems)
    _terminate_and_confirm_recovery(e, contaminated, pid, token="b7-no-token")

"""Batch 5.5: workspace lifecycle, onboarding and workspace-schema migrations. OFFLINE. OWNER: Tarang.

System under test (production code): api.workspace_lifecycle (BusinessProfile, mock_verification, trial_sample,
RegistrationPolicy / RegistrationThrottle, Registration, plan_workspace_migration), api.control_plane (control schema
v2, directory_rows, lifecycle transitions with generations, activity, inactive-trial report, the provisioning-role
evaluation), api.workspace_context (version- and generation-aware SqlStoreResolver, ONBOARDING_ROUTES),
api.auth_routes (/auth/registration, /auth/register), api.auth_admin (lifecycle commands) and api.auth (activity).
Doubles: the SQLite control plane (api/tests/control_sqlite.py), a recording provisioner (the real atomic provisioning
needs PostgreSQL: api/tests/test_lifecycle_pg.py), never-connecting placeholder engines.
"""
from __future__ import annotations

import io
import threading
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, update

import api.auth as auth
import api.control_plane as cp
import api.workspace_context as wc
import api.workspace_lifecycle as wl
from api import auth_admin, main
from api.store_sql import SqlStore, WorkspaceSchema
from api.tests.control_sqlite import Clock, control_engines
from api.tests.test_auth_http import ORIGIN, PW, call, hosted, _isolated, login  # noqa: F401 - fixtures
from api.tests.test_workspace_context import placeholder_engines  # noqa: F401 - fixture

WS_A, WS_B = WorkspaceSchema("ws_" + "a" * 16), WorkspaceSchema("ws_" + "b" * 16)
GSTIN = "27ABCDE1234F1Z5"  # format-valid, synthetic


@pytest.fixture
def db(tmp_path):
    control, admin = control_engines(tmp_path)
    clock = Clock()
    ns = type("DB", (), {})()
    ns.__dict__.update(control=control, admin=admin, clock=clock, cp=cp.ControlPlane(control),
                       adm=cp.ControlAdmin(admin, clock=clock))
    yield ns
    control.dispose()
    admin.dispose()


def _row(db, wid):
    with db.admin.connect() as c:
        return c.execute(select(cp.workspaces).where(cp.workspaces.c.workspace_id == wid)).one()


# ================================================================ business information and the MOCK verification
def test_business_profile_is_validated_and_normalised_never_echoed():
    p = wl.BusinessProfile.parse({"unit_name": "  Alpha   Fab ", "city": "Pune", "gstin": GSTIN.lower()})
    assert p == wl.BusinessProfile("Alpha Fab", "Pune", GSTIN)
    assert wl.BusinessProfile.parse({"unit_name": "Alpha Fab"}) == wl.BusinessProfile("Alpha Fab")
    for bad in (None, [], {"unit_name": ""}, {"unit_name": "A"}, {"unit_name": "x" * 81},
                {"unit_name": "Alpha\x00Fab"}, {"unit_name": "Alpha", "extra": 1}, {"unit_name": 7},
                {"unit_name": "Alpha", "gstin": "NOT-A-GSTIN-123"}, {"unit_name": "Alpha", "city": "x"}):
        with pytest.raises(wl.InvalidRegistration) as e:
            wl.BusinessProfile.parse(bad)
        assert "NOT-A-GSTIN" not in str(e.value) and "Alpha" not in str(e.value)


def test_mock_verification_is_deterministic_labelled_and_never_a_real_check():
    assert wl.mock_verification(wl.BusinessProfile("Alpha")) == "pending"
    assert wl.mock_verification(wl.BusinessProfile("Alpha", gstin=GSTIN)) == "mock_verified"
    assert wl.mock_verification(wl.BusinessProfile("Alpha", gstin="99ABCDE1234F1Z5")) == "mock_rejected"
    doc = " ".join(wl.mock_verification.__doc__.split())
    assert "NOT a legal or governmental verification" in doc and "no registry or API is called" in doc
    assert set(cp.VERIFICATION_STATES) == {"not_applicable", "pending", "mock_verified", "mock_rejected"}


# ================================================================ the fictional trial sample
def test_trial_sample_is_fictional_current_and_carries_no_routable_contact():
    today = date(2026, 12, 14)
    s = wl.trial_sample(today)
    assert all("(fictional)" in p.name for p in s["parties"])
    assert all(p.phone.startswith("000000000") and len(p.phone) == 12 for p in s["parties"])
    real_seed_names = {"Sharma Steel", "Jindal Traders", "Gupta Metals", "Raipur Ispat", "Navkar Steel"}
    assert not real_seed_names & {p.name for p in s["parties"]}
    assert all(r.valid_until > today >= r.quoted_on for r in s["rates"] + s["freight"])  # usable, not stale
    assert all(isinstance(r.rate_per_kg_ex_gst, Decimal) for r in s["rates"])
    assert [h["month"] for h in s["history"]] == ["2026-09", "2026-10", "2026-11"]
    assert "fictional" in wl.TRIAL_UNIT_NAME


def test_trial_sample_loads_through_the_production_seed_path_into_a_clean_store(tmp_path):
    store = SqlStore(f"sqlite:///{(tmp_path / 'trial.sqlite').as_posix()}")
    try:
        with store._write() as c:  # the same execute-only helper provisioning runs in its transaction
            store._apply_seed(c, wl.trial_sample(date(2026, 12, 14)))
        assert {p.id for p in store.list_parties()} == {"s_sample_a", "s_sample_b", "t_sample", "b_sample"}
        assert len(store.rates_for("MS angle", True, True)) == 2 and store.list_enquiries() == []
        assert store.settings().owner_phone == ""  # no owner recipient
    finally:
        store.close()


# ================================================================ control schema v2 and directory rows
def test_directory_rows_enforce_kind_verification_and_profile_rules(db):
    now = db.clock()
    for kw in (dict(kind="trial", gstin=GSTIN), dict(kind="trial", city="Pune"),
               dict(kind="trial", verification="pending"), dict(kind="business", verification="not_applicable"),
               dict(kind="business", gstin="bad"), dict(kind="team"), dict(kind="business", verification="verified")):
        with pytest.raises(cp.AdminRefused):
            cp.directory_rows("wsX", WS_A, now=now, **kw)
    rows = cp.directory_rows("wsX", WS_A, kind="business", now=now, gstin=GSTIN, verification="mock_verified")
    with db.admin.connect() as c, c.begin():
        for s in rows:
            c.execute(s)
    r = _row(db, "wsX")
    assert (r.schema_version, r.generation, r.verification, r.state, r.retired_at) == (2, 1, "mock_verified",
                                                                                       "active", None)


def test_the_database_refuses_a_trial_with_a_business_profile_or_a_retired_row_without_a_time(db):
    from sqlalchemy.exc import IntegrityError
    rows = cp.directory_rows("wsX", WS_A, kind="trial", now=db.clock())
    with db.admin.connect() as c, c.begin():
        for s in rows:
            c.execute(s)
    for values in (dict(gstin=GSTIN), dict(verification="pending"), dict(state="deleted"),
                   dict(generation=0), dict(schema_version=0)):
        with pytest.raises(IntegrityError):
            with db.admin.connect() as c, c.begin():
                c.execute(update(cp.workspaces).where(cp.workspaces.c.workspace_id == "wsX").values(**values))


# ================================================================ lifecycle
def test_suspend_reactivate_retire_are_idempotent_ordered_and_bump_the_generation(db):
    db.adm.register_workspace("wsA", WS_A, kind="business")
    gen = lambda: _row(db, "wsA").generation  # noqa: E731
    assert db.adm.suspend_workspace("wsA") is True and gen() == 2
    assert db.adm.suspend_workspace("wsA") is False and gen() == 2  # idempotent: no change, no bump
    assert db.cp.workspace_record("wsA").state == "suspended"
    assert db.adm.reactivate_workspace("wsA") is True and gen() == 3
    assert db.adm.reactivate_workspace("wsA") is False
    with pytest.raises(cp.AdminRefused):
        db.adm.reactivate_workspace("wsZ")
    assert db.adm.retire_workspace("wsA") is True and gen() == 4 and _row(db, "wsA").retired_at is not None
    assert db.adm.retire_workspace("wsA") is False
    for op in (db.adm.suspend_workspace, db.adm.reactivate_workspace):  # terminal
        with pytest.raises(cp.AdminRefused):
            op("wsA")
    assert db.cp.workspace_record("wsA").state == "deleted" and gen() == 4


def test_reactivation_restores_only_the_state_never_revoked_authority(db):
    hasher = auth.CredentialHasher()
    db.adm.register_workspace("wsA", WS_A, kind="business")
    for name in ("asha", "ravi"):
        db.adm.create_user(auth.new_user_id(), name, hasher.hash(auth.check_new_password(PW, name)))
        db.adm.add_membership(name, "wsA", "member")
    db.adm.suspend_workspace("wsA")
    db.adm.remove_membership("ravi", "wsA")
    db.adm.set_status("asha", "disabled")
    db.adm.reactivate_workspace("wsA")
    users = {u: db.cp.user_for_login(u) for u in ("asha", "ravi")}
    assert users["asha"].status == "disabled"
    assert [m.workspace_id for m in db.cp.memberships_for(users["ravi"].user_id)] == []


def test_a_retired_workspace_accepts_no_new_member(db):
    db.adm.register_workspace("wsA", WS_A, kind="business")
    db.adm.create_user(auth.new_user_id(), "asha", auth.CredentialHasher().hash(auth.check_new_password(PW, "asha")))
    db.adm.retire_workspace("wsA")
    with pytest.raises(cp.AdminRefused):
        db.adm.add_membership("asha", "wsA", "member")


def test_status_inspection_and_the_inactive_trial_report_change_nothing(db):
    db.adm.register_workspace("wsA", WS_A, kind="business", unit_name="Alpha")
    db.adm.register_workspace("wsB", WS_B, kind="trial")
    s = db.adm.workspace_status("wsA")
    assert (s["kind"], s["state"], s["generation"], s["members"], s["verification"]) == ("business", "active", 1,
                                                                                         0, "pending")
    db.clock.advance(days=31)
    assert db.adm.inactive_trials() == ["wsB"]  # business workspaces are never reported
    assert db.cp.touch_workspace("wsB", db.clock) is True
    assert db.adm.inactive_trials() == []
    assert _row(db, "wsB").state == "active" and _row(db, "wsB").generation == 1  # a report changes nothing


def test_activity_is_written_at_most_once_per_interval_and_never_backwards(db):
    db.adm.register_workspace("wsB", WS_B, kind="trial")
    assert db.cp.touch_workspace("wsB", db.clock) is False  # just created
    db.clock.advance(minutes=59)
    assert db.cp.touch_workspace("wsB", db.clock) is False
    db.clock.advance(minutes=2)
    assert db.cp.touch_workspace("wsB", db.clock) is True
    assert db.cp.touch_workspace("wsB", db.clock) is False
    assert db.cp.touch_workspace("bad id", db.clock) is False


# ================================================================ the provisioning boundary (pure)
BOUNDARY_OK = dict(cu="udyog_owner", su="udyog_owner", rolsuper=False, rolbypassrls=False, rolcreaterole=False,
                   rolcreatedb=False, rolreplication=False, member_of_privileged=False, powerful=[], memberships=0,
                   db_create=True, db_temp=False, public_create=False, control_owner="udyog_owner")


def test_the_provisioning_role_must_be_a_non_superuser_schema_owner_with_nothing_cluster_wide():
    assert cp.evaluate_provisioning_role(BOUNDARY_OK) == ()
    for change, fragment in ((dict(rolsuper=True), "superuser"), (dict(rolcreaterole=True), "create roles"),
                             (dict(rolcreatedb=True), "create databases"), (dict(rolreplication=True), "replication"),
                             (dict(rolbypassrls=True), "row security"), (dict(memberships=1), "member of another"),
                             (dict(powerful=["pg_read_all_data"]), "member of another"),
                             (dict(db_create=False), "cannot create schemas"),
                             (dict(db_temp=True), "temporary tables"),
                             (dict(public_create=True), "public schema"),
                             (dict(control_owner="someone_else"), "does not own the control schema"),
                             (dict(cu="other"), "SET ROLE")):
        problems = cp.evaluate_provisioning_role({**BOUNDARY_OK, **change})
        assert any(fragment in p for p in problems), change


def test_registration_refuses_to_start_without_the_verified_boundary_or_on_sqlite(db):
    from api.store_sql import ADMIN_ENGINE, ENGINE_ROLE_OPTION  # noqa: F401
    with pytest.raises(cp.InsufficientPrivileges):
        cp.verify_provisioning_boundary(db.admin)


# ================================================================ registration policy and throttle
def test_registration_is_disabled_by_default_and_never_has_a_default_capacity():
    assert wl.RegistrationPolicy().enabled is False
    assert wl.RegistrationPolicy.from_env({}).enabled is False
    with pytest.raises(ValueError):
        wl.RegistrationPolicy(kinds=frozenset({"trial"}))  # caps are required
    with pytest.raises(ValueError):
        wl.RegistrationPolicy(kinds=frozenset({"team"}), capacity=wl.Capacity(1, 1, 1))
    for bad in ({"REGISTRATION_KINDS": "trial"},
                {"REGISTRATION_KINDS": "trial", "REGISTRATION_MAX_ACCOUNTS": "10",
                 "REGISTRATION_MAX_WORKSPACES": "ten", "REGISTRATION_MAX_TRIAL_WORKSPACES": "5"},
                {"REGISTRATION_KINDS": "trial,admin", "REGISTRATION_MAX_ACCOUNTS": "1",
                 "REGISTRATION_MAX_WORKSPACES": "1", "REGISTRATION_MAX_TRIAL_WORKSPACES": "1"}):
        with pytest.raises(ValueError):
            wl.RegistrationPolicy.from_env(bad)
    p = wl.RegistrationPolicy.from_env({"REGISTRATION_KINDS": "business,trial", "REGISTRATION_MAX_ACCOUNTS": "20",
                                        "REGISTRATION_MAX_WORKSPACES": "15",
                                        "REGISTRATION_MAX_TRIAL_WORKSPACES": "5"})
    assert p.kinds == {"business", "trial"} and p.capacity == wl.Capacity(20, 15, 5)
    with pytest.raises(ValueError):
        wl.RegistrationPolicy(kinds=frozenset({"trial"}), capacity=wl.Capacity(1, 1, 1), max_concurrent=0)


def test_the_registration_throttle_has_its_own_limits_and_leaves_login_limits_alone():
    t = wl.RegistrationThrottle(user_limit=7, addr_limit=9, reg_addr_limit=2, reg_all_limit=3)
    assert (t.limit("reg_addr"), t.limit("reg_all"), t.limit("user"), t.limit("addr")) == (2, 3, 7, 9)
    assert {"reg_addr", "reg_all"} <= set(cp.THROTTLE_KINDS)


class RecordingProvisioner:
    def __init__(self, outcome=None, gate=None):
        self.calls, self.outcome, self.gate = [], outcome, gate

    def provision(self, **kw):
        if self.gate is not None:
            self.gate()
        self.calls.append(kw)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        kind = kw["kind"]
        return wl.Provisioned("wsp_" + "0" * 24, kind, 1, kw["account"].user_id,
                              "not_applicable" if kind == "trial" else "pending")


def _registration(db, provisioner, **policy):
    pol = wl.RegistrationPolicy(kinds=frozenset({"business", "trial"}), capacity=wl.Capacity(10, 10, 10),
                                throttle=wl.RegistrationThrottle(reg_addr_limit=3, reg_all_limit=100), **policy)
    return wl.Registration(provisioner, db.cp, policy=pol, clock=db.clock)


def test_register_validates_hashes_outside_and_hands_the_provisioner_only_server_values(db):
    prov = RecordingProvisioner()
    reg = _registration(db, prov)
    out = reg.register(kind="business", username="Asha.Fab", password=PW, business={"unit_name": "Alpha Fab"},
                       client="203.0.113.5")
    assert out == wl.Registered("asha.fab", "wsp_" + "0" * 24, "business", "pending")
    kw = prov.calls[0]
    assert kw["kind"] == "business" and kw["profile"] == wl.BusinessProfile("Alpha Fab")
    assert kw["account"].username == "asha.fab" and kw["account"].password_hash.startswith("$argon2id$")
    assert PW not in repr(kw) and kw["capacity"] == wl.Capacity(10, 10, 10)
    assert set(kw) == {"kind", "profile", "account", "capacity"}  # no schema, workspace id or role from a client


@pytest.mark.parametrize("kw", [
    dict(kind="admin"), dict(kind=None), dict(username="a"), dict(username="Ãsha"), dict(password="short"),
    dict(password="asha-fab-asha-fab"[:10] + "x"), dict(kind="trial", business={"unit_name": "X Fab"}),
    dict(kind="business", business=None)])
def test_register_refuses_bad_input_before_provisioning(db, kw):
    prov = RecordingProvisioner()
    base = dict(kind="business", username="asha", password=PW, business={"unit_name": "Alpha Fab"})
    with pytest.raises((wl.RegistrationClosed, wl.InvalidRegistration)):
        _registration(db, prov).register(**{**base, **kw})
    assert prov.calls == []


def test_a_disabled_kind_is_closed(db):
    pol = wl.RegistrationPolicy(kinds=frozenset({"trial"}), capacity=wl.Capacity(1, 1, 1))
    reg = wl.Registration(RecordingProvisioner(), db.cp, policy=pol, clock=db.clock)
    assert reg.available() == {"enabled": True, "kinds": ["trial"], "business_verification": "mock"}
    with pytest.raises(wl.RegistrationClosed):
        reg.register(kind="business", username="asha", password=PW, business={"unit_name": "Alpha"})


def test_registration_attempts_are_durably_throttled_per_address(db):
    prov = RecordingProvisioner(outcome=wl.UsernameUnavailable())
    reg = _registration(db, prov)
    for _ in range(3):
        with pytest.raises(wl.UsernameUnavailable):  # failed attempts count too (no free enumeration)
            reg.register(kind="trial", username="asha", password=PW, client="203.0.113.5")
    with pytest.raises(wl.RegistrationThrottled) as blocked:
        reg.register(kind="trial", username="other", password=PW, client="203.0.113.5")
    assert 0 < blocked.value.retry_after <= 30 * 60  # the temporary cooldown is reported, never open-ended
    assert len(prov.calls) == 3
    fresh = _registration(db, RecordingProvisioner())  # a new process: the block is in the database, not memory
    with pytest.raises(wl.RegistrationThrottled):
        fresh.register(kind="trial", username="other", password=PW, client="203.0.113.5")
    fresh.register(kind="trial", username="other", password=PW, client="198.51.100.7")  # another address


def test_the_default_registration_throttle_allows_a_small_team_and_is_still_bounded(db):
    """Regression (staging acceptance): the old default (five per address per hour, one-hour block) locked an operator
    out after testing a handful of fictional accounts. The default now admits ten, still bounded, with a short block."""
    pol = wl.RegistrationPolicy(kinds=frozenset({"trial"}), capacity=wl.Capacity(20, 20, 10)).throttle
    bucket = [("reg_addr", "a" * 64)]
    assert all(db.cp.reserve_attempt(bucket, db.clock(), pol) for _ in range(10))
    refused = db.cp.reserve_attempt(bucket, db.clock(), pol)
    assert not refused and refused.retry_at is not None
    assert cp.retry_after_seconds(refused.retry_at, db.clock()) == 10 * 60


def test_registration_concurrency_is_bounded_and_refuses_instead_of_queueing(db):
    entered, release = threading.Event(), threading.Event()

    def gate():
        entered.set()
        assert release.wait(10)
    reg = _registration(db, RecordingProvisioner(gate=gate), max_concurrent=1)
    t = threading.Thread(target=lambda: reg.register(kind="trial", username="first", password=PW, client="192.0.2.1"))
    t.start()
    try:
        assert entered.wait(10)
        with pytest.raises(wl.RegistrationBusy):
            reg.register(kind="trial", username="second", password=PW, client="192.0.2.2")
    finally:
        release.set()
        t.join(10)
    assert not t.is_alive()
    reg.register(kind="trial", username="third", password=PW, client="192.0.2.3")  # the slot was released


def test_a_busy_registration_costs_no_attempt(db):
    """A 503 (concurrency slot full) created nothing and checked nothing, so it must not eat into the address
    budget: otherwise two people starting together could push each other into a cooldown."""
    entered, release = threading.Event(), threading.Event()

    def gate():
        entered.set()
        assert release.wait(10)
    reg = _registration(db, RecordingProvisioner(gate=gate), max_concurrent=1)
    t = threading.Thread(target=lambda: reg.register(kind="trial", username="first", password=PW, client="192.0.2.1"))
    t.start()
    try:
        assert entered.wait(10)
        for _ in range(3):
            with pytest.raises(wl.RegistrationBusy):
                reg.register(kind="trial", username="second", password=PW, client="192.0.2.2")
    finally:
        release.set()
        t.join(10)
    with db.admin.connect() as c:
        rows = list(c.execute(select(cp.login_throttle.c.attempts)
                              .where(cp.login_throttle.c.bucket == auth._bucket("reg_addr", "192.0.2.2")))
                    .scalars())
    assert rows and all(a == 0 for a in rows)  # three busy answers, not three attempts


# ================================================================ migrations (mechanism; no real historical step)
def _step(source, online=False):
    return wl.WorkspaceMigration(source, lambda c: None, online=online)


def test_the_registry_has_one_data_preserving_step_and_version_two_is_current():
    assert [step.source for step in wl.WORKSPACE_MIGRATIONS] == [1]
    assert wl.WORKSPACE_SCHEMA_VERSION == 2
    assert [step.source for step in wl.plan_workspace_migration(1, 2, wl.WORKSPACE_MIGRATIONS)] == [1]
    assert wl.plan_workspace_migration(2, 2, wl.WORKSPACE_MIGRATIONS) == ()


def test_migration_plans_are_ordered_and_refuse_unknown_newer_or_gapped_paths():
    reg = (_step(2), _step(1), _step(3))
    assert [s.source for s in wl.plan_workspace_migration(1, 4, reg)] == [1, 2, 3]
    assert [s.source for s in wl.plan_workspace_migration(3, 4, reg)] == [3]
    for found, target, registry in ((None, 1, ()), (0, 1, ()), ("1", 1, ()), (2, 1, ()), (1, 3, (_step(1),)),
                                    (1, 2, (_step(1), _step(1)))):
        with pytest.raises(wl.MigrationRefused):
            wl.plan_workspace_migration(found, target, registry)


# ================================================================ the version- and generation-aware resolver
def _rec(version=2, generation=1, state="active"):
    return wc.WorkspaceRecord("wsA", WS_A, wc.WorkspaceConfig("910000001111"), state, schema_version=version,
                              generation=generation)


def test_a_cached_verification_is_not_trusted_across_a_generation_change(placeholder_engines):
    rt, _ = placeholder_engines
    checked = []
    res = wc.SqlStoreResolver(rt, verify=lambda e, ws: checked.append(ws))
    res.store_for(_rec(generation=1))
    res.store_for(_rec(generation=1))
    assert len(checked) == 1
    res.store_for(_rec(generation=2))  # a lifecycle change or migration happened: verify again
    assert len(checked) == 2
    res.store_for(_rec(generation=1))  # never "trusted because seen before": the pair must match exactly
    assert len(checked) == 3


def test_the_strict_resolver_requires_this_codes_version_and_the_schemas_own_stamp(placeholder_engines,
                                                                                  monkeypatch):
    rt, _ = placeholder_engines
    checked = []
    res = wc.SqlStoreResolver(rt, verify=lambda e, ws: checked.append(ws), require_version=True)
    for rec in (_rec(version=1), _rec(version=None), _rec(generation=None),
                wc.WorkspaceRecord("wsA", WS_A, wc.WorkspaceConfig())):
        with pytest.raises(wc.WorkspaceUnavailable):
            res.store_for(rec)
    assert checked == []  # refused before anything is read
    stamps = iter(["1", None, "2"])
    monkeypatch.setattr(res, "_stamp", lambda ws: next(stamps))
    for _ in range(2):  # a different or missing stamp: damaged, never served
        with pytest.raises(wc.WorkspaceUnavailable):
            res.store_for(_rec())
    assert isinstance(res.store_for(_rec()), SqlStore)


def test_workspace_records_refuse_malformed_versions():
    for bad in (dict(schema_version=0), dict(generation=-1), dict(schema_version=True), dict(generation="1")):
        with pytest.raises(TypeError):
            wc.WorkspaceRecord("wsA", WS_A, **bad)


# ================================================================ HTTP onboarding routes
def test_registration_routes_are_public_exact_and_closed_by_default(hosted):
    assert [(m, rx.pattern, a) for m, rx, a in wc.ONBOARDING_ROUTES] == [
        ("GET", "/auth/registration", wc.PUBLIC_ACCESS), ("POST", "/auth/register", wc.PUBLIC_ACCESS)]
    assert wc.route_access("POST", "/auth/register/") is None and wc.route_access("PUT", "/auth/register") is None
    r = call(hosted, "GET", "/auth/registration")
    assert r.status_code == 200 and r.json() == {"enabled": False, "kinds": [], "business_verification": "mock"}
    r = call(hosted, "POST", "/auth/register", json_body={"kind": "trial", "username": "newbie", "password": PW})
    assert r.status_code == 404 and r.json() == {"detail": "registration is not available"}
    assert r.headers["cache-control"] == "no-store"


@pytest.fixture
def onboarding(hosted, monkeypatch):
    prov = RecordingProvisioner()
    reg = _registration(type("D", (), {"cp": hosted.cp, "clock": hosted.clock})(), prov)
    monkeypatch.setattr(hosted.runtime, "_onboarding", reg)
    hosted.prov = prov
    return hosted


def test_register_answers_201_without_a_session_and_labels_the_verification_as_mock(onboarding):
    r = call(onboarding, "POST", "/auth/register",
             json_body={"kind": "business", "username": "NewFab", "password": PW,
                        "business": {"unit_name": "New Fab", "gstin": GSTIN}})
    assert r.status_code == 201, r.text
    assert "set-cookie" not in r.headers and PW not in r.text
    assert r.json() == {"username": "newfab", "workspace_id": "wsp_" + "0" * 24, "kind": "business",
                        "verification": "pending", "verification_is_mock": True, "next": "login"}


@pytest.mark.parametrize("case", ["origin", "content_type", "too_big", "extra_key", "missing_key", "not_object"])
def test_register_refuses_malformed_requests_before_any_work(onboarding, case):
    body = {"kind": "trial", "username": "newbie", "password": PW}
    kw = dict(json_body=body)
    if case == "origin":
        kw["origin"] = "https://evil.example"
    elif case == "content_type":
        kw = dict(content=b"kind=trial", headers={"Content-Type": "application/x-www-form-urlencoded"})
    elif case == "too_big":
        kw = dict(json_body={**body, "business": {"unit_name": "x" * 5000}})
    elif case == "extra_key":
        kw = dict(json_body={**body, "workspace_id": "wsA"})  # a client never names a workspace
    elif case == "missing_key":
        kw = dict(json_body={"kind": "trial", "username": "newbie"})
    else:
        kw = dict(content=b"[1]", headers={"Content-Type": "application/json"})
    r = call(onboarding, "POST", "/auth/register", **kw)
    assert r.status_code in (400, 403, 413, 415) and onboarding.prov.calls == []
    assert PW not in r.text


@pytest.mark.parametrize("exc,status", [(wl.UsernameUnavailable(), 409), (wl.CapacityReached(), 503),
                                        (wl.ProvisioningFailed(), 503), (RuntimeError("password=hunter2"), 503)])
def test_register_maps_outcomes_to_fixed_answers(onboarding, exc, status):
    onboarding.prov.outcome = exc
    r = call(onboarding, "POST", "/auth/register", json_body={"kind": "trial", "username": "newbie", "password": PW})
    assert r.status_code == status and "hunter2" not in r.text


def test_register_policy_errors_are_422_and_name_the_rule_only(onboarding):
    r = call(onboarding, "POST", "/auth/register",
             json_body={"kind": "trial", "username": "newbie", "password": "short77"})
    assert r.status_code == 422 and "8 characters" in r.json()["detail"] and "short77" not in r.text


def test_a_registered_trial_owner_reaches_only_their_own_workspace(onboarding):
    """End to end on the HTTP surface with the control plane: the registered account (created here by the operator
    path standing in for the PostgreSQL-only provisioning) sees exactly its own membership; forged ids are refused."""
    adm = onboarding.adm
    adm.register_workspace("wsT", WorkspaceSchema("ws_" + "c" * 16), kind="trial", unit_name=wl.TRIAL_UNIT_NAME)
    adm.create_user(auth.new_user_id(), "trialist", onboarding.hasher.hash(auth.check_new_password(PW, "trialist")))
    adm.add_membership("trialist", "wsT", "owner")
    token, view = login(onboarding, "trialist")
    assert [m["workspace_id"] for m in view["memberships"]] == ["wsT"]
    assert view["memberships"][0]["verification"] == "not_applicable"
    for forged in ("wsA", "wsB", "wsZ"):
        r = call(onboarding, "POST", "/auth/workspace", token=token, csrf=view["csrf_token"],
                 json_body={"workspace_id": forged})
        assert r.status_code == 403


def test_suspension_and_retirement_refuse_the_next_request_of_a_live_session(onboarding):
    token, view = login(onboarding, "asha")
    ok = call(onboarding, "GET", "/parties", token=token, workspace="wsA")
    assert ok.status_code == 200
    onboarding.adm.suspend_workspace("wsA")
    assert call(onboarding, "GET", "/parties", token=token, workspace="wsA").status_code == 403
    onboarding.adm.reactivate_workspace("wsA")
    assert call(onboarding, "GET", "/parties", token=token, workspace="wsA").status_code == 200
    onboarding.adm.retire_workspace("wsA")
    assert call(onboarding, "GET", "/parties", token=token, workspace="wsA").status_code == 403
    r = call(onboarding, "POST", "/auth/workspace", token=token, csrf=view["csrf_token"],
             json_body={"workspace_id": "wsA"})
    assert r.status_code == 403


def test_workspace_requests_record_activity_at_most_hourly(onboarding):
    token, _ = login(onboarding, "asha")
    calls = []
    real = onboarding.cp.touch_workspace
    onboarding.cp.touch_workspace = lambda wid, now: calls.append(wid) or real(wid, now)
    for _ in range(3):
        assert call(onboarding, "GET", "/parties", token=token, workspace="wsA").status_code == 200
    assert calls == ["wsA"]


# ================================================================ operator CLI
def _cli(db, *argv):
    out = io.StringIO()
    rc = auth_admin.run(list(argv), admin_engine_factory=lambda: _Undisposed(db.admin), out=out)
    return rc, out.getvalue()


class _Undisposed:
    """The CLI disposes its engine; the fixture still needs this one."""

    def __init__(self, engine):
        self._e = engine

    def __getattr__(self, name):
        return getattr(self._e, name)

    def dispose(self):
        pass


def test_cli_lifecycle_commands(db, monkeypatch):
    monkeypatch.setattr(cp, "require_engine_role", lambda e, r: None)  # the wrapper stands in for the admin engine
    db.adm.register_workspace("wsA", WS_A, kind="business")
    assert _cli(db, "suspend-workspace", "--workspace-id", "wsA") == (0, "workspace wsA: suspended\n")
    assert _cli(db, "suspend-workspace", "--workspace-id", "wsA") == (0, "workspace wsA: suspended (already)\n")
    rc, text = _cli(db, "workspace-status", "--workspace-id", "wsA")
    assert rc == 0 and "suspended" in text and "generation=2" in text
    assert _cli(db, "retire-workspace", "--workspace-id", "wsA", "--confirm", "wsB")[0] == 2
    rc, text = _cli(db, "retire-workspace", "--workspace-id", "wsA", "--confirm", "wsA")
    assert rc == 0 and "schema and data kept" in text
    assert _cli(db, "reactivate-workspace", "--workspace-id", "wsA")[0] == 2
    rc, text = _cli(db, "provision-workspace", "--kind", "trial", "--runtime-role", "udyog_rt")
    assert rc == 2 and "PostgreSQL only" in text
    rc, text = _cli(db, "inactive-trials")
    assert rc == 0 and "report only" in text
    assert _cli(db, "migrate-workspace", "--workspace-id", "bad id")[0] == 2


def test_activation_stays_closed_and_records_every_5_5_prerequisite():
    assert wc.HOSTED_ACTIVATION_ENABLED is False
    reqs = " ".join(wc.HOSTED_ACTIVATION_REQUIREMENTS)
    for needle in ("verify_provisioning_boundary", "NON-superuser", "registration cap", "not derived from the 5.2 PoC",
                   "OUTSIDE the lifecycle operations", "inactive-trials", "trial workspaces never send outbound",
                   "not accepted for any hosted environment"):
        assert needle in reqs, needle


def test_no_lifecycle_operation_is_reachable_over_http():
    paths = {r.path for r in main.app.routes if hasattr(r, "path")}
    assert not {p for p in paths if any(w in p for w in ("suspend", "retire", "reactivate", "provision", "migrate",
                                                         "delete"))}
    assert all(a == wc.PUBLIC_ACCESS for _m, _rx, a in wc.ONBOARDING_ROUTES)

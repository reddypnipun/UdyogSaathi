"""Workspace provisioning, onboarding and workspace-schema migrations (Batch 5.5). OWNER: Tarang.

ONE atomic transaction per new workspace (api.workspace_storage.provision_workspace_schema + its in_transaction
extension, on the ADMIN engine, DIRECT connection):

    admission lock -> capacity and username check -> CREATE SCHEMA ws_<16hex> -> tables + counter ->
    runtime grants -> extension: [new account] -> directory row (version, generation 1, kind,
    state active, mock verification) -> activity row -> OWNER membership -> the schema's version stamp -> COMMIT

Any failure anywhere rolls ALL of it back: no schema, no directory row, no account, no membership (no orphan, nothing
partially reachable). Every identifier is server-generated (workspace id, schema name, user id); a client never names
a schema, a role or a workspace. A collision of a generated identifier is retried with fresh ones (bounded); a taken
username is a refusal. Passwords are hashed by the caller BEFORE the transaction (never inside it).

Self-service registration (Registration) is DISABLED unless the operator configures it explicitly (RegistrationPolicy:
no default capacity), runs only when verify_provisioning_boundary accepted the admin role (a non-superuser schema
owner: no CREATEROLE/CREATEDB/REPLICATION/BYPASSRLS, no role memberships), is throttled durably (control-plane
throttle rows, per address and global), bounded in concurrency, and creates NO session: the client logs in afterwards
(a lost response is recovered by logging in; a repeated registration is refused as "username unavailable").

Business onboarding records self-declared basic information and a MOCK verification outcome. It is NOT a legal,
tax or governmental verification and is never presented as one. Trial workspaces carry a clearly fictional sample
business (no real names, numbers or contacts) and no business profile.

Workspace-schema migrations (migrate_workspace) are explicit, ordered, transactional and row-locked; unknown, newer,
damaged or unstamped schemas are refused, never repaired. WORKSPACE_MIGRATIONS is EMPTY: version 1 is the only
released workspace layout, and no speculative historical migration exists. The mechanism is tested with fixtures.
"""
from __future__ import annotations

import logging
import re
import secrets
import threading
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Callable, Iterator, Optional

from sqlalchemy import func, insert, select, text, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.schema import CreateTable

from agent.store import seed_price_history
from api import auth
from api import control_plane as cp
from api import workspace_storage as wsg
from api.store_sql import (ADMIN_ENGINE, SCHEMA_VERSION_META_KEY, WORKSPACE_SCHEMA_VERSION, SqlStore, WorkspaceSchema,
                           hosted_metadata, meta as workspace_meta, require_engine_role)
from api.workspace_context import verify_workspace_complete
from shared.models import FreightRate, Party, Rate, Recipe, Settings

log = logging.getLogger(__name__)

REGISTRATION_LOCK_KEY = 0x7564_7265_6700_0001  # one transaction-scoped advisory lock serialises capacity decisions
WORKSPACE_ID_RE = re.compile(r"^wsp_[0-9a-f]{24}$")
MAX_ATTEMPTS = 3  # fresh identifiers after a generated-identifier collision
REGISTRATION_BODY_LIMIT = 4096
KINDS = ("business", "trial")
_RETRY_CONSTRAINTS = {"pk_workspaces", "uq_workspaces_schema_name", "pk_users", "pk_workspace_activity",
                      "pk_memberships"}
_PRINTABLE = re.compile(r"^[^\x00-\x1f\x7f]+$")


# ---------------------------------------------------------------- outcomes (messages are fixed, value-free)
class LifecycleError(Exception):
    """Base. str() is always a fixed, client-safe text."""


class RegistrationClosed(LifecycleError):
    def __init__(self):
        super().__init__("registration is not available")


class RegistrationThrottled(LifecycleError):
    """A registration bucket is blocked. `retry_after` (seconds) is the time until it opens again, when known."""

    def __init__(self, retry_after: Optional[int] = None):
        super().__init__("too many registration attempts; try again later")
        self.retry_after = retry_after if isinstance(retry_after, int) and retry_after > 0 else None


class RegistrationBusy(LifecycleError):
    def __init__(self):
        super().__init__("registration is busy; try again shortly")


class UsernameUnavailable(LifecycleError):
    def __init__(self):
        super().__init__("that username cannot be used; choose another")


class CapacityReached(LifecycleError):
    def __init__(self):
        super().__init__("no new workspaces can be created at the moment")


class InvalidRegistration(LifecycleError):
    """Input refused by the policy. The message names the rule, never the value."""


class ProvisioningFailed(LifecycleError):
    def __init__(self):
        super().__init__("the workspace could not be created; nothing was kept")


class MigrationRefused(LifecycleError):
    """A workspace migration was refused before or during its transaction; nothing was changed."""


# ---------------------------------------------------------------- identifiers
def new_workspace_id() -> str:
    return "wsp_" + secrets.token_hex(12)


# ---------------------------------------------------------------- business information and MOCK verification
def _clean_text(raw: object, *, what: str, lo: int, hi: int, required: bool) -> Optional[str]:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if required:
            raise InvalidRegistration(f"{what} is required")
        return None
    if not isinstance(raw, str):
        raise InvalidRegistration(f"{what} must be text")
    value = unicodedata.normalize("NFC", " ".join(raw.split()))
    if not lo <= len(value) <= hi or not _PRINTABLE.fullmatch(value):
        raise InvalidRegistration(f"{what} must be {lo}-{hi} printable characters")
    return value


@dataclass(frozen=True)
class BusinessProfile:
    """Self-declared basic business information. Nothing here is checked against any registry."""
    unit_name: str
    city: Optional[str] = None
    gstin: Optional[str] = None

    @classmethod
    def parse(cls, raw: object) -> "BusinessProfile":
        if not isinstance(raw, dict) or set(raw) - {"unit_name", "city", "gstin"}:
            raise InvalidRegistration("business information must be an object with unit_name, city and gstin only")
        gstin = _clean_text(raw.get("gstin"), what="the GSTIN", lo=15, hi=15, required=False)
        if gstin is not None:
            gstin = gstin.upper()
            if not re.fullmatch(cp.GSTIN_PATTERN, gstin):
                raise InvalidRegistration("the GSTIN is not in the 15-character GSTIN format")
        return cls(_clean_text(raw.get("unit_name"), what="the unit name", lo=2, hi=80, required=True),
                   _clean_text(raw.get("city"), what="the city", lo=2, hi=80, required=False), gstin)


def mock_verification(profile: BusinessProfile) -> str:
    """MOCK (evaluation release): a deterministic stand-in for a future verification provider. A well-formed GSTIN
    whose two-digit state code is in 01-38 -> "mock_verified"; no GSTIN -> "pending". NOT a legal or governmental
    verification: no document is read, no registry or API is called, and the outcome proves nothing about the
    business. Clients must label it as a mock check."""
    if profile.gstin is None:
        return "pending"
    return "mock_verified" if 1 <= int(profile.gstin[:2]) <= 38 else "mock_rejected"


# ---------------------------------------------------------------- the fictional trial sample
TRIAL_UNIT_NAME = "Sample Fabrication Unit (fictional trial)"
TRIAL_SAMPLE_NAME = "trial-sample-v1"


def trial_sample(today: date) -> dict:
    """A clearly FICTIONAL sample business, in the seed form SqlStore._apply_seed takes. Names say "(fictional)";
    phone fields are non-routable placeholders (000000000xxx: never a real subscriber); dates are relative to `today`
    so the sample rates are current. No real company, person or contact."""
    month = lambda back: (today.replace(day=1) - timedelta(days=28 * back)).strftime("%Y-%m")  # noqa: E731
    parties = [
        Party(id="s_sample_a", name="Sample Supplier A (fictional)", type="supplier", phone="000000000101",
              city="Sample City", distance_km=Decimal("15"), is_new=False),
        Party(id="s_sample_b", name="Sample Supplier B (fictional)", type="supplier", phone="000000000102",
              city="Sample City", distance_km=Decimal("40"), is_new=False),
        Party(id="t_sample", name="Sample Transporter (fictional)", type="transporter", phone="000000000111",
              city="Sample City", is_new=False),
        Party(id="b_sample", name="Sample Buyer (fictional)", type="buyer", phone="000000000121",
              city="Sample Town", is_new=False),
    ]
    quoted, valid = today - timedelta(days=1), today + timedelta(days=6)
    rates = [
        Rate(party_id="s_sample_a", material="MS angle", rate_per_kg_ex_gst=Decimal("84.00"), gst_pct=Decimal("18"),
             basis="delivered", quoted_on=quoted, valid_until=valid, is_firm=True, confirmed_by_owner=True),
        Rate(party_id="s_sample_b", material="MS angle", rate_per_kg_ex_gst=Decimal("81.50"), gst_pct=Decimal("18"),
             basis="ex_works", freight_per_kg=Decimal("3.00"), quoted_on=quoted, valid_until=valid, is_firm=False,
             confirmed_by_owner=True),
    ]
    freight = [FreightRate(party_id="t_sample", route_from="Sample City", route_to="Sample unit",
                           trip_rate=Decimal("1600"), loading=Decimal("100"), unloading=Decimal("100"),
                           capacity_kg=Decimal("1000"), is_verbal=False, quoted_on=quoted,
                           valid_until=today + timedelta(days=30), confirmed_by_owner=True)]
    history = seed_price_history([{"material": "MS angle", "month": month(b), "avg_rate_per_kg": v}
                                  for b, v in ((3, "78.00"), (2, "79.20"), (1, "80.10"))],
                                 f"seed:{TRIAL_SAMPLE_NAME}")
    return {"parties": parties,
            "recipes": [Recipe(product="sample bracket", material="MS angle", kg_per_piece=Decimal("0.8"),
                               conversion_cost_per_piece=Decimal("30"))],
            "settings": Settings(), "rates": rates, "freight": freight, "history": history,
            "marker": f"seed:{TRIAL_SAMPLE_NAME}", "history_marker": f"seed_price_history:{TRIAL_SAMPLE_NAME}"}


# ---------------------------------------------------------------- the atomic provisioning
@dataclass(frozen=True)
class NewAccount:
    """An account created in the SAME transaction as its workspace. password_hash is already Argon2id."""
    username: str
    password_hash: str
    user_id: str = field(default_factory=auth.new_user_id)

    def __repr__(self) -> str:  # never the hash
        return f"NewAccount(username={self.username!r})"


@dataclass(frozen=True)
class Capacity:
    """Race-safe caps (checked under REGISTRATION_LOCK_KEY inside the provisioning transaction). None = no cap
    (operator provisioning). Counts: accounts = all users; workspaces = all non-retired; trials = non-retired trials."""
    max_accounts: Optional[int] = None
    max_workspaces: Optional[int] = None
    max_trial_workspaces: Optional[int] = None


@dataclass(frozen=True)
class Provisioned:
    workspace_id: str
    kind: str
    schema_version: int
    user_id: Optional[str] = None
    verification: str = "not_applicable"


class WorkspaceProvisioner:
    """The ONLY code path that creates workspaces (operator CLI and self-service registration). Admin engine only."""

    def __init__(self, admin: Engine, *, runtime_role: str, clock: Callable[[], datetime] = cp.utc_now):
        require_engine_role(admin, ADMIN_ENGINE)
        self._admin, self._role, self._clock = admin, wsg.validated_role_name(runtime_role), clock

    def provision(self, *, kind: str, unit_name: Optional[str] = None, profile: Optional[BusinessProfile] = None,
                  account: Optional[NewAccount] = None, owner_username: Optional[str] = None,
                  owner_phone: str = "", capacity: Capacity = Capacity()) -> Provisioned:
        """Create ONE workspace atomically. `account` = a new account that becomes its owner (registration);
        `owner_username` = an EXISTING account that becomes its owner (operator); neither = no member yet (a team
        workspace; the operator adds members afterwards). Raises UsernameUnavailable, CapacityReached, or
        ProvisioningFailed (nothing kept)."""
        if kind not in KINDS:
            raise InvalidRegistration("unknown workspace kind")
        if account is not None and owner_username is not None:
            raise InvalidRegistration("one owner only")
        if kind == "trial":
            if profile is not None:
                raise InvalidRegistration("a trial workspace carries no business information")
            unit_name, verification, owner_phone = TRIAL_UNIT_NAME, "not_applicable", ""
        else:
            verification = mock_verification(profile) if profile is not None else "pending"
            unit_name = profile.unit_name if profile is not None else unit_name
        sample = trial_sample(self._clock().date()) if kind == "trial" else None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            wid, ws = new_workspace_id(), WorkspaceSchema.generate()
            acct = account if account is None or attempt == 1 else NewAccount(account.username, account.password_hash)
            ext = _Extension(wid, ws, kind=kind, unit_name=unit_name, profile=profile, verification=verification,
                             owner_phone=owner_phone, account=acct, owner_username=owner_username,
                             capacity=capacity, sample=sample, now=self._clock())
            try:
                wsg.provision_workspace_schema(self._admin, ws, runtime_role=self._role, seed_path=None,
                                               before_create=ext.admit, in_transaction=ext)
            except LifecycleError:
                raise
            except cp.AdminRefused as e:
                log.warning("provisioning refused (%s)", type(e).__name__)
                raise ProvisioningFailed() from None
            except DBAPIError as e:
                if _retryable(e) and attempt < MAX_ATTEMPTS:
                    log.warning("provisioning: a generated identifier collided; retrying with fresh identifiers")
                    continue
                if _constraint(e) == "uq_users_username":
                    raise UsernameUnavailable() from None
                log.error("provisioning failed (%s %s)", type(e).__name__, _sqlstate(e))
                raise ProvisioningFailed() from None
            except Exception as e:  # noqa: BLE001 - nothing was kept: the transaction rolled back
                log.error("provisioning failed (%s)", type(e).__name__)
                raise ProvisioningFailed() from None
            return Provisioned(wid, kind, WORKSPACE_SCHEMA_VERSION, acct.user_id if acct else ext.owner_id,
                               verification)
        raise ProvisioningFailed()  # pragma: no cover - the loop returns or raises


def _sqlstate(e: DBAPIError) -> str:
    return getattr(e.orig, "sqlstate", "") or ""


def _constraint(e: DBAPIError) -> str:
    return getattr(getattr(e.orig, "diag", None), "constraint_name", "") or ""


def _retryable(e: DBAPIError) -> bool:
    """A collision of a SERVER-GENERATED identifier: the schema name (42P06) or a generated key (23505)."""
    state = _sqlstate(e)
    return state == "42P06" or (state == "23505" and _constraint(e) in _RETRY_CONSTRAINTS)


class _Extension:
    """The in-transaction step (execute-only connection, already mapped to the new schema; control tables are
    schema-qualified, so the map does not touch them). Trusted internal code; never reachable by a client."""

    def __init__(self, wid, ws, *, kind, unit_name, profile, verification, owner_phone, account, owner_username,
                 capacity, sample, now):
        self.wid, self.ws, self.kind, self.unit_name, self.profile = wid, ws, kind, unit_name, profile
        self.verification, self.owner_phone, self.account = verification, owner_phone, account
        self.owner_username, self.capacity, self.sample, self.now = owner_username, capacity, sample, now
        self.owner_id: Optional[str] = None

    def __call__(self, c) -> None:
        # Admission already holds the transaction advisory lock. Keep it through commit.
        if self.account is not None:
            c.execute(insert(cp.users).values(
                user_id=self.account.user_id, username=self.account.username,
                password_hash=self.account.password_hash, credential_version=1, status="active",
                created_at=self.now, updated_at=self.now, password_changed_at=self.now, last_login_at=None))
            self.owner_id = self.account.user_id
        elif self.owner_username is not None:
            row = c.execute(select(cp.users.c.user_id, cp.users.c.status)
                            .where(cp.users.c.username == self.owner_username).with_for_update()).first()
            if row is None or row.status != "active":
                raise cp.AdminRefused("the owner account does not exist or is not active")
            self.owner_id = row.user_id
        p = self.profile
        for statement in cp.directory_rows(self.wid, self.ws, kind=self.kind, now=self.now, unit_name=self.unit_name,
                                           owner_phone=self.owner_phone, city=p.city if p else None,
                                           gstin=p.gstin if p else None, verification=self.verification):
            c.execute(statement)
        if self.owner_id is not None:
            c.execute(insert(cp.memberships).values(user_id=self.owner_id, workspace_id=self.wid, role=cp.OWNER,
                                                    created_at=self.now))
        if self.sample is not None:
            SqlStore._detached(self.ws)._apply_seed(c, self.sample)  # noqa: SLF001 - execute-only, same transaction
        cp.stamp_workspace_version(c, WORKSPACE_SCHEMA_VERSION)

    def admit(self, c) -> None:
        """Serialize registration admission before any workspace DDL is attempted."""
        c.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": REGISTRATION_LOCK_KEY})
        self._check_capacity(c)
        if self.account is not None:
            taken = c.execute(select(cp.users.c.user_id).where(cp.users.c.username == self.account.username)).first()
            if taken is not None:
                raise UsernameUnavailable()

    def _check_capacity(self, c) -> None:
        cap = self.capacity
        live = cp.workspaces.c.state != cp.RETIRED
        if cap.max_accounts is not None and self.account is not None:
            if c.execute(select(func.count()).select_from(cp.users)).scalar_one() >= cap.max_accounts:
                raise CapacityReached()
        if cap.max_workspaces is not None:
            if c.execute(select(func.count()).select_from(cp.workspaces).where(live)).scalar_one() \
                    >= cap.max_workspaces:
                raise CapacityReached()
        if cap.max_trial_workspaces is not None and self.kind == "trial":
            if c.execute(select(func.count()).select_from(cp.workspaces)
                         .where(live, cp.workspaces.c.kind == "trial")).scalar_one() >= cap.max_trial_workspaces:
                raise CapacityReached()


# ---------------------------------------------------------------- self-service registration
@dataclass(frozen=True)
class RegistrationThrottle(cp.ThrottlePolicy):
    """Durable registration throttle (control-plane rows): per client address and one global bucket. Ten per address
    per window is enough for a real team behind one NAT (the old five-per-hour blocked an operator testing a handful
    of fictional accounts for a full hour) while still bounding mass account creation."""
    reg_addr_limit: int = 10
    reg_all_limit: int = 100

    def limit(self, kind: str) -> int:
        if kind == "reg_addr":
            return self.reg_addr_limit
        if kind == "reg_all":
            return self.reg_all_limit
        return super().limit(kind)


@dataclass(frozen=True)
class RegistrationPolicy:
    """Disabled unless configured. Enabling a kind REQUIRES every cap (there is no default capacity; nothing here is
    derived from the 5.2 proof of concept). Provider quotas and the operating reserve are 5.8's, not this."""
    kinds: frozenset = frozenset()
    capacity: Capacity = Capacity()
    throttle: RegistrationThrottle = RegistrationThrottle(window=timedelta(minutes=30), block=timedelta(minutes=10))
    max_concurrent: int = 2

    def __post_init__(self):
        if set(self.kinds) - set(KINDS):
            raise ValueError("unknown registration kind")
        if self.kinds and None in (self.capacity.max_accounts, self.capacity.max_workspaces,
                                   self.capacity.max_trial_workspaces):
            raise ValueError("registration needs explicit account, workspace and trial caps")
        for v in (self.capacity.max_accounts, self.capacity.max_workspaces, self.capacity.max_trial_workspaces):
            if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 0):
                raise ValueError("caps are non-negative integers")
        if not isinstance(self.max_concurrent, int) or not 1 <= self.max_concurrent <= 8:
            raise ValueError("max_concurrent must be 1-8")

    @property
    def enabled(self) -> bool:
        return bool(self.kinds)

    ENV_KINDS, ENV_ACCOUNTS = "REGISTRATION_KINDS", "REGISTRATION_MAX_ACCOUNTS"
    ENV_WORKSPACES, ENV_TRIALS = "REGISTRATION_MAX_WORKSPACES", "REGISTRATION_MAX_TRIAL_WORKSPACES"

    @classmethod
    def from_env(cls, env) -> "RegistrationPolicy":
        """REGISTRATION_KINDS unset/empty = disabled. Otherwise "business", "trial" or "business,trial", and all three
        caps must be set to non-negative integers; anything malformed is refused (never guessed)."""
        raw = (env.get(cls.ENV_KINDS) or "").strip()
        if not raw:
            return cls()
        kinds = frozenset(k.strip() for k in raw.split(","))
        caps = []
        for name in (cls.ENV_ACCOUNTS, cls.ENV_WORKSPACES, cls.ENV_TRIALS):
            v = (env.get(name) or "").strip()
            if not v.isdigit():
                raise ValueError(f"{name} must be set to a non-negative integer when registration is enabled")
            caps.append(int(v))
        return cls(kinds=kinds, capacity=Capacity(*caps))


@dataclass(frozen=True)
class Registered:
    """What the client learns. No session: it logs in next."""
    username: str
    workspace_id: str
    kind: str
    verification: str


class Registration:
    """POST /auth/register behind api.auth_routes. Blocking (DB + Argon2id): call from a worker thread."""

    def __init__(self, provisioner: WorkspaceProvisioner, control: cp.ControlPlane, *, policy: RegistrationPolicy,
                 hasher: Optional[auth.CredentialHasher] = None, clock: Callable[[], datetime] = cp.utc_now):
        if not isinstance(policy, RegistrationPolicy):
            raise TypeError("Registration needs a RegistrationPolicy")
        self._provisioner, self._control, self.policy = provisioner, control, policy
        self._hasher = hasher or auth.CredentialHasher()
        self._clock = clock
        self._slots = threading.BoundedSemaphore(policy.max_concurrent)

    def available(self) -> dict:
        return {"enabled": self.policy.enabled, "kinds": sorted(self.policy.kinds),
                "business_verification": "mock"}

    @contextmanager
    def _slot(self) -> Iterator[None]:
        if not self._slots.acquire(blocking=False):
            raise RegistrationBusy()
        try:
            yield
        finally:
            self._slots.release()

    def register(self, *, kind: object, username: object, password: object, business: object = None,
                 client: Optional[str] = None) -> Registered:
        if not isinstance(kind, str) or kind not in self.policy.kinds:
            raise RegistrationClosed()
        try:
            name = auth.canonical_username(username)
            pw = auth.check_new_password(password, name)
        except auth.PolicyViolation as e:
            raise InvalidRegistration(str(e)) from None
        if kind == "business":
            profile = BusinessProfile.parse(business)
        elif business is not None:
            raise InvalidRegistration("a trial carries no business information")
        else:
            profile = None
        addr = auth._bucket("reg_addr", auth.address_bucket_value(client))  # noqa: SLF001 - the shared bucket hash
        reservation = self._control.reserve_attempt([("reg_addr", addr), ("reg_all", auth._bucket("reg_all", "all"))],
                                                    self._clock, self.policy.throttle)
        if not reservation:
            raise RegistrationThrottled(cp.retry_after_seconds(reservation.retry_at, self._clock()))
        try:
            with self._slot():
                password_hash = self._hasher.hash(pw)  # outside any transaction
                done = self._provisioner.provision(kind=kind, profile=profile, account=NewAccount(name, password_hash),
                                                   capacity=self.policy.capacity)
        except RegistrationBusy:
            # A busy moment checked no password and created nothing (and is no username signal): give the attempts
            # back so a second person starting at the same time cannot use up somebody else's budget.
            self._control.release_attempt(reservation, self._clock)
            raise
        log.info("registration: a %s workspace was created", kind)
        return Registered(name, done.workspace_id, kind, done.verification)


def build_registration(engines, *, policy: RegistrationPolicy, hasher=None, clock=cp.utc_now) -> Optional[Registration]:
    """None when registration is disabled. Otherwise the provisioning boundary is verified FIRST (a superuser or
    otherwise over-privileged admin role refuses startup), and the runtime role to grant is read from the runtime
    engine's own login (never configuration or input)."""
    if not policy.enabled:
        return None
    cp.verify_provisioning_boundary(engines.admin)
    with engines.runtime.connect() as c:
        runtime_role = c.execute(text("SELECT session_user::text")).scalar_one()
    return Registration(WorkspaceProvisioner(engines.admin, runtime_role=runtime_role, clock=clock),
                        cp.ControlPlane(engines.control), policy=policy, hasher=hasher, clock=clock)


# ---------------------------------------------------------------- workspace-schema migrations
@dataclass(frozen=True)
class WorkspaceMigration:
    """One step from `source` to `source + 1`. `apply(conn)` receives an execute-only connection mapped to the
    workspace schema, inside the migration transaction. online=False: the workspace must be SUSPENDED first."""
    source: int
    apply: Callable
    online: bool = False
    description: str = ""
    creates_tables: bool = False  # True: the runtime role must be granted on the new tables in the same transaction


def _workspace_v1_to_v2(conn) -> None:
    """5.7: ONLY the new hosted tables (permissions, manual-delivery bindings, audit). No existing table, row or
    constraint is altered; legacy local databases never see this (hosted_metadata is not the legacy metadata)."""
    for table in hosted_metadata.sorted_tables:
        conn.execute(CreateTable(table))


WORKSPACE_MIGRATIONS: tuple = (WorkspaceMigration(
    1, _workspace_v1_to_v2, online=False, creates_tables=True,
    description="5.7 hosted recipient permission, manual-delivery binding and audit tables"),)


def plan_workspace_migration(found: Optional[int], target: int, registry: tuple) -> tuple:
    """Pure: the ordered steps from `found` to `target`, or MigrationRefused (unknown, newer or a gap)."""
    if found is None or not isinstance(found, int) or found < 1:
        raise MigrationRefused("refused: the workspace has no valid schema version")
    if found > target:
        raise MigrationRefused("refused: the workspace schema is newer than this code")
    by_source = {}
    for m in registry:
        if m.source in by_source:
            raise MigrationRefused("refused: the migration registry has two steps from one version")
        by_source[m.source] = m
    steps = []
    for v in range(found, target):
        if v not in by_source:
            raise MigrationRefused("refused: no migration step from a version on the path")
        steps.append(by_source[v])
    return tuple(steps)


def migrate_workspace(admin: Engine, workspace_id: str, *, registry: tuple = WORKSPACE_MIGRATIONS,
                      target: int = WORKSPACE_SCHEMA_VERSION, clock=cp.utc_now,
                      verify: Optional[Callable] = None, runtime_role: Optional[str] = None) -> int:
    """Migrate ONE workspace in ONE transaction (admin engine, direct): directory row locked FOR UPDATE (so concurrent
    migrations and lifecycle changes serialise), the schema's own stamp must equal the directory's, each step is
    applied in order, the result is verified with `verify` (production: check_schema against this code's layout), and
    the stamp, version and generation are updated together. Returns the number of steps (0 = already current).
    Anything wrong -> MigrationRefused / the error, and NOTHING changed."""
    require_engine_role(admin, ADMIN_ENGINE)
    if not cp.is_valid_workspace_id(workspace_id):
        raise MigrationRefused("refused: no such workspace")
    with admin.connect() as conn, conn.begin():
        row = conn.execute(select(cp.workspaces.c.schema_name, cp.workspaces.c.schema_version, cp.workspaces.c.state)
                           .where(cp.workspaces.c.workspace_id == workspace_id).with_for_update()).first()
        if row is None:
            raise MigrationRefused("refused: no such workspace")
        if row.state == cp.RETIRED:
            raise MigrationRefused("refused: the workspace is retired")
        steps = plan_workspace_migration(int(row.schema_version), target, registry)
        if not steps:
            return 0
        if any(s.creates_tables for s in steps) and runtime_role is None:
            raise MigrationRefused("refused: this migration creates tables; name the workspace runtime role")
        if any(not s.online for s in steps) and row.state != cp.SUSPENDED:
            raise MigrationRefused("refused: suspend the workspace before an offline migration")
        ws = WorkspaceSchema(row.schema_name)
        mapped = conn.execution_options(schema_translate_map=ws.translate_map())
        stamp = mapped.execute(select(workspace_meta.c.value)
                               .where(workspace_meta.c.key == SCHEMA_VERSION_META_KEY)).scalar()
        if stamp != str(row.schema_version):
            raise MigrationRefused("refused: the schema's version stamp differs from the directory (damaged)")
        ext = wsg._ExtensionConnection(mapped)  # noqa: SLF001 - the same execute-only proxy as provisioning
        for step in steps:
            step.apply(ext)
        if runtime_role is not None:
            role = wsg.validated_role_name(runtime_role)
            wsg._grant_runtime(conn, wsg.quote_identifier(conn, ws.name), role)  # noqa: SLF001 - exact existing grant verifier
        (verify or verify_workspace_complete)(conn, ws)  # complete and compatible with THIS code's layout
        mapped.execute(update(workspace_meta).where(workspace_meta.c.key == SCHEMA_VERSION_META_KEY)
                       .values(value=str(target)))
        conn.execute(update(cp.workspaces).where(cp.workspaces.c.workspace_id == workspace_id).values(
            schema_version=target, generation=cp.workspaces.c.generation + 1, updated_at=clock()))
        return len(steps)


__all__ = [
    "BusinessProfile", "mock_verification", "trial_sample", "TRIAL_UNIT_NAME", "NewAccount", "Capacity",
    "Provisioned", "WorkspaceProvisioner", "RegistrationThrottle", "RegistrationPolicy", "Registered",
    "Registration", "build_registration", "WorkspaceMigration", "WORKSPACE_MIGRATIONS", "plan_workspace_migration",
    "migrate_workspace", "new_workspace_id", "LifecycleError", "RegistrationClosed", "RegistrationThrottled",
    "RegistrationBusy", "UsernameUnavailable", "CapacityReached", "InvalidRegistration", "ProvisioningFailed",
    "MigrationRefused", "REGISTRATION_LOCK_KEY", "REGISTRATION_BODY_LIMIT",
]

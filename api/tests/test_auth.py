"""Batch 5.4c/5.4d: passwords, hashing, tokens, CSRF, origin policy and the SessionAuth authenticator. OFFLINE.
OWNER: Tarang.

System under test: production api.auth on production api.control_plane, with a temporary SQLite control database
(api/tests/control_sqlite.py) and a settable clock. Real Argon2id (production parameters) throughout: no weakened
hasher exists. PostgreSQL row-lock behaviour is in api/tests/test_auth_pg.py (opt-in).
"""
from __future__ import annotations

import threading
import unicodedata
from datetime import timedelta

import pytest
from sqlalchemy import select

import api.auth as auth
import api.control_plane as cp
import api.workspace_context as wc
from api.store_sql import WorkspaceSchema
from api.tests.control_sqlite import Clock, control_engines

ORIGIN = "https://app.example.test"
WS_A, WS_B = WorkspaceSchema("ws_aaaaaaaaaaaaaaaa"), WorkspaceSchema("ws_bbbbbbbbbbbbbbbb")
GOOD_PW = "correct horse battery staple"
OTHER_PW = "a different long passphrase"


class CountingHasher(auth.CredentialHasher):
    """The production hasher, observed: every verification records whether it targeted a real stored hash."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.verifications, self.gate = [], None

    def verify(self, stored, pw):
        self.verifications.append(stored is not None)
        if self.gate is not None:
            self.gate()
        return super().verify(stored, pw)


@pytest.fixture
def env(tmp_path):
    control, admin = control_engines(tmp_path)
    clock = Clock()
    hasher = CountingHasher()
    ns = type("Env", (), {})()
    ns.control, ns.admin, ns.clock, ns.hasher = control, admin, clock, hasher
    ns.cp = cp.ControlPlane(control)
    ns.adm = cp.ControlAdmin(admin, clock=clock)
    ns.auth = auth.SessionAuth(ns.cp, origins=auth.OriginPolicy([ORIGIN]), hasher=hasher, clock=clock,
                               throttle=cp.ThrottlePolicy(user_limit=5, addr_limit=20))
    ns.adm.register_workspace("wsA", WS_A, kind="business", unit_name="Alpha Fab")
    ns.adm.register_workspace("wsB", WS_B, kind="trial", unit_name="Beta Trial")
    yield ns
    control.dispose()
    admin.dispose()


def make_user(env, username="asha", pw=GOOD_PW, hasher=None):
    user_id = auth.new_user_id()
    env.adm.create_user(user_id, username, (hasher or env.hasher).hash(auth.check_new_password(pw, username)))
    return user_id


def req(token=None, method="GET", workspace=None, csrf=None, origin=None, extra=()):
    h = []
    if token is not None:
        h.append((b"cookie", f"theme=dark; {auth.SESSION_COOKIE}={token}".encode()))
    if workspace is not None:
        h.append((auth.WORKSPACE_HEADER.encode(), workspace.encode()))
    if csrf is not None:
        h.append((auth.CSRF_HEADER.encode(), csrf.encode()))
    if origin is not None:
        h.append((b"origin", origin.encode()))
    return wc.HostedRequest(method, "/x", tuple(h) + tuple(extra))


# ================================================================ usernames and password policy
def test_usernames_are_ascii_canonical_lowercase():
    assert auth.canonical_username("Asha.K_1-x") == "asha.k_1-x"
    for bad in ("ab", "a" * 33, "āsha", "asha​", "as ha", "asha@x", "", None, 5, "ASHAK"):
        with pytest.raises(auth.PolicyViolation):
            auth.canonical_username(bad)


def test_passwords_are_nfc_normalised_bounded_by_code_points_and_never_truncated():
    composed, decomposed = "café au lait ok", "café au lait ok"
    assert auth.normalize_password(composed) == auth.normalize_password(decomposed)
    emoji = "\U0001F525" * 128  # 128 code points, 512 UTF-8 bytes: the largest valid password is accepted
    assert auth.normalize_password(emoji) == emoji and len(emoji.encode()) == auth.PASSWORD_MAX_BYTES
    for too_long in ("x" * 129, "\U0001F525" * 129, "y" * 100_000):
        with pytest.raises(auth.PolicyViolation):
            auth.normalize_password(too_long)  # refused, never shortened to 128
    with pytest.raises(auth.PolicyViolation):
        auth.normalize_password(b"bytes are not text")


def test_new_password_policy_accepts_passphrases_in_any_script_and_refuses_weak_ones():
    for ok in (GOOD_PW, "मेरा पासवर्ड बहुत लंबा है", "\U0001F525\U0001F9F1 steel & sparks 77", "Tr0ub4dor&3xyz",
               "  leading and trailing spaces  "):
        assert auth.check_new_password(ok, "asha") == unicodedata.normalize("NFC", ok)
    for bad in ("short9!", "Password123", "password1234", "p a s s w o r d 1 2 3", "qwertyuiop", "1234567890",
                "aaaaaaaaaaab", "abcdefghijklmn", "asha2026asha!", "AshaAsha2026", "ahsa-ahsa-ahsa",
                "UdyogSaathi2026!", "iloveindia!!", "welcome@123", "steelfabrication"):
        with pytest.raises(auth.PolicyViolation):
            auth.check_new_password(bad, "asha")


def test_the_minimum_new_password_length_is_eight_and_login_never_applies_it(env):
    """One number everywhere the UI, the API and the operator CLI set a password; an account created under an older,
    longer minimum still signs in because login verifies the stored credential and never re-applies today's rule."""
    assert auth.PASSWORD_MIN == 8
    assert auth.check_new_password("8chars!!", "asha") == "8chars!!"  # exactly eight code points
    with pytest.raises(auth.PolicyViolation) as e:
        auth.check_new_password("7chars!", "asha")
    assert "8 characters" in str(e.value)
    env.adm.create_user(auth.new_user_id(), "legacy", env.hasher.hash("old-pw"))
    assert env.auth.login("legacy", "old-pw").token


def test_the_blocklist_is_local_reasonably_sized_and_normalised():
    words = auth.password_blocklist()
    assert 300 <= len(words) <= 100_000 and "password" in words and "udyogsaathi" in words
    assert all(w == unicodedata.normalize("NFC", w).casefold() for w in words)


# ================================================================ hashing
def test_hashes_are_argon2id_with_the_policy_parameters(env):
    h = env.hasher.hash("pw-for-format-check")
    assert h.startswith("$argon2id$v=19$m=19456,t=2,p=1$") and auth._stored_parameters_ok(h)
    assert env.hasher.verify(h, "pw-for-format-check") == (True, False)
    assert env.hasher.verify(h, "wrong") == (False, False)
    assert env.hasher.verify(None, "anything") == (False, False)  # dummy verification


def test_weaker_hashers_cannot_be_constructed():
    for kw in (dict(memory_cost=8192), dict(time_cost=1), dict(parallelism=2), dict(memory_cost=10_000_000)):
        with pytest.raises(ValueError):
            auth.CredentialHasher(**kw)


@pytest.mark.parametrize("stored", [
    "$argon2id$v=19$m=4194304,t=2,p=1$" + "A" * 22 + "$" + "B" * 43,   # 4 GiB memory
    "$argon2id$v=19$m=19456,t=999,p=1$" + "A" * 22 + "$" + "B" * 43,   # 999 passes
    "$argon2id$v=19$m=19456,t=2,p=64$" + "A" * 22 + "$" + "B" * 43,    # 64 lanes
    "$argon2id$v=19$m=1024,t=2,p=1$" + "A" * 22 + "$" + "B" * 43,      # weaker than policy
    "$argon2i$v=19$m=19456,t=2,p=1$" + "A" * 22 + "$" + "B" * 43,      # not argon2id
    "$argon2id$v=16$m=19456,t=2,p=1$" + "A" * 22 + "$" + "B" * 43,     # old version
    "$2b$12$" + "x" * 53, "plaintext", "", "$argon2id$v=19$m=19456,t=2,p=1$" + "A" * 600,
])
def test_out_of_bounds_stored_hashes_are_refused_without_being_computed(env, stored):
    targets, real = [], env.hasher._ph

    class Spy:  # argon2's PasswordHasher has slots: observe it through a delegating proxy
        def __getattr__(self, name):
            return getattr(real, name)

        def verify(self, target, pw):
            targets.append(target)
            return real.verify(target, pw)
    env.hasher._ph = Spy()
    assert env.hasher.verify(stored, "whatever") == (False, False)
    assert targets == [env.hasher._dummy_hash()]  # the dummy, never the hostile parameters


def test_rehash_upgrades_weaker_hashes_and_never_downgrades(env):
    stronger = auth.CredentialHasher(time_cost=3)
    h3 = stronger.hash("pw-upgrade-check")
    assert env.hasher.verify(h3, "pw-upgrade-check") == (True, False)  # stronger than policy: kept
    h2 = env.hasher.hash("pw-upgrade-check")
    assert stronger.verify(h2, "pw-upgrade-check") == (True, True)     # weaker than the new policy: upgraded


def test_the_hash_limiter_bounds_concurrency_queue_and_wait():
    lim = auth.HashLimiter(concurrency=2, queue=1, timeout=0.3)
    inside, release = threading.Barrier(3), threading.Event()

    def hold():
        with lim.slot():
            inside.wait(5)
            release.wait(5)
    holders = [threading.Thread(target=hold) for _ in range(2)]
    for t in holders:
        t.start()
    inside.wait(5)
    assert lim.active == 2
    waiter_result = []

    def wait_one():
        try:
            with lim.slot():
                waiter_result.append("got")
        except auth.AuthBusy:
            waiter_result.append("busy")
    w = threading.Thread(target=wait_one)
    w.start()
    deadline = threading.Event()
    deadline.wait(0.05)
    with pytest.raises(auth.AuthBusy):  # one already waiting: the queue (1) is full -> immediate refusal
        with lim.slot():
            pass
    w.join(5)
    assert waiter_result == ["busy"]  # waited past its 0.3 s deadline
    release.set()
    for t in holders:
        t.join(5)
    with lim.slot():
        assert lim.active == 1
    assert lim.active == 0


# ================================================================ tokens, CSRF, cookies, headers, origins
def test_tokens_are_256_bit_random_and_stored_only_as_digests():
    tokens = {auth.new_session_token() for _ in range(200)}
    assert len(tokens) == 200 and all(len(t) == 43 and auth._TOKEN_RE.fullmatch(t) for t in tokens)
    t = next(iter(tokens))
    assert len(auth.session_key(t)) == 64 and t not in auth.session_key(t)


def test_csrf_tokens_are_session_bound_one_way_and_checked_in_constant_time(monkeypatch):
    a, b = auth.new_session_token(), auth.new_session_token()
    ca = auth.csrf_token_for(a)
    assert ca == auth.csrf_token_for(a) and ca != auth.csrf_token_for(b) and a not in ca
    assert auth.csrf_matches(a, ca) and not auth.csrf_matches(b, ca)
    for bad in (None, "", ca[:-1], ca + "x", ca.upper(), 5, "=" * 43):
        assert not auth.csrf_matches(a, bad)
    compared = []
    real = auth.hmac.compare_digest
    monkeypatch.setattr(auth.hmac, "compare_digest", lambda x, y: compared.append(1) or real(x, y))
    auth.csrf_matches(a, ca)
    assert compared == [1]


def test_session_cookies_have_exactly_the_required_attributes():
    t = auth.new_session_token()
    c = auth.session_cookie(t)
    assert c == f"__Host-udyog_session={t}; Max-Age=604800; Path=/; Secure; HttpOnly; SameSite=Lax"
    assert "domain" not in c.lower()
    assert auth.cleared_session_cookie().startswith("__Host-udyog_session=; Max-Age=0; Path=/; Secure; HttpOnly")
    with pytest.raises(ValueError):
        auth.session_cookie("not a token; Domain=evil")


def test_session_cookie_parsing_refuses_duplicates_and_malformed_values():
    t = auth.new_session_token()
    assert auth.session_token_from([(b"cookie", f"a=1; {auth.SESSION_COOKIE}={t}; b=2".encode())]) == t
    assert auth.session_token_from([(b"cookie", b"a=1")]) is None
    with pytest.raises(wc.AmbiguousRequest):  # split across two Cookie headers
        auth.session_token_from([(b"cookie", f"{auth.SESSION_COOKIE}={t}".encode()),
                                 (b"cookie", f"{auth.SESSION_COOKIE}={t}".encode())])
    with pytest.raises(wc.AmbiguousRequest):
        auth.session_token_from([(b"cookie", f"{auth.SESSION_COOKIE}={t}; {auth.SESSION_COOKIE}=x".encode())])
    for bad in ("short", t + "A", t[:-1] + "!", "", "' OR 1=1 --"):
        with pytest.raises(wc.AuthenticationRequired):
            auth.session_token_from([(b"cookie", f"{auth.SESSION_COOKIE}={bad}".encode())])


def test_origin_policy_configuration_is_exact():
    assert auth.OriginPolicy([ORIGIN, "https://app.example.test:8443", "http://127.0.0.1:3000"]).origins
    for bad in ("*", "https://*.example.test", "http://app.example.test", "https://app.example.test/",
                "https://app.example.test/path", "https://user@app.example.test", "https://App.example.test",
                "https://app.example.test:443", " https://app.example.test", "null", "app.example.test"):
        with pytest.raises(ValueError):
            auth.OriginPolicy([bad])
    assert auth.OriginPolicy.from_env({}).origins == frozenset()
    assert auth.OriginPolicy.from_env({auth.OriginPolicy.ENV: f"{ORIGIN}, https://b.example.test"}).origins == \
        {ORIGIN, "https://b.example.test"}


def test_origin_check_refuses_missing_null_foreign_and_duplicate_origins():
    pol = auth.OriginPolicy([ORIGIN])
    pol.check([(b"origin", ORIGIN.encode())])
    for headers in ([], [(b"origin", b"null")], [(b"origin", b"https://evil.example")],
                    [(b"origin", ORIGIN.encode() + b"/")], [(b"origin", ORIGIN.upper().encode())]):
        with pytest.raises(wc.RequestForgeryRefused):
            pol.check(headers)
    with pytest.raises(wc.AmbiguousRequest):
        pol.check([(b"origin", ORIGIN.encode()), (b"origin", ORIGIN.encode())])
    with pytest.raises(wc.RequestForgeryRefused):
        auth.OriginPolicy([]).check([(b"origin", ORIGIN.encode())])  # nothing configured: fail closed


def test_address_buckets_group_ipv6_by_64_and_never_read_forwarded_headers():
    assert auth.address_bucket_value("203.0.113.9") == "203.0.113.9"
    assert auth.address_bucket_value("2001:db8:1:2:aaaa::1") == auth.address_bucket_value("2001:db8:1:2:bbbb::9")
    assert auth.address_bucket_value("2001:db8:1:2::1") != auth.address_bucket_value("2001:db8:1:3::1")
    assert auth.address_bucket_value("::ffff:203.0.113.9") == "203.0.113.9"
    assert auth.address_bucket_value(None) == auth.address_bucket_value("not-an-ip") == "unknown"
    import inspect
    assert "forwarded" not in inspect.getsource(auth.SessionAuth).lower()


# ================================================================ login
def test_login_issues_a_session_whose_token_is_never_stored(env):
    make_user(env)
    issued = env.auth.login("Asha", GOOD_PW, client="203.0.113.9")
    assert auth._TOKEN_RE.fullmatch(issued.token) and issued.username == "asha" and issued.token not in repr(issued)
    with env.admin.connect() as c:
        keys = list(c.execute(select(cp.sessions.c.session_key)).scalars())
    assert keys == [auth.session_key(issued.token)]
    import pathlib
    db_bytes = b"".join(f.read_bytes() for f in pathlib.Path(env.admin.url.database).parent.glob("*.sqlite"))
    assert db_bytes and issued.token.encode() not in db_bytes and GOOD_PW.encode() not in db_bytes


def test_every_login_failure_is_the_same_answer_with_the_same_hashing_work(env):
    make_user(env, "asha")
    make_user(env, "susp")
    make_user(env, "gone")
    env.adm.set_status("susp", "suspended")
    env.adm.set_status("gone", "disabled")
    answers = []
    for username, pw in (("nobody", GOOD_PW), ("asha", OTHER_PW), ("susp", GOOD_PW), ("gone", GOOD_PW),
                         ("asha", GOOD_PW.upper())):
        env.hasher.verifications.clear()
        with pytest.raises(auth.AuthFailed) as e:
            env.auth.login(username, pw, client="203.0.113.9")
        answers.append(str(e.value))
        assert len(env.hasher.verifications) == 1  # exactly one Argon2id verification in every case
    assert set(answers) == {auth.GENERIC_LOGIN_FAILURE}


def test_malformed_credentials_are_refused_before_any_database_or_hashing_work(env):
    for username, pw in ((None, GOOD_PW), ("asha", None), ("a", GOOD_PW), ("asha", "x" * 129), ({"u": 1}, [1]),
                         ("asha", "")):
        with pytest.raises(auth.AuthFailed):
            env.auth.login(username, pw)
    assert env.hasher.verifications == []
    with env.admin.connect() as c:
        assert list(c.execute(select(cp.login_throttle.c.bucket))) == []


def test_username_throttle_blocks_even_the_right_password_then_expires(env):
    make_user(env)
    for _ in range(5):
        with pytest.raises(auth.AuthFailed):
            env.auth.login("asha", OTHER_PW, client="203.0.113.1")
    env.hasher.verifications.clear()
    with pytest.raises(auth.AuthThrottled):
        env.auth.login("asha", GOOD_PW, client="203.0.113.2")  # another address: the username bucket decides
    assert env.hasher.verifications == []  # refused before any hashing
    env.clock.advance(minutes=16)
    assert env.auth.login("asha", GOOD_PW, client="203.0.113.2").token


def test_the_default_throttle_does_not_lock_an_operator_out_after_five_attempts(env):
    """Staging acceptance regression: the operator reported being locked out after 4-5 sign-in attempts across
    different accounts. With the shipped defaults (10 per username, 50 per address per 15 minutes) five misses from
    one address, spread over five accounts, leave every account usable: only the real spray limit blocks."""
    policy = cp.ThrottlePolicy()
    assert (policy.user_limit, policy.addr_limit) == (10, 50)  # bounded, and far above a person testing
    default = auth.SessionAuth(env.cp, origins=auth.OriginPolicy([ORIGIN]), hasher=env.hasher, clock=env.clock,
                               throttle=policy)
    make_user(env)
    for i in range(5):
        with pytest.raises(auth.AuthFailed):
            default.login(f"tester{i}", OTHER_PW, client="198.51.100.60")
    assert default.login("asha", GOOD_PW, client="198.51.100.60").token  # the sixth attempt still works
    with pytest.raises(auth.AuthFailed):  # and the budget is not unlimited
        default.login("asha", OTHER_PW, client="198.51.100.60")


def test_address_throttle_limits_spraying_across_usernames(env):
    for i in range(20):
        with pytest.raises(auth.AuthFailed):
            env.auth.login(f"user{i:02d}", GOOD_PW, client="198.51.100.7")
    with pytest.raises(auth.AuthThrottled):
        env.auth.login("user99", GOOD_PW, client="198.51.100.7")
    with pytest.raises(auth.AuthFailed):  # another address is not affected
        env.auth.login("user99", GOOD_PW, client="198.51.100.8")


def test_a_successful_login_costs_no_budget_but_never_forgives_failures(env):
    """5.4f: a success gives back only its OWN reservation (username and address). Failures, its own earlier ones and
    any parallel guesses, stay counted until their window ends: a real login never resets a guesser's budget."""
    make_user(env)
    for _ in range(4):
        with pytest.raises(auth.AuthFailed):
            env.auth.login("asha", OTHER_PW, client="198.51.100.9")
    for _ in range(3):  # successes do not consume the budget
        env.auth.login("asha", GOOD_PW, client="198.51.100.9")
    with pytest.raises(auth.AuthFailed):  # the fifth failure in the window is still allowed ...
        env.auth.login("asha", OTHER_PW, client="198.51.100.10")
    with pytest.raises(auth.AuthThrottled):  # ... the sixth is not: the four earlier failures were not forgiven
        env.auth.login("asha", OTHER_PW, client="198.51.100.10")
    with env.admin.connect() as c:
        addr = c.execute(select(cp.login_throttle.c.attempts).where(cp.login_throttle.c.kind == "addr")
                         .order_by(cp.login_throttle.c.attempts.desc())).scalars().first()
    assert addr == 4  # the four failures from that address; its three successes were given back


def test_a_real_login_during_a_guessing_race_does_not_refill_the_guessers_budget(env):
    make_user(env)
    for _ in range(2):
        with pytest.raises(auth.AuthFailed):
            env.auth.login("asha", OTHER_PW, client="203.0.113.50")

    def guesses_while_the_owner_verifies():
        env.hasher.gate = None
        for i in range(2):  # parallel guesses reserved while the real login (also counted) is being verified
            with pytest.raises(auth.AuthFailed):
                env.auth.login("asha", OTHER_PW, client=f"203.0.113.6{i}")
    env.hasher.gate = guesses_while_the_owner_verifies
    assert env.auth.login("asha", GOOD_PW, client="198.51.100.1").token
    with pytest.raises(auth.AuthFailed):     # 2 + 2 failures counted: one more guess fits the limit of 5 ...
        env.auth.login("asha", OTHER_PW, client="203.0.113.70")
    with pytest.raises(auth.AuthThrottled):  # ... and then the bucket is blocked (a reset would have allowed 5 more)
        env.auth.login("asha", OTHER_PW, client="203.0.113.71")


def test_concurrent_wrong_passwords_never_exceed_the_reserved_attempts(env):
    make_user(env)
    start, outcomes = threading.Barrier(12), []

    def attempt(i):
        start.wait()
        try:
            env.auth.login("asha", OTHER_PW, client=f"203.0.113.{i}")
        except Exception as e:  # noqa: BLE001
            outcomes.append(type(e).__name__)
    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert sorted(outcomes) == ["AuthFailed"] * 5 + ["AuthThrottled"] * 7
    assert len(env.hasher.verifications) == 5  # reserved BEFORE hashing: never more verifications than the limit


def test_a_throttled_login_reports_when_the_cooldown_ends(env):
    """A 429 must be actionable: the caller learns how long the temporary block lasts, and the same correct password
    works once it has passed (never a permanent lockout)."""
    make_user(env)
    for _ in range(5):
        with pytest.raises(auth.AuthFailed):
            env.auth.login("asha", OTHER_PW, client="203.0.113.9")
    with pytest.raises(auth.AuthThrottled) as e:
        env.auth.login("asha", OTHER_PW, client="203.0.113.9")
    assert 1 <= e.value.retry_after <= 15 * 60
    env.clock.advance(minutes=15, seconds=1)
    assert env.auth.login("asha", GOOD_PW, client="203.0.113.9").token


def test_a_busy_hasher_does_not_consume_a_login_attempt(env):
    """A 503 (hash limiter busy) is not a password guess: its reservation is given back, so a slow moment cannot lock
    the owner out."""
    make_user(env)
    saved = env.auth.hasher

    class Busy(auth.CredentialHasher):
        def verify(self, stored, pw):
            raise auth.AuthBusy()

    env.auth.hasher = Busy()
    with pytest.raises(auth.AuthBusy):
        env.auth.login("asha", GOOD_PW, client="203.0.113.8")
    env.auth.hasher = saved
    with env.admin.connect() as c:
        attempts = list(c.execute(select(cp.login_throttle.c.attempts)).scalars())
    assert attempts and all(a == 0 for a in attempts)  # no attempt was consumed
    assert env.auth.login("asha", GOOD_PW, client="203.0.113.8").token


@pytest.mark.parametrize("race", ["reset", "suspend", "suspend_then_reactivate", "block"])
def test_a_reset_or_suspension_during_verification_prevents_the_session(env, race):
    make_user(env)

    def during_verification():
        env.hasher.gate = None
        if race == "reset":
            env.adm.set_password("asha", env.hasher.hash(auth.check_new_password(OTHER_PW, "asha")))
        elif race == "suspend":
            env.adm.set_status("asha", "suspended")
        elif race == "suspend_then_reactivate":
            env.adm.set_status("asha", "suspended")
            env.adm.set_status("asha", "active")
        else:  # concurrent failures block the username bucket meanwhile
            for _ in range(6):
                env.cp.reserve_attempt([("user", auth._bucket("user", "asha"))], env.clock(),
                                       cp.ThrottlePolicy(user_limit=5))
    env.hasher.gate = during_verification
    with pytest.raises(auth.AuthFailed) as e:
        env.auth.login("asha", GOOD_PW, client="203.0.113.5")
    assert str(e.value) == auth.GENERIC_LOGIN_FAILURE
    with env.admin.connect() as c:
        assert list(c.execute(select(cp.sessions.c.session_key))) == []


def test_login_upgrades_a_weaker_hash_and_keeps_working(env):
    stronger_policy = CountingHasher(memory_cost=24_576)
    make_user(env)  # stored with the 19456 KiB policy
    env.auth.hasher = stronger_policy
    env.auth.login("asha", GOOD_PW)
    assert env.cp.user_for_login("asha").password_hash.startswith("$argon2id$v=19$m=24576,t=2,p=1$")
    assert env.auth.login("asha", GOOD_PW).token


def test_login_replaces_only_this_browsers_previous_session(env):
    make_user(env)
    first, other = env.auth.login("asha", GOOD_PW), env.auth.login("asha", GOOD_PW)
    env.auth.login("asha", GOOD_PW, replace_token=first.token)
    with pytest.raises(wc.AuthenticationRequired):
        env.auth.authenticate(req(first.token))
    assert env.auth.authenticate(req(other.token)).user_id  # an unrelated session survives


# ================================================================ per-request authentication
def _member_session(env, role="owner", workspaces=("wsA",)):
    make_user(env)
    for w in workspaces:
        env.adm.add_membership("asha", w, role)
    return env.auth.login("asha", GOOD_PW)


def test_authenticate_returns_the_account_with_no_workspace_and_its_csrf_token(env):
    issued = _member_session(env)
    p = env.auth.authenticate(req(issued.token))
    assert (p.username, p.workspace_id, p.role, p.selected_workspace_id) == ("asha", None, None, "wsA")
    assert p.csrf_token == issued.csrf_token and p.capabilities == frozenset()
    assert issued.token not in repr(p) and p.session_key not in repr(p)


def test_missing_invalid_expired_and_revoked_sessions_are_refused(env):
    issued = _member_session(env)
    for bad in (None, auth.new_session_token()):
        with pytest.raises(wc.AuthenticationRequired):
            env.auth.authenticate(req(bad))
    env.clock.advance(hours=8, seconds=1)
    with pytest.raises(wc.AuthenticationRequired):
        env.auth.authenticate(req(issued.token))  # idle-expired
    fresh, issued_at = env.auth.login("asha", GOOD_PW), env.clock()
    refused_at = None
    for _ in range(60):  # active every 4 hours: idle never expires, the absolute deadline still does
        env.clock.advance(hours=4)
        try:
            env.auth.authenticate(req(fresh.token))
        except wc.AuthenticationRequired:
            refused_at = env.clock()
            break
    assert refused_at is not None and timedelta(days=7) <= refused_at - issued_at < timedelta(days=7, hours=4)
    with pytest.raises(wc.AuthenticationRequired):
        env.auth.authenticate(req(fresh.token))
    last = env.auth.login("asha", GOOD_PW)
    env.auth.logout(env.auth.authenticate(req(last.token)))
    with pytest.raises(wc.AuthenticationRequired):
        env.auth.authenticate(req(last.token))  # replay after logout


def test_status_and_password_changes_end_existing_sessions(env):
    issued = _member_session(env)
    env.adm.set_status("asha", "suspended")
    env.adm.set_status("asha", "active")
    with pytest.raises(wc.AuthenticationRequired):  # reactivation never revives an old session
        env.auth.authenticate(req(issued.token))
    again = env.auth.login("asha", GOOD_PW)
    env.adm.set_password("asha", env.hasher.hash(auth.check_new_password(OTHER_PW, "asha")))
    with pytest.raises(wc.AuthenticationRequired):
        env.auth.authenticate(req(again.token))
    with pytest.raises(auth.AuthFailed):
        env.auth.login("asha", GOOD_PW)
    assert env.auth.login("asha", OTHER_PW).token


def test_unsafe_methods_need_the_exact_origin_and_the_session_bound_csrf_token(env):
    issued = _member_session(env)
    other = env.auth.login("asha", GOOD_PW)
    ok = dict(method="POST", origin=ORIGIN, csrf=issued.csrf_token)
    assert env.auth.authenticate(req(issued.token, **ok)).user_id
    for bad in (dict(origin=None), dict(origin="https://evil.example"), dict(origin="null"), dict(csrf=None),
                dict(csrf=other.csrf_token), dict(csrf="x" * 43)):
        with pytest.raises(wc.RequestForgeryRefused):
            env.auth.authenticate(req(issued.token, **(ok | bad)))
    with pytest.raises(wc.AmbiguousRequest):
        env.auth.authenticate(req(issued.token, **ok, extra=((auth.CSRF_HEADER.encode(), b"x"),)))
    assert env.auth.authenticate(req(issued.token, method="GET")).user_id  # safe methods need neither


def test_workspace_resolution_requires_the_intended_workspace_to_equal_the_selection(env):
    issued = _member_session(env, role="member", workspaces=("wsA", "wsB"))
    assert issued.selected_workspace_id is None  # two memberships: nothing chosen yet
    with pytest.raises(wc.WorkspaceSelectionConflict):
        env.auth.resolve(req(issued.token, workspace="wsA"))
    p = env.auth.authenticate(req(issued.token))
    env.auth.select_workspace(p, "wsA")
    ref = env.auth.resolve(req(issued.token, workspace="wsA"))
    assert ref.workspace_id == "wsA" and ref.principal.role == "member"
    assert ref.principal.capabilities == {wc.READ, wc.OPERATE}
    for header in (None, "wsB", "wsZ", "WSA", "../wsA", "ws_aaaaaaaaaaaaaaaa"):
        with pytest.raises(wc.WorkspaceSelectionConflict):
            env.auth.resolve(req(issued.token, workspace=header))
    with pytest.raises(wc.AmbiguousRequest):
        env.auth.resolve(req(issued.token, workspace="wsA", extra=((b"x-udyog-workspace", b"wsA"),)))


def test_membership_and_workspace_state_are_rechecked_on_every_request(env):
    issued = _member_session(env)
    assert env.auth.resolve(req(issued.token, workspace="wsA")).principal.role == "owner"
    env.adm.remove_membership("asha", "wsA")
    with pytest.raises(wc.WorkspaceAccessRefused) as e:
        env.auth.resolve(req(issued.token, workspace="wsA"))
    assert type(e.value) is wc.WorkspaceAccessRefused
    env.adm.add_membership("asha", "wsA", "member")
    assert env.auth.resolve(req(issued.token, workspace="wsA")).principal.role == "member"  # role re-read
    from sqlalchemy import update
    with env.admin.connect() as c, c.begin():
        c.execute(update(cp.workspaces).where(cp.workspaces.c.workspace_id == "wsA").values(state="suspended"))
    with pytest.raises(wc.WorkspaceAccessRefused):
        env.auth.resolve(req(issued.token, workspace="wsA"))


def test_selecting_a_workspace_the_account_is_not_a_member_of_is_refused(env):
    issued = _member_session(env)
    p = env.auth.authenticate(req(issued.token))
    for target in ("wsB", "wsZ", "../wsA", None, 5, WS_A.name):
        with pytest.raises(wc.WorkspaceAccessRefused):
            env.auth.select_workspace(p, target)
    assert env.auth.authenticate(req(issued.token)).selected_workspace_id == "wsA"


def test_concurrent_logout_and_requests_never_resurrect_a_session(env):
    issued = _member_session(env)
    p = env.auth.authenticate(req(issued.token))
    start, errors = threading.Barrier(9), []

    def hit():
        start.wait()
        for _ in range(5):
            env.clock.advance(minutes=6)  # activity updates are due on every call
            try:
                env.auth.authenticate(req(issued.token))
            except wc.AuthenticationRequired:
                pass
            except Exception as e:  # noqa: BLE001
                errors.append(e)

    def out():
        start.wait()
        env.auth.logout(p)
    threads = [threading.Thread(target=hit) for _ in range(8)] + [threading.Thread(target=out)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert errors == []
    with pytest.raises(wc.AuthenticationRequired):
        env.auth.authenticate(req(issued.token))


# ================================================================ HostedRuntime enforces the principal (5.4d)
class _Refs:
    def __init__(self, ref):
        self.ref = ref

    def resolve(self, request):
        return self.ref


def _runtime_with(ref):
    from api.tests.test_workspace_context import DictDirectory, MemoryStores, record
    directory = DictDirectory({"wsA": record("wsA", WS_A, ""), "wsB": record("wsB", WS_B, "")})
    return wc.HostedRuntime(membership=_Refs(ref), directory=directory,
                            stores=MemoryStores({"wsA": "store-a", "wsB": "store-b"}))


def test_open_scope_refuses_refs_without_a_matching_capable_principal():
    owner_a = wc.Principal(user_id="usr_a", username="asha", workspace_id="wsA", role=wc.OWNER)
    member_a = wc.Principal(user_id="usr_a", username="asha", workspace_id="wsA", role=wc.MEMBER)
    account = wc.Principal(user_id="usr_a", username="asha")
    read, decide = wc.HostedRequest("GET", "/x", ()), wc.HostedRequest("GET", "/x", (), wc.DECIDE)
    for ref, request in ((wc.WorkspaceRef("wsA"), read),                          # no principal (5.3-style ref)
                         (wc.WorkspaceRef("wsB", principal=owner_a), read),       # principal of another workspace
                         (wc.WorkspaceRef("wsA", principal=account), read),       # an account, not a member
                         (wc.WorkspaceRef("wsA", principal=member_a), decide)):   # member lacks DECIDE
        with pytest.raises(wc.WorkspaceAccessRefused):
            _runtime_with(ref).open_scope(request)
    scope = _runtime_with(wc.WorkspaceRef("wsA", principal=owner_a)).open_scope(decide)
    assert scope.store == "store-a" and scope.principal is owner_a
    assert _runtime_with(wc.WorkspaceRef("wsA", principal=member_a)).open_scope(read).principal is member_a


def test_principals_cannot_be_built_inconsistently():
    for kw in (dict(workspace_id="wsA"), dict(workspace_id="wsA", role="admin"), dict(role=wc.OWNER),
               dict(workspace_id="../x", role=wc.OWNER), dict(user_id="")):
        with pytest.raises(TypeError):
            wc.Principal(**({"user_id": "usr_a", "username": "asha"} | kw))
    with pytest.raises(wc.WorkspaceAccessRefused):
        wc.WorkspaceRef("wsA", principal="usr_a")
    assert wc.Principal(user_id="usr_a", username="asha").capabilities == frozenset()


def test_open_principal_needs_an_authenticator_and_never_fabricates_a_workspace():
    rt = _runtime_with(None)
    with pytest.raises(wc.AuthenticationRequired):
        rt.open_principal(wc.HostedRequest("GET", "/auth/session", ()))

    class WorkspaceSmuggler:
        def authenticate(self, request):
            return wc.Principal(user_id="usr_a", username="asha", workspace_id="wsA", role=wc.OWNER)
    from api.tests.test_workspace_context import DictDirectory, MemoryStores
    rt2 = wc.HostedRuntime(membership=_Refs(None), directory=DictDirectory({}), stores=MemoryStores({}),
                           authenticator=WorkspaceSmuggler())
    with pytest.raises(wc.AuthenticationRequired):
        rt2.open_principal(wc.HostedRequest("GET", "/auth/session", ()))
    assert rt.in_flight() == 0 and rt2.in_flight() == 0


def test_operations_are_counted_and_refused_once_closing_began():
    rt = _runtime_with(None)
    with rt.operation():
        assert rt.in_flight() == 1
        assert rt.close(timeout=0.05) is False  # deferred while the operation runs: never closed under it
    assert rt.in_flight() == 0 and rt.close(timeout=0.05) is True
    with pytest.raises(wc.HostedModeUnavailable):
        with rt.operation():
            pass


def test_concurrent_logins_each_get_their_own_session(env):
    """As many simultaneous logins as the username budget allows (user_limit=5) all succeed, and each releases only
    its OWN reservation, so the budget is whole again afterwards. (5.4f: in-flight attempts count, so MORE simultaneous
    attempts than the limit block the username, and a block during verification refuses even a correct password;
    that conservative rule is covered by the reservation tests and the PostgreSQL acceptance suite.)"""
    make_user(env)
    start, tokens = threading.Barrier(5), []

    def login():
        start.wait()
        tokens.append(env.auth.login("asha", GOOD_PW).token)
    threads = [threading.Thread(target=login) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert len(set(tokens)) == 5
    assert all(env.auth.authenticate(req(t)).username == "asha" for t in tokens)
    for _ in range(5):  # nothing left reserved: five more (sequential) logins still fit the budget
        tokens.append(env.auth.login("asha", GOOD_PW).token)
    assert len(set(tokens)) == 10


def test_activation_stays_closed_and_the_requirements_keep_every_deployment_prerequisite():
    """5.4 closure: local acceptance is recorded, and nothing it does not prove is marked done."""
    assert wc.HOSTED_ACTIVATION_ENABLED is False
    reqs = " ".join(wc.HOSTED_ACTIVATION_REQUIREMENTS)
    for needle in ("accepted LOCALLY", "ONE application instance", "NTP", "TEMP", "NIST", "production pooler",
                   "Argon2id parameters benchmarked", "public origin", "forwarded-address", "5.11", "5.12"):
        assert needle in reqs, needle

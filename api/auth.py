"""Account authentication: passwords, sessions, CSRF, the hosted authenticator (Batch 5.4c/5.4d). OWNER: Tarang.

Identity comes ONLY from a server-side session: an opaque random token (256 bits, secrets module) held by the browser
in the cookie __Host-udyog_session (Secure, HttpOnly, SameSite=Lax, Path=/, no Domain); the server stores only its
SHA-256 digest (api.control_plane.sessions). Access comes ONLY from the membership row; the schema only from the
trusted directory. Headers, bodies, URL parameters and frontend state are claims, never proof:
  * the intended-workspace header (X-Udyog-Workspace) must EQUAL the session's server-side selection (else 409) and
    is then checked against the membership row; it never selects anything by itself;
  * a client never names a schema.

Per request (SessionAuth.resolve / .authenticate): exactly one well-formed session cookie -> for unsafe methods an
exact trusted Origin and the session-bound CSRF token (constant-time) -> ONE control-plane transaction reading the
session, the account and the membership (no authorization is cached across requests) -> valid only if unrevoked,
before both deadlines, account active, credential version unchanged. Idle expiry slides at most every
ACTIVITY_INTERVAL and never past the absolute deadline, never reviving a revoked or expired session.

CSRF: token = HMAC-SHA256(key = the raw session token, "udyog-csrf-v1"), base64url. Returned by GET /auth/session,
required in X-CSRF-Token on every authenticated unsafe request, compared in constant time. It is bound to the
session (changes with it), reveals nothing about the session token (one-way), and needs no stored secret.

Passwords: NFC-normalised (the same normalisation when set and when verified), 10..128 code points, at most 512
UTF-8 bytes (= 128 x 4: no valid password is rejected by the byte limit), never truncated, no composition rules or
expiry; a local blocklist plus username-derived checks. Argon2id (argon2-cffi): m=19456 KiB, t=2, p=1 minimum; at
most HASH_CONCURRENCY computations per process with a bounded queue and acquisition deadline (AuthBusy otherwise);
stored PHC parameters are bounded BEFORE verification (a corrupted or hostile hash cannot demand unbounded memory or
time). Hashing never runs on the event loop (callers run in a worker thread) and never inside a DB transaction.

Login (SessionAuth.login): shape checks -> ATOMIC reservation of one attempt in the address bucket, then the
username bucket (before any hashing; concurrent requests cannot exceed a limit) -> read the account (transaction
ends) -> verify OUTSIDE any transaction (unknown / inactive accounts verify a dummy hash: same work, same answer)
-> optional rehash computed outside -> ONE transaction that re-locks the account and re-checks status, credential
version and the username block, compare-and-sets the rehash, revokes only this browser's previous session, inserts
the new session and clears the username bucket. Every failure is the same AuthFailed("Invalid username or
password.") whatever the cause (unknown, wrong password, suspended, disabled, raced reset).

Trusted client address: the ASGI client address only. Deployments behind a reverse proxy must configure the ASGI
server's own trusted-proxy handling (uvicorn --proxy-headers --forwarded-allow-ips=<proxy>); this module never reads
X-Forwarded-For or similar headers itself.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import logging
import os
import re
import secrets
import threading
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional
from urllib.parse import urlsplit

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from api.control_plane import (ControlPlane, LoginUser, MembershipView, ThrottlePolicy, retry_after_seconds,
                               utc_now)
from api.workspace_context import (AmbiguousRequest, AuthenticationRequired, HostedRequest, Principal,
                                   RequestForgeryRefused, WorkspaceAccessRefused, WorkspaceRef,
                                   WorkspaceSelectionConflict, is_valid_workspace_id)

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- constants
SESSION_COOKIE = "__Host-udyog_session"
WORKSPACE_HEADER = "x-udyog-workspace"
CSRF_HEADER = "x-csrf-token"
IDLE_TIMEOUT = timedelta(hours=8)
ABSOLUTE_TIMEOUT = timedelta(days=7)
ACTIVITY_INTERVAL = timedelta(minutes=5)
MAX_SESSIONS_PER_USER = 10
TOKEN_BYTES = 32  # 256 bits
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")  # token_urlsafe(32): 43 base64url characters, no padding
_CSRF_RE = re.compile(r"[A-Za-z0-9_-]{43}")
_CSRF_CONTEXT = b"udyog-csrf-v1"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

USERNAME_RE = re.compile(r"[a-z0-9._-]{3,32}")
PASSWORD_MIN, PASSWORD_MAX = 8, 128  # Unicode code points after NFC (NIST SP 800-63B's single-factor floor)
PASSWORD_MAX_BYTES = PASSWORD_MAX * 4  # UTF-8 never needs more than 4 bytes per code point
RAW_PASSWORD_MAX_BYTES = 4 * PASSWORD_MAX_BYTES  # bound before normalisation work (NFC can shrink, rarely grow)

# Argon2id: the minimum the policy allows (OWASP baseline) and the bounds a STORED hash must satisfy before it is
# verified (a corrupted or hostile row must not demand unbounded memory, time or threads).
ARGON2_MEMORY_KIB, ARGON2_TIME, ARGON2_PARALLELISM = 19_456, 2, 1
ARGON2_HASH_LEN, ARGON2_SALT_LEN = 32, 16
STORED_MEMORY_RANGE = (19_456, 131_072)  # KiB
STORED_TIME_RANGE = (2, 10)
STORED_PARALLELISM_RANGE = (1, 4)
_PHC_RE = re.compile(r"\$argon2id\$v=19\$m=(\d{1,7}),t=(\d{1,3}),p=(\d{1,2})"
                     r"\$([A-Za-z0-9+/]{16,64})\$([A-Za-z0-9+/]{32,128})")
MAX_STORED_HASH = 512

HASH_CONCURRENCY = 2
HASH_QUEUE = 8
HASH_ACQUIRE_TIMEOUT_S = 5.0

GENERIC_LOGIN_FAILURE = "Invalid username or password."
THROTTLED = "Too many sign-in attempts. Try again later."
BUSY = "Sign-in is busy. Try again shortly."


# ---------------------------------------------------------------- errors
class AuthFailed(Exception):
    """Every authentication failure (unknown account, wrong password, inactive account, raced reset). One message."""

    def __init__(self):
        super().__init__(GENERIC_LOGIN_FAILURE)


class AuthThrottled(Exception):
    """A bucket is blocked. `retry_after` (seconds) is the time until it opens again, when known: the API returns it
    as Retry-After so a person (and a client) can tell a temporary cooldown from a permanent refusal."""

    def __init__(self, retry_after: Optional[int] = None):
        super().__init__(THROTTLED)
        self.retry_after = retry_after if isinstance(retry_after, int) and retry_after > 0 else None


class AuthBusy(Exception):
    def __init__(self):
        super().__init__(BUSY)


class PolicyViolation(ValueError):
    """A username or new password does not meet the policy (operator-facing; never echoes the value)."""


# ---------------------------------------------------------------- usernames and passwords
def canonical_username(raw: object) -> str:
    """ASCII only, lowercased, [a-z0-9._-]{3,32}. Anything else is refused (never stripped or transliterated)."""
    if not isinstance(raw, str) or not raw.isascii():
        raise PolicyViolation("usernames are 3-32 ASCII characters: letters, digits, '.', '_' or '-'")
    canonical = raw.lower()
    if not USERNAME_RE.fullmatch(canonical):
        raise PolicyViolation("usernames are 3-32 ASCII characters: letters, digits, '.', '_' or '-'")
    return canonical


def normalize_password(raw: object) -> str:
    """NFC; the SAME function when a password is set and when it is verified. Bounded before and after; never
    truncated (an over-long password is refused, not shortened)."""
    if not isinstance(raw, str):
        raise PolicyViolation("a password must be text")
    if len(raw) > 4 * PASSWORD_MAX or len(raw.encode("utf-8", "surrogatepass")) > RAW_PASSWORD_MAX_BYTES:
        raise PolicyViolation("passwords are at most 128 characters")
    try:
        normalized = unicodedata.normalize("NFC", raw)
        encoded = normalized.encode("utf-8")
    except UnicodeError:
        raise PolicyViolation("a password must be valid text") from None
    if len(normalized) > PASSWORD_MAX or len(encoded) > PASSWORD_MAX_BYTES:
        raise PolicyViolation("passwords are at most 128 characters")
    return normalized


BLOCKLIST_PATH = Path(__file__).with_name("password_blocklist.txt")


@lru_cache(maxsize=1)
def password_blocklist() -> frozenset:
    """The bundled list of common / expected / breached password candidates (casefolded, NFC)."""
    words = set()
    for line in BLOCKLIST_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            words.add(unicodedata.normalize("NFC", line).casefold())
    return frozenset(words)


_SEQUENCES = ("0123456789", "1234567890", "9876543210", "abcdefghijklmnopqrstuvwxyz", "qwertyuiop", "asdfghjkl",
              "zxcvbnm", "1qaz2wsx3edc", "qazwsxedc")
_SERVICE_WORDS = ("udyogsaathi", "udyog", "saathi", "password", "passw0rd")


def _skeleton(value: str) -> str:
    """Casefolded, NFKC, letters and digits only: what a 'derived' password is compared on."""
    return "".join(ch for ch in unicodedata.normalize("NFKC", value).casefold() if ch.isalnum())


def check_new_password(raw: object, username: str) -> str:
    """Validate a NEW password (operator creation / reset) and return the normalised form to hash. Length by code
    points; any characters (spaces, emoji, any script) and pasting are fine; no composition rules."""
    pw = normalize_password(raw)
    if len(pw) < PASSWORD_MIN:
        raise PolicyViolation(f"passwords are at least {PASSWORD_MIN} characters")
    folded = pw.casefold()
    skel = _skeleton(pw)
    if folded in password_blocklist() or skel in password_blocklist():
        raise PolicyViolation("that password is too common or has appeared in breaches; choose another")
    if len(set(pw)) < 4:
        raise PolicyViolation("that password repeats too few characters; choose another")
    if any(skel and skel in seq * 2 for seq in _SEQUENCES):
        raise PolicyViolation("that password is a simple keyboard or number sequence; choose another")
    user_skel = _skeleton(username)
    if user_skel and skel:
        derived = skel in user_skel or skel == user_skel[::-1]
        if len(user_skel) >= 4:  # substring checks only for usernames long enough not to occur by chance
            derived = derived or user_skel in skel or user_skel[::-1] in skel
        if derived:
            raise PolicyViolation("a password must not be derived from the username")
    stripped = skel
    for word in _SERVICE_WORDS:
        stripped = stripped.replace(word, "")
    if len(stripped.strip("0123456789")) < 4 and stripped != skel:
        raise PolicyViolation("that password is too easy to guess for this service; choose another")
    return pw


# ---------------------------------------------------------------- hashing
def _stored_parameters_ok(stored: object) -> bool:
    if not isinstance(stored, str) or len(stored) > MAX_STORED_HASH:
        return False
    m = _PHC_RE.fullmatch(stored)
    if m is None:
        return False
    mem, t, p = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return (STORED_MEMORY_RANGE[0] <= mem <= STORED_MEMORY_RANGE[1] and STORED_TIME_RANGE[0] <= t <= STORED_TIME_RANGE[1]
            and STORED_PARALLELISM_RANGE[0] <= p <= STORED_PARALLELISM_RANGE[1])


class HashLimiter:
    """At most `concurrency` hash computations at once per process, at most `queue` callers waiting, each for at most
    `timeout` seconds. Over capacity or past the deadline -> AuthBusy (never an unbounded pile-up of threads or
    memory: concurrency x 19 MiB at peak)."""

    def __init__(self, concurrency: int = HASH_CONCURRENCY, queue: int = HASH_QUEUE,
                 timeout: float = HASH_ACQUIRE_TIMEOUT_S):
        if concurrency < 1 or queue < 0 or timeout < 0:
            raise ValueError("invalid hash limiter bounds")
        self._concurrency, self._queue, self._timeout = concurrency, queue, timeout
        self._cond = threading.Condition()
        self._active = self._waiting = 0

    @property
    def active(self) -> int:
        with self._cond:
            return self._active

    @contextmanager
    def slot(self) -> Iterator[None]:
        with self._cond:
            if self._active >= self._concurrency:
                if self._waiting >= self._queue:
                    raise AuthBusy()
                self._waiting += 1
                try:
                    deadline = time.monotonic() + self._timeout
                    while self._active >= self._concurrency:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise AuthBusy()
                        self._cond.wait(remaining)
                finally:
                    self._waiting -= 1
            self._active += 1
        try:
            yield
        finally:
            with self._cond:
                self._active -= 1
                self._cond.notify()


class CredentialHasher:
    """Argon2id with at least the policy parameters (stronger is allowed, weaker is refused at construction)."""

    def __init__(self, *, memory_cost: int = ARGON2_MEMORY_KIB, time_cost: int = ARGON2_TIME,
                 parallelism: int = ARGON2_PARALLELISM, limiter: Optional[HashLimiter] = None):
        if (memory_cost < ARGON2_MEMORY_KIB or time_cost < ARGON2_TIME or parallelism != ARGON2_PARALLELISM
                or memory_cost > STORED_MEMORY_RANGE[1] or time_cost > STORED_TIME_RANGE[1]):
            raise ValueError("Argon2id parameters outside the policy")
        self._ph = PasswordHasher(time_cost=time_cost, memory_cost=memory_cost, parallelism=parallelism,
                                  hash_len=ARGON2_HASH_LEN, salt_len=ARGON2_SALT_LEN, type=Type.ID)
        self._limiter = limiter or HashLimiter()
        self._dummy: Optional[str] = None
        self._dummy_lock = threading.Lock()

    @property
    def limiter(self) -> HashLimiter:
        return self._limiter

    def hash(self, normalized_password: str) -> str:
        with self._limiter.slot():
            return self._ph.hash(normalized_password)

    def _dummy_hash(self) -> str:
        with self._dummy_lock:
            if self._dummy is None:
                self._dummy = self._ph.hash(secrets.token_urlsafe(24))
            return self._dummy

    def warm(self) -> None:
        """Compute the dummy hash now, so the FIRST unknown-account login costs the same as every other one."""
        self._dummy_hash()

    def verify(self, stored: Optional[str], normalized_password: str) -> tuple[bool, bool]:
        """(matches, needs_rehash). `stored` None (unknown or inactive account) verifies against a dummy hash: the
        same work, always False. A stored hash outside the parameter bounds is refused WITHOUT being computed."""
        if stored is not None and not _stored_parameters_ok(stored):
            log.error("a stored credential was refused: its hash parameters are outside the allowed bounds")
            stored = None
        target = stored if stored is not None else self._dummy_hash()
        with self._limiter.slot():
            try:
                self._ph.verify(target, normalized_password)
                matched = stored is not None
            except (VerifyMismatchError, VerificationError, InvalidHashError):
                matched = False
        return matched, bool(matched and self._weaker_than_policy(stored))

    def _weaker_than_policy(self, stored: str) -> bool:
        """Rehash only to UPGRADE (stored memory or time cost below this hasher's); never downgrade a stronger hash."""
        m = _PHC_RE.fullmatch(stored)
        return m is not None and (int(m.group(1)) < self._ph.memory_cost or int(m.group(2)) < self._ph.time_cost)


# ---------------------------------------------------------------- tokens
def new_session_token() -> str:
    return secrets.token_urlsafe(TOKEN_BYTES)


def session_key(token: str) -> str:
    """The ONLY form of a session token the server stores or logs-adjacently handles."""
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def csrf_token_for(token: str) -> str:
    mac = hmac.new(token.encode("ascii"), _CSRF_CONTEXT, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).rstrip(b"=").decode("ascii")


def csrf_matches(token: str, presented: object) -> bool:
    if not isinstance(presented, str) or not _CSRF_RE.fullmatch(presented):
        return False
    return hmac.compare_digest(csrf_token_for(token).encode("ascii"), presented.encode("ascii"))


def _bucket(kind: str, value: str) -> str:
    return hashlib.sha256(f"udyog-throttle-v1\x00{kind}\x00{value}".encode("utf-8")).hexdigest()


def address_bucket_value(client: Optional[str]) -> str:
    """IPv4: the address; IPv6: its /64 (one host controls a whole /64). Unknown -> one shared bucket."""
    if not client:
        return "unknown"
    try:
        ip = ipaddress.ip_address(client)
    except ValueError:
        return "unknown"
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.IPv6Network((int(ip) >> 64 << 64, 64)))
    return str(ip)


# ---------------------------------------------------------------- header parsing (duplicates are refused)
def _header_values(headers: Iterable, name: str) -> list[str]:
    target = name.encode("latin-1")
    return [v.decode("latin-1") for k, v in headers if k.lower() == target]


def single_header(headers: Iterable, name: str) -> Optional[str]:
    """None if absent; the value if exactly once; AmbiguousRequest if repeated."""
    values = _header_values(headers, name)
    if len(values) > 1:
        raise AmbiguousRequest("ambiguous request")
    return values[0] if values else None


def session_token_from(headers: Iterable) -> Optional[str]:
    """The session cookie across ALL Cookie headers (HTTP/2 may split them). None if absent; AmbiguousRequest if the
    session cookie appears more than once; AuthenticationRequired if malformed."""
    found = []
    for value in _header_values(headers, "cookie"):
        for part in value.split(";"):
            name, sep, val = part.strip().partition("=")
            if sep and name == SESSION_COOKIE:
                found.append(val.strip())
    if len(found) > 1:
        raise AmbiguousRequest("ambiguous request")
    if not found:
        return None
    if not _TOKEN_RE.fullmatch(found[0]):
        raise AuthenticationRequired("authentication required")
    return found[0]


# ---------------------------------------------------------------- browser origin policy
class OriginPolicy:
    """The exact public origin(s) of the same-origin deployment (UDYOG_PUBLIC_ORIGINS, comma-separated). https only
    (http only for an explicit loopback origin, for local acceptance runs); scheme://host[:port] with no path, query,
    user info or wildcard. Unsafe hosted requests must carry exactly one Origin equal to one of them; missing,
    malformed, "null" or any other origin is refused. Empty policy = every unsafe request refused (fail closed)."""

    ENV = "UDYOG_PUBLIC_ORIGINS"

    def __init__(self, origins: Iterable[str] = ()):
        self.origins = frozenset(self._validated(o) for o in origins)

    @classmethod
    def from_env(cls, env=os.environ) -> "OriginPolicy":
        raw = env.get(cls.ENV, "")
        return cls([o for o in (p.strip() for p in raw.split(",")) if o])

    @staticmethod
    def _validated(origin: str) -> str:
        bad = ValueError(f"{OriginPolicy.ENV} must list exact origins like https://app.example.com")
        if not isinstance(origin, str) or origin != origin.strip() or "*" in origin:
            raise bad
        try:
            u = urlsplit(origin)
            port = u.port
        except ValueError:
            raise bad from None
        if u.path or u.query or u.fragment or u.username or u.password or not u.hostname:
            raise bad
        loopback = u.hostname in ("127.0.0.1", "localhost", "::1")
        if u.scheme != "https" and not (u.scheme == "http" and loopback):
            raise bad
        if origin != origin.lower():
            raise bad
        if port is not None and port == {"https": 443, "http": 80}[u.scheme]:
            raise bad  # browsers omit a default port from Origin: a configured one would never match
        return origin

    def check(self, headers: Iterable) -> None:
        origin = single_header(headers, "origin")
        if origin is None or origin not in self.origins:
            raise RequestForgeryRefused("request refused")


# ---------------------------------------------------------------- the authenticator
@dataclass(frozen=True)
class IssuedSession:
    token: str = ""
    user_id: str = ""
    username: str = ""
    selected_workspace_id: Optional[str] = None

    def __repr__(self) -> str:  # never the token
        return f"IssuedSession(user={self.user_id!r})"

    @property
    def csrf_token(self) -> str:
        return csrf_token_for(self.token)


class SessionAuth:
    """The production MembershipResolver + PrincipalResolver for hosted mode, and the login / logout / session /
    workspace-selection operations behind api.auth_routes. Stateless between requests (no authorization cache)."""

    def __init__(self, control: ControlPlane, *, origins: OriginPolicy, hasher: Optional[CredentialHasher] = None,
                 clock: Callable[[], datetime] = utc_now, throttle: ThrottlePolicy = ThrottlePolicy(),
                 max_sessions: int = MAX_SESSIONS_PER_USER):
        if not isinstance(control, ControlPlane):
            raise TypeError("SessionAuth needs a ControlPlane")
        if not isinstance(origins, OriginPolicy):
            raise TypeError("SessionAuth needs an OriginPolicy")
        self.control, self.origins = control, origins
        self.hasher = hasher or CredentialHasher()
        self.hasher.warm()
        self._clock, self._throttle, self._max_sessions = clock, throttle, max_sessions
        self._touched: dict = {}  # workspace id -> monotonic time of the last activity write (5.5)
        self._touch_lock = threading.Lock()

    # -- login / logout
    def login(self, username: object, password: object, *, client: Optional[str] = None,
              replace_token: Optional[str] = None) -> IssuedSession:
        """Blocking (DB + Argon2id): call from a worker thread. Raises AuthFailed / AuthThrottled / AuthBusy."""
        try:
            name = canonical_username(username)
            pw = normalize_password(password)
        except PolicyViolation:
            raise AuthFailed() from None
        if not pw:
            raise AuthFailed()
        user_bucket = _bucket("user", name)
        reservation = self.control.reserve_attempt([("addr", _bucket("addr", address_bucket_value(client))),
                                                    ("user", user_bucket)], self._clock, self._throttle)
        if not reservation:
            raise AuthThrottled(retry_after_seconds(reservation.retry_at, self._clock()))
        user = self.control.user_for_login(name)  # its transaction has ended: nothing is held while hashing
        stored = user.password_hash if user is not None and user.status == "active" else None
        try:
            matched, needs_rehash = self.hasher.verify(stored, pw)
        except AuthBusy:
            # The password was never checked, so this is not a guess: give the attempt back instead of letting a
            # busy moment (503) count toward a lockout.
            self.control.release_attempt(reservation, self._clock)
            raise
        if not matched or user is None:
            raise AuthFailed()
        rehash = self.hasher.hash(pw) if needs_rehash else None
        token = new_session_token()
        replace_key = session_key(replace_token) if replace_token else None
        issued = self.control.issue_session(
            user=user, session_key=session_key(token), now=self._clock, idle=IDLE_TIMEOUT,
            absolute=ABSOLUTE_TIMEOUT, user_bucket=user_bucket, replace_key=replace_key, rehash=rehash,
            max_sessions=self._max_sessions, reservation=reservation)
        if issued is None:
            raise AuthFailed()  # raced reset / suspension / block: the same answer as a wrong password
        return IssuedSession(token, user.user_id, user.username, issued.selected_workspace_id)

    def logout(self, principal: Principal) -> None:
        if principal.session_key:
            self.control.revoke_session(principal.session_key, self._clock, "logout")

    def select_workspace(self, principal: Principal, workspace_id: object) -> None:
        if not is_valid_workspace_id(workspace_id) or not principal.session_key:
            raise WorkspaceAccessRefused("workspace access refused")
        if not self.control.select_workspace(principal.session_key, principal.user_id, workspace_id, self._clock):
            raise WorkspaceAccessRefused("workspace access refused")

    def memberships(self, principal: Principal) -> list[MembershipView]:
        return self.control.memberships_for(principal.user_id)

    # -- per-request authentication
    def _session(self, request: HostedRequest):
        headers = request.headers
        token = session_token_from(headers)
        if token is None:
            raise AuthenticationRequired("authentication required")
        if request.method.upper() not in SAFE_METHODS:
            self.origins.check(headers)
            if not csrf_matches(token, single_header(headers, CSRF_HEADER)):
                raise RequestForgeryRefused("request refused")
        state = self.control.session_state(session_key(token), self._clock, activity_interval=ACTIVITY_INTERVAL,
                                           idle=IDLE_TIMEOUT)
        if state is None or not state.valid():  # decided at a time read after the session row was read
            raise AuthenticationRequired("authentication required")
        return token, state

    def authenticate(self, request: HostedRequest) -> Principal:
        """Authenticated-only routes: the account, no workspace."""
        token, state = self._session(request)
        return Principal(user_id=state.user_id, username=state.username,
                         selected_workspace_id=state.selected_workspace_id, session_key=state.session_key,
                         csrf_token=csrf_token_for(token))

    def resolve(self, request: HostedRequest) -> WorkspaceRef:
        """Workspace routes: the declared intended workspace must be present, well-formed, EQUAL to the session's
        server-side selection, and the account must be a member of it (role from the membership row) in an active
        workspace. The directory and store are resolved afterwards by HostedRuntime from that id only."""
        intended = single_header(request.headers, WORKSPACE_HEADER)
        token, state = self._session(request)
        if intended is None or not is_valid_workspace_id(intended):
            raise WorkspaceSelectionConflict("workspace selection conflict")
        if state.selected_workspace_id is None or state.selected_workspace_id != intended:
            raise WorkspaceSelectionConflict("workspace selection conflict")
        if state.role is None or state.workspace_state != "active":
            raise WorkspaceAccessRefused("workspace access refused")
        principal = Principal(user_id=state.user_id, username=state.username, workspace_id=intended,
                              role=state.role, selected_workspace_id=state.selected_workspace_id,
                              session_key=state.session_key, csrf_token=csrf_token_for(token))
        self._note_activity(intended)
        return WorkspaceRef(intended, principal=principal)

    def _note_activity(self, workspace_id: str) -> None:
        """5.5 retention foundation: record workspace use at most once per ACTIVITY_TOUCH_INTERVAL per process (and
        the database statement itself never moves it more often). Best effort: a failure never refuses the request."""
        from api.control_plane import ACTIVITY_TOUCH_INTERVAL
        now = time.monotonic()
        with self._touch_lock:
            last = self._touched.get(workspace_id)
            if last is not None and now - last < ACTIVITY_TOUCH_INTERVAL.total_seconds():
                return
            if len(self._touched) >= 10_000:
                self._touched.clear()  # bounded memory
            self._touched[workspace_id] = now
        try:
            self.control.touch_workspace(workspace_id, self._clock)
        except Exception as e:  # noqa: BLE001 - activity is advisory
            log.warning("workspace activity could not be recorded (%s)", type(e).__name__)


# ---------------------------------------------------------------- cookies
def session_cookie(token: str, max_age: int = int(ABSOLUTE_TIMEOUT.total_seconds())) -> str:
    if not _TOKEN_RE.fullmatch(token or ""):
        raise ValueError("refused: not a session token")
    return f"{SESSION_COOKIE}={token}; Max-Age={max_age}; Path=/; Secure; HttpOnly; SameSite=Lax"


def cleared_session_cookie() -> str:
    return f"{SESSION_COOKIE}=; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Lax"


def new_user_id() -> str:
    return "usr_" + secrets.token_hex(16)


# ---------------------------------------------------------------- hosted runtime assembly
def build_hosted_runtime(open_engines: Callable[[], object], *, origins: OriginPolicy,
                         hasher: Optional[CredentialHasher] = None, clock: Callable[[], datetime] = utc_now,
                         registration=None, execution=None, llm_factory=None):
    """open_engines() -> an api.control_plane.HostedEngines (the composite owner: runtime + admin + control). Then,
    before anything can serve: the control schema version is verified (read-only, no DDL), the control role's EXACT
    effective privileges and the workspace runtime role's exclusion from the control schema are verified, and an
    empty origin policy is refused. Builds SessionAuth (membership + principal resolver), the persistent directory and
    the production SqlStoreResolver into one HostedRuntime that owns the engines. Any failure closes the engines
    before the error propagates. Still behind HOSTED_ACTIVATION_ENABLED (hosted_lifespan / activate_hosted).

    5.5: the resolver is version-strict (directory version = this code's, schema stamp checked, cache keyed by the
    directory generation). registration: an api.workspace_lifecycle.RegistrationPolicy, or None (= disabled, the
    default). An enabled policy additionally requires verify_provisioning_boundary on the admin role.

    5.8: execution: an api.hosted_execution.ExecutionPolicy, or None (= hosted agent execution disabled, the default);
    llm_factory: the provider factory the workers call (required with a policy). Workers are NOT started here
    (HostedExecution.start, by the deployment); HostedRuntime.close() stops them before disposing anything."""
    from api.control_plane import (ControlPlaneDirectory, HostedEngines, verify_control_privileges,
                                   verify_control_schema)
    from api.workspace_context import HostedRuntime, SqlStoreResolver
    from api.workspace_lifecycle import RegistrationPolicy, build_registration
    if not isinstance(origins, OriginPolicy) or not origins.origins:
        raise ValueError(f"hosted mode needs the exact public origin(s) in {OriginPolicy.ENV}")
    if registration is not None and not isinstance(registration, RegistrationPolicy):
        raise TypeError("registration must be a RegistrationPolicy (or None)")
    from api.hosted_execution import ExecutionPolicy, build_execution
    if execution is not None and (not isinstance(execution, ExecutionPolicy) or not callable(llm_factory)):
        raise TypeError("execution must be an ExecutionPolicy with an llm_factory (or None)")
    engines = open_engines()
    try:
        if not isinstance(engines, HostedEngines):
            raise TypeError("build_hosted_runtime needs HostedEngines")
        verify_control_schema(engines.control)
        verify_control_privileges(engines.control, engines.runtime)
        control = ControlPlane(engines.control)
        auth = SessionAuth(control, origins=origins, hasher=hasher, clock=clock)
        onboarding = (build_registration(engines, policy=registration, hasher=auth.hasher, clock=clock)
                      if registration is not None else None)
        directory = ControlPlaneDirectory(control)
        stores = SqlStoreResolver(engines.runtime, require_version=True)
        jobs = (build_execution(engines, execution, directory=directory, stores=stores, llm_factory=llm_factory,
                                clock=clock) if execution is not None else None)
        return HostedRuntime(membership=auth, directory=directory, stores=stores, owner=engines,
                             authenticator=auth, onboarding=onboarding, execution=jobs)
    except BaseException:
        engines.close()
        raise

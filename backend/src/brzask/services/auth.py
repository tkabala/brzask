"""Logging in: password sessions, trusted proxies, CSRF tokens, signed links, throttling.

A session is a random token in an HttpOnly cookie; only its SHA-256 is stored,
so a copy of the database cannot be used to log in, and logging out deletes
it. Requests that change something also send a CSRF token: an HMAC of the
session token under AUTH_SESSION_SECRET, which a page on another site cannot
read or compute. Article links carry an HMAC of the article ID, so they work
from feed readers and mail without a session.

Behind a reverse proxy that authenticates (AUTH_MODE=header), the user name
comes from a header, believed only when the connection itself comes from one
of TRUSTED_PROXIES; anyone else could send the same header.
"""

import hashlib
import hmac
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from ipaddress import IPv4Network, IPv6Network, ip_address

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy.orm import Session

from brzask.db.models import LoginSession, User
from brzask.repositories import LoginSessionRepository

# How long a login lasts; logging in again starts a new one.
SESSION_LIFETIME = timedelta(days=30)
# A session's last use is written at most this often, not on every request.
TOUCH_INTERVAL = timedelta(hours=1)

# Throttling of failed logins. Chosen, not measured: with argon2 and these
# limits, guessing gets about 80 tries an hour from everywhere together.
FAILURE_WINDOW_SECONDS = 15 * 60
FAILURES_PER_CLIENT = 5
FAILURES_OVERALL = 20

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    """An argon2id hash for AUTH_PASSWORD_HASH."""
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _sign(secret: str, purpose: str, value: str) -> str:
    message = f"{purpose}:{value}".encode()
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def csrf_token(secret: str, session_token: str) -> str:
    """The CSRF token that goes with a session."""
    return _sign(secret, "csrf", session_token)


def same_token(expected: str, sent: str | None) -> bool:
    # Compared as bytes: compare_digest refuses strings with non-ASCII characters.
    return sent is not None and hmac.compare_digest(expected.encode(), sent.encode())


def link_signature(
    secret: str, article_id: int, t: int | None = None, *, profile_id: int | None = None
) -> str:
    """Signs `/open` links; 16 hex characters are 64 bits, plenty against guessing.

    A link to a moment of a video signs the second too, so the signature of one
    link opens neither another moment nor the plain link. The profile the open
    is recorded in is signed too; links signed without one record in the
    default profile.
    """
    value = str(article_id) if t is None else f"{article_id}:{t}"
    if profile_id is None:
        return _sign(secret, "open", value)[:16]
    # A purpose of its own: "5:7" must not also read as article 5 at second 7.
    return _sign(secret, "open-in-profile", f"{profile_id}:{value}")[:16]


def link_signature_matches(
    secret: str,
    article_id: int,
    sent: str | None,
    t: int | None = None,
    *,
    profile_id: int | None = None,
) -> bool:
    return same_token(link_signature(secret, article_id, t, profile_id=profile_id), sent)


def is_trusted(peer: str | None, proxies: Sequence[IPv4Network | IPv6Network]) -> bool:
    """Whether the address a connection comes from is one of the trusted proxies."""
    if peer is None:
        return False
    try:
        address = ip_address(peer)
    except ValueError:  # e.g. a Unix socket, or a test client's name
        return False
    # An IPv4 client reaching an IPv6 socket appears as ::ffff:a.b.c.d.
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return any(address in network for network in proxies)


def client_address(
    peer: str | None,
    forwarded_for: str | None,
    proxies: Sequence[IPv4Network | IPv6Network],
) -> str:
    """The client's address: the peer, or behind trusted proxies the last
    address in X-Forwarded-For that is not one of them.

    Read from the right, as only the proxies' own entries can be believed;
    a client can put anything at the start.
    """
    if not is_trusted(peer, proxies) or not forwarded_for:
        return peer or "unknown"
    hops = [hop.strip() for hop in forwarded_for.split(",") if hop.strip()]
    for hop in reversed(hops):
        if not is_trusted(hop, proxies):
            return hop
    return hops[0] if hops else peer or "unknown"


def header_csrf_token(secret: str, user: str) -> str:
    """The CSRF token of a user authenticated by the proxy, who has no session."""
    return _sign(secret, "csrf-user", user)


@dataclass(frozen=True, slots=True)
class NewLogin:
    token: str  # the cookie value; only its hash is stored
    expires_at: datetime


def log_in(session: Session, user: User, now: datetime) -> NewLogin:
    """Start a session for `user`; expired ones are cleared on the way."""
    logins = LoginSessionRepository(session)
    logins.delete_expired(now)
    token = secrets.token_urlsafe(32)
    login = logins.add(user.id, token_hash(token), now + SESSION_LIFETIME)
    return NewLogin(token, login.expires_at)


def current_login(session: Session, token: str, now: datetime) -> LoginSession | None:
    """The valid session for a cookie value, its last use updated now and then.

    None also when its user has been disabled since.
    """
    logins = LoginSessionRepository(session)
    login = logins.find_valid(token_hash(token), now)
    if login is None or login.user.disabled_at is not None:
        return None
    if login.last_used_at is None or now - login.last_used_at >= TOUCH_INTERVAL:
        logins.touch(login, now)
    return login


def log_out(session: Session, token: str) -> bool:
    """End a session. False when there was none."""
    return LoginSessionRepository(session).delete(token_hash(token))


@dataclass
class LoginThrottle:
    """Counts failed logins in a sliding window, per client, per user name and overall.

    Kept in memory: a restart forgets it, which only gives back a few tries.
    """

    clock: Callable[[], float] = time.monotonic
    _failures: dict[str, deque[float]] = field(default_factory=dict)
    _all: deque[float] = field(default_factory=deque)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def retry_after(self, *keys: str) -> int | None:
        """Seconds until all of `keys` (a client, a user name) may try again, or None."""
        with self._lock:
            now = self.clock()
            self._expire(now)
            waits = []
            for key in keys:
                mine = self._failures.get(key)
                if mine is not None and len(mine) >= FAILURES_PER_CLIENT:
                    waits.append(mine[-FAILURES_PER_CLIENT] + FAILURE_WINDOW_SECONDS - now)
            if len(self._all) >= FAILURES_OVERALL:
                waits.append(self._all[-FAILURES_OVERALL] + FAILURE_WINDOW_SECONDS - now)
            return max(1, int(max(waits)) + 1) if waits else None

    def failed(self, *keys: str) -> None:
        """One failed try, counted against each key and once overall."""
        with self._lock:
            now = self.clock()
            for key in keys:
                self._failures.setdefault(key, deque()).append(now)
            self._all.append(now)

    def succeeded(self, *keys: str) -> None:
        with self._lock:
            for key in keys:
                self._failures.pop(key, None)

    def _expire(self, now: float) -> None:
        cutoff = now - FAILURE_WINDOW_SECONDS
        while self._all and self._all[0] <= cutoff:
            self._all.popleft()
        for client in list(self._failures):
            failures = self._failures[client]
            while failures and failures[0] <= cutoff:
                failures.popleft()
            if not failures:
                del self._failures[client]

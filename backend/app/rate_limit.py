"""
rate_limit.py
=======================================================================
R5 - per-client rate limiting for the public (ngrok) deployment.

Who is "the client"?
--------------------
The backend binds to 127.0.0.1 only, so every request arrives from
127.0.0.1: either from the local ngrok agent (public traffic) or from a
process on this laptop (local development, tests).

* ngrok appends the real client address as the LAST value of
  X-Forwarded-For ("use the last value of each header", ngrok HTTP docs).
  Earlier values are whatever the client sent and are never trusted.
* X-Forwarded-For is read only when the TCP peer is exactly 127.0.0.1.
  A request from any other peer (including ::1) is keyed by that peer
  address and its forwarding headers are ignored.
* A 127.0.0.1 request with no forwarding headers is a direct local call
  (the laptop itself: local development, the regression suite). It is
  not limited. Public traffic cannot produce such a request, because
  ngrok always adds X-Forwarded-For.
* Limitation: the backend cannot tell the ngrok agent apart from another
  local process by its address. Local processes are already inside the
  trust boundary (they can read backend/.env), so this is accepted.

Limits are per client IP (IPv6 grouped by /64) and deliberately generous:
a class or conference audience may share one public NAT address. Failed
logins are additionally limited per email address, which protects an
account without blocking a shared network.

In-memory state, valid for the single uvicorn process the start-up
scripts launch. RATE_LIMIT_ENABLED=false switches the limiter off.
=======================================================================
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
import threading
import time
from dataclasses import dataclass

# The only peer whose forwarding headers are trusted: the backend and the
# local ngrok agent talk over IPv4 loopback (uvicorn binds 127.0.0.1 only).
TRUSTED_PROXY = "127.0.0.1"
MAX_TRACKED_KEYS = 20_000          # memory bound; oldest windows are dropped first


@dataclass(frozen=True)
class Rule:
    name: str
    methods: tuple[str, ...]
    prefix: str
    limit: int
    window: int                    # seconds
    exact: bool = False


# Most specific first; the first matching rule applies. Numbers are per
# client IP. They leave several times the head-room one person needs.
RULES: tuple[Rule, ...] = (
    Rule("login", ("POST",), "/auth/login", 30, 60, exact=True),
    Rule("register", ("POST",), "/auth/register", 30, 600, exact=True),
    Rule("assistant", ("POST",), "/api/agent", 30, 60),
    Rule("document", ("POST",), "/api/extract-document", 20, 60, exact=True),
    Rule("doctors", ("GET",), "/api/doctors", 20, 60),       # calls OpenStreetMap
    Rule("predict", ("POST",), "/api/predict", 60, 60, exact=True),
    Rule("simulate", ("POST",), "/api/simulate", 120, 60, exact=True),
    Rule("history", ("GET", "POST", "DELETE"), "/api/history", 180, 60),
    Rule("default", (), "", 600, 60),
)

LOGIN_FAILURES_PER_EMAIL = 10
LOGIN_FAILURE_WINDOW = 15 * 60
LOGIN_BODY_PARSE_LIMIT = 16 * 1024

TOO_MANY = "Too many requests. Please wait {seconds} seconds and try again."
TOO_MANY_LOGINS = (
    "Too many failed sign-in attempts for this account. "
    "Please wait {seconds} seconds and try again."
)


def enabled() -> bool:
    return os.getenv("RATE_LIMIT_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}


# ---------------------------------------------------------------------
# Client identification
# ---------------------------------------------------------------------


def _normalise_ip(value: str) -> str | None:
    value = value.strip()
    if value.startswith("[") and "]" in value:          # [v6]:port
        value = value[1:value.index("]")]
    elif value.count(":") == 1:                          # v4:port
        value = value.split(":", 1)[0]
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return None
    if ip.version == 6:
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


def client_key(scope) -> str | None:
    """
    Rate-limit key for the request, or None for a direct local request
    (peer 127.0.0.1 without forwarding headers), which is not limited.
    """

    peer = (scope.get("client") or ("", 0))[0] or ""
    if peer != TRUSTED_PROXY:
        return _normalise_ip(peer) or "peer:unknown"

    forwarded: list[str] = []
    via_proxy = False
    for name, value in scope.get("headers", []):
        if name == b"x-forwarded-for":
            via_proxy = True
            forwarded.extend(v for v in value.decode("latin-1").split(","))
        elif name in (b"x-forwarded-host", b"x-forwarded-proto", b"forwarded"):
            via_proxy = True

    if not via_proxy:
        return None

    # ngrok's value is the last one; everything before it is client-supplied.
    last = forwarded[-1] if forwarded else ""
    return _normalise_ip(last) or "proxy:unparseable"


# ---------------------------------------------------------------------
# Counters (fixed windows, thread-safe; sync endpoints run in threads)
# ---------------------------------------------------------------------


class _Counter:
    def __init__(self):
        self._lock = threading.Lock()
        self._windows: dict[tuple, tuple[float, int]] = {}

    def hit(self, key: tuple, limit: int, window: int, now: float | None = None) -> int:
        """Count one event. Returns 0 if allowed, else seconds until the window resets."""

        now = time.monotonic() if now is None else now
        with self._lock:
            start, count = self._windows.get(key, (now, 0))
            if now - start >= window:
                start, count = now, 0
            if count >= limit:
                return max(1, math.ceil(window - (now - start)))
            self._windows[key] = (start, count + 1)
            self._prune(now)
            return 0

    def blocked_for(self, key: tuple, limit: int, window: int, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        with self._lock:
            start, count = self._windows.get(key, (now, 0))
            if now - start >= window or count < limit:
                return 0
            return max(1, math.ceil(window - (now - start)))

    def reset(self) -> None:
        with self._lock:
            self._windows.clear()

    def _prune(self, now: float) -> None:
        if len(self._windows) <= MAX_TRACKED_KEYS:
            return
        longest = max(max(r.window for r in RULES), LOGIN_FAILURE_WINDOW)
        for k in [k for k, (s, _) in self._windows.items() if now - s >= longest]:
            del self._windows[k]
        while len(self._windows) > MAX_TRACKED_KEYS:
            del self._windows[next(iter(self._windows))]


_counter = _Counter()


def reset() -> None:
    _counter.reset()


def match_rule(method: str, path: str) -> Rule:
    for rule in RULES:
        if rule.methods and method not in rule.methods:
            continue
        if rule.exact and path.rstrip("/") != rule.prefix:
            continue
        if not rule.exact and not path.startswith(rule.prefix):
            continue
        return rule
    return RULES[-1]


# ---------------------------------------------------------------------
# ASGI middleware
# ---------------------------------------------------------------------


class RateLimitMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") == "OPTIONS" or not enabled():
            await self.app(scope, receive, send)
            return

        client = client_key(scope)
        if client is None:
            await self.app(scope, receive, send)
            return

        method, path = scope.get("method", "GET"), scope.get("path", "")
        rule = match_rule(method, path)
        wait = _counter.hit((rule.name, client), rule.limit, rule.window)
        if wait:
            await _too_many(send, wait, TOO_MANY.format(seconds=wait))
            return

        if rule.name != "login":
            await self.app(scope, receive, send)
            return

        # Failed logins per email: read the small JSON body, replay it to the app.
        body, more = b"", True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                break
            body += message.get("body", b"")
            more = message.get("more_body", False)

        email = _login_email(body)
        if email:
            key = ("login-fail", email)
            wait = _counter.blocked_for(key, LOGIN_FAILURES_PER_EMAIL, LOGIN_FAILURE_WINDOW)
            if wait:
                await _too_many(send, wait, TOO_MANY_LOGINS.format(seconds=wait))
                return

        replayed = False

        async def replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        async def watch(message):
            if message["type"] == "http.response.start" and message.get("status") == 401 and email:
                _counter.hit(("login-fail", email), 10**9, LOGIN_FAILURE_WINDOW)
            await send(message)

        await self.app(scope, replay, watch)


def _login_email(body: bytes) -> str | None:
    if not body or len(body) > LOGIN_BODY_PARSE_LIMIT:
        return None
    try:
        email = json.loads(body).get("email")
    except (ValueError, AttributeError):
        return None
    if not isinstance(email, str):
        return None
    email = email.strip().lower()
    return email[:320] or None


async def _too_many(send, wait: int, detail: str) -> None:
    from app.security import _send_json  # security headers included

    await _send_json(send, 429, {"detail": detail}, extra_headers=[(b"retry-after", str(wait).encode())])

"""Sign-in, sessions, brute-force brake and response headers."""
from __future__ import annotations

import hashlib
import hmac
import time
from collections import deque

from aiohttp import web

from telebatch.config import Settings
from telebatch.utils.cache import TTLCache

COOKIE = "tb_session"
TTL = 30 * 24 * 3600
ATTEMPTS, WINDOW = 8, 300  # failed sign-ins per address and 5 minutes

HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                               "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Server": "TeleBatch",  # no version numbers for scanners
}


def share_headers(script_hash: str = "") -> dict[str, str]:
    """For a shared page (/s/…). It is served from the dashboard's own
    origin, so the sandbox gives it an opaque origin: even an escaping bug
    could not call /api/* with the admin's cookie. The one script it may run
    is named by its hash; nothing is loaded from anywhere."""
    script = f"script-src '{script_hash}'; " if script_hash else ""
    sandbox = "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox" if script_hash else "sandbox"
    return {
        "Content-Security-Policy": f"default-src 'none'; {script}style-src 'unsafe-inline'; img-src data:; "
                                   f"base-uri 'none'; form-action 'none'; frame-ancestors 'none'; {sandbox}",
        "X-Robots-Tag": "noindex, nofollow",
        "Referrer-Policy": "no-referrer",  # a link clicked in a share must not carry the share's address
        "Cache-Control": "no-store",       # revoking works at once
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
    }


def same(given: str, expected: str) -> bool:
    """Constant-time, and an empty expectation matches nothing."""
    if not given or not expected:
        return False
    return hmac.compare_digest(given.encode(), expected.encode())


class Sessions:
    """Stateless: the cookie is "<expiry>.<signature>". Nothing is kept in
    memory, a restart signs nobody out, and changing the password (or
    SECRET_KEY) signs everybody out."""

    def __init__(self, settings: Settings):
        seed = f"{settings.admin_user}\0{settings.admin_password}\0{settings.secret_key or settings.bot_token}"
        self._key = hashlib.sha256(seed.encode()).digest()
        self._failures = TTLCache(ttl=WINDOW, size=2000)

    def _sign(self, expiry: int) -> str:
        return hmac.new(self._key, str(expiry).encode(), hashlib.sha256).hexdigest()

    def create(self) -> str:
        expiry = int(time.time()) + TTL
        return f"{expiry}.{self._sign(expiry)}"

    def valid(self, token: str | None) -> bool:
        expiry, _, signature = (token or "").partition(".")
        return (expiry.isascii() and expiry.isdigit() and len(expiry) < 12 and int(expiry) > time.time()
                and hmac.compare_digest(signature.encode(), self._sign(int(expiry)).encode()))

    # ── brute-force brake ───────────────────────────────────────────
    def blocked(self, address: str) -> bool:
        tries: deque = self._failures.get(address, deque())
        while tries and tries[0] < time.monotonic() - WINDOW:
            tries.popleft()
        return len(tries) >= ATTEMPTS

    def failed(self, address: str) -> None:
        tries = self._failures.get(address, deque(maxlen=ATTEMPTS))
        tries.append(time.monotonic())
        self._failures.put(address, tries)

    def succeeded(self, address: str) -> None:
        self._failures.pop(address)


def client_address(request: web.Request, trust_proxy: bool) -> str:
    """Behind a proxy the last X-Forwarded-For entry is the one the proxy
    itself added; earlier ones can be made up by the client."""
    if trust_proxy and (chain := request.headers.get("X-Forwarded-For")):
        return chain.split(",")[-1].strip()
    return request.remote or "?"


def is_https(request: web.Request, trust_proxy: bool) -> bool:
    return request.secure or (trust_proxy and request.headers.get("X-Forwarded-Proto", "").split(",")[0] == "https")

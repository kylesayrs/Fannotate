"""Password hashing, the secret shared by the two servers, and login rate limiting."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import os
import secrets
import time
import unicodedata
from collections import deque
from pathlib import Path

MIN_PASSWORD, MAX_PASSWORD = 12, 256
_N, _R, _P = 2**15, 8, 3  # scrypt, 32 MB (an OWASP-recommended setting)


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    data = unicodedata.normalize("NFKC", password).encode()
    return hashlib.scrypt(data, salt=salt, n=n, r=r, p=p, maxmem=256 * n * r, dklen=32)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, _N, _R, _P)
    return "$".join(["scrypt", str(_N), str(_R), str(_P), *(base64.b64encode(b).decode() for b in (salt, digest))])


_DUMMY = hash_password(secrets.token_urlsafe())


def verify_password(password: str, stored: str | None) -> bool:
    """Whether the password matches. With no stored hash (unknown user) it takes the same time and is False."""
    _, n, r, p, salt, digest = (stored or _DUMMY).split("$")
    actual = _scrypt(password, base64.b64decode(salt), int(n), int(r), int(p))
    return hmac.compare_digest(actual, base64.b64decode(digest)) and stored is not None


def internal_token(data_dir: Path) -> str:
    """The secret the web server sends to the job server, created by whichever starts first.

    Without it the job server refuses requests, so neither other programs on the machine nor a web page
    open in its browser can use it, or claim to be some user, by calling its port directly.
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / "internal_token"
    if not path.exists():
        tmp = data_dir / f".internal_token.{os.getpid()}.{secrets.token_hex(4)}"
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(32))
        try:
            os.link(tmp, path)  # atomic, and fails if the other server got there first
        except FileExistsError:
            pass
        finally:
            tmp.unlink()
    return path.read_text().strip()


class LoginThrottle:
    """Sliding-window limits on failed logins, per address and per username. In memory: one web process."""

    WINDOW = 15 * 60
    PER_ADDRESS = 10
    PER_USERNAME = 100  # high, so that a stranger can't easily lock a user out
    MAX_KEYS = 20_000

    def __init__(self) -> None:
        self._attempts: dict[tuple[str, str], deque[float]] = {}

    @staticmethod
    def _address(ip: str) -> str:
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return "unknown"
        # One IPv6 customer has at least a /64 to pick addresses from.
        return str(ipaddress.ip_network((addr, 64), strict=False)) if addr.version == 6 else str(addr)

    def _keys(self, ip: str, username: str):
        yield ("ip", self._address(ip)), self.PER_ADDRESS
        yield ("user", username.lower()[:32]), self.PER_USERNAME

    def attempt(self, ip: str, username: str) -> bool:
        """Record an attempt, before the password is checked. False: over the limit, refuse it."""
        now = time.monotonic()
        if len(self._attempts) > self.MAX_KEYS:
            self._attempts = {k: q for k, q in self._attempts.items() if q and q[-1] > now - self.WINDOW}
            for key in list(self._attempts)[: max(0, len(self._attempts) - self.MAX_KEYS // 2)]:
                del self._attempts[key]
        queues = []
        for key, limit in self._keys(ip, username):
            q = self._attempts.setdefault(key, deque())
            while q and q[0] <= now - self.WINDOW:
                q.popleft()
            if len(q) >= limit:
                return False
            queues.append(q)
        for q in queues:
            q.append(now)
        return True

    def succeeded(self, ip: str, username: str) -> None:
        """Take back this one attempt. (Not all of them, or someone with an account could keep resetting the count.)"""
        for key, _ in self._keys(ip, username):
            if q := self._attempts.get(key):
                q.pop()

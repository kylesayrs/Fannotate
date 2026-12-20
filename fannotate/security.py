"""Request guards shared by the web server and the job server.

Both servers run on the user's machine and spend the user's Claude and Google Cloud credentials on
every job. Any web page the user visits can send requests to 127.0.0.1, so each server checks:

* Host: only loopback names are accepted. This defeats DNS rebinding, where an attacker's domain
  is re-pointed at 127.0.0.1 so their page can read our responses as same-origin.
* Origin / Sec-Fetch-Site: a browser request from another site is refused. This stops cross-site
  form posts that would start jobs (and spend credits) without the user knowing.

Requests without these browser headers (curl, the web server's own proxy) still pass the Host check.
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit

from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]"}
# Extra host names, comma-separated, for setups that really need them (e.g. a reverse proxy).
EXTRA_HOSTS = {h.strip().lower() for h in os.environ.get("FANNOTATE_ALLOWED_HOSTS", "").split(",") if h.strip()}

CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self'",
    "img-src 'self' data:",
    "media-src 'self' blob:",
    "connect-src 'self'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'self'",
    "frame-ancestors 'none'",
])
SECURITY_HEADERS = [
    (b"content-security-policy", CSP.encode()),
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"cross-origin-opener-policy", b"same-origin"),
    (b"cross-origin-resource-policy", b"same-origin"),
]


def _hostname(value: str) -> str:
    """'127.0.0.1:8000' -> '127.0.0.1', '[::1]:8000' -> '[::1]'."""
    value = value.strip().lower()
    if value.startswith("["):
        return value.split("]", 1)[0] + "]"
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def _allowed_host(host: str) -> bool:
    return _hostname(host) in LOOPBACK_HOSTS | EXTRA_HOSTS


class LocalOnlyMiddleware:
    """Refuse requests aimed at another host name or sent by another site's page.

    add_headers: also send the browser hardening headers (for the server that serves pages).
    """

    def __init__(self, app: ASGIApp, *, add_headers: bool = False):
        self.app = app
        self.add_headers = add_headers

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        if not _allowed_host(headers.get("host", "")):
            return await PlainTextResponse("Invalid host", status_code=421)(scope, receive, send)

        # Same origin means same host *and port*: another dev server on localhost:3000 is refused too.
        origin = headers.get("origin")
        if origin and origin != "null" and urlsplit(origin).netloc.lower() != headers["host"].strip().lower():
            return await PlainTextResponse("Cross-origin request refused", status_code=403)(scope, receive, send)
        if origin == "null" or headers.get("sec-fetch-site") in ("cross-site", "same-site"):
            return await PlainTextResponse("Cross-site request refused", status_code=403)(scope, receive, send)

        if not self.add_headers:
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])
                present = {k.lower() for k, _ in message["headers"]}
                message["headers"] = list(message["headers"]) + [
                    (k, v) for k, v in SECURITY_HEADERS if k not in present
                ]
            await send(message)

        await self.app(scope, receive, send_with_headers)

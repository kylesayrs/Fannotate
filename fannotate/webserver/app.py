"""Web server, the only part that faces the internet: login, pages, and a proxy to the job server.

It decides who the user is; the job server decides what that user may see. Only the job endpoints listed below are
reachable through it.

Run: uv run uvicorn fannotate.webserver.app:app --port 8000
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import re
from collections import Counter
from contextlib import asynccontextmanager
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from ..config import LOOPBACK, Settings
from ..config import settings as default_settings
from ..db import USERNAME, Database, User
from ..security import MAX_PASSWORD, LoginThrottle, internal_token, verify_password

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # logs each request to the job server at INFO
log = logging.getLogger("fannotate.webserver")

HERE = Path(__file__).parent
JOB_ID = re.compile(r"[0-9a-f]{12,32}")
FORWARD_REQUEST = {"content-type", "content-length", "range", "last-event-id"}
FORWARD_RESPONSE = {"content-type", "content-length", "content-range", "accept-ranges",
                    "etag", "last-modified", "x-accel-buffering"}
MAX_STREAMS = 20  # open job-server requests per user (each open viewer holds one)
MAX_UPLOADS = 2  # of which uploads

SECURITY_HEADERS = {
    "content-security-policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                               "media-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; "
                               "frame-ancestors 'none'",
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    # Not no-referrer: that makes browsers send "Origin: null" with the login form.
    "referrer-policy": "same-origin",
    "cross-origin-opener-policy": "same-origin",
    "cross-origin-resource-policy": "same-origin",
    "permissions-policy": "camera=(), microphone=(), geolocation=()",
}


class Guard:
    """Checks every request's Host and the Origin of those that change something, and adds the security headers.

    It also replaces the connection's address, which is the proxy's, with the visitor's. Uvicorn's access log reads it
    from the same scope, so it shows the visitor too.
    """

    def __init__(self, app, settings: Settings):
        self.app = app
        self.settings = settings
        self.hosts = {settings.public_host, *LOOPBACK}
        self.headers = [(k.encode(), v.encode()) for k, v in SECURITY_HEADERS.items()]

    def _set_visitor(self, scope) -> None:
        if not self.settings.client_ip_header:
            return
        sent = dict(scope["headers"]).get(self.settings.client_ip_header.encode(), b"").decode("latin-1")
        try:
            scope["client"] = (str(ipaddress.ip_address(sent.strip())), 0)  # the port isn't known
        except ValueError:
            pass  # not through the proxy: keep the connection's own address

    def _refusal(self, scope) -> str | None:
        headers = {k: v.decode("latin-1") for k, v in scope["headers"]}
        host = headers.get(b"host", "").lower()
        if urlsplit(f"//{host}").hostname not in self.hosts:
            return "Unknown host"
        if scope["method"] in ("GET", "HEAD"):
            return None
        # Cross-site request forgery: browsers send Origin with every POST and pages can't fake it.
        origin = headers.get(b"origin", "").lower()
        if origin == self.settings.public_origin or (self.settings.is_local and origin == f"http://{host}"):
            return None
        return "Cross-site request refused"

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send) if scope["type"] == "lifespan" else None

        self._set_visitor(scope)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                if not any(k.lower() == b"cache-control" for k, _ in headers):
                    headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers + self.headers}
            await send(message)

        try:
            refusal = self._refusal(scope)
        except ValueError:  # a malformed Host
            refusal = "Unknown host"
        app = PlainTextResponse(refusal, status_code=403) if refusal else self.app
        await app(scope, receive, send_with_headers)


class Assets(StaticFiles):
    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["cache-control"] = "no-cache"  # may be kept, but is checked for changes
        return response


def versioned(match: re.Match) -> str:
    """Add a hash of the file to a static URL: Cloudflare lets browsers reuse css and js for hours, whatever we
    send, and a new page with an old stylesheet looks broken."""
    path = match[0]
    return f"{path}?v={hashlib.sha256((HERE / path.lstrip('/')).read_bytes()).hexdigest()[:12]}"


class TooLarge(Exception):
    pass


class Proxied(StreamingResponse):
    """A streamed job-server response that is always closed, also when the browser goes away halfway."""

    def __init__(self, upstream: httpx.Response, release):
        headers = {k: v for k, v in upstream.headers.items() if k.lower() in FORWARD_RESPONSE}
        super().__init__(upstream.aiter_raw(), status_code=upstream.status_code, headers=headers)
        self._upstream, self._release = upstream, release

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._release()
            await self._upstream.aclose()


def check_settings(settings: Settings) -> None:
    if not (settings.is_https or settings.is_local or settings.allow_insecure_http):
        raise RuntimeError(
            f"FANNOTATE_PUBLIC_URL is {settings.public_url}: over plain http, passwords and session cookies can be "
            "read on the way. Use its https:// address (see docs/DEPLOY.md)."
        )
    if not settings.is_local and not settings.client_ip_header:
        log.warning("FANNOTATE_CLIENT_IP_HEADER is not set: every visitor shares one login rate limit.")


def create_app(settings: Settings = default_settings, transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    check_settings(settings)
    base = settings.base_path
    cookie = "__Secure-fannotate" if settings.is_https else "fannotate"
    max_body = settings.max_upload_mb * 2**20
    throttle = LoginThrottle()
    hashing = asyncio.Semaphore(2)  # each password check takes 32 MB and a core for a moment
    streams: Counter[str] = Counter()
    uploads: Counter[str] = Counter()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.db = Database(settings.data_dir)
        app.state.token = internal_token(settings.data_dir)
        app.state.client = httpx.AsyncClient(
            base_url=settings.job_server_url, transport=transport, trust_env=False,
            timeout=httpx.Timeout(None, connect=10),
            # No cap here (the default of 100 would let a few users' open viewers block everyone); see MAX_STREAMS.
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=20),
        )
        yield
        await app.state.client.aclose()
        app.state.db.close()

    app = FastAPI(title="Fannotate", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(Guard, settings=settings)
    router = APIRouter()

    def signed_in(request: Request) -> User | None:
        token = request.cookies.get(cookie)
        return app.state.db.session_user(token) if token else None

    def client_ip(request: Request) -> str:
        return request.client.host if request.client else ""  # the visitor's, see Guard

    def page(name: str, status_code: int = 200, **values: str) -> HTMLResponse:
        html = (HERE / "templates" / name).read_text(encoding="utf-8")
        html = re.sub(r"/static/[\w./-]+", versioned, html)
        values["BASE"] = base
        html = re.sub(r"\{\{(\w+)\}\}", lambda m: escape(values.get(m[1], "")), html)
        return HTMLResponse(html, status_code=status_code)

    # --- pages -----------------------------------------------------------
    def to_login(job_id: str = "") -> RedirectResponse:
        return RedirectResponse(f"{base}/login" + (f"?job={job_id}" if job_id else ""), status_code=303)

    @router.get("/")
    async def home(request: Request):
        user = signed_in(request)
        return page("index.html", USER=user.username) if user else to_login()

    @router.get("/view/{job_id}")
    async def view(job_id: str, request: Request):
        if not JOB_ID.fullmatch(job_id):
            return PlainTextResponse("Not found", status_code=404)
        user = signed_in(request)
        return page("view.html", USER=user.username) if user else to_login(job_id)

    # --- login -----------------------------------------------------------
    # After logging in, the only place to go other than home is a job, so there is no URL to redirect to elsewhere.
    @router.get("/login")
    async def login_page(request: Request, job: str = ""):
        job = job if JOB_ID.fullmatch(job) else ""
        if signed_in(request):
            return RedirectResponse(f"{base}/view/{job}" if job else f"{base}/", status_code=303)
        return page("login.html", JOB=job)

    @router.post("/login")
    async def login(request: Request, username: str = Form(""), password: str = Form(""), job: str = Form("")):
        job = job if JOB_ID.fullmatch(job) else ""
        username = username.strip()
        ip = client_ip(request)
        known_form = bool(USERNAME.fullmatch(username)) and len(password) <= MAX_PASSWORD
        if not throttle.attempt(ip, username if known_form else ""):
            log.warning("login refused, too many attempts from %s", ip)
            return page("login.html", 429, JOB=job, ERROR="Too many attempts. Try again in 15 minutes.")
        found = app.state.db.password_hash(username) if known_form else None
        async with hashing:
            ok = await asyncio.to_thread(verify_password, password[:MAX_PASSWORD], found[1] if found else None)
        if not ok:
            # Only names that exist: people sometimes type their password in the username field.
            log.warning("failed login as %s from %s", app.state.db.user(found[0]).username if found else "an unknown user", ip)
            return page("login.html", 401, JOB=job, ERROR="Wrong username or password.")
        throttle.succeeded(ip, username)
        log.info("login as %s from %s", app.state.db.user(found[0]).username, ip)
        if old := request.cookies.get(cookie):
            app.state.db.end_session(old)
        seconds = settings.session_days * 86400
        response = RedirectResponse(f"{base}/view/{job}" if job else f"{base}/", status_code=303)
        response.set_cookie(cookie, app.state.db.start_session(found[0], seconds), max_age=seconds,
                            path=base or "/", secure=settings.is_https, httponly=True, samesite="lax")
        return response

    @router.post("/logout")
    async def logout(request: Request):
        if token := request.cookies.get(cookie):
            app.state.db.end_session(token)
        response = to_login()
        response.delete_cookie(cookie, path=base or "/", secure=settings.is_https, httponly=True, samesite="lax")
        return response

    # --- job server ------------------------------------------------------
    async def forward(request: Request, path: str):
        user = signed_in(request)
        if user is None:
            return JSONResponse({"detail": "Not signed in"}, status_code=401)
        upload = request.method == "POST"
        too_large = JSONResponse({"detail": f"Uploads can be at most {settings.max_upload_mb} MB."}, status_code=413)
        length = request.headers.get("content-length", "0")
        if upload and (not length.isdigit() or int(length) > max_body):
            return too_large
        if streams[user.id] >= MAX_STREAMS or (upload and uploads[user.id] >= MAX_UPLOADS):
            return JSONResponse({"detail": "Too many open requests. Close some tabs and try again."}, status_code=429)

        exceeded = False

        async def body():
            nonlocal exceeded
            total = 0
            async for chunk in request.stream():
                total += len(chunk)  # Content-Length may be missing
                if total > max_body:
                    exceeded = True
                    raise TooLarge
                yield chunk

        def release():
            streams[user.id] -= 1
            if not streams[user.id]:
                del streams[user.id]

        headers = {k: v for k, v in request.headers.items() if k.lower() in FORWARD_REQUEST}
        headers |= {"x-fannotate-token": app.state.token, "x-fannotate-user": user.id}
        client: httpx.AsyncClient = app.state.client
        streams[user.id] += 1
        uploads[user.id] += upload
        try:
            upstream = await client.send(
                client.build_request(request.method, path, headers=headers, content=body() if upload else None),
                stream=True,
            )
        except BaseException as e:
            release()
            if isinstance(e, TooLarge):
                return too_large
            if isinstance(e, httpx.HTTPError):
                log.warning("job server: %r", e)
                return JSONResponse({"detail": "The job server is not running."}, status_code=502)
            raise
        finally:
            uploads[user.id] -= upload
        if exceeded:  # the job server answered before noticing that the body was cut off
            release()
            await upstream.aclose()
            return too_large
        return Proxied(upstream, release)

    @router.get("/api/jobs")
    @router.post("/api/jobs")
    async def jobs(request: Request):
        return await forward(request, "/jobs")

    @router.get("/api/jobs/{job_id}")
    @router.get("/api/jobs/{job_id}/{part}")
    async def job(request: Request, job_id: str, part: str = ""):
        if not JOB_ID.fullmatch(job_id) or part not in ("", "events", "media"):
            return JSONResponse({"detail": "Not found"}, status_code=404)
        return await forward(request, f"/jobs/{job_id}" + (f"/{part}" if part else ""))

    app.include_router(router, prefix=base)
    app.mount(f"{base}/static", Assets(directory=HERE / "static"), name="static")
    if base:
        @app.get("/")
        @app.get(base)
        async def to_home():
            return RedirectResponse(f"{base}/", status_code=307)
    return app


app = create_app()

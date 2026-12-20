"""Web server: serves the pages and proxies /api/* to the job server (streaming both ways).

Run: uv run uvicorn fannotate.webserver.app:app --port 8000
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from ..config import settings

STATIC = Path(__file__).parent / "static"
FORWARD_REQUEST = {"content-type", "content-length", "range", "accept", "last-event-id"}
FORWARD_RESPONSE = {"content-type", "content-length", "content-range", "accept-ranges", "cache-control",
                    "etag", "last-modified", "x-accel-buffering"}

log = logging.getLogger("fannotate.webserver")

client: httpx.AsyncClient


@asynccontextmanager
async def lifespan(_: FastAPI):
    global client
    client = httpx.AsyncClient(base_url=settings.job_server_url, timeout=httpx.Timeout(None, connect=10))
    yield
    await client.aclose()


app = FastAPI(title="Fannotate", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
async def home():
    return FileResponse(STATIC / "index.html")


@app.get("/view/{job_id}")
async def view(job_id: str):
    return FileResponse(STATIC / "view.html")


@app.api_route("/api/{path:path}", methods=["GET", "POST", "DELETE"])
async def proxy(path: str, request: Request):
    headers = {k: v for k, v in request.headers.items() if k.lower() in FORWARD_REQUEST}
    upstream = client.build_request(
        request.method,
        f"/{path}",
        params=request.query_params,
        headers=headers,
        content=request.stream() if request.method == "POST" else None,
    )
    try:
        resp = await client.send(upstream, stream=True)
    except httpx.ConnectError:
        return JSONResponse({"detail": "The job server is not running."}, status_code=502)

    async def body():
        try:
            async for chunk in resp.aiter_raw():
                yield chunk
        except httpx.TransportError as e:
            # The job server went away mid-response (restart, crash). An event stream has no natural end,
            # so finish it cleanly: EventSource then reconnects and gets a fresh snapshot. Anything else
            # (e.g. audio) is truncated and must fail loudly.
            if not resp.headers.get("content-type", "").startswith("text/event-stream"):
                raise
            log.warning("upstream event stream /%s dropped: %s", path, e)

    return StreamingResponse(
        body(),
        status_code=resp.status_code,
        headers={k: v for k, v in resp.headers.items() if k.lower() in FORWARD_RESPONSE},
        background=BackgroundTask(resp.aclose),
    )

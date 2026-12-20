"""Web server: serves the pages and proxies /api/* to the job server (streaming both ways).

Run: uv run uvicorn fannotate.webserver.app:app --port 8000
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import re
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from ..config import settings
from ..security import LocalOnlyMiddleware

JOB_ID = re.compile(r"[0-9a-f]{12}")
STATIC = Path(__file__).parent / "static"
FORWARD_REQUEST = {"content-type", "content-length", "range", "accept", "last-event-id"}
FORWARD_RESPONSE = {"content-type", "content-length", "content-range", "accept-ranges", "cache-control",
                    "etag", "last-modified", "x-accel-buffering"}

client: httpx.AsyncClient


@asynccontextmanager
async def lifespan(_: FastAPI):
    global client
    client = httpx.AsyncClient(base_url=settings.job_server_url, timeout=httpx.Timeout(None, connect=10))
    yield
    await client.aclose()


app = FastAPI(title="Fannotate", lifespan=lifespan)
app.add_middleware(LocalOnlyMiddleware, add_headers=True)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
async def home():
    return FileResponse(STATIC / "index.html")


@app.get("/view/{job_id}")
async def view(job_id: str):
    if not JOB_ID.fullmatch(job_id):
        return JSONResponse({"detail": "No such job"}, status_code=404)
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
    return StreamingResponse(
        resp.aiter_raw(),
        status_code=resp.status_code,
        headers={k: v for k, v in resp.headers.items() if k.lower() in FORWARD_RESPONSE},
        background=BackgroundTask(resp.aclose),
    )

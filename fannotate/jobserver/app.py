"""Job-processing server: accepts uploads, runs pipelines, streams progress as Server-Sent Events.

Run: uv run uvicorn fannotate.jobserver.app:app --port 8001
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from ..config import settings
from ..db import Database, User
from ..security import internal_token
from .budget import Budget, LimitReached
from .generate import KINDS, LANGUAGES, MAX_LINKS, RESEARCH_CHOICES, find_links, levels_for
from .jobs import LLM_PANES, Job, JobStore
from .llm import LLM
from .pipeline import fail, run_job

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("fannotate.jobserver")

# Extension → type the file is served back as. The browser's own claim about an upload is never served back: a
# "text/html" recording would run as a page on this site.
AUDIO_TYPES = {
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".flac": "audio/flac", ".ogg": "audio/ogg", ".oga": "audio/ogg",
    ".opus": "audio/ogg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".mp4": "video/mp4", ".webm": "video/webm",
    ".weba": "audio/webm", ".amr": "audio/amr",
}
TEXT_EXTS = {".txt", ".md", ".text", ".lrc", ".srt", ".csv"}

MAX_PROMPT = 4000  # characters, for each of the free-text prompts
_LANGUAGE_NAME = re.compile(r"[^\W\d_][\w ()'’,-]{0,59}")
_LANGUAGE_CODE = re.compile(r"[A-Za-z]{2,4}(-[A-Za-z0-9]{2,8}){0,3}")

store: JobStore
llm: LLM
db: Database
budget: Budget
running: asyncio.Semaphore
_token = b""
_tasks: set[asyncio.Task] = set()


@asynccontextmanager
async def lifespan(_: FastAPI):
    global store, llm, db, budget, running, _token
    _token = internal_token(settings.data_dir).encode()
    db = Database(settings.data_dir)
    budget = Budget(db, settings)
    running = asyncio.Semaphore(settings.max_running_jobs)
    store = JobStore(settings.data_dir)
    llm = LLM(settings)
    log.info("model=%s fake_llm=%s fake_stt=%s", settings.model, settings.fake_llm, settings.fake_stt)
    yield
    for t in _tasks:
        t.cancel()
    db.close()


class RequireToken:
    """Refuse requests that don't come from the web server, before reading their body."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            sent = dict(scope["headers"]).get(b"x-fannotate-token", b"")
            if not (_token and hmac.compare_digest(sent, _token)):
                return await JSONResponse({"detail": "Forbidden"}, status_code=403)(scope, receive, send)
        await self.app(scope, receive, send)


app = FastAPI(title="Fannotate job server", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(RequireToken)


def current_user(x_fannotate_user: Annotated[str, Header()]) -> User:
    """The signed-in user, as established by the web server."""
    user = db.user(x_fannotate_user)
    if user is None or not user.enabled:
        raise HTTPException(401, "Not signed in")
    return user


CurrentUser = Annotated[User, Depends(current_user)]


def _kind_of(upload: UploadFile) -> str | None:
    ext = Path(upload.filename or "").suffix.lower()
    ctype = (upload.content_type or "").lower()
    if ext in AUDIO_TYPES or ctype.startswith(("audio/", "video/")):
        return "audio"
    if ext in TEXT_EXTS or ctype.startswith("text/"):
        return "text"
    return None


async def _save_source(job: Job, file: UploadFile | None, text: str) -> None:
    folder = store.dir(job)
    if file is None or not file.filename:
        (folder / "source.txt").write_text(text, encoding="utf-8")
        return
    if job.kind == "audio":
        ext = Path(file.filename).suffix.lower()
        dest = folder / (f"source{ext}" if ext in AUDIO_TYPES else "source.audio")
        job.media_path, job.media_type = str(dest), AUDIO_TYPES.get(ext, "audio/mpeg")
    else:
        dest = folder / "source.txt"
    with dest.open("wb") as out:
        while chunk := await file.read(1 << 20):
            out.write(chunk)


async def _run(job: Job) -> None:
    async with running:
        await run_job(job, store, llm, settings, budget)


@app.post("/jobs")
async def create_job(
    user: CurrentUser,
    file: UploadFile | None = File(None),
    text: str = Form(""),
    panes: str = Form("translation,annotation"),
    target_language: str = Form("English"),
    source_language: str = Form(""),
    context: str = Form(""),
    annotation_language: str = Form(""),
    generate_prompt: str = Form(""),
    generate_kind: str = Form("audio"),
    research: str = Form("auto"),
    generate_language: str = Form(""),  # empty: as the prompt says
    generate_level: str = Form(""),  # empty: no difficulty instructions
):
    requested = [p.strip() for p in panes.split(",") if p.strip()]
    bad = [p for p in requested if p not in LLM_PANES]
    if bad:
        raise HTTPException(400, f"Unknown pane(s): {', '.join(bad)}")
    requested = [p for p in LLM_PANES if p in requested]  # canonical order
    if "translation" in requested and not target_language.strip():
        raise HTTPException(400, "Choose a language to translate into.")
    target_language, source_language = target_language.strip(), source_language.strip()
    annotation_language = annotation_language.strip() or target_language or "English"
    for name in (target_language, annotation_language):
        if name and not _LANGUAGE_NAME.fullmatch(name):
            raise HTTPException(400, "That isn't a language name.")
    if source_language and not _LANGUAGE_CODE.fullmatch(source_language):
        raise HTTPException(400, "That isn't a language code.")
    if max(len(context), len(generate_prompt)) > MAX_PROMPT:
        raise HTTPException(400, f"Prompts can be at most {MAX_PROMPT:,} characters.")
    if len(text) > settings.max_text_chars:
        raise HTTPException(400, f"Text is too long (limit {settings.max_text_chars:,} characters).")

    generation = None
    if generate_prompt.strip():
        if generate_kind not in KINDS:
            raise HTTPException(400, "Generate either audio or text.")
        if research not in RESEARCH_CHOICES:
            raise HTTPException(400, f"Research must be one of: {', '.join(RESEARCH_CHOICES)}.")
        if generate_language and generate_language not in LANGUAGES:
            raise HTTPException(400, f"Can't generate in {generate_language!r}.")
        if generate_level and generate_level not in levels_for(generate_language):
            raise HTTPException(400, f"Difficulty must be one of: {', '.join(levels_for(generate_language))}.")
        if len(find_links(generate_prompt)) > MAX_LINKS:
            raise HTTPException(400, f"Use at most {MAX_LINKS} links.")
        kind, filename = generate_kind, generate_prompt.strip()[:60]
        generation = {"prompt": generate_prompt.strip(), "research": research, "language": generate_language,
                      "level": generate_level, "plan": None}
    elif file is not None and file.filename:
        kind = _kind_of(file)
        if kind is None:
            raise HTTPException(400, "Unsupported file type. Upload audio (mp3, wav, m4a, …) or plain text.")
        filename = "".join(c for c in Path(file.filename).name if c.isprintable())[-200:] or "Upload"
    elif text.strip():
        kind, filename = "text", "Pasted text"
    else:
        raise HTTPException(400, "Upload a file, paste some text or describe what to generate.")
    if kind == "text" and not requested:
        raise HTTPException(400, "Turn on translation or annotation.")

    active = sum(not j.finished for j in store.owned_by(user.id))
    try:
        budget.admit(user, active, generation is not None)
    except LimitReached as e:
        raise HTTPException(429, str(e)) from e

    job = store.create(
        owner=user.id,
        kind=kind,
        filename=filename,
        panes=requested,
        target_language=target_language,
        source_language=source_language,
        context=context.strip(),
        annotation_language=annotation_language,
        generation=generation,
    )
    try:
        if generation is None:  # otherwise the pipeline creates the source
            await _save_source(job, file, text)
    except BaseException:
        fail(store, job, "The upload could not be saved.")  # or it would count as running for ever
        raise

    task = asyncio.create_task(_run(job))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return {"id": job.id}


@app.get("/jobs")
async def list_jobs(user: CurrentUser):
    jobs = sorted(store.owned_by(user.id), key=lambda j: j.created, reverse=True)
    return [
        {"id": j.id, "kind": j.kind, "filename": j.filename, "generated": j.generation is not None, "status": j.status, "created": j.created,
         "panes": j.panes, "target_language": j.target_language,
         "annotation_language": j.annotation_language or j.target_language}
        for j in jobs[:50]
    ]


def owned_job(job_id: str, user: CurrentUser) -> Job:
    job = store.get(job_id)
    if job is None or not job.owner or job.owner != user.id:
        raise HTTPException(404, "No such job")  # the same for someone else's, so ids can't be probed
    return job


OwnedJob = Annotated[Job, Depends(owned_job)]


@app.get("/jobs/{job_id}")
async def get_job(job: OwnedJob):
    return job.snapshot()


@app.get("/jobs/{job_id}/media")
async def get_media(job: OwnedJob):
    path = store.media(job)
    if path is None:
        raise HTTPException(404, "This job has no media")
    # From the extension, since jobs made before AUDIO_TYPES recorded whatever type the uploader claimed.
    return FileResponse(path, media_type=AUDIO_TYPES.get(path.suffix, "audio/mpeg"))


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@app.get("/jobs/{job_id}/events")
async def job_events(job: OwnedJob, request: Request):

    async def stream():
        # Snapshot and cursor are taken together (no await in between), so no event is lost or repeated.
        seen = len(job.events)
        yield _sse({"type": "snapshot", "job": job.snapshot()})
        if job.finished:
            return
        while True:
            if not await store.wait(job, seen, timeout=15):
                if await request.is_disconnected():
                    return
                yield ": keep-alive\n\n"
                continue
            new = job.events[seen:]
            seen += len(new)
            for event in new:
                yield _sse(event)
            if job.finished and seen == len(job.events):
                return

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

"""Job-processing server: accepts uploads, runs pipelines, streams progress as Server-Sent Events.

Run: uv run uvicorn fannotate.jobserver.app:app --port 8001
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse

from ..config import settings
from .generate import KINDS, LANGUAGES, RESEARCH_CHOICES, levels_for
from .jobs import LLM_PANES, JobStore
from .llm import LLM
from .pipeline import run_job

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("fannotate.jobserver")

AUDIO_EXTS = {".mp3", ".wav", ".flac", ".ogg", ".oga", ".opus", ".m4a", ".aac", ".mp4", ".webm", ".weba", ".amr"}
TEXT_EXTS = {".txt", ".md", ".text", ".lrc", ".srt", ".csv"}

store: JobStore
llm: LLM
_tasks: set[asyncio.Task] = set()


@asynccontextmanager
async def lifespan(_: FastAPI):
    global store, llm
    store = JobStore(settings.data_dir)
    llm = LLM(settings)
    log.info("model=%s fake_llm=%s fake_stt=%s", settings.model, settings.fake_llm, settings.fake_stt)
    yield
    for t in _tasks:
        t.cancel()


app = FastAPI(title="Fannotate job server", lifespan=lifespan)


def _kind_of(upload: UploadFile) -> str | None:
    ext = Path(upload.filename or "").suffix.lower()
    ctype = (upload.content_type or "").lower()
    if ext in AUDIO_EXTS or ctype.startswith(("audio/", "video/")):
        return "audio"
    if ext in TEXT_EXTS or ctype.startswith("text/"):
        return "text"
    return None


@app.post("/jobs")
async def create_job(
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
    annotation_language = annotation_language.strip() or target_language.strip() or "English"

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
        kind, filename = generate_kind, generate_prompt.strip()[:60]
        generation = {"prompt": generate_prompt.strip(), "research": research, "language": generate_language,
                      "level": generate_level, "plan": None}
    elif file is not None and file.filename:
        kind = _kind_of(file)
        if kind is None:
            raise HTTPException(400, "Unsupported file type. Upload audio (mp3, wav, m4a, …) or plain text.")
        filename = Path(file.filename).name
    elif text.strip():
        kind, filename = "text", "Pasted text"
    else:
        raise HTTPException(400, "Upload a file, paste some text or describe what to generate.")
    if kind == "text" and not requested:
        raise HTTPException(400, "Turn on translation or annotation.")

    job = store.create(
        kind=kind,
        filename=filename,
        panes=requested,
        target_language=target_language.strip(),
        source_language=source_language.strip(),
        context=context.strip(),
        annotation_language=annotation_language,
        generation=generation,
    )
    job_dir = store.dir(job)
    if generation is not None:
        pass  # the pipeline creates the source
    elif kind == "audio":
        dest = job_dir / f"source{Path(filename).suffix.lower() or '.audio'}"
        with dest.open("wb") as out:
            while chunk := await file.read(1 << 20):
                out.write(chunk)
        job.media_path = str(dest)
        job.media_type = file.content_type or mimetypes.guess_type(filename)[0] or "audio/mpeg"
    else:
        dest = job_dir / "source.txt"
        if file is not None and file.filename:
            with dest.open("wb") as out:
                while chunk := await file.read(1 << 20):
                    out.write(chunk)
        else:
            dest.write_text(text, encoding="utf-8")

    task = asyncio.create_task(run_job(job, store, llm, settings))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return {"id": job.id}


@app.get("/jobs")
async def list_jobs():
    jobs = sorted(store.jobs.values(), key=lambda j: j.created, reverse=True)
    return [
        {"id": j.id, "kind": j.kind, "filename": j.filename, "generated": j.generation is not None, "status": j.status, "created": j.created,
         "panes": j.panes, "target_language": j.target_language,
         "annotation_language": j.annotation_language or j.target_language}
        for j in jobs[:50]
    ]


def _get(job_id: str):
    job = store.get(job_id)
    if job is None:
        raise HTTPException(404, "No such job")
    return job


@app.get("/jobs/{job_id}")
async def get_job(job_id: str):
    return _get(job_id).snapshot()


@app.get("/jobs/{job_id}/media")
async def get_media(job_id: str):
    job = _get(job_id)
    if not job.media_path:
        raise HTTPException(404, "This job has no media")
    return FileResponse(job.media_path, media_type=job.media_type)


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@app.get("/jobs/{job_id}/events")
async def job_events(job_id: str, request: Request):
    job = _get(job_id)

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

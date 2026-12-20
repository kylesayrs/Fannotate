"""The job pipeline: source → segments → translation → annotation, streamed line by line."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from ..config import Settings
from . import prompts
from .jobs import Job, JobStore
from .llm import LLM, GenerationError
from .segment import segment_text
from .transcribe import TranscriptionError, transcribe

log = logging.getLogger(__name__)


class PipelineError(Exception):
    pass


class Abort:
    """Shared by a job's panes: set once a fatal error makes every remaining call pointless."""

    def __init__(self) -> None:
        self.reason: str | None = None


def _stage(store: JobStore, job: Job, stage: str, message: str) -> None:
    job.stage, job.message = stage, message
    store.publish(job, {"type": "status", "status": job.status, "stage": stage, "message": message}, save_now=True)


def _read_text(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-16"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


async def run_job(job: Job, store: JobStore, llm: LLM, settings: Settings) -> None:
    job.status = "running"
    try:
        # 1. Segments
        if job.kind == "audio":
            _stage(store, job, "transcribing", "Transcribing audio…")
            stt: dict = {}
            try:
                segments, language = await transcribe(Path(job.media_path), job.source_language, settings, stt)
            finally:
                if "billed_seconds" in stt:
                    job.record_stt(settings.stt_strategy, settings.stt_model, stt["billed_seconds"], stt["requests"],
                                   simulated=settings.fake_stt)
            job.detected_language = language
        else:
            _stage(store, job, "segmenting", "Splitting text into lines…")
            text = _read_text(store.dir(job) / "source.txt")
            if len(text) > settings.max_text_chars:
                raise PipelineError(f"Text is too long ({len(text):,} characters; limit {settings.max_text_chars:,}).")
            segments = segment_text(text)
        if not segments:
            raise PipelineError("No speech was recognised." if job.kind == "audio" else "The text is empty.")

        job.segments = segments
        for pane in job.panes:
            job.outputs[pane] = [None] * len(segments)
            job.errors[pane] = [None] * len(segments)
        store.publish(
            job,
            {
                "type": "segments",
                "segments": [s.to_dict() for s in segments],
                "detected_language": job.detected_language,
                "cost": job.cost_summary(),
            },
            save_now=True,
        )

        # 2. Line-by-line generation
        if job.panes:
            _stage(store, job, "generating", "Generating " + " and ".join(job.panes) + "…")
            await generate(job, store, llm, settings)

        job.status = "done"
        _stage(store, job, "done", "Done")
        store.publish(job, {"type": "done", "usage": job.usage, "cost": job.cost_summary()}, save_now=True)
    except (PipelineError, TranscriptionError) as e:
        _fail(store, job, str(e))
    except Exception as e:  # noqa: BLE001
        log.exception("job %s failed", job.id)
        _fail(store, job, f"Unexpected error: {e}")


def _fail(store: JobStore, job: Job, message: str) -> None:
    job.status, job.stage, job.message = "error", "error", message
    store.publish(job, {"type": "error", "message": message}, save_now=True)


async def generate(job: Job, store: JobStore, llm: LLM, settings: Settings) -> None:
    segments = job.segments
    n = len(segments)
    # One limit per pane: with a shared one, every queued translation got ahead of the annotations,
    # so the panes ran one after the other instead of side by side.
    loop = asyncio.get_running_loop()
    translations: list[asyncio.Future[str | None]] = [loop.create_future() for _ in range(n)]
    want_translation = "translation" in job.panes
    abort = Abort()
    tasks: list[Awaitable[None]] = []

    if want_translation:
        system = prompts.translation_system(segments, job.kind, job.target_language)

        async def translation_user(i: int) -> str:
            return prompts.translation_user(segments[i])

        def on_translation(i: int, text: str | None) -> None:
            if not translations[i].done():
                translations[i].set_result(text)

        tasks.append(
            run_pane(job, store, llm, asyncio.Semaphore(settings.concurrency), abort, "translation", system, translation_user,
                     settings.translation_effort, on_translation)
        )
    else:
        for f in translations:
            f.set_result(None)

    if "annotation" in job.panes:
        system = prompts.annotation_system(
            segments, job.kind, job.target_language, job.context, has_translation=want_translation
        )

        async def annotation_user(i: int) -> str:
            # Waits for this line's translation only, so both panes stream side by side.
            translation = await translations[i]
            return prompts.annotation_user(segments[i], translation, job.target_language)

        tasks.append(
            run_pane(job, store, llm, asyncio.Semaphore(settings.concurrency), abort, "annotation", system, annotation_user, settings.annotation_effort)
        )

    await asyncio.gather(*tasks)
    if abort.reason:
        raise PipelineError(f"Stopped generating: {abort.reason}")


async def run_pane(
    job: Job,
    store: JobStore,
    llm: LLM,
    sem: asyncio.Semaphore,
    abort: Abort,
    pane: str,
    system: str,
    build_user: Callable[[int], Awaitable[str]],
    effort: str,
    on_result: Callable[[int, str | None], None] | None = None,
) -> None:
    """Generate one pane line by line.

    The first line runs alone so its request writes the prompt cache; the rest then fan out
    concurrently and read it. (Requests sent before the first one has written the cache all miss.)
    `build_user` is the hook for future conditional generation: it may await other lines' outputs.
    A fatal error (auth, billing) on any line sets `abort`, and lines not yet sent are skipped.
    """

    async def one(i: int) -> None:
        text: str | None = None
        try:
            user = await build_user(i)
            async with sem:
                if abort.reason:
                    raise GenerationError("Not generated: the job stopped after an account-level error.")
                result = await llm.generate(system, user, effort=effort)
            text = result.text
            for key, val in (("input", result.input_tokens), ("output", result.output_tokens),
                             ("cache_read", result.cache_read), ("cache_write", result.cache_write),
                             ("requests", 1)):
                job.usage[key] += val
            job.record_claude(result, simulated=result.simulated)
            job.outputs[pane][i] = text
            store.publish(job, {"type": "item", "pane": pane, "seg": i, "text": text, "usage": job.usage,
                                "cost": job.cost_summary()})
        except GenerationError as e:
            if e.fatal and not abort.reason:
                abort.reason = str(e)
            job.errors[pane][i] = str(e)
            store.publish(job, {"type": "item_error", "pane": pane, "seg": i, "error": str(e)})
        except Exception as e:  # noqa: BLE001
            log.exception("%s line %d failed", pane, i)
            job.errors[pane][i] = f"Unexpected error: {e}"
            store.publish(job, {"type": "item_error", "pane": pane, "seg": i, "error": job.errors[pane][i]})
        finally:
            if on_result:
                on_result(i, text)

    await one(0)
    await asyncio.gather(*(one(i) for i in range(1, len(job.segments))))

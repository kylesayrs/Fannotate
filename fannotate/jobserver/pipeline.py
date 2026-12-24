"""The job pipeline: source → segments → translation → annotation, streamed line by line."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from pathlib import Path

from ..config import Settings
from . import prompts
from .budget import Budget, LimitReached, estimate_call, estimate_job, estimate_tokens
from .jobs import Job, JobStore
from .generate import STT_LANGUAGE, SourceGenerationError, augment_prompt, generate_source, make_plan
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


def _read_text(path: Path, max_chars: int) -> str:
    if path.stat().st_size > max_chars * 4 + 4:  # no encoding uses more than 4 bytes per character
        raise PipelineError(f"Text is too long (limit {max_chars:,} characters).")
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-16"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


async def run_job(job: Job, store: JobStore, llm: LLM, settings: Settings, budget: Budget | None = None) -> None:
    """Run the whole pipeline. Without a `budget`, nothing limits what it spends."""

    def heard(seconds: float) -> None:
        # Called with the audio's length just before it is transcribed.
        if budget and not settings.fake_stt:
            cost = seconds / 60 * settings.stt_usd_per_minute
            budget.check(job, cost)
            budget.charge(job, "speech", seconds / 60, cost)

    job.status = "running"
    try:
        # 0. Generated source (Gemini Notebook), which then goes through the pipeline like an upload
        if job.generation is not None:
            await create_source(job, store, llm, settings, budget)

        # 1. Segments
        if job.kind == "audio":
            _stage(store, job, "transcribing", "Transcribing audio…")
            segments, language = await transcribe(
                Path(job.media_path), job.source_language, settings, on_duration=heard)
            job.detected_language = language
        else:
            _stage(store, job, "segmenting", "Splitting text into lines…")
            text = _read_text(store.dir(job) / "source.txt", settings.max_text_chars)
            if len(text) > settings.max_text_chars:
                raise PipelineError(f"Text is too long ({len(text):,} characters; limit {settings.max_text_chars:,}).")
            segments = segment_text(text)
        if not segments:
            raise PipelineError("No speech was recognised." if job.kind == "audio" else "The text is empty.")
        if len(segments) > settings.max_lines:
            raise PipelineError(f"The source has too many lines ({len(segments):,}; limit {settings.max_lines:,}).")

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
            },
            save_now=True,
        )

        # 2. Line-by-line generation
        if job.panes:
            if budget and not settings.fake_llm:
                budget.check(job, estimate_job(settings.model, job.panes, segments))
            _stage(store, job, "generating", "Generating " + " and ".join(job.panes) + "…")
            await generate(job, store, llm, settings, budget)

        job.status = "done"
        _stage(store, job, "done", "Done")
        store.publish(job, {"type": "done", "usage": job.usage}, save_now=True)
    except (PipelineError, TranscriptionError, SourceGenerationError, LimitReached) as e:
        fail(store, job, str(e))
    except Exception:  # noqa: BLE001
        log.exception("job %s failed", job.id)
        fail(store, job, "Something went wrong while processing this job.")


async def create_source(
    job: Job, store: JobStore, llm: LLM, settings: Settings, budget: Budget | None = None
) -> None:
    gen = job.generation
    _stage(store, job, "planning", "Planning the generation…")
    language, level = gen.get("language", ""), gen.get("level", "")
    with _hold(budget, job, 0.0 if settings.fake_llm else 0.03):
        plan, result = await make_plan(gen["prompt"], gen.get("research", "auto"), llm, settings, language)
        if result is not None:
            _add_usage(job, result, budget)
    gen["plan"] = plan.to_dict()
    gen["instructions"] = augment_prompt(gen["prompt"], language, level)  # kept so it can be inspected
    job.filename = plan.title
    store.publish(job, {"type": "generation", "generation": gen, "filename": job.filename}, save_now=True)

    path = await generate_source(
        gen["prompt"], job.kind, plan, store.dir(job), settings,
        lambda message: _stage(store, job, "creating", message),
        gen["instructions"],
    )
    if job.kind == "audio":
        job.media_path = str(path)
        job.media_type = "audio/mp4"
        if not job.source_language:
            job.source_language = STT_LANGUAGE.get(plan.language, "")
    store.publish(job, {"type": "status", "status": job.status, "stage": "created", "message": "Source ready"},
                  save_now=True)


def _hold(budget: Budget | None, job: Job, usd: float):
    return budget.hold(job, usd) if budget else nullcontext()


def _add_usage(job: Job, result, budget: Budget | None) -> None:
    if budget:
        budget.charge(job, "claude", 1, result.cost_usd)
    for key, val in (("input", result.input_tokens), ("output", result.output_tokens),
                     ("cache_read", result.cache_read), ("cache_write", result.cache_write), ("requests", 1)):
        job.usage[key] += val


def fail(store: JobStore, job: Job, message: str) -> None:
    job.status, job.stage, job.message = "error", "error", message
    store.publish(job, {"type": "error", "message": message}, save_now=True)


async def generate(
    job: Job, store: JobStore, llm: LLM, settings: Settings, budget: Budget | None = None
) -> None:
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
                     settings.translation_effort, on_translation, budget=budget)
        )
    else:
        for f in translations:
            f.set_result(None)

    if "annotation" in job.panes:
        system = prompts.annotation_system(
            segments, job.kind, job.annotation_language or job.target_language, job.context,
            has_translation=want_translation,
        )

        async def annotation_user(i: int) -> str:
            # Waits for this line's translation only, so both panes stream side by side.
            translation = await translations[i]
            return prompts.annotation_user(segments[i], translation, job.target_language)

        tasks.append(
            run_pane(job, store, llm, asyncio.Semaphore(settings.concurrency), abort, "annotation", system, annotation_user,
                     settings.annotation_effort, budget=budget)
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
    *,
    budget: Budget | None = None,
) -> None:
    """Generate one pane line by line.

    The first line runs alone so its request writes the prompt cache; the rest then fan out
    concurrently and read it. (Requests sent before the first one has written the cache all miss.)
    `build_user` is the hook for future conditional generation: it may await other lines' outputs.
    A fatal error (auth, billing, a spending limit) on any line sets `abort`, and lines not yet sent are skipped.
    """

    fake = getattr(getattr(llm, "settings", None), "fake_llm", False)
    estimate = estimate_call(llm.settings.model, pane, estimate_tokens(system)) if budget and not fake else 0.0

    async def one(i: int) -> None:
        text: str | None = None
        try:
            user = await build_user(i)
            async with sem:
                if abort.reason:
                    raise GenerationError("Not generated: the job was stopped.")
                with _hold(budget, job, estimate):
                    try:
                        result = await llm.generate(system, user, effort=effort)
                    except GenerationError as e:
                        if e.result:
                            _add_usage(job, e.result, budget)
                        raise
                    _add_usage(job, result, budget)
            text = result.text
            job.outputs[pane][i] = text
            store.publish(job, {"type": "item", "pane": pane, "seg": i, "text": text, "usage": job.usage})
        except (GenerationError, LimitReached) as e:
            if (isinstance(e, LimitReached) or e.fatal) and not abort.reason:
                abort.reason = str(e)
            job.errors[pane][i] = str(e)
            store.publish(job, {"type": "item_error", "pane": pane, "seg": i, "error": str(e)})
        except Exception:  # noqa: BLE001
            log.exception("%s line %d failed", pane, i)
            job.errors[pane][i] = "Something went wrong on this line."
            store.publish(job, {"type": "item_error", "pane": pane, "seg": i, "error": job.errors[pane][i]})
        finally:
            if on_result:
                on_result(i, text)

    await one(0)
    await asyncio.gather(*(one(i) for i in range(1, len(job.segments))))

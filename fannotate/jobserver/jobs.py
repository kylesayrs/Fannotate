"""Job state, an append-only event log per job, and on-disk persistence."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import pricing
from .segment import Segment

log = logging.getLogger(__name__)

LLM_PANES = ("translation", "annotation")


@dataclass
class Job:
    id: str
    kind: str  # "audio" | "text"
    filename: str
    panes: list[str]  # LLM panes requested: subset of LLM_PANES
    target_language: str
    source_language: str
    context: str
    created: float = field(default_factory=time.time)
    status: str = "queued"  # queued | running | done | error
    stage: str = "queued"
    message: str = ""
    media_path: str | None = None
    media_type: str | None = None
    detected_language: str | None = None
    segments: list[Segment] = field(default_factory=list)
    outputs: dict[str, list[str | None]] = field(default_factory=dict)
    errors: dict[str, list[str | None]] = field(default_factory=dict)
    usage: dict[str, int] = field(
        default_factory=lambda: {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "requests": 0}
    )
    # Billable usage by service, for cost reporting (see pricing.compute_cost):
    #   claude: {price key (model): {input, output, cache_read, cache_write_5m, cache_write_1h, requests}}
    #   stt:    {"<strategy>/<model>": {model, strategy, seconds (billed), requests}}
    #   simulated: True if any of it came from FANNOTATE_FAKE_LLM / FANNOTATE_FAKE_STT
    billing: dict[str, Any] = field(default_factory=pricing.empty_billing)

    # runtime only
    events: list[dict] = field(default_factory=list, repr=False)
    _signal: asyncio.Event = field(default_factory=asyncio.Event, repr=False)

    @property
    def finished(self) -> bool:
        return self.status in ("done", "error")

    def record_claude(self, result: Any, *, simulated: bool = False) -> None:
        """Add one Messages API response's usage (an llm.Result)."""
        prompt = result.input_tokens + result.cache_read + result.cache_write
        key = pricing.claude_price_key(result.model or "unknown", prompt)
        u = self.billing["claude"].setdefault(
            key, {"input": 0, "output": 0, "cache_read": 0, "cache_write_5m": 0, "cache_write_1h": 0, "requests": 0}
        )
        u["input"] += result.input_tokens
        u["output"] += result.output_tokens
        u["cache_read"] += result.cache_read
        u["cache_write_5m"] += result.cache_write - result.cache_write_1h
        u["cache_write_1h"] += result.cache_write_1h
        u["requests"] += 1
        self.billing["simulated"] = self.billing.get("simulated", False) or simulated

    def record_stt(self, strategy: str, model: str, seconds: float, requests: int, *, simulated: bool = False) -> None:
        u = self.billing["stt"].setdefault(
            f"{strategy}/{model}", {"model": model, "strategy": strategy, "seconds": 0, "requests": 0}
        )
        u["seconds"] += seconds
        u["requests"] += requests
        self.billing["simulated"] = self.billing.get("simulated", False) or simulated

    def cost_summary(self) -> dict[str, Any]:
        """Total dollar cost so far, for the views; the itemised version is pricing.compute_cost."""
        return {"total": pricing.total_cost(self.billing), "simulated": bool(self.billing.get("simulated"))}

    def snapshot(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "filename": self.filename,
            "panes": self.panes,
            "target_language": self.target_language,
            "source_language": self.source_language,
            "context": self.context,
            "created": self.created,
            "status": self.status,
            "stage": self.stage,
            "message": self.message,
            "has_media": self.media_path is not None,
            "detected_language": self.detected_language,
            "segments": [s.to_dict() for s in self.segments],
            "outputs": self.outputs,
            "errors": self.errors,
            "usage": self.usage,
            "billing": self.billing,
            "cost": self.cost_summary(),
        }

    def to_disk(self) -> dict[str, Any]:
        d = self.snapshot()
        d.pop("has_media")
        d.pop("cost")
        d["media_path"] = self.media_path
        d["media_type"] = self.media_type
        return d

    @classmethod
    def from_disk(cls, d: dict[str, Any]) -> "Job":
        segments = [Segment.from_dict(s) for s in d.pop("segments", [])]
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__ and not k.startswith("_")}
        job = cls(**known)
        job.segments = segments
        return job


class JobStore:
    def __init__(self, root: Path):
        self.root = root / "jobs"
        self.root.mkdir(parents=True, exist_ok=True)
        self.jobs: dict[str, Job] = {}
        self._save_handles: dict[str, asyncio.TimerHandle] = {}
        self._load()

    # --- lifecycle -------------------------------------------------------
    def _load(self) -> None:
        for path in self.root.glob("*/job.json"):
            try:
                job = Job.from_disk(json.loads(path.read_text()))
            except Exception:  # noqa: BLE001
                log.exception("could not load %s", path)
                continue
            if not job.finished:
                job.status, job.stage = "error", "error"
                job.message = "Interrupted: the job server restarted while this job was running."
                self._write(job)
            self.jobs[job.id] = job

    def create(self, **kwargs: Any) -> Job:
        job = Job(id=uuid.uuid4().hex[:12], **kwargs)
        self.dir(job).mkdir(parents=True, exist_ok=True)
        self.jobs[job.id] = job
        self._write(job)
        return job

    def get(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    def dir(self, job: Job) -> Path:
        return self.root / job.id

    # --- events ----------------------------------------------------------
    def publish(self, job: Job, event: dict[str, Any], *, save_now: bool = False) -> None:
        job.events.append(event)
        job._signal.set()
        job._signal = asyncio.Event()
        if save_now:
            self._write(job)
        else:
            self._schedule_save(job)

    async def wait(self, job: Job, seen: int, timeout: float) -> bool:
        """Wait until the job has more than `seen` events. Returns False on timeout."""
        if len(job.events) > seen:
            return True
        signal = job._signal
        try:
            await asyncio.wait_for(signal.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    # --- persistence -----------------------------------------------------
    def _schedule_save(self, job: Job) -> None:
        if job.id in self._save_handles:
            return
        loop = asyncio.get_running_loop()

        def run() -> None:
            self._save_handles.pop(job.id, None)
            self._write(job)

        self._save_handles[job.id] = loop.call_later(1.0, run)

    def _write(self, job: Job) -> None:
        handle = self._save_handles.pop(job.id, None)
        if handle:
            handle.cancel()
        path = self.dir(job) / "job.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(job.to_disk(), ensure_ascii=False))
        tmp.replace(path)

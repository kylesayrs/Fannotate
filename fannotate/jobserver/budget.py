"""Spending and usage limits, checked before every billable call.

Costs come from the token counts and audio lengths of each call and are added to the usage ledger as they happen.
Calls in flight are held against the limits at their estimated cost, so parallel calls can't all slip under
a nearly used-up limit. An estimate can be low, so a limit can be passed by a few calls' worth: the
provider-side limits in docs/DEPLOY.md are the hard stop.
"""

from __future__ import annotations

import shutil
from collections import defaultdict
from contextlib import contextmanager

from ..config import Settings
from ..db import Database, User, today
from .jobs import Job
from .segment import Segment

# US dollars per million tokens: input, output, cache read, 5-minute cache write.
# https://platform.claude.com/docs/en/about-claude/pricing
PRICES = {
    "claude-fable-5-2": (8, 40, 0.20, 10),
    "claude-fable-5": (10, 50, 1.0, 12.5),  # also 5.1, whose cache reads are cheaper
    "claude-opus-5-6": (4, 20, 0.20, 5),
    "claude-opus-5-5": (4, 20, 0.20, 5),
    "claude-opus": (5, 25, 0.50, 6.25),
    "claude-sonnet-5-6": (2, 10, 0.10, 2.5),
    "claude-sonnet-5-5": (2, 10, 0.10, 2.5),
    "claude-sonnet-5": (2, 10, 0.20, 2.5),
    "claude-sonnet": (3, 15, 0.30, 3.75),
    "claude-haiku-5-5": (0.5, 2.5, 0.05, 0.625),  # the price above 100K-token prompts
    "claude-haiku": (1, 5, 0.10, 1.25),
}
UNKNOWN_MODEL = (10, 50, 1.0, 12.5)  # the dearest, so an unlisted model is never under-counted


def claude_cost(model: str, input_: int = 0, output: int = 0, cache_read: int = 0, cache_write: int = 0) -> float:
    prefix = max((p for p in PRICES if model.startswith(p)), key=len, default=None)
    i, o, r, w = PRICES[prefix] if prefix else UNKNOWN_MODEL
    return (input_ * i + output * o + cache_read * r + cache_write * w) / 1e6


# Output tokens per line, thinking included, measured on real jobs (34 and 365) and rounded up.
OUTPUT_TOKENS = {"translation": 60, "annotation": 400}


def estimate_tokens(text: str) -> int:
    ascii_ = sum(c < "\x80" for c in text)
    return int(ascii_ / 3.5 + (len(text) - ascii_) * 1.2) + 1


def estimate_call(model: str, pane: str, prompt_tokens: int) -> float:
    return claude_cost(model, 150, OUTPUT_TOKENS[pane], prompt_tokens)


def estimate_job(model: str, panes: list[str], segments: list[Segment]) -> float:
    prompt = 600 + sum(estimate_tokens(s.text) + 5 for s in segments)
    return sum(len(segments) * estimate_call(model, p, prompt) + claude_cost(model, cache_write=prompt) for p in panes)


class LimitReached(Exception):
    """A limit was hit. The message is shown to the user."""


class Budget:
    def __init__(self, db: Database, settings: Settings):
        self.db = db
        self.settings = settings
        self._held: dict[str, float] = defaultdict(float)  # by "user:<id>", "job:<id>" and "total"

    # --- starting a job --------------------------------------------------
    def admit(self, user: User, active_jobs: int, generation: bool) -> None:
        """Raise LimitReached if the user can't start a job now; otherwise count it."""
        s, db = self.settings, self.db
        if active_jobs >= s.user_active_jobs:
            raise LimitReached(f"You already have {active_jobs} jobs running. Wait for one to finish.")
        if db.count_today("job", user.id) >= s.user_daily_jobs:
            raise LimitReached(f"You've reached the limit of {s.user_daily_jobs} jobs a day. Try again tomorrow.")
        if generation:
            if db.count_today("generation", user.id) >= s.user_daily_generations:
                raise LimitReached(f"You've reached the limit of {s.user_daily_generations} generated sources a day.")
            if db.count_today("generation") >= s.total_daily_generations:
                raise LimitReached("Today's limit on generated sources has been reached. Try again tomorrow.")
        self._check(user.id, None, 0.01)
        if shutil.disk_usage(s.data_dir).free < s.min_free_disk_mb * 2**20:
            raise LimitReached("The server is low on disk space. Please tell the administrator.")
        db.add_usage(user.id, "job", 1)
        if generation:
            db.add_usage(user.id, "generation", 1)

    # --- spending --------------------------------------------------------
    def _check(self, user_id: str, job: Job | None, usd: float) -> None:
        s, db, day = self.settings, self.db, today()
        user = db.user(user_id)
        if user is None or not user.enabled:
            raise LimitReached("This account is disabled.")
        limit = s.user_monthly_usd if user.monthly_usd is None else user.monthly_usd
        if job is not None and job.cost_usd + self._held.get(f"job:{job.id}", 0) + usd > s.job_usd:
            raise LimitReached(f"This job is too large: it would cost more than the ${s.job_usd:g} limit for one job. "
                               "Use a shorter source or fewer panes.")
        if db.spent(day[:7], user_id) + self._held.get(f"user:{user_id}", 0) + usd > limit:
            raise LimitReached("This would go over your monthly usage limit, which resets on the 1st (UTC).")
        if db.spent(day) + self._held.get("total", 0) + usd > s.total_daily_usd:
            raise LimitReached("The service has reached its daily usage limit. Try again tomorrow.")
        if db.spent(day[:7]) + self._held.get("total", 0) + usd > s.total_monthly_usd:
            raise LimitReached("The service has reached its monthly usage limit.")

    def check(self, job: Job, usd: float) -> None:
        """Raise LimitReached if spending `usd` more on this job would pass a limit."""
        self._check(job.owner, job, usd)

    @contextmanager
    def hold(self, job: Job, usd: float):
        """Check `usd`, and count it as spent until the block ends. Charge the real cost inside the block."""
        self.check(job, usd)
        keys = (f"job:{job.id}", f"user:{job.owner}", "total")
        for k in keys:
            self._held[k] += usd
        try:
            yield
        finally:
            for k in keys:
                self._held[k] -= usd
                if self._held[k] < 1e-9:
                    del self._held[k]

    def charge(self, job: Job, service: str, amount: float, usd: float) -> None:
        job.cost_usd += usd
        self.db.add_usage(job.owner, service, amount, usd)

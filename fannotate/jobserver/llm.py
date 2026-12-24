"""Claude calls."""

from __future__ import annotations

import asyncio
import logging
import os
import random
from dataclasses import dataclass

import anthropic

from ..config import Settings
from .budget import claude_cost

log = logging.getLogger(__name__)


class GenerationError(Exception):
    def __init__(self, message: str, *, fatal: bool = False, result: "Result | None" = None):
        super().__init__(message)
        self.result = result  # what the failed call used, when it was billed anyway
        # fatal: the account or request setup is wrong (auth, billing, unknown model), so every
        # other line would fail the same way. The pipeline stops instead of sending them.
        self.fatal = fatal


def _is_fatal(e: anthropic.APIStatusError) -> bool:
    msg = str(e.message).lower()
    return e.status_code in (401, 403, 404) or "credit balance" in msg or "billing" in msg


@dataclass
class Result:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cost_usd: float = 0.0


def _cost(resp) -> float:
    """What the response cost. A refusal answered by a fallback model has one usage entry per attempt."""
    attempts = getattr(resp.usage, "iterations", None) or [resp.usage]
    return sum(
        claude_cost(getattr(u, "model", None) or resp.model, u.input_tokens or 0, u.output_tokens or 0,
                    u.cache_read_input_tokens or 0, u.cache_creation_input_tokens or 0)
        for u in attempts
    )


# Credentials come only from the Anthropic CLI profile (`ant auth login`). The SDK checks these
# variables before the profile, so they are removed rather than allowed to take precedence.
_ENV_CREDENTIALS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def make_client() -> anthropic.AsyncAnthropic:
    for name in _ENV_CREDENTIALS:
        if os.environ.pop(name, None) is not None:
            log.warning("Ignoring %s: Fannotate authenticates only through the `ant` CLI profile.", name)
    return anthropic.AsyncAnthropic(max_retries=4)


class LLM:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.client = None if settings.fake_llm else make_client()

    async def generate(self, system: str, user: str, *, effort: str, max_tokens: int = 8000) -> Result:
        if self.settings.fake_llm:
            return await self._fake(system, user)

        params = dict(
            model=self.settings.model,
            max_tokens=max_tokens,
            # Explicit breakpoint: the system prompt is identical for every line of a pane.
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user}],
            thinking={"type": "adaptive"},
            output_config={"effort": effort},
        )
        try:
            if self.settings.fallbacks:
                resp = await self.client.beta.messages.create(
                    **params, betas=["server-side-fallback-2026-07-01"], fallbacks="default"
                )
            else:
                resp = await self.client.messages.create(**params)
        except anthropic.APIStatusError as e:
            # The details (organization, billing, request ids) are for the log, not for whoever is using the site.
            log.error("Claude API error %s: %s", e.status_code, e.message)
            fatal = _is_fatal(e)
            message = "The annotation service is unavailable. Please tell the administrator." if fatal else (
                f"The annotation service returned an error ({e.status_code}).")
            raise GenerationError(message, fatal=fatal) from e
        except anthropic.APIConnectionError as e:
            log.error("Could not reach the Claude API: %s", e)
            raise GenerationError("Could not reach the annotation service.", fatal=True) from e

        u = resp.usage
        text = "".join(b.text for b in resp.content if b.type == "text").strip()
        result = Result(
            text=text,
            input_tokens=u.input_tokens or 0,
            output_tokens=u.output_tokens or 0,
            cache_read=getattr(u, "cache_read_input_tokens", 0) or 0,
            cache_write=getattr(u, "cache_creation_input_tokens", 0) or 0,
            cost_usd=_cost(resp),
        )
        if resp.stop_reason == "refusal":
            raise GenerationError("The model declined to process this line.", result=result)
        if resp.stop_reason == "max_tokens" and not text:
            raise GenerationError("Ran out of output tokens.", result=result)
        return result

    async def _fake(self, system: str, user: str) -> Result:
        """Offline stand-in for development: echoes the line after a short delay."""
        await asyncio.sleep(random.uniform(0.2, 0.8))
        line = user.split("\n", 1)[1].split("\n\n", 1)[0] if "\n" in user else user
        if system.startswith("You are translating"):
            return Result(text=f"⟨translated⟩ {line}")
        return Result(
            text=f"**Fake annotation.** This line says *{line[:60]}*.\n- Set `FANNOTATE_FAKE_LLM=0` for real output."
        )

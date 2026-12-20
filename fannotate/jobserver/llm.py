"""Claude calls."""

from __future__ import annotations

import asyncio
import logging
import os
import random
from dataclasses import dataclass

import anthropic

from ..config import Settings

log = logging.getLogger(__name__)


class GenerationError(Exception):
    def __init__(self, message: str, *, fatal: bool = False):
        super().__init__(message)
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
    cache_write: int = 0  # all cache writes; cache_write_1h of them were written to the 1-hour cache
    cache_write_1h: int = 0
    model: str = ""  # the model that served the request (may differ with server-side fallbacks)
    simulated: bool = False  # synthetic usage from FANNOTATE_FAKE_LLM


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
            raise GenerationError(f"API error {e.status_code}: {e.message}", fatal=_is_fatal(e)) from e
        except anthropic.APIConnectionError as e:
            raise GenerationError(f"Could not reach the Claude API: {e}", fatal=True) from e

        if resp.stop_reason == "refusal":
            raise GenerationError("The model declined to process this line.")
        text = "".join(b.text for b in resp.content if b.type == "text").strip()
        if resp.stop_reason == "max_tokens" and not text:
            raise GenerationError("Ran out of output tokens.")

        u = resp.usage
        creation = getattr(u, "cache_creation", None)
        return Result(
            text=text,
            input_tokens=u.input_tokens or 0,
            output_tokens=u.output_tokens or 0,
            cache_read=getattr(u, "cache_read_input_tokens", 0) or 0,
            cache_write=getattr(u, "cache_creation_input_tokens", 0) or 0,
            cache_write_1h=(getattr(creation, "ephemeral_1h_input_tokens", 0) or 0) if creation else 0,
            model=getattr(resp, "model", None) or self.settings.model,
        )

    async def _fake(self, system: str, user: str) -> Result:
        """Offline stand-in for development: echoes the line after a short delay.

        Usage is synthetic (about four characters per token, every call a cache hit) so the cost
        display has something to show; jobs run this way are marked as simulated.
        """
        await asyncio.sleep(random.uniform(0.2, 0.8))
        line = user.split("\n", 1)[1].split("\n\n", 1)[0] if "\n" in user else user
        if system.startswith("You are translating"):
            text = f"⟨translated⟩ {line}"
        else:
            text = f"**Fake annotation.** This line says *{line[:60]}*.\n- Set `FANNOTATE_FAKE_LLM=0` for real output."
        return Result(
            text=text,
            input_tokens=len(user) // 4 + 1,
            output_tokens=len(text) // 4 + 1,
            cache_read=len(system) // 4,
            model=self.settings.model,
            simulated=True,
        )

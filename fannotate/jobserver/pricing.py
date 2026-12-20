"""Service prices and per-job cost computation.

Everything that needs updating when prices change is in the two tables below. All prices are list
prices in USD; negotiated discounts, free tiers and taxes are not modelled.
"""

from __future__ import annotations

import math
from typing import Any

PRICES_AS_OF = "2026-12-20"

# --------------------------------------------------------------------------- Claude
# USD per million tokens (MTok).
# Source: https://platform.claude.com/docs/en/about-claude/pricing ("Model pricing"), read 2026-12-20.
# Standard (global) routing, no Batch API, no fast mode. cache_write_5m / cache_write_1h are the
# 5-minute and 1-hour prompt-cache write prices; cache_read is "Cache hits and refreshes".
CLAUDE_PRICES: dict[str, dict[str, float]] = {
    # model id                       input   5m write  1h write  cache read  output
    "claude-fable-5-2":   {"input": 8.00, "cache_write_5m": 10.00, "cache_write_1h": 16.00, "cache_read": 0.20, "output": 40.00},
    "claude-mythos-5-2":  {"input": 8.00, "cache_write_5m": 10.00, "cache_write_1h": 16.00, "cache_read": 0.20, "output": 40.00},
    "claude-fable-5-1":   {"input": 10.00, "cache_write_5m": 12.50, "cache_write_1h": 20.00, "cache_read": 0.25, "output": 50.00},
    "claude-mythos-5-1":  {"input": 10.00, "cache_write_5m": 12.50, "cache_write_1h": 20.00, "cache_read": 0.25, "output": 50.00},
    "claude-fable-5":     {"input": 10.00, "cache_write_5m": 12.50, "cache_write_1h": 20.00, "cache_read": 1.00, "output": 50.00},
    "claude-mythos-5":    {"input": 10.00, "cache_write_5m": 12.50, "cache_write_1h": 20.00, "cache_read": 1.00, "output": 50.00},
    "claude-opus-5-5":    {"input": 4.00, "cache_write_5m": 5.00, "cache_write_1h": 8.00, "cache_read": 0.20, "output": 20.00},
    "claude-opus-5":      {"input": 5.00, "cache_write_5m": 6.25, "cache_write_1h": 10.00, "cache_read": 0.50, "output": 25.00},
    "claude-opus-4-8":    {"input": 5.00, "cache_write_5m": 6.25, "cache_write_1h": 10.00, "cache_read": 0.50, "output": 25.00},
    "claude-opus-4-7":    {"input": 5.00, "cache_write_5m": 6.25, "cache_write_1h": 10.00, "cache_read": 0.50, "output": 25.00},
    "claude-opus-4-6":    {"input": 5.00, "cache_write_5m": 6.25, "cache_write_1h": 10.00, "cache_read": 0.50, "output": 25.00},
    "claude-opus-4-5":    {"input": 5.00, "cache_write_5m": 6.25, "cache_write_1h": 10.00, "cache_read": 0.50, "output": 25.00},
    "claude-sonnet-5-5":  {"input": 2.00, "cache_write_5m": 2.50, "cache_write_1h": 4.00, "cache_read": 0.10, "output": 10.00},
    "claude-sonnet-5":    {"input": 2.00, "cache_write_5m": 2.50, "cache_write_1h": 4.00, "cache_read": 0.20, "output": 10.00},
    "claude-sonnet-4-6":  {"input": 3.00, "cache_write_5m": 3.75, "cache_write_1h": 6.00, "cache_read": 0.30, "output": 15.00},
    "claude-sonnet-4-5":  {"input": 3.00, "cache_write_5m": 3.75, "cache_write_1h": 6.00, "cache_read": 0.30, "output": 15.00},
    # Haiku 5.5 is priced per request by prompt length (input + cache reads + cache writes).
    "claude-haiku-5-5":   {"input": 0.10, "cache_write_5m": 0.125, "cache_write_1h": 0.20, "cache_read": 0.01, "output": 0.50},
    "claude-haiku-5-5 (prompt > 100k)":
                          {"input": 0.50, "cache_write_5m": 0.625, "cache_write_1h": 1.00, "cache_read": 0.05, "output": 2.50},
    "claude-haiku-4-5":   {"input": 1.00, "cache_write_5m": 1.25, "cache_write_1h": 2.00, "cache_read": 0.10, "output": 5.00},
}
HAIKU_LONG_PROMPT = 100_000  # tokens; claude-haiku-5-5 requests above this use the "(prompt > 100k)" row

# --------------------------------------------------------------------------- Google Speech-to-Text v2
# USD per minute of audio, billed per second; each request is rounded up to a whole second.
# Source: https://cloud.google.com/speech-to-text/pricing (V2, "Standard" recognition, first tier
# 0-500,000 min/month), read 2026-12-20. Chirp models are "Standard" models there. Fannotate does not
# use dynamic batch ($0.003/min) and the volume discounts above 500k min/month are not modelled.
STT_PRICES_PER_MINUTE: dict[str, float] = {
    "chirp_3": 0.016,
    "chirp_2": 0.016,
    "chirp": 0.016,
}
STT_DEFAULT_PER_MINUTE = 0.016  # standard tier, for models not listed above

CLAUDE_TOKEN_TYPES = (
    ("input", "Input tokens"),
    ("cache_write_5m", "Cache write tokens (5 min)"),
    ("cache_write_1h", "Cache write tokens (1 h)"),
    ("cache_read", "Cache read tokens"),
    ("output", "Output tokens (incl. thinking)"),
)


def claude_price_key(model: str, prompt_tokens: int) -> str:
    """The CLAUDE_PRICES row a request is billed under."""
    if model == "claude-haiku-5-5" and prompt_tokens > HAIKU_LONG_PROMPT:
        return "claude-haiku-5-5 (prompt > 100k)"
    return model


def billed_seconds(seconds: float) -> int:
    """Google rounds each request up to the next whole second."""
    return max(0, math.ceil(round(seconds, 6)))


def empty_billing() -> dict[str, Any]:
    return {"claude": {}, "stt": {}, "simulated": False}


def compute_cost(billing: dict[str, Any]) -> dict[str, Any]:
    """Itemised cost of a job's recorded usage (see Job.billing)."""
    lines: list[dict[str, Any]] = []
    unpriced: list[str] = []

    for key, u in sorted((billing.get("claude") or {}).items()):
        prices = CLAUDE_PRICES.get(key)
        if prices is None:
            unpriced.append(key)
        for field, label in CLAUDE_TOKEN_TYPES:
            qty = u.get(field, 0) or 0
            if not qty:
                continue
            rate = prices[field] if prices else None
            lines.append({
                "service": "Claude", "model": key, "item": label, "quantity": qty, "unit": "tokens",
                "rate": rate, "rate_unit": "$ / MTok",
                "cost": qty * rate / 1_000_000 if rate is not None else None,
                "requests": u.get("requests", 0),
            })

    for key, u in sorted((billing.get("stt") or {}).items()):
        model = u.get("model") or key.rsplit("/", 1)[-1]
        rate = STT_PRICES_PER_MINUTE.get(model, STT_DEFAULT_PER_MINUTE)
        secs = u.get("seconds", 0) or 0
        lines.append({
            "service": "Google Speech-to-Text v2", "model": key, "item": "Audio (billed per second)",
            "quantity": secs, "unit": "seconds", "rate": rate, "rate_unit": "$ / min",
            "cost": secs / 60 * rate, "requests": u.get("requests", 0),
        })

    services: dict[str, float] = {}
    for line in lines:
        services[line["service"]] = services.get(line["service"], 0.0) + (line["cost"] or 0.0)
    return {
        "currency": "USD",
        "total": sum(services.values()),
        "services": services,
        "lines": lines,
        "unpriced_models": unpriced,
        "simulated": bool(billing.get("simulated")),
        "prices_as_of": PRICES_AS_OF,
        "sources": {
            "Claude": "https://platform.claude.com/docs/en/about-claude/pricing",
            "Google Speech-to-Text v2": "https://cloud.google.com/speech-to-text/pricing",
        },
    }


def total_cost(billing: dict[str, Any] | None) -> float:
    return compute_cost(billing or empty_billing())["total"]

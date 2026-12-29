"""AI provider adapter — Venice (chat) — and the gateway's price estimates.

This makes the actual HTTP call to the AI provider. The gateway route
calls it after token gating has been verified.
"""

import logging
import os
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)

# ── Response Types ───────────────────────────────────────────────────


@dataclass
class AIResponse:
    content: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float


# ── Cost Estimation ──────────────────────────────────────────────────

# Venice AI pricing (per 1M tokens), from https://api.venice.ai/api/v1/models on 2026-12-29.
# Venice no longer lists kimi-k2-5: it answers that name with kimi-k2-6, at kimi-k2-6's price.
VENICE_COST_PER_1M_INPUT = 0.75
VENICE_COST_PER_1M_OUTPUT = 3.50

# OpenAI TTS pricing (per 1M characters). Spiritus prices its own speech with this.
TTS_COST_PER_1M_CHARS = {"tts-1": 15.0, "tts-1-hd": 30.0, "gpt-4o-mini-tts": 12.0}


def estimate_chat_cost(input_tokens: int, output_tokens: int) -> float:
    return (input_tokens * VENICE_COST_PER_1M_INPUT / 1_000_000) + (
        output_tokens * VENICE_COST_PER_1M_OUTPUT / 1_000_000
    )


def estimate_tts_cost(characters: int, model: str = "tts-1-hd") -> float:
    rate = TTS_COST_PER_1M_CHARS.get(model, 30.0)
    return characters * rate / 1_000_000


def estimate_chat_tokens_from_prompt(prompt: str, messages: list[dict] | None) -> int:
    """Rough pre-call estimate for token gating. ~4 chars per token."""
    if messages:
        total_chars = sum(len(str(m.get("content", ""))) for m in messages)
    else:
        total_chars = len(prompt)
    return max(total_chars // 4, 10)


# ── Venice AI (Chat Completions) ─────────────────────────────────────

VENICE_API_URL = "https://api.venice.ai/api/v1/chat/completions"
VENICE_DEFAULT_MODEL = "kimi-k2-5"


async def call_venice(
    messages: list[dict],
    model: str | None = None,
    max_tokens: int = 4096,
) -> AIResponse:
    """Call Venice AI chat completion API."""
    api_key = os.environ.get("VENICE_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("VENICE_API_KEY not set")

    model = model or VENICE_DEFAULT_MODEL

    async with httpx.AsyncClient(timeout=120) as client:
        response = await client.post(
            VENICE_API_URL,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": model,
                "max_tokens": max_tokens,
                "messages": messages,
            },
        )
        response.raise_for_status()
        data = response.json()

    choice = data["choices"][0]["message"]["content"]
    usage = data.get("usage", {})
    input_tokens = usage.get("prompt_tokens", 0)
    output_tokens = usage.get("completion_tokens", 0)
    cost = estimate_chat_cost(input_tokens, output_tokens)

    return AIResponse(
        content=choice,
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost,
    )

"""AI Gateway routes — token-gated proxy to AI providers.

Browser-side callers (ZugaExtension, ZugaLife onboarding) hit these endpoints.
Every call: authenticate → estimate cost → can_spend (wallet + monthly cap, then the
daily AI budget) → call provider → record_spend + charge → respond.

Endpoints:
    POST /api/ai/chat   — Text completion (Venice AI)
    GET  /api/ai/models — Available models and estimated costs
"""

import logging

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from core.auth.middleware import get_current_user
from core.auth.models import CurrentUser
from core.credits.manager import (
    can_spend,
    dollars_to_tokens,
    get_balance,
    record_spend,
    try_spend,
)
from core.gateway.providers import (
    VENICE_COST_PER_1M_INPUT,
    VENICE_COST_PER_1M_OUTPUT,
    VENICE_DEFAULT_MODEL,
    call_venice,
    estimate_chat_cost,
    estimate_chat_tokens_from_prompt,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["ai-gateway"])

# One model is sold (hm-#1472), because there is one price: every call is billed at
# the kimi-k2-5 rate, so passing another name through sold a dearer model at it.
# These are the names that mean it; "fast" is what Spiritus onboarding sends.
_MODEL_NAMES = (None, "", VENICE_DEFAULT_MODEL, "fast")


async def _reject_if_over_limit(user_id: str, user_email: str, est_tokens: float) -> None:
    """Raise 402 if the wallet or the user's own monthly cap can't cover the estimate."""
    if await can_spend(user_id, user_email, est_tokens, capped=True):
        return
    balance = await get_balance(user_id)
    if balance["total"] >= est_tokens:
        error = "spending_cap_reached"
        message = f"This call needs ~{est_tokens:.1f} tokens, more than your monthly spending cap allows."
    else:
        error = "insufficient_tokens"
        message = f"This call needs ~{est_tokens:.0f} tokens. You have {balance['total']:.0f}."
    raise HTTPException(
        status_code=402,
        detail={
            "error": error,
            "message": message,
            "balance": balance,
            "estimated_cost": round(est_tokens, 1),
        },
    )


# ── Request/Response Models ──────────────────────────────────────────


class ChatRequest(BaseModel):
    """Request for AI text completion."""

    prompt: str = Field(default="", max_length=100_000)
    messages: list[dict] | None = Field(
        default=None,
        description="OpenAI-compatible messages array. If provided, prompt is ignored.",
    )
    task: str = Field(default="chat", max_length=64, description="Studio/feature identifier for cost tracking")
    max_tokens: int = Field(default=4096, ge=1, le=16384)
    model: str | None = Field(default=None, max_length=128, description="Only kimi-k2-5 (or 'fast', same model)")


class ChatResponse(BaseModel):
    content: str
    model: str
    input_tokens: int
    output_tokens: int
    tokens_charged: float
    tokens_remaining: float


# ── Chat Completion ──────────────────────────────────────────────────


@router.post("/api/ai/chat")
async def ai_chat(
    body: ChatRequest,
    user: CurrentUser = Depends(get_current_user),
) -> ChatResponse:
    """Token-gated AI text completion via Venice AI.

    Returns 400 for any model but the one sold, 402 with a structured body if the user's wallet or monthly cap can't
    cover the pre-flight estimate, and 503 if the day's AI budget can't. Both are
    asked BEFORE the provider call (hm-#1386); actual cost is deducted after it.
    """
    if body.model not in _MODEL_NAMES:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "unsupported_model",
                "message": f"Only the {VENICE_DEFAULT_MODEL} model is available. Leave 'model' out.",
            },
        )

    # Build messages
    if body.messages:
        messages = body.messages
    elif body.prompt:
        messages = [{"role": "user", "content": body.prompt}]
    else:
        raise HTTPException(status_code=400, detail="Either prompt or messages required")

    # ZugaPlatform-only dependency, and Spiritus imports this package standalone.
    from core.budget.manager import can_spend as budget_can_spend
    from core.budget.manager import record_spend as budget_record

    # Pre-flight estimate, with the output counted in full: try_spend can only refuse later.
    est_input = estimate_chat_tokens_from_prompt(body.prompt, body.messages)
    est_cost = estimate_chat_cost(est_input, body.max_tokens)

    await _reject_if_over_limit(user.id, user.email, dollars_to_tokens(est_cost))
    if not await budget_can_spend(est_cost):
        raise HTTPException(status_code=503, detail="Daily AI budget reached; try later.")

    # Call Venice AI
    try:
        result = await call_venice(
            messages=messages,
            model=VENICE_DEFAULT_MODEL,
            max_tokens=body.max_tokens,
        )
    except (RuntimeError, httpx.HTTPStatusError, httpx.TransportError):
        logger.exception("Venice provider error for user %s", user.id)
        raise HTTPException(status_code=503, detail="AI service unavailable")
    except Exception:
        logger.exception("Unexpected error calling Venice for user %s", user.id)
        raise HTTPException(status_code=502, detail="AI provider error")

    await budget_record(result.cost_usd)

    # Deduct actual cost. try_spend takes nothing when it refuses, and the provider has
    # already billed us, so then take what is left (record_spend floors at zero).
    actual_tokens = dollars_to_tokens(result.cost_usd)
    charge = {
        "user_id": user.id,
        "tokens": actual_tokens,
        "cost_usd": result.cost_usd,
        "service": "venice",
        "reason": body.task,
        "model": result.model,
    }
    if not await try_spend(email=user.email, **charge):
        logger.warning(
            "Post-call charge refused for user %s, taking what is left. task=%s cost=$%.4f",
            user.id, body.task, result.cost_usd,
        )
        await record_spend(**charge)

    balance = await get_balance(user.id)

    return ChatResponse(
        content=result.content,
        model=result.model,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        tokens_charged=round(actual_tokens, 1),
        tokens_remaining=balance["total"],
    )


# ── Models & Pricing Info ────────────────────────────────────────────


@router.get("/api/ai/models")
async def available_models() -> dict:
    """List available AI models and estimated token costs per feature.

    Public endpoint — helps frontend show cost previews before users commit.
    """
    estimates = {
        "therapist_message": round(dollars_to_tokens(0.05), 1),
        "journal_reflection": round(dollars_to_tokens(0.005), 1),
        "habit_insight": round(dollars_to_tokens(0.005), 1),
        "meditation_5min": round(dollars_to_tokens(0.30), 1),
        "meditation_15min": round(dollars_to_tokens(0.40), 1),
        "news_bias_check": round(dollars_to_tokens(0.01), 1),
        "trader_signal": round(dollars_to_tokens(0.02), 1),
        "learn_tutoring": round(dollars_to_tokens(0.03), 1),
    }

    return {
        "chat": {
            "provider": "venice",
            "default_model": VENICE_DEFAULT_MODEL,
            "cost_per_1m_input_usd": VENICE_COST_PER_1M_INPUT,
            "cost_per_1m_output_usd": VENICE_COST_PER_1M_OUTPUT,
        },
        "estimated_token_costs": estimates,
    }

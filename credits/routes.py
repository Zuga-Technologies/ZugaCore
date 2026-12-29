"""ZugaTokens API routes — balance, history, purchases, Stripe checkout, admin views, and S2S reporting."""

import hashlib
import hmac
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from core.auth.middleware import get_current_user, require_admin
from core.auth.models import CurrentUser, UserRecord
from core.auth.repository import _is_admin_email
from core.credits.manager import (
    _get_welcome_tokens,
    _validate_user_id,
    add_purchased_tokens,
    add_subscription_tokens,
    can_spend,
    get_all_usage,
    get_balance,
    get_autotopup_settings,
    get_spending_cap,
    get_transaction_history,
    get_usage,
    grant_tokens,
    set_autotopup_settings,
    set_spending_cap,
    record_spend,
    set_test_tier,
    tokens_to_dollars,
    try_spend,
    TEST_EMAIL,
)
from core.credits.models import TokenBalance, TokenTransaction
from core.credits.stripe_service import (
    cancel_subscription,
    create_checkout_subscription,
    create_checkout_topup,
    create_portal_session,
    create_setup_intent,
    get_available_plans,
    get_saved_card,
    get_subscription_status,
    TOPUP_PACKS,
)
from core.credits.webhooks import handle_stripe_webhook
from core.database.session import get_session

logger = logging.getLogger(__name__)
router = APIRouter(tags=["tokens"])


# ── Service-to-service auth ─────────────────────────────────────────────

def _verify_service_key(x_service_key: str = Header(alias="X-Service-Key")) -> str:
    """Validate the shared service key for studio-to-ZugaPlatform token calls."""
    expected = os.environ.get("STUDIO_SERVICE_KEY", "").strip()
    if not expected or x_service_key != expected:
        raise HTTPException(status_code=403, detail="Invalid service key")
    return x_service_key


# ── Overlay HMAC auth ────────────────────────────────────────────────────

def _verify_overlay_hmac(
    user_id: str,
    signature: str,
    timestamp_str: str,
    secret: str,
) -> None:
    """Verify an overlay HMAC signature. Raises HTTPException 401 on any failure.

    Callers are responsible for deciding whether to attempt HMAC verification
    (e.g., only when all three inputs are present) vs. falling back to other
    auth methods. This helper only runs the core verification: timestamp
    parsing, 5-minute freshness window, and constant-time signature compare.
    """
    try:
        timestamp = int(timestamp_str)
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid timestamp")
    if abs(int(time.time()) - timestamp) > 300:
        raise HTTPException(status_code=401, detail="Request expired")
    message = f"{user_id}:{timestamp}"
    expected = hmac.new(
        secret.encode(), message.encode(), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise HTTPException(status_code=401, detail="Invalid signature")


async def _resolve_overlay_user_id(raw_id: str) -> str:
    """Map an overlay-supplied X-User-Id to the canonical app ``users.id``.

    Overlay clients sometimes send the SuperTokens session id instead of the
    app-level ``users.id`` that ``token_balance`` is keyed by — which made a
    funded wallet read as empty (and a spend hit a phantom wallet). Resolve a
    SuperTokens id → app id when we can; leave non-account ids (Steam/device
    ids that legitimately key their own wallets) untouched. Runs only after
    auth has verified the raw id, so it never widens access.
    """
    from core.auth.repository import get_user_by_id, get_user_by_supertokens_id

    if await get_user_by_id(raw_id) is not None:
        return raw_id
    rec = await get_user_by_supertokens_id(raw_id)
    return rec.id if rec is not None else raw_id


# ── User-Facing Token Endpoints ──────────────────────────────────────────

@router.get("/api/tokens/balance")
async def my_balance(user: CurrentUser = Depends(get_current_user)) -> dict:
    """Get your ZugaToken balance across all wallets."""
    if user.is_admin:
        balance = await get_balance(user.id)
        balance["is_unlimited"] = True
        return balance

    balance = await get_balance(user.id)
    balance["is_unlimited"] = False
    return balance


@router.get("/api/gamer/tokens/balance")
async def gamer_balance(request: Request) -> dict:
    """Get token balance for Overlay clients. Supports HMAC or X-User-Id auth.

    The Overlay can't easily maintain a browser session, so this endpoint
    accepts HMAC-signed requests (X-App-Signature + X-Timestamp + X-User-Id).
    """
    user_id = request.headers.get("X-User-Id", "").strip()
    if not user_id:
        raise HTTPException(status_code=401, detail="Missing X-User-Id header")

    signature = request.headers.get("X-App-Signature", "")
    timestamp_str = request.headers.get("X-Timestamp", "")
    secret = os.environ.get("OVERLAY_APP_SECRET", "").strip()

    if signature and timestamp_str and secret:
        _verify_overlay_hmac(user_id, signature, timestamp_str, secret)
    else:
        # No HMAC — require service key as fallback
        service_key = request.headers.get("X-Service-Key", "")
        expected_key = os.environ.get("STUDIO_SERVICE_KEY", "").strip()
        if not expected_key or service_key != expected_key:
            raise HTTPException(status_code=401, detail="Authentication required")

    user_id = await _resolve_overlay_user_id(user_id)
    try:
        _validate_user_id(user_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    balance = await get_balance(user_id)
    return balance


@router.get("/api/tokens/history")
async def my_history(
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    type: Annotated[str | None, Query(max_length=32)] = None,
    reason: Annotated[str | None, Query(max_length=255)] = None,
    days: Annotated[int | None, Query(ge=1, le=365)] = None,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """Get your recent token transaction history, optionally filtered by
    transaction type, reason (feature/studio), and a trailing day window."""
    date_from = (
        datetime.now(timezone.utc) - timedelta(days=days) if days else None
    )
    transactions = await get_transaction_history(
        user.id,
        limit=limit,
        type_filter=type,
        reason_filter=reason,
        date_from=date_from,
    )
    return {"transactions": transactions}


@router.get("/api/tokens/usage")
async def my_usage(
    days: Annotated[int, Query(ge=1, le=365)] = 30,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """Get your token usage summary (spend breakdown by service)."""
    return await get_usage(user.id, days=days)


class SpendingCapRequest(BaseModel):
    cap_tokens: float | None = Field(default=None, ge=0)


@router.get("/api/tokens/spending-cap")
async def my_spending_cap(user: CurrentUser = Depends(get_current_user)) -> dict:
    """Get your monthly spending cap state (cap_tokens null = disabled)."""
    return await get_spending_cap(user.id)


@router.post("/api/tokens/spending-cap")
async def set_my_spending_cap(
    body: SpendingCapRequest,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """Set or clear (cap_tokens=null) your monthly token spending cap."""
    return await set_spending_cap(user.id, body.cap_tokens)


# ── Auto top-up (opt-in; server-gated by AUTOTOPUP_ENABLED) ───────────────

def _autotopup_enabled() -> bool:
    return os.environ.get("AUTOTOPUP_ENABLED", "").strip().lower() == "true"


class AutotopupRequest(BaseModel):
    enabled: bool | None = None
    threshold: float | None = Field(default=None, ge=0)
    pack: str | None = Field(default=None, max_length=32)


async def _autotopup_payload(user_id: str) -> dict:
    settings = await get_autotopup_settings(user_id)
    card = await get_saved_card(user_id)
    return {"available": True, "card": card, **settings}


@router.get("/api/tokens/autotopup")
async def my_autotopup(user: CurrentUser = Depends(get_current_user)) -> dict:
    """Auto top-up settings. `available:false` when the feature flag is off."""
    if not _autotopup_enabled():
        return {"available": False}
    return await _autotopup_payload(user.id)


@router.post("/api/tokens/autotopup")
async def set_my_autotopup(
    body: AutotopupRequest,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """Update auto top-up settings (only provided fields change)."""
    if not _autotopup_enabled():
        raise HTTPException(status_code=403, detail="Auto top-up is not available")
    if body.pack is not None and body.pack not in TOPUP_PACKS:
        raise HTTPException(status_code=422, detail=f"Invalid pack: {body.pack}")
    await set_autotopup_settings(
        user.id, enabled=body.enabled, threshold=body.threshold, pack=body.pack,
    )
    return await _autotopup_payload(user.id)


@router.post("/api/tokens/setup-intent")
async def my_setup_intent(user: CurrentUser = Depends(get_current_user)) -> dict:
    """Create a SetupIntent so the frontend can save a card for auto top-up."""
    if not _autotopup_enabled():
        raise HTTPException(status_code=403, detail="Auto top-up is not available")
    return await create_setup_intent(user.id, user.email)


# ── Stripe Purchase / Subscription Endpoints ──────────────────────────────


def _app_url() -> str:
    return os.environ.get("APP_BASE_URL", "https://zugabot.ai")


class PurchaseRequest(BaseModel):
    pack: str = Field(max_length=32)


class SubscribeRequest(BaseModel):
    tier: str = Field(max_length=32)


@router.get("/api/tokens/packs")
async def list_packs(user: CurrentUser = Depends(get_current_user)) -> dict:
    """List available top-up packs and subscription tiers with live Stripe prices."""
    return get_available_plans()


@router.get("/api/tokens/subscription")
async def my_subscription(user: CurrentUser = Depends(get_current_user)) -> dict:
    """Get your current subscription status."""
    status = await get_subscription_status(user.id)
    if not status:
        return {"subscribed": False}
    return {
        # past_due counts: it is what shows the plan card and its Manage billing button,
        # the only place to fix the card (hm-#1360). Nothing grants access from this flag.
        "subscribed": status["status"] in ("active", "cancelling", "past_due"),
        **status,
    }


@router.post("/api/tokens/purchase")
async def purchase_topup(
    body: PurchaseRequest,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """Create a Stripe Checkout session for a one-time token top-up."""
    base = _app_url()
    try:
        checkout_url = await create_checkout_topup(
            user_id=user.id,
            email=user.email,
            pack=body.pack,
            success_url=f"{base}/purchase/success",
            cancel_url=f"{base}/purchase/cancelled",
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        logger.error("Stripe config error on purchase: %s", e)
        raise HTTPException(status_code=503, detail="Payment system not configured")
    except Exception as e:
        logger.exception("Unexpected error creating checkout session")
        raise HTTPException(status_code=500, detail="Failed to create checkout session")
    return {"checkout_url": checkout_url}


@router.post("/api/tokens/subscribe")
async def subscribe_tier(
    body: SubscribeRequest,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """Create a Stripe Checkout session for a subscription."""
    base = _app_url()
    try:
        checkout_url = await create_checkout_subscription(
            user_id=user.id,
            email=user.email,
            tier=body.tier,
            success_url=f"{base}/purchase/success",
            cancel_url=f"{base}/purchase/cancelled",
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        logger.error("Stripe config error on subscribe: %s", e)
        raise HTTPException(status_code=503, detail="Payment system not configured")
    except Exception as e:
        logger.exception("Unexpected error creating subscription session")
        raise HTTPException(status_code=500, detail="Failed to create checkout session")
    return {"checkout_url": checkout_url}


@router.post("/api/tokens/cancel-subscription")
async def cancel_sub(user: CurrentUser = Depends(get_current_user)) -> dict:
    """Cancel your subscription at the end of the current billing period."""
    try:
        return await cancel_subscription(user.id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/api/tokens/portal")
async def open_portal(user: CurrentUser = Depends(get_current_user)) -> dict:
    """Create a Stripe Customer Portal session.

    CA ARL: portal is the canonical "online cancellation" surface — users can
    cancel, change payment, view invoices without contacting support.
    """
    base = _app_url()
    try:
        portal_url = await create_portal_session(
            user_id=user.id,
            email=user.email,
            return_url=f"{base}/account/billing",
        )
    except RuntimeError as e:
        logger.error("Stripe config error on portal: %s", e)
        raise HTTPException(status_code=503, detail="Payment system not configured")
    except Exception:
        logger.exception("Unexpected error creating portal session")
        raise HTTPException(status_code=500, detail="Failed to create portal session")
    return {"portal_url": portal_url}


@router.post("/api/webhooks/stripe")
async def stripe_webhook(request: Request) -> dict:
    """Stripe webhook endpoint — verifies signature and processes events."""
    return await handle_stripe_webhook(request)


# ── Admin Token Endpoints ────────────────────────────────────────────────

class GrantTokensRequest(BaseModel):
    user_id: str = Field(max_length=255)
    amount: float = Field(gt=0, le=100_000)
    reason: str = Field(default="admin_grant", max_length=255)


@router.get("/api/admin/tokens/overview")
async def admin_overview(
    days: Annotated[int, Query(ge=1, le=365)] = 30,
    user: CurrentUser = Depends(require_admin),
) -> dict:
    """Admin: overview of token economy metrics."""
    all_usage = await get_all_usage(days=days)
    total_tokens = sum(u["total_tokens"] for u in all_usage)
    total_usd = sum(u["total_usd"] for u in all_usage)
    return {
        "total_users": len(all_usage),
        "total_tokens_spent": total_tokens,
        "total_raw_cost_usd": total_usd,
        "users": all_usage,
    }


@router.get("/api/admin/tokens/user/{user_id}")
async def admin_user_detail(
    user_id: str,
    user: CurrentUser = Depends(require_admin),
) -> dict:
    """Admin: detailed token info for a specific user."""
    balance = await get_balance(user_id)
    usage = await get_usage(user_id, days=30)
    transactions = await get_transaction_history(user_id, limit=100)
    return {
        "balance": balance,
        "usage_30d": usage,
        "recent_transactions": transactions,
    }


@router.post("/api/admin/tokens/grant")
async def admin_grant(
    body: GrantTokensRequest,
    user: CurrentUser = Depends(require_admin),
) -> dict:
    """Admin: grant bonus tokens to a user."""
    result = await grant_tokens(body.user_id, body.amount, body.reason)
    logger.info("Admin %s granted %s tokens to %s", user.email, body.amount, body.user_id)
    return result


# ── Test Account Tier Toggle ─────────────────────────────────────────────

class SetTestTierRequest(BaseModel):
    user_id: str
    email: str
    tier: str  # "free", "starter", "plus", "power"


@router.post("/api/admin/tokens/set-tier")
async def admin_set_test_tier(
    body: SetTestTierRequest,
    user: CurrentUser = Depends(require_admin),
) -> dict:
    """Admin: toggle the test account between free/subscriber tiers.

    Restricted to the designated test email only.
    """
    if not TEST_EMAIL or body.email.lower() != TEST_EMAIL.lower():
        raise HTTPException(
            status_code=403,
            detail="This endpoint is restricted to the designated test account",
        )

    try:
        result = await set_test_tier(body.user_id, body.email, body.tier)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    logger.info("Admin %s set test tier: %s → %s", user.email, body.email, body.tier)
    return result


# ── Overlay Token Endpoints (HMAC or session auth) ──────────────────────

class OverlaySpendRequest(BaseModel):
    amount: float = Field(gt=0, le=10_000)
    source: str = Field(default="gamer_overlay", max_length=64)
    reason: str = Field(default="overflow_query", max_length=255)


@router.post("/api/tokens/spend")
async def overlay_token_spend(body: OverlaySpendRequest, request: Request) -> dict:
    """Deduct tokens from a user's balance. Used by Overlay for overflow.

    Auth: X-User-Id header required. Accepts either:
      - Session auth (logged-in user)
      - HMAC signature (X-App-Signature + X-Timestamp) from Overlay
    """
    user_id = request.headers.get("X-User-Id", "").strip()

    # Try session auth first
    if not user_id:
        try:
            user = await get_current_user(request)
            user_id = user.id
        except Exception:
            raise HTTPException(status_code=401, detail="Authentication required")

    if not user_id:
        raise HTTPException(status_code=401, detail="Missing user identification")

    # Verify HMAC signature if present
    signature = request.headers.get("X-App-Signature", "")
    timestamp_str = request.headers.get("X-Timestamp", "")
    if signature and timestamp_str:
        secret = os.environ.get("OVERLAY_APP_SECRET", "").strip()
        if secret:
            _verify_overlay_hmac(user_id, signature, timestamp_str, secret)
        # Signature valid — proceed
    else:
        # No signature — require session auth
        try:
            user = await get_current_user(request)
            if user.id != user_id:
                raise HTTPException(status_code=403, detail="User ID mismatch")
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=401, detail="Authentication required")

    # Canonicalize AFTER auth (HMAC is signed over the raw id) so a SuperTokens
    # id can't drain a phantom wallet — spend hits the same wallet the UI reads.
    user_id = await _resolve_overlay_user_id(user_id)

    # Look up email for the user
    email = ""
    try:
        async with get_session() as session:
            result = await session.execute(
                select(UserRecord.email).where(UserRecord.id == user_id)
            )
            email = result.scalar_one_or_none() or ""
    except Exception:
        pass

    # Estimate raw cost from tokens (reverse the 3x markup)
    cost_usd = tokens_to_dollars(body.amount)

    # Atomic check-and-deduct: holds a per-user lock across check + deduct
    # so two concurrent overlay spends for the same user can't both pass and
    # drain the wallet below zero. Returns False if insufficient tokens.
    try:
        success = await try_spend(
            user_id=user_id,
            email=email,
            tokens=body.amount,
            cost_usd=cost_usd,
            service=body.source,
            reason=body.reason,
            model=None,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not success:
        balance = await get_balance(user_id)
        raise HTTPException(
            status_code=402,
            detail={
                "error": "insufficient_tokens",
                "requested": body.amount,
                "balance": balance,
            },
        )

    balance = await get_balance(user_id)
    return {"recorded": True, "balance": balance}


# ── Service-to-Service Endpoints (for standalone studios) ────────────────

class CanSpendRequest(BaseModel):
    user_id: str = Field(max_length=255)
    email: str = Field(max_length=255)
    estimated_tokens: float = Field(gt=0, description="Must be positive — callers must estimate cost")


class ReportSpendRequest(BaseModel):
    user_id: str = Field(max_length=255)
    tokens: float = Field(gt=0, le=100_000)
    cost_usd: float = Field(ge=0, le=1000)
    service: str = Field(max_length=64)
    reason: str = Field(max_length=255)
    model: str | None = Field(default=None, max_length=128)
    metadata: dict | None = None


class ServiceGrantRequest(BaseModel):
    user_id: str = Field(max_length=255)
    amount: float = Field(gt=0, le=100_000)
    reason: str = Field(min_length=1, max_length=255)


@router.post("/api/credits/can-spend")
async def check_can_spend(
    body: CanSpendRequest,
    _key: str = Depends(_verify_service_key),
) -> dict:
    """Check if a user can spend tokens. Service-to-service only."""
    try:
        allowed = await can_spend(body.user_id, body.email, body.estimated_tokens)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not allowed:
        balance = await get_balance(body.user_id)
        return {"allowed": False, "balance": balance}
    return {"allowed": True}


@router.post("/api/credits/grant")
async def service_grant(
    body: ServiceGrantRequest,
    _key: str = Depends(_verify_service_key),
) -> dict:
    """Grant tokens to a user from a service-to-service caller.

    Same X-Service-Key gate as can-spend / report-spend. Used by standalone
    studios (e.g. ZugaSnipe verified-buy rewards) to credit user wallets
    without going through the user-admin path. Returns the manager's
    `{tokens_granted, new_total}` shape.
    """
    try:
        result = await grant_tokens(body.user_id, body.amount, body.reason)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    logger.info(
        "Service grant: user=%s amount=%.1f reason=%s",
        body.user_id, body.amount, body.reason,
    )
    return result


@router.post("/api/credits/report-spend")
async def report_spend(
    body: ReportSpendRequest,
    _key: str = Depends(_verify_service_key),
) -> dict:
    """Record a token spend from a standalone studio. Service-to-service only."""
    # Cap metadata size to prevent storage amplification
    meta = body.metadata
    if meta:
        serialized = json.dumps(meta)
        if len(serialized) > 4096:
            meta = {"truncated": True, "original_keys": list(meta.keys())[:20]}

    try:
        await record_spend(
            user_id=body.user_id,
            tokens=body.tokens,
            cost_usd=body.cost_usd,
            service=body.service,
            reason=body.reason,
            model=body.model,
            metadata=meta,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    logger.info(
        "Service spend reported: user=%s tokens=%.1f service=%s reason=%s",
        body.user_id, body.tokens, body.service, body.reason,
    )
    return {"recorded": True}


# ── CLI Admin Endpoints (service-key auth, no user session needed) ────────

@router.get("/api/cli/users")
async def cli_list_users(
    _key: str = Depends(_verify_service_key),
) -> dict:
    """CLI: List all registered users with their roles and balances."""
    async with get_session() as session:
        result = await session.execute(
            select(UserRecord).order_by(UserRecord.created_at)
        )
        users = result.scalars().all()

    user_list = []
    for u in users:
        balance = await get_balance(u.id)
        user_list.append({
            "id": u.id,
            "name": u.name or "",
            "email": u.email,
            "role": u.role,
            "balance": balance,
            "created_at": u.created_at.isoformat() if u.created_at else None,
        })

    return {"users": user_list, "count": len(user_list)}


@router.get("/api/cli/usage")
async def cli_usage_report(
    days: Annotated[int, Query(ge=1, le=365)] = 30,
    _key: str = Depends(_verify_service_key),
) -> dict:
    """CLI: Usage report across all users (AI calls, cost, tokens)."""
    all_usage = await get_all_usage(days=days)

    # Enrich with user names
    async with get_session() as session:
        result = await session.execute(select(UserRecord))
        users = {u.id: u for u in result.scalars().all()}

    enriched = []
    for u in all_usage:
        user = users.get(u["user_id"])
        enriched.append({
            **u,
            "name": user.name if user else "",
            "email": user.email if user else u["user_id"],
        })

    enriched.sort(key=lambda x: x["total_tokens"], reverse=True)
    total_tokens = sum(u["total_tokens"] for u in enriched)
    total_usd = sum(u["total_usd"] for u in enriched)

    return {
        "period_days": days,
        "total_tokens": total_tokens,
        "total_raw_cost_usd": round(total_usd, 4),
        "users": enriched,
    }


@router.get("/api/cli/audit/{user_id}")
async def cli_user_audit(
    user_id: str,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    _key: str = Depends(_verify_service_key),
) -> dict:
    """CLI: Full audit trail for a specific user."""
    balance = await get_balance(user_id)
    usage = await get_usage(user_id, days=30)
    transactions = await get_transaction_history(user_id, limit=limit)

    # Get user info
    async with get_session() as session:
        result = await session.execute(
            select(UserRecord).where(UserRecord.id == user_id)
        )
        user = result.scalar_one_or_none()

    return {
        "user": {
            "id": user_id,
            "name": user.name if user else "",
            "email": user.email if user else user_id,
            "role": user.role if user else "unknown",
        },
        "balance": balance,
        "usage_30d": usage,
        "transactions": transactions,
    }


@router.post("/api/cli/sync-roles")
async def cli_sync_roles(
    _key: str = Depends(_verify_service_key),
) -> dict:
    """CLI: Sync user roles from ADMIN_EMAILS env var to the users table.

    Updates any user whose DB role doesn't match what ADMIN_EMAILS says.
    """
    updated = []
    async with get_session() as session:
        result = await session.execute(select(UserRecord))
        users = result.scalars().all()

        for user in users:
            expected_role = "admin" if _is_admin_email(user.email) else "user"
            if user.role != expected_role:
                old_role = user.role
                user.role = expected_role
                updated.append({
                    "email": user.email,
                    "old_role": old_role,
                    "new_role": expected_role,
                })

    return {"updated": updated, "count": len(updated)}


@router.post("/api/cli/reset-free-tokens")
async def cli_reset_free_tokens(
    _key: str = Depends(_verify_service_key),
) -> dict:
    """CLI: Reset all users' free_tokens to the current ZUGATOKEN_WELCOME_GRANT value.

    Used to correct balances after an env var misconfiguration.
    """
    target = _get_welcome_tokens()
    updated = []

    async with get_session() as session:
        result = await session.execute(select(TokenBalance))
        balances = result.scalars().all()

        for bal in balances:
            if bal.free_tokens != target:
                old = bal.free_tokens
                bal.free_tokens = target
                total = target + bal.sub_tokens + bal.sub_rollover + bal.purchased_tokens
                session.add(TokenTransaction(
                    user_id=bal.user_id,
                    type="grant",
                    amount=target - old,
                    source="free",
                    reason=f"admin_reset_free_tokens:{old:.0f}->{target:.0f}",
                    balance_after=total,
                ))
                updated.append({"user_id": bal.user_id, "old": old, "new": target})

    return {"target": target, "updated": updated, "count": len(updated)}

"""Stripe integration for ZugaTokens — checkout sessions, subscriptions, and customer portal.

This module wraps the Stripe SDK. All token crediting happens in webhooks.py,
never here. This module only creates Stripe objects and returns URLs.

Usage:
    from core.credits.stripe_service import create_checkout_subscription, create_checkout_topup

    url = await create_checkout_subscription(user_id, email, "starter", success_url, cancel_url)
    # Redirect user to url — Stripe handles the rest
    # Webhook fires → webhooks.py credits tokens
"""

import logging
import os
import time

import stripe
from sqlalchemy import select

from core.credits.models import Subscription, TokenBalance
from core.database.session import get_session

logger = logging.getLogger(__name__)

# ── Stripe Configuration ─────────────────────────────────────────────

def _get_stripe_key() -> str:
    key = os.environ.get("STRIPE_SECRET_KEY", "").strip()
    if not key:
        raise RuntimeError("STRIPE_SECRET_KEY not set")
    return key


def _init_stripe() -> None:
    stripe.api_key = _get_stripe_key()


def _tax_kwargs() -> dict:
    """Return checkout-session kwargs that enable Stripe Tax when configured.

    Set STRIPE_TAX_ENABLED=true to opt in. Stripe Tax must also be activated
    in the Dashboard (Settings → Tax) AND an origin address registered;
    otherwise checkout creation fails. Off by default so the code ships
    safely before Dashboard config.
    """
    if os.environ.get("STRIPE_TAX_ENABLED", "").strip().lower() != "true":
        return {}
    return {"automatic_tax": {"enabled": True}}


# ── Product/Price Mappings ───────────────────────────────────────────

# Subscription tiers → Stripe Price IDs (set in env after creating in Stripe Dashboard)
SUBSCRIPTION_TIERS = {
    "starter": {
        "price_env": "STRIPE_PRICE_SUB_STARTER",
        "tokens": 950,
        "bonus_pct": 0.05,
        "label": "Starter — $10/mo",
    },
    "plus": {
        "price_env": "STRIPE_PRICE_SUB_PLUS",
        "tokens": 2400,
        "bonus_pct": 0.04,
        "label": "Plus — $20/mo",
    },
    "power": {
        "price_env": "STRIPE_PRICE_SUB_POWER",
        "tokens": 4750,
        "bonus_pct": 0.05,
        "label": "Power — $35/mo",
    },
}

# Top-up packs → Stripe Price IDs
TOPUP_PACKS = {
    "starter": {
        "price_env": "STRIPE_PRICE_TOPUP_STARTER",
        "tokens": 200,
        "label": "200 tokens — $2",
    },
    "standard": {
        "price_env": "STRIPE_PRICE_TOPUP_STANDARD",
        "tokens": 550,
        "label": "550 tokens — $5",
    },
    "best_value": {
        "price_env": "STRIPE_PRICE_TOPUP_BEST_VALUE",
        "tokens": 1200,
        "label": "1,200 tokens — $10",
    },
    "bulk": {
        "price_env": "STRIPE_PRICE_TOPUP_BULK",
        "tokens": 3125,
        # Was 3500 (0.714c/token) -- cheaper per-token than the Power
        # subscription (0.737c/token), which meant there was never a reason
        # to subscribe instead of just buying one-off top-ups. 3125 puts
        # this at 0.8c/token: still the best-value top-up (beats Best
        # Value's 0.833c) without ever beating a subscription's rate, same
        # shape as every competitor checked (Poe/RunwayML/ElevenLabs/Zapier/
        # Midjourney) where committing to a subscription always wins.
        "label": "3,125 tokens — $25",
    },
}


def _get_price_id(env_var: str) -> str:
    """Get a Stripe Price ID from environment. Raises if not configured."""
    price_id = os.environ.get(env_var, "").strip()
    if not price_id:
        raise ValueError(f"Stripe price not configured: {env_var}")
    return price_id


# ── Customer Management ──────────────────────────────────────────────

async def get_or_create_customer(user_id: str, email: str) -> str:
    """Get existing Stripe customer ID or create one. Returns customer ID.

    Checks the subscription table first for a stored stripe_cust_id,
    then falls back to searching Stripe by email, then creates new.
    """
    _init_stripe()

    # Check our DB first
    stored_id = await _get_stored_customer_id(user_id)
    if stored_id:
        return stored_id

    # Search Stripe by email — verify user_id matches to prevent cross-user collision
    customers = stripe.Customer.list(email=email, limit=5)
    for cust in customers.data:
        try:
            cust_user_id = cust.metadata["user_id"] if cust.metadata else None
        except (KeyError, AttributeError):
            cust_user_id = None
        if cust_user_id == user_id:
            await _store_customer_id(user_id, cust.id)
            return cust.id

    # Create new customer
    customer = stripe.Customer.create(
        email=email,
        metadata={"user_id": user_id},
    )
    await _store_customer_id(user_id, customer.id)
    logger.info("Created Stripe customer %s for user %s", customer.id, user_id)
    return customer.id


async def _get_stored_customer_id(user_id: str) -> str | None:
    """Look up stripe_cust_id from our subscription table."""
    async with get_session() as session:
        result = await session.execute(
            select(Subscription.stripe_cust_id).where(Subscription.user_id == user_id)
        )
        return result.scalar_one_or_none()


async def _store_customer_id(user_id: str, customer_id: str) -> None:
    """Backfill stripe_cust_id on an existing Subscription row that lacks one.

    This is a best-effort cache. It writes ONLY when a Subscription row
    exists AND its stripe_cust_id is currently None. It does NOT insert
    new rows — those come from the checkout.session.completed webhook
    in webhooks.py::_activate_subscription.

    No-op cases (both intentional):
        - No Subscription row yet → the webhook will create one with the id
        - Existing row already has stripe_cust_id → trust the stored value
    """
    async with get_session() as session:
        result = await session.execute(
            select(Subscription).where(Subscription.user_id == user_id)
        )
        sub = result.scalar_one_or_none()
        if sub and not sub.stripe_cust_id:
            sub.stripe_cust_id = customer_id


# ── Auto top-up: SetupIntent + off-session charge ────────────────────
#
# SECURITY: charge_offsession charges a saved card without the user present.
# It is only ever reached when AUTOTOPUP_ENABLED is set AND the user opted in
# AND a payment method was saved via a SetupIntent. Every charge is idempotent
# at the webhook (keyed on the PaymentIntent id) and rate-guarded in the
# manager (autotopup_last_charge). Verify end-to-end in Stripe TEST mode
# before enabling in prod.

async def create_setup_intent(user_id: str, email: str) -> dict:
    """Create a SetupIntent so the frontend (Stripe.js) can save a card for
    off-session auto top-up. Returns {client_secret, customer_id}."""
    _init_stripe()
    customer_id = await get_or_create_customer(user_id, email)
    intent = stripe.SetupIntent.create(
        customer=customer_id,
        usage="off_session",
        payment_method_types=["card"],
        metadata={"user_id": user_id, "purpose": "autotopup"},
    )
    logger.info("Created autotopup SetupIntent for user %s", user_id)
    return {"client_secret": intent.client_secret, "customer_id": customer_id}


async def get_saved_card(user_id: str) -> dict | None:
    """Return {brand, last4} for the user's saved auto top-up card, or None."""
    async with get_session() as session:
        result = await session.execute(
            select(TokenBalance.autotopup_pm_id).where(TokenBalance.user_id == user_id)
        )
        pm_id = result.scalar_one_or_none()
    if not pm_id:
        return None
    try:
        _init_stripe()
        pm = stripe.PaymentMethod.retrieve(pm_id)
        card = pm.get("card") or {}
        return {"brand": card.get("brand"), "last4": card.get("last4")}
    except Exception as e:
        logger.warning("Could not retrieve saved card for user %s: %s", user_id, e)
        return None


async def charge_offsession(user_id: str, pack: str) -> dict:
    """Charge the user's saved card off-session for a top-up pack.

    Returns {status, payment_intent}. Token crediting happens in the
    payment_intent.succeeded webhook (idempotent), never here.
    """
    if pack not in TOPUP_PACKS:
        raise ValueError(f"Invalid pack: {pack}")
    async with get_session() as session:
        result = await session.execute(
            select(
                TokenBalance.autotopup_cust_id,
                TokenBalance.autotopup_pm_id,
            ).where(TokenBalance.user_id == user_id)
        )
        row = result.one_or_none()
    if not row or not row[0] or not row[1]:
        raise ValueError("No saved payment method for off-session charge")
    customer_id, pm_id = row[0], row[1]

    _init_stripe()
    pack_info = TOPUP_PACKS[pack]
    price_id = _get_price_id(pack_info["price_env"])
    amount = _fetch_stripe_price(price_id)
    if not amount:
        raise ValueError(f"Could not resolve price for pack {pack}")

    intent = stripe.PaymentIntent.create(
        amount=amount,
        currency="usd",
        customer=customer_id,
        payment_method=pm_id,
        off_session=True,
        confirm=True,
        metadata={
            "user_id": user_id,
            "type": "topup",
            "source": "autotopup",
            "pack": pack,
            "tokens": str(pack_info["tokens"]),
        },
    )
    logger.info("Off-session autotopup charge for user %s pack %s → %s", user_id, pack, intent.status)
    return {"status": intent.status, "payment_intent": intent.id}


# ── Checkout Sessions ────────────────────────────────────────────────

_FINISHED_STATUSES = ("expired", "cancelled")


def _already_subscribed_message(sub: Subscription) -> str:
    """Why a second plan is refused, and what to do instead, in the buyer's words."""
    if sub.status == "active":
        return (
            f"You already have an active {sub.tier} subscription. To change or cancel it, "
            "open Manage billing. You can also buy a top-up instead."
        )
    if sub.status == "pending":
        return (
            f"Your {sub.tier} plan is waiting for its first payment to clear. Tokens arrive "
            "when it does. A second plan would bill you twice."
        )
    if sub.status == "cancelling":
        return (
            f"Your {sub.tier} plan is set to cancel but has not ended yet. Open Manage billing "
            "to resume it, buy a top-up, or subscribe again after it ends."
        )
    return (
        f"Your {sub.tier} plan is still open because its last payment did not go through. "
        "Open Manage billing and update your card on that plan, or cancel it there. "
        "A second plan would bill you twice."
    )


async def create_checkout_subscription(
    user_id: str,
    email: str,
    tier: str,
    success_url: str,
    cancel_url: str,
) -> str:
    """Create a Stripe Checkout session for a subscription. Returns checkout URL.

    The actual token allocation happens in the webhook handler when
    checkout.session.completed fires — never here.
    """
    if tier not in SUBSCRIPTION_TIERS:
        raise ValueError(f"Invalid tier: {tier}. Must be one of {list(SUBSCRIPTION_TIERS.keys())}")

    # One live plan per account (hm-#1360). Every status but a finished one can still
    # be billed by Stripe: past_due is being retried, and "cancelling" may be a past_due
    # plan too (the webhook stores the scheduled cancel over the failed payment). A
    # second checkout would overwrite this row and orphan the old, still-billing plan.
    async with get_session() as session_db:
        result = await session_db.execute(
            select(Subscription).where(
                Subscription.user_id == user_id,
                Subscription.status.not_in(_FINISHED_STATUSES),
            )
        )
        existing = result.scalar_one_or_none()
        if existing:
            raise ValueError(_already_subscribed_message(existing))

    _init_stripe()
    tier_info = SUBSCRIPTION_TIERS[tier]
    price_id = _get_price_id(tier_info["price_env"])
    customer_id = await get_or_create_customer(user_id, email)

    session = stripe.checkout.Session.create(
        customer=customer_id,
        mode="subscription",
        line_items=[{"price": price_id, "quantity": 1}],
        success_url=success_url,
        cancel_url=cancel_url,
        # Required when an existing Customer is passed — lets Stripe write
        # address/name collected during Checkout back to the Customer for
        # invoice compliance and future tax calc.
        customer_update={"address": "auto", "name": "auto"},
        metadata={
            "user_id": user_id,
            "type": "subscription",
            "tier": tier,
            "tokens": str(tier_info["tokens"]),
        },
        subscription_data={
            "metadata": {
                "user_id": user_id,
                "tier": tier,
                "tokens_per_cycle": str(tier_info["tokens"]),
            },
            # CA ARL — description shown on Stripe confirmation + invoices.
            # Substantive placeholder for now; Mike-approved [T11A] copy
            # replaces this before revenue launch.
            "description": (
                f"{tier_info['label']} — recurring monthly subscription. "
                "Renews automatically until cancelled."
            ),
        },
        # CA ARL — disclosure shown ABOVE the Subscribe button at checkout.
        # [MIKE COPY T11A] placeholder; the final wording is Mike's lane.
        custom_text={
            "submit": {
                "message": (
                    f"You will be charged for {tier_info['label']} on a "
                    "recurring monthly basis until you cancel. You can "
                    "cancel anytime online from your account settings — "
                    "no phone call required."
                ),
            },
        },
        **_tax_kwargs(),
    )

    logger.info("Created subscription checkout for user %s tier %s", user_id, tier)
    return session.url


async def create_checkout_topup(
    user_id: str,
    email: str,
    pack: str,
    success_url: str,
    cancel_url: str,
) -> str:
    """Create a Stripe Checkout session for a one-time token purchase. Returns checkout URL."""
    if pack not in TOPUP_PACKS:
        raise ValueError(f"Invalid pack: {pack}. Must be one of {list(TOPUP_PACKS.keys())}")

    _init_stripe()
    pack_info = TOPUP_PACKS[pack]
    price_id = _get_price_id(pack_info["price_env"])
    customer_id = await get_or_create_customer(user_id, email)

    session = stripe.checkout.Session.create(
        customer=customer_id,
        mode="payment",
        line_items=[{"price": price_id, "quantity": 1}],
        success_url=success_url,
        cancel_url=cancel_url,
        customer_update={"address": "auto", "name": "auto"},
        # Force the payment receipt email even if a Dashboard toggle drifts off.
        payment_intent_data={"receipt_email": email},
        # Issue a real Stripe Invoice so the customer also gets
        # "Invoice paid" with a hosted invoice URL.
        invoice_creation={"enabled": True},
        metadata={
            "user_id": user_id,
            "type": "topup",
            "pack": pack,
            "tokens": str(pack_info["tokens"]),
        },
        **_tax_kwargs(),
    )

    logger.info("Created top-up checkout for user %s pack %s", user_id, pack)
    return session.url


# ── Customer Portal ──────────────────────────────────────────────────

async def create_portal_session(user_id: str, email: str, return_url: str) -> str:
    """Create a Stripe Customer Portal session for self-serve subscription management.

    Users can cancel, upgrade/downgrade, update payment method, and view invoices.
    Returns the portal URL.
    """
    _init_stripe()
    customer_id = await get_or_create_customer(user_id, email)

    session = stripe.billing_portal.Session.create(
        customer=customer_id,
        return_url=return_url,
    )

    logger.info("Created portal session for user %s", user_id)
    return session.url


# ── Subscription Management ──────────────────────────────────────────

async def cancel_subscription(user_id: str) -> dict:
    """Cancel a user's subscription at period end (they keep tokens until expiry)."""
    _init_stripe()

    async with get_session() as session:
        result = await session.execute(
            select(Subscription).where(
                Subscription.user_id == user_id,
                Subscription.status == "active",
            )
        )
        sub = result.scalar_one_or_none()

    if not sub:
        raise ValueError("No active subscription found")

    if not sub.stripe_sub_id:
        raise ValueError("Subscription has no Stripe ID — cannot cancel via Stripe")

    # Cancel at period end so user keeps tokens for the rest of the billing cycle
    stripe.Subscription.modify(
        sub.stripe_sub_id,
        cancel_at_period_end=True,
    )

    logger.info("Scheduled cancellation for user %s sub %s", user_id, sub.stripe_sub_id)
    return {
        "status": "cancelling",
        "effective_date": sub.current_period_end.isoformat() if sub.current_period_end else None,
        "message": "Subscription will cancel at the end of the current billing period",
    }


def _is_missing(exc: Exception) -> bool:
    """Stripe's "that does not exist": nothing there can be billing anybody."""
    return isinstance(exc, stripe.InvalidRequestError) and exc.code == "resource_missing"


def subscription_has_ended(sub_id: str) -> bool:
    """True when Stripe will never charge this subscription again."""
    _init_stripe()
    try:
        return stripe.Subscription.retrieve(sub_id).status in ("canceled", "incomplete_expired")
    except stripe.InvalidRequestError as exc:
        if not _is_missing(exc):
            raise
        logger.warning("Stripe does not know subscription %s", sub_id)
        return True


def cancel_now(sub_id: str) -> bool:
    """Cancel one Stripe subscription at once, with no refund. Safe to repeat.

    True if this call cancelled it, False if there was nothing left to cancel.
    """
    if subscription_has_ended(sub_id):
        return False
    stripe.Subscription.cancel(sub_id)
    logger.info("Cancelled Stripe subscription %s", sub_id)
    return True


async def cancel_for_deletion(user_id: str, email: str, cancelled: list[str]) -> None:
    """Stop every Stripe charge for an account that is about to be deleted.

    Cancels at once, not at period end: the account and its tokens are going.
    Looks at Stripe too, not only at our one row per user, so a plan our table
    never recorded is found. Raises if any of it could not be confirmed, and the
    caller must then keep the account. Each plan cancelled here is added to
    `cancelled`, so the caller can say so even when a later step fails.

    Somebody we hold no plan and no Stripe customer for does not depend on Stripe:
    the search by email still runs, and its failure does not stop them.
    """
    async with get_session() as session:
        rows = (await session.execute(
            select(Subscription).where(Subscription.user_id == user_id)
        )).scalars().all()
        autotopup_customer = await session.scalar(
            select(TokenBalance.autotopup_cust_id).where(TokenBalance.user_id == user_id)
        )
    sub_ids = {r.stripe_sub_id for r in rows if r.stripe_sub_id and r.status not in _FINISHED_STATUSES}
    customers = {r.stripe_cust_id for r in rows if r.stripe_cust_id}
    if autotopup_customer:
        customers.add(autotopup_customer)

    if not os.environ.get("STRIPE_SECRET_KEY", "").strip():
        if sub_ids:
            raise RuntimeError("STRIPE_SECRET_KEY is not set and a subscription is open")
        return  # payments were never set up here
    _init_stripe()

    try:
        for customer in stripe.Customer.list(email=email, limit=100).auto_paging_iter():
            try:
                owner = customer.metadata["user_id"] if customer.metadata else None
            except (KeyError, AttributeError):
                owner = None
            if owner == user_id:
                customers.add(customer.id)

        for customer_id in customers:
            try:
                # A checkout still open in another tab would start billing after the deletion.
                for checkout in stripe.checkout.Session.list(
                    customer=customer_id, status="open"
                ).auto_paging_iter():
                    stripe.checkout.Session.expire(checkout.id)
                for sub in stripe.Subscription.list(
                    customer=customer_id, status="all", limit=100
                ).auto_paging_iter():
                    sub_ids.add(sub.id)
            except stripe.InvalidRequestError as exc:
                if not _is_missing(exc):
                    raise
                logger.warning("Stripe does not know customer %s", customer_id)
    except stripe.StripeError:
        if sub_ids or customers:
            raise
        logger.warning("ALERT deleting user %s without an answer from Stripe: we hold no plan "
                       "and no customer for them", user_id, exc_info=True)
        return

    for sub_id in sorted(sub_ids):
        if cancel_now(sub_id):
            cancelled.append(sub_id)


async def get_subscription_status(user_id: str) -> dict | None:
    """Get a user's current subscription status. Returns None if no subscription."""
    async with get_session() as session:
        result = await session.execute(
            select(Subscription).where(Subscription.user_id == user_id)
        )
        sub = result.scalar_one_or_none()

    if not sub:
        return None

    return {
        "tier": sub.tier,
        "status": sub.status,
        "tokens_per_cycle": sub.tokens_per_cycle,
        "current_period_start": sub.current_period_start.isoformat() if sub.current_period_start else None,
        "current_period_end": sub.current_period_end.isoformat() if sub.current_period_end else None,
    }


# ── Product Catalog (for frontend) ──────────────────────────────────

_price_cache: dict[str, int] = {}  # price_id → unit_amount (cents)
_price_cache_ts: float = 0
_PRICE_CACHE_TTL = 300  # 5 minutes


def _fetch_stripe_price(price_id: str) -> int | None:
    """Fetch a price's unit_amount from Stripe, with 5-minute cache."""
    global _price_cache, _price_cache_ts

    now = time.time()
    if now - _price_cache_ts > _PRICE_CACHE_TTL:
        _price_cache.clear()
        _price_cache_ts = now

    if price_id in _price_cache:
        return _price_cache[price_id]

    try:
        _init_stripe()
        price_obj = stripe.Price.retrieve(price_id)
        amount = price_obj.unit_amount  # in cents
        _price_cache[price_id] = amount
        return amount
    except Exception as e:
        logger.warning("Could not fetch Stripe price %s: %s", price_id, e)
        return None


def get_available_plans() -> dict:
    """Return available subscription tiers and top-up packs for the frontend.

    Fetches live prices from Stripe (cached 5 min) so users always see
    the real price. Only includes plans that have their Stripe Price ID configured.
    """
    subscription_tiers = []
    for tier_id, info in SUBSCRIPTION_TIERS.items():
        price_id = os.environ.get(info["price_env"], "").strip()
        if not price_id:
            continue
        price_cents = _fetch_stripe_price(price_id)
        bonus_pct = info.get("bonus_pct", 0)
        subscription_tiers.append({
            "id": tier_id,
            "label": info["label"],
            "tokens_per_month": info["tokens"],
            "bonus_pct": bonus_pct,
            "bonus_tokens": int(info["tokens"] * bonus_pct) if bonus_pct else 0,
            "price_cents": price_cents,  # live from Stripe
        })

    topup_packs = []
    for pack_id, info in TOPUP_PACKS.items():
        price_id = os.environ.get(info["price_env"], "").strip()
        if not price_id:
            continue
        price_cents = _fetch_stripe_price(price_id)
        topup_packs.append({
            "id": pack_id,
            "label": info["label"],
            "tokens": info["tokens"],
            "price_cents": price_cents,  # live from Stripe
        })

    return {"subscription_tiers": subscription_tiers, "topup_packs": topup_packs}

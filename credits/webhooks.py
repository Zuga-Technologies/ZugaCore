"""Stripe webhook event handlers — where payments become tokens.

This is the ONLY place tokens are credited from Stripe events.
Never credit tokens from the checkout endpoint or client-side calls.

Handles:
    checkout.session.completed  → First subscription payment OR one-time top-up,
                                  only once the money has arrived
    checkout.session.async_payment_succeeded → the same, for delayed payment methods
    checkout.session.async_payment_failed    → delayed payment bounced: no tokens
    invoice.paid                → Recurring subscription renewal
    customer.subscription.updated → Tier changes, cancellation scheduling
    customer.subscription.deleted → Subscription fully ended
    payment_intent.payment_failed → Flag past_due status
"""

import json
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

import stripe
from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from core.auth.models import UserRecord
from core.credits.manager import (
    add_purchased_tokens,
    add_subscription_tokens,
    claw_back_purchased_tokens,
    claw_back_subscription_tokens,
    grant_tokens,
    store_autotopup_pm,
)
from core.credits.models import Subscription, TokenTransaction
from core.credits.stripe_service import (
    SUBSCRIPTION_TIERS,
    TOPUP_PACKS,
    cancel_now,
    subscription_has_ended,
)
from core.database.session import get_session

logger = logging.getLogger(__name__)


def _init_stripe() -> None:
    """Initialize Stripe API key. Raises if not configured."""
    key = os.environ.get("STRIPE_SECRET_KEY", "").strip()
    if not key:
        raise RuntimeError("STRIPE_SECRET_KEY not set")
    stripe.api_key = key


def _get_webhook_secret() -> str:
    secret = os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip()
    if not secret:
        raise RuntimeError("STRIPE_WEBHOOK_SECRET not set")
    return secret


# ── Stripe API shape (2025-03-31 "basil" and later) ──────────────────
# The installed SDK (stripe 15.x) defaults to API 2026-06-24, where
# current_period_* lives on each subscription ITEM, not the Subscription, and
# an invoice names its subscription at parent.subscription_details.subscription,
# not invoice.subscription. Webhook payloads follow the endpoint's API version,
# which can be either, so every read below tries the new place and falls back
# to the old one. (hm-#1125, hm-#1176)

def _field(obj, name: str):
    """Read one field off a webhook dict, a StripeObject or a test stub; None if absent."""
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(name)
    try:
        return obj[name]
    except (KeyError, TypeError, AttributeError):
        return getattr(obj, name, None)


def _ts(value) -> datetime | None:
    return datetime.fromtimestamp(value, tz=timezone.utc) if value else None


def _period_bounds(sub_obj) -> tuple[datetime | None, datetime | None]:
    """A subscription's current period: from its first item, else the legacy top-level fields."""
    data = _field(_field(sub_obj, "items"), "data") or []
    item = data[0] if len(data) else None
    start = _field(item, "current_period_start") or _field(sub_obj, "current_period_start")
    end = _field(item, "current_period_end") or _field(sub_obj, "current_period_end")
    return _ts(start), _ts(end)


def _invoice_subscription_id(invoice) -> str | None:
    """The subscription an invoice bills: legacy invoice.subscription, else parent.subscription_details."""
    sub = _field(invoice, "subscription")
    if not sub:
        sub = _field(_field(_field(invoice, "parent"), "subscription_details"), "subscription")
    if sub and not isinstance(sub, str):
        sub = _field(sub, "id")  # expanded object
    return sub or None


def _tier_for_price(price_id: str | None) -> str | None:
    """The subscription tier whose Stripe price id is this one. The ids are not in the code:
    each tier names the env var that holds its id (SUBSCRIPTION_TIERS[tier]["price_env"])."""
    if not price_id:
        return None
    for tier, info in SUBSCRIPTION_TIERS.items():
        if os.environ.get(info["price_env"], "").strip() == price_id:
            return tier
    return None


def _line_is_proration(line) -> bool:
    """A proration line on a bill: legacy line.proration, else the item details on its parent."""
    if _field(line, "proration") is True:
        return True
    return _field(_field(_field(line, "parent"), "subscription_item_details"), "proration") is True


def _invoice_tier(invoice) -> str | None:
    """The tier an invoice bills, read from Stripe's price on its recurring lines.

    The price sits at line.price (id or object) on older API versions and at
    line.pricing.price_details.price from 2025-03-31. Proration lines are passed over:
    a mid-cycle plan change puts them on the next renewal beside the plain line for
    the new plan, and they name the OLD plan too. None when no line names a price we
    sell, so the caller keeps the tier it has stored.
    """
    for line in _field(_field(invoice, "lines"), "data") or []:
        if _line_is_proration(line):
            continue
        price = _field(line, "price")
        if price and not isinstance(price, str):
            price = _field(price, "id")
        price = price or _field(_field(_field(line, "pricing"), "price_details"), "price")
        tier = _tier_for_price(price)
        if tier:
            return tier
    return None


# ── Idempotency Guard ────────────────────────────────────────────────

async def _already_processed(stripe_id: str, tx_type: str) -> bool:
    """Check if a Stripe event has already been processed.

    A fast path for ordinary retries, and it spares a Stripe API call. It cannot stop
    two overlapping deliveries, which can both read "not yet": that is _credit_once.
    """
    if not stripe_id:
        return False

    async with get_session() as session:
        result = await session.execute(
            select(TokenTransaction.id).where(
                TokenTransaction.stripe_id == stripe_id,
                TokenTransaction.type == tx_type,
            ).limit(1)
        )
        return result.scalar_one_or_none() is not None


async def _credit_once(
    stripe_id: str | None,
    tx_type: str,
    credit: Callable[[], Awaitable[dict]],
) -> dict | None:
    """Run a ledger-writing credit. Returns None if another delivery got there first.

    The unique (stripe_id, type) index is what makes crediting exactly-once: the
    wallet change and the ledger row commit together, so the loser of a race rolls
    back both. A unique failure can also be two first-ever credits colliding on the
    new wallet row, where nothing was processed and the payment still has to land.
    So look again: only a ledger row for this event means duplicate. Anything else
    re-raises into a 500, and Stripe redelivers.
    """
    try:
        return await credit()
    except IntegrityError:
        if stripe_id and await _already_processed(stripe_id, tx_type):
            return None
        raise


async def _account_exists(user_id: str) -> bool:
    async with get_session() as session:
        return await session.scalar(
            select(UserRecord.id).where(UserRecord.id == user_id)
        ) is not None


# ── Main Entry Point ─────────────────────────────────────────────────

async def handle_stripe_webhook(request: Request) -> dict:
    """Verify and dispatch a Stripe webhook event.

    Called from the route handler with the raw request.
    Returns a dict with processing result.
    """
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature", "")

    try:
        stripe.Webhook.construct_event(
            payload, sig_header, _get_webhook_secret()
        )
    except ValueError:
        logger.error("Invalid webhook payload")
        raise HTTPException(status_code=400, detail="Invalid payload")
    except stripe.SignatureVerificationError:
        logger.error("Invalid webhook signature")
        raise HTTPException(status_code=400, detail="Invalid signature")

    # Parse payload as a plain dict — newer stripe SDK Event/StripeObject types
    # don't inherit from dict, so .get() raises AttributeError. Working off the
    # raw JSON keeps every downstream handler using normal dict semantics.
    event = json.loads(payload)
    event_type = event["type"]
    data = event["data"]["object"]

    logger.info("Stripe webhook received: %s (id: %s)", event_type, event.get("id"))

    handler = _EVENT_HANDLERS.get(event_type)
    if handler:
        return await handler(data)

    logger.debug("Unhandled Stripe event type: %s", event_type)
    return {"status": "ignored", "event_type": event_type}


# ── Event Handlers ───────────────────────────────────────────────────

async def _handle_checkout_completed(session: dict) -> dict:
    """Handle checkout.session.completed and .async_payment_succeeded.

    Tokens are credited only once Stripe says the money is in (hm-#1263): a bank
    debit completes checkout as "unpaid" and pays, or bounces, days later. Both
    events claim the same ledger key, so the tokens arrive exactly once.
    """
    metadata = session.get("metadata", {})
    user_id = metadata.get("user_id")
    payment_type = metadata.get("type")  # "subscription" or "topup"

    if not user_id:
        logger.error("Checkout completed without user_id in metadata: %s", session.get("id"))
        return {"status": "error", "reason": "missing user_id"}

    if payment_type not in ("subscription", "topup"):
        logger.warning("Unknown checkout type: %s", payment_type)
        return {"status": "ignored", "reason": "unknown checkout type"}

    if not await _account_exists(user_id):
        # Deleted since the checkout was opened: stop the plan, write nothing back.
        if session.get("subscription"):
            cancel_now(session["subscription"])
        logger.error(
            "ALERT payment for an account that no longer exists, nothing credited, "
            "refund by hand: checkout=%s user=%s", session.get("id"), user_id,
        )
        return {"status": "ignored", "reason": "account deleted"}

    # "no_payment_required" is a 100% discount or a trial: nothing is owed.
    if session.get("payment_status") not in ("paid", "no_payment_required"):
        if payment_type == "subscription":
            await _record_pending_subscription(session, metadata)
        logger.info("Checkout %s not paid yet, no tokens until it is", session.get("id"))
        return {"status": "awaiting_payment"}

    if payment_type == "subscription":
        return await _activate_subscription(session, metadata)
    return await _credit_topup(session, metadata)


async def _record_pending_subscription(session: dict, metadata: dict) -> None:
    """Note a plan whose first payment has not cleared, without giving anything.

    The row stops a second plan being bought meanwhile (hm-#1360) and lets account
    deletion find this one. An open plan's row is left alone, and so is the row of
    this same plan: a redelivery must not turn a bounced one back into "pending",
    which nothing would ever end. A plan the row does not name is asked about at
    Stripe first, for the same reason.
    """
    tier = metadata.get("tier")
    stripe_sub_id = session.get("subscription")
    if tier not in SUBSCRIPTION_TIERS or not stripe_sub_id:
        return
    query = select(Subscription).where(Subscription.user_id == metadata["user_id"])

    def may_record(row) -> bool:
        return row is None or (
            row.stripe_sub_id != stripe_sub_id and row.status in ("expired", "cancelled")
        )

    async with get_session() as db:
        if not may_record((await db.execute(query)).scalar_one_or_none()):
            return
    if subscription_has_ended(stripe_sub_id):  # no transaction held across the call
        return
    async with get_session() as db:
        sub = (await db.execute(query)).scalar_one_or_none()
        if not may_record(sub):
            return
        if sub is None:
            sub = Subscription(user_id=metadata["user_id"])
            db.add(sub)
        sub.tier = tier
        sub.stripe_sub_id = stripe_sub_id
        sub.stripe_cust_id = session.get("customer")
        sub.status = "pending"
        sub.tokens_per_cycle = SUBSCRIPTION_TIERS[tier]["tokens"]


async def _handle_async_payment_failed(session: dict) -> dict:
    """A delayed payment bounced. Nothing was credited; end the unpaid plan.

    Cancelled rather than left to retry: a later success on this first invoice
    would take money that no handler turns into tokens.
    """
    stripe_sub_id = session.get("subscription")
    if stripe_sub_id:
        cancel_now(stripe_sub_id)
        async with get_session() as db:
            sub = (await db.execute(
                select(Subscription).where(
                    Subscription.stripe_sub_id == stripe_sub_id,
                    Subscription.status.in_(("pending", "past_due")),  # invoice.payment_failed may land first
                )
            )).scalar_one_or_none()
            if sub:
                sub.status = "expired"
    logger.warning("Delayed payment failed for checkout %s", session.get("id"))
    return {"status": "payment_failed"}


async def _activate_subscription(session: dict, metadata: dict) -> dict:
    """Create subscription record and credit first cycle tokens."""
    user_id = metadata["user_id"]
    tier = metadata.get("tier")
    stripe_sub_id = session.get("subscription")
    stripe_cust_id = session.get("customer")

    # CRITICAL: Validate tier and get token count from server-side config, not metadata
    if not tier or tier not in SUBSCRIPTION_TIERS:
        logger.error("Invalid or missing tier in checkout metadata: tier=%s user=%s", tier, user_id)
        return {"status": "error", "reason": "invalid tier"}

    tokens = SUBSCRIPTION_TIERS[tier]["tokens"]

    # Idempotency: skip if already processed
    if stripe_sub_id and await _already_processed(stripe_sub_id, "subscription"):
        logger.info("Duplicate subscription webhook skipped: %s", stripe_sub_id)
        return {"status": "already_processed"}

    # Get subscription period from Stripe. If the API is unreachable, let
    # the exception propagate — a 500 response tells Stripe to retry the
    # webhook, which is better than writing a half-populated row that the
    # idempotency check would then block from ever being corrected.
    _init_stripe()
    period_start = None
    period_end = None
    if stripe_sub_id:
        sub_obj = stripe.Subscription.retrieve(stripe_sub_id)
        period_start, period_end = _period_bounds(sub_obj)

    # Upsert subscription record
    async with get_session() as session_db:
        result = await session_db.execute(
            select(Subscription).where(Subscription.user_id == user_id)
        )
        sub = result.scalar_one_or_none()

        if sub:
            sub.tier = tier
            sub.stripe_sub_id = stripe_sub_id
            sub.stripe_cust_id = stripe_cust_id
            sub.status = "active"
            sub.tokens_per_cycle = tokens
            sub.current_period_start = period_start
            sub.current_period_end = period_end
        else:
            session_db.add(Subscription(
                user_id=user_id,
                tier=tier,
                stripe_sub_id=stripe_sub_id,
                stripe_cust_id=stripe_cust_id,
                status="active",
                tokens_per_cycle=tokens,
                current_period_start=period_start,
                current_period_end=period_end,
            ))

    # Credit first cycle tokens
    credited = await _credit_once(
        stripe_sub_id, "subscription",
        lambda: add_subscription_tokens(user_id, tokens, stripe_id=stripe_sub_id),
    )
    if credited is None:
        logger.info("Duplicate subscription webhook lost the race: %s", stripe_sub_id)
        return {"status": "already_processed"}

    # Signup bonus — goes into purchased bucket (never expires)
    # Uses a derived stripe_id for idempotency so retries don't double-grant
    bonus_pct = SUBSCRIPTION_TIERS[tier].get("bonus_pct", 0)
    bonus_tokens = 0
    if bonus_pct > 0:
        bonus_tokens = int(tokens * bonus_pct)
        bonus_stripe_id = f"bonus_{stripe_sub_id}" if stripe_sub_id else None
        if not bonus_stripe_id or not await _already_processed(bonus_stripe_id, "grant"):
            await _credit_once(
                bonus_stripe_id, "grant",
                lambda: grant_tokens(user_id, bonus_tokens, reason="subscription_bonus", stripe_id=bonus_stripe_id),
            )
            logger.info("Subscription bonus: user=%s bonus=%d", user_id, bonus_tokens)
        else:
            logger.info("Duplicate subscription bonus skipped: %s", bonus_stripe_id)

    logger.info(
        "Subscription activated: user=%s tier=%s tokens=%d bonus=%d stripe_sub=%s",
        user_id, tier, tokens, bonus_tokens, stripe_sub_id,
    )
    return {"status": "subscription_activated", "tier": tier, "tokens": tokens, "bonus": bonus_tokens}


async def _credit_topup(session: dict, metadata: dict) -> dict:
    """Credit purchased tokens from a one-time top-up."""
    user_id = metadata["user_id"]
    pack = metadata.get("pack")
    payment_intent = session.get("payment_intent")

    # CRITICAL: Validate pack and get token count from server-side config, not metadata
    if not pack or pack not in TOPUP_PACKS:
        logger.error("Invalid or missing pack in checkout metadata: pack=%s user=%s", pack, user_id)
        return {"status": "error", "reason": "invalid pack"}

    tokens = TOPUP_PACKS[pack]["tokens"]

    # Idempotency: skip if already processed
    if payment_intent and await _already_processed(payment_intent, "purchase"):
        logger.info("Duplicate top-up webhook skipped: %s", payment_intent)
        return {"status": "already_processed"}

    credited = await _credit_once(
        payment_intent, "purchase",
        lambda: add_purchased_tokens(user_id, tokens, stripe_id=payment_intent),
    )
    if credited is None:
        logger.info("Duplicate top-up webhook lost the race: %s", payment_intent)
        return {"status": "already_processed"}

    logger.info(
        "Top-up credited: user=%s pack=%s tokens=%d stripe_pi=%s",
        user_id, pack, tokens, payment_intent,
    )
    return {"status": "topup_credited", "pack": pack, "tokens": tokens}


async def _handle_invoice_paid(invoice: dict) -> dict:
    """Handle invoice.paid — refill subscription tokens when a billing cycle renews.

    Only an invoice whose billing_reason is subscription_cycle buys a cycle of tokens.
    A plan change bills a proration invoice (subscription_update), and manual and
    subscription_threshold invoices exist too: each fires invoice.paid, none renews
    anything, and crediting them gave a full month of tokens per change.
    """
    stripe_sub_id = _invoice_subscription_id(invoice)
    if not stripe_sub_id:
        return {"status": "ignored", "reason": "no subscription on invoice"}

    billing_reason = invoice.get("billing_reason")
    if billing_reason == "subscription_create":
        # checkout.session.completed handles the first invoice
        logger.debug("Skipping first invoice (handled by checkout): %s", stripe_sub_id)
        return {"status": "skipped", "reason": "first invoice handled by checkout"}
    if billing_reason != "subscription_cycle":
        logger.info(
            "Skipping invoice %s for %s: billing_reason=%r is not a renewal",
            invoice.get("id"), stripe_sub_id, billing_reason,
        )
        return {"status": "skipped", "reason": "invoice is not a billing cycle renewal"}

    # Idempotency: use invoice ID as the stripe_id
    invoice_id = invoice.get("id", "")
    if invoice_id and await _already_processed(invoice_id, "subscription"):
        logger.info("Duplicate invoice webhook skipped: %s", invoice_id)
        return {"status": "already_processed"}

    # Look up subscription and update period in a single session
    _init_stripe()
    async with get_session() as session:
        result = await session.execute(
            select(Subscription).where(Subscription.stripe_sub_id == stripe_sub_id)
        )
        sub = result.scalar_one_or_none()

        if not sub:
            # Money taken and no tokens to give it to (hm-#1360). Still a 200: a retry
            # can never find the row, and a failing endpoint gets disabled by Stripe.
            logger.error(
                "ALERT paid invoice for unknown subscription, no tokens credited: "
                "invoice=%s subscription=%s", invoice.get("id"), stripe_sub_id,
            )
            return {"status": "error", "reason": "subscription not found"}

        # Update period dates from Stripe
        try:
            sub_obj = stripe.Subscription.retrieve(stripe_sub_id)
            period_start, period_end = _period_bounds(sub_obj)
            if period_start:
                sub.current_period_start = period_start
            if period_end:
                sub.current_period_end = period_end
            sub.status = "active"
        except Exception as e:
            logger.warning("Could not update subscription period: %s", e)

        # The tier Stripe billed beats the stored one: a plan change made in the
        # customer portal does not rewrite the checkout metadata the row came from.
        billed_tier = _invoice_tier(invoice)
        if billed_tier and billed_tier != sub.tier:
            logger.info("Tier changed on renewal: user=%s %s -> %s", sub.user_id, sub.tier, billed_tier)
            sub.tier = billed_tier
            sub.tokens_per_cycle = SUBSCRIPTION_TIERS[billed_tier]["tokens"]

        # Capture values before session closes
        user_id = sub.user_id
        tokens_per_cycle = sub.tokens_per_cycle
        tier = sub.tier

    # Credit tokens for this cycle
    credited = await _credit_once(
        invoice_id, "subscription",
        lambda: add_subscription_tokens(user_id, tokens_per_cycle, stripe_id=invoice_id),
    )
    if credited is None:
        logger.info("Duplicate invoice webhook lost the race: %s", invoice_id)
        return {"status": "already_processed"}

    logger.info("Subscription renewed: user=%s tier=%s tokens=%d", user_id, tier, tokens_per_cycle)
    return {"status": "subscription_renewed", "tokens": tokens_per_cycle}


async def _handle_subscription_updated(subscription: dict) -> dict:
    """Handle customer.subscription.updated — tier changes, cancellation scheduling."""
    stripe_sub_id = subscription.get("id")
    cancel_at_period_end = subscription.get("cancel_at_period_end", False)
    status = subscription.get("status")  # "active", "past_due", "canceled", etc.

    # Single session for read + write (no TOCTOU gap)
    async with get_session() as session:
        result = await session.execute(
            select(Subscription).where(Subscription.stripe_sub_id == stripe_sub_id)
        )
        sub = result.scalar_one_or_none()

        if not sub:
            logger.debug("Subscription updated for unknown sub: %s", stripe_sub_id)
            return {"status": "ignored", "reason": "subscription not in our DB"}

        # Status dispatch — "cancelling" = user scheduled cancellation, still
        # active until period end; "cancelled"/"expired" is set by
        # subscription.deleted when it actually ends.
        #
        # Scope note: this handles only the statuses produced by the product's
        # current Stripe features (active, past_due, cancel-at-period-end).
        # Statuses NOT handled — trialing, incomplete, paused, unpaid — silently
        # leave sub.status unchanged. When you enable trials or pause-collection
        # in Stripe, extend this block to cover them.
        if cancel_at_period_end:
            sub.status = "cancelling"
        elif status == "past_due":
            sub.status = "past_due"
        elif status == "active" and sub.status != "pending":
            sub.status = "active"  # "pending" waits for the money, not for this

        # Check for tier change regardless of status. A past_due user who
        # upgrades via the Stripe Dashboard should still have the tier recorded
        # in our DB, otherwise their token allocation stays stuck at the old
        # tier until the next invoice.paid cycle catches up.
        meta = subscription.get("metadata", {})
        new_tier = meta.get("tier")
        if new_tier and new_tier in SUBSCRIPTION_TIERS and new_tier != sub.tier:
            old_tier = sub.tier
            sub.tier = new_tier
            sub.tokens_per_cycle = SUBSCRIPTION_TIERS[new_tier]["tokens"]
            logger.info("Tier changed: user=%s %s -> %s", sub.user_id, old_tier, new_tier)

        # Update period
        period_start, period_end = _period_bounds(subscription)
        if period_start:
            sub.current_period_start = period_start
        if period_end:
            sub.current_period_end = period_end

    logger.info("Subscription updated: sub=%s status=%s", stripe_sub_id, status)
    return {"status": "updated", "stripe_status": status}


async def _handle_subscription_deleted(subscription: dict) -> dict:
    """Handle customer.subscription.deleted — subscription fully ended."""
    stripe_sub_id = subscription.get("id")

    async with get_session() as session:
        result = await session.execute(
            select(Subscription).where(Subscription.stripe_sub_id == stripe_sub_id)
        )
        sub = result.scalar_one_or_none()
        if sub:
            sub.status = "expired"
            logger.info("Subscription expired: user=%s tier=%s", sub.user_id, sub.tier)
            return {"status": "expired", "user_id": sub.user_id}

    logger.debug("Subscription deleted for unknown sub: %s", stripe_sub_id)
    return {"status": "ignored", "reason": "subscription not in our DB"}


async def _handle_payment_failed(payment_intent: dict) -> dict:
    """Handle payment_intent.payment_failed — flag subscription as past_due."""
    invoice_id = payment_intent.get("invoice")
    if not invoice_id:
        return {"status": "ignored", "reason": "no invoice on payment_intent"}

    _init_stripe()
    try:
        invoice = stripe.Invoice.retrieve(invoice_id)
        stripe_sub_id = _invoice_subscription_id(invoice)
    except Exception as e:
        logger.warning("Could not fetch invoice for failed payment: %s", e)
        return {"status": "error", "reason": "stripe_api_error"}

    return await _mark_past_due(stripe_sub_id)


async def _handle_invoice_payment_failed(invoice: dict) -> dict:
    """Handle invoice.payment_failed. On API 2025-03-31+ a PaymentIntent no longer
    names its invoice, so payment_intent.payment_failed can't find the
    subscription; this event carries the invoice directly."""
    return await _mark_past_due(_invoice_subscription_id(invoice))


async def _mark_past_due(stripe_sub_id: str | None) -> dict:
    if not stripe_sub_id:
        return {"status": "ignored", "reason": "no subscription on invoice"}

    async with get_session() as session:
        result = await session.execute(
            select(Subscription).where(Subscription.stripe_sub_id == stripe_sub_id)
        )
        sub = result.scalar_one_or_none()
        if sub:
            sub.status = "past_due"
            logger.warning("Payment failed: user=%s sub=%s", sub.user_id, stripe_sub_id)
            return {"status": "past_due", "user_id": sub.user_id}

    return {"status": "ignored", "reason": "subscription not found"}


async def _ledger_row(stripe_id: str, tx_type: str) -> TokenTransaction | None:
    async with get_session() as session:
        return (await session.execute(
            select(TokenTransaction).where(
                TokenTransaction.stripe_id == stripe_id,
                TokenTransaction.type == tx_type,
            ).limit(1)
        )).scalar_one_or_none()


def _charge_invoice_id(charge: dict) -> str | None:
    """The invoice a charge paid: charge.invoice on old API versions, else ask Stripe."""
    invoice = _field(charge, "invoice")
    if not invoice:
        _init_stripe()
        found = stripe.InvoicePayment.list(
            payment={"type": "payment_intent", "payment_intent": charge["payment_intent"]}, limit=1,
        )
        data = _field(found, "data") or []
        invoice = _field(data[0], "invoice") if len(data) else None
    if invoice and not isinstance(invoice, str):
        invoice = _field(invoice, "id")
    return invoice or None


async def _claw_back_subscription(charge: dict, refund_fraction: float, idempotency_id: str, reason: str) -> dict:
    """Refund or dispute of a plan payment: take back that cycle's tokens (hm-#1263).

    The ledger keys a first cycle on the subscription id (its bonus on bonus_<id>)
    and a renewal on the invoice id. A Stripe error raises, so Stripe redelivers.
    """
    not_found = {"status": "ignored", "reason": "original purchase not found"}
    invoice_id = _charge_invoice_id(charge)
    if not invoice_id:
        return not_found
    _init_stripe()
    invoice = stripe.Invoice.retrieve(invoice_id)
    stripe_sub_id = _invoice_subscription_id(invoice)
    if not stripe_sub_id:
        return not_found

    first = _field(invoice, "billing_reason") == "subscription_create"
    cycle = await _ledger_row(stripe_sub_id if first else invoice_id, "subscription")
    if not cycle:
        return not_found
    bonus = await _ledger_row(f"bonus_{stripe_sub_id}", "grant") if first else None

    result = await _credit_once(
        idempotency_id, "refund",
        lambda: claw_back_subscription_tokens(
            cycle.user_id,
            cycle.amount,
            bonus.amount if bonus else 0,
            refund_fraction,
            stripe_id=idempotency_id,
            reason=reason,
            payment_ref=charge["payment_intent"],
        ),
    )
    if result is None:
        return {"status": "already_processed"}
    return {"status": reason, "user_id": cycle.user_id, "tokens_clawed_back": result["tokens_clawed_back"]}


async def _claw_back_for_charge(charge: dict, refund_fraction: float, idempotency_id: str, reason: str) -> dict:
    """Find what this payment bought and deduct `refund_fraction` of the tokens
    credited for it: a top-up by its payment_intent, else a plan cycle by its
    invoice. Shared between refund and dispute handlers."""
    payment_intent = charge.get("payment_intent")
    if not payment_intent:
        return {"status": "ignored", "reason": "no payment_intent on charge"}

    if await _already_processed(idempotency_id, "refund"):
        logger.info("Duplicate %s webhook skipped: %s", reason, idempotency_id)
        return {"status": "already_processed"}

    original = await _ledger_row(payment_intent, "purchase")
    if not original:
        result = await _claw_back_subscription(charge, refund_fraction, idempotency_id, reason)
        if result["status"] == "ignored":
            logger.warning("%s for unknown payment_intent: %s", reason, payment_intent)
        return result

    tokens_to_claw_back = original.amount * refund_fraction
    if tokens_to_claw_back <= 0:
        return {"status": "ignored", "reason": "zero tokens to claw back"}

    result = await _credit_once(
        idempotency_id, "refund",
        lambda: claw_back_purchased_tokens(
            user_id=original.user_id,
            tokens=tokens_to_claw_back,
            stripe_id=idempotency_id,
            reason=reason,
            payment_ref=payment_intent,
            credited=original.amount,
        ),
    )
    if result is None:
        logger.info("Duplicate %s webhook lost the race: %s", reason, idempotency_id)
        return {"status": "already_processed"}
    return {
        "status": reason,
        "user_id": original.user_id,
        "tokens_clawed_back": result["tokens_clawed_back"],
    }


def _charge_refunds(charge: dict) -> list:
    """Every refund on a charge, newest first.

    The charge in the event carries the list only on old API versions, and then at most
    ten of them; when it is missing, cut short, or has a refund with no amount, ask Stripe.
    A Stripe failure surfaces as a 500 so Stripe redelivers the event.
    """
    listed = charge.get("refunds") or {}
    data = _field(listed, "data") or []
    complete = (
        data
        and not _field(listed, "has_more")
        and all(_field(r, "id") and isinstance(_field(r, "amount"), int) for r in data)
    )
    if complete:
        return list(data)
    if not charge.get("id"):
        return []
    _init_stripe()
    return list(stripe.Refund.list(charge=charge["id"], limit=100).auto_paging_iter())


async def _handle_charge_refunded(charge: dict) -> dict:
    """Handle charge.refunded — deduct tokens for each refund's own share.

    Stripe fires this for partial AND full refunds, but charge.amount_refunded is the
    running total, so it cannot say how much THIS refund was: the second of two
    partial refunds read that total again and took the first one's share twice. Each
    refund is clawed back on its own id and its own amount (a share of the originally
    credited tokens), and one already clawed back is skipped. So the event may be
    redelivered, or arrive after a later refund's event, and the total stays exact.
    Floors at zero in the manager — already-spent tokens aren't recovered
    (standard digital-goods policy).
    """
    amount = charge.get("amount", 0) or 0
    amount_refunded = charge.get("amount_refunded", 0) or 0
    if amount <= 0 or amount_refunded <= 0:
        return {"status": "ignored", "reason": "no refund amount"}

    results = []
    for refund in _charge_refunds(charge):
        if _field(refund, "status") in ("failed", "canceled"):
            continue  # no money went back, so no tokens come back
        results.append(await _claw_back_for_charge(
            charge, _field(refund, "amount") / amount, _field(refund, "id"), reason="refund",
        ))

    clawed = [r for r in results if r["status"] == "refund"]
    if clawed:
        return {
            "status": "refund",
            "user_id": clawed[0]["user_id"],
            "tokens_clawed_back": sum(r["tokens_clawed_back"] for r in clawed),
        }
    if not results:
        return {"status": "ignored", "reason": "no refund to claw back"}
    return next((r for r in results if r["status"] == "already_processed"), results[0])


async def _handle_charge_dispute_created(dispute: dict) -> dict:
    """Handle charge.dispute.created — deduct tokens on chargeback.

    A dispute creation locks the funds at Stripe; we treat it as a 100% claw-back
    immediately. If the dispute is later won the merchant can manually re-grant
    via the admin endpoint (rare for digital goods).
    """
    charge_id = dispute.get("charge")
    dispute_id = dispute.get("id")
    if not charge_id or not dispute_id:
        return {"status": "ignored", "reason": "missing charge or dispute id"}

    # A Dispute names its payment_intent itself, so no API call is needed for a
    # top-up. The old path called Charge.retrieve(...).to_dict_recursive(), which
    # stripe 15.x no longer has: the AttributeError was caught, the webhook
    # answered 200, Stripe never retried, and no chargeback was ever clawed back.
    payment_intent = dispute.get("payment_intent")
    if isinstance(payment_intent, dict):
        payment_intent = payment_intent.get("id")
    if payment_intent:
        charge = {"id": charge_id, "payment_intent": payment_intent}
    else:
        # Let a Stripe API failure surface as a 500 so Stripe redelivers the event.
        _init_stripe()
        charge = stripe.Charge.retrieve(charge_id).to_dict()

    return await _claw_back_for_charge(charge, refund_fraction=1.0, idempotency_id=dispute_id, reason="dispute")


async def _handle_setup_intent_succeeded(setup_intent: dict) -> dict:
    """Handle setup_intent.succeeded — save the card for off-session auto top-up."""
    metadata = setup_intent.get("metadata") or {}
    if metadata.get("purpose") != "autotopup":
        return {"status": "ignored", "reason": "not an autotopup setup intent"}
    user_id = metadata.get("user_id")
    customer_id = setup_intent.get("customer")
    pm_id = setup_intent.get("payment_method")
    if not (user_id and customer_id and pm_id):
        return {"status": "ignored", "reason": "missing user/customer/payment_method"}
    if not await _account_exists(user_id):
        return {"status": "ignored", "reason": "account deleted"}
    await store_autotopup_pm(user_id, customer_id, pm_id)
    return {"status": "autotopup_pm_saved", "user_id": user_id}


async def _handle_payment_intent_succeeded(payment_intent: dict) -> dict:
    """Handle payment_intent.succeeded — credit off-session auto top-ups.

    Only acts on PaymentIntents we created for auto top-up (metadata
    type=topup, source=autotopup). Checkout-driven top-ups are credited by
    checkout.session.completed; both claim the same (PaymentIntent id, 'purchase')
    ledger row, so only one credits even if they fire together.
    """
    metadata = payment_intent.get("metadata") or {}
    if metadata.get("type") != "topup" or metadata.get("source") != "autotopup":
        return {"status": "ignored", "reason": "not an autotopup payment intent"}
    user_id = metadata.get("user_id")
    pack = metadata.get("pack")
    pi_id = payment_intent.get("id")
    if not pack or pack not in TOPUP_PACKS:
        logger.error("Invalid pack on autotopup PI: pack=%s user=%s", pack, user_id)
        return {"status": "error", "reason": "invalid pack"}
    if pi_id and await _already_processed(pi_id, "purchase"):
        logger.info("Duplicate autotopup PI skipped: %s", pi_id)
        return {"status": "already_processed"}
    if not await _account_exists(user_id):
        logger.error("ALERT auto top-up for a deleted account, refund by hand: pi=%s", pi_id)
        return {"status": "ignored", "reason": "account deleted"}
    tokens = TOPUP_PACKS[pack]["tokens"]
    credited = await _credit_once(
        pi_id, "purchase",
        lambda: add_purchased_tokens(user_id, tokens, stripe_id=pi_id),
    )
    if credited is None:
        logger.info("Duplicate autotopup PI lost the race: %s", pi_id)
        return {"status": "already_processed"}
    logger.info("Auto top-up credited: user=%s pack=%s tokens=%d pi=%s", user_id, pack, tokens, pi_id)
    return {"status": "autotopup_credited", "pack": pack, "tokens": tokens}


# ── Event Router ─────────────────────────────────────────────────────

_EVENT_HANDLERS = {
    "checkout.session.completed": _handle_checkout_completed,
    "checkout.session.async_payment_succeeded": _handle_checkout_completed,
    "checkout.session.async_payment_failed": _handle_async_payment_failed,
    "invoice.paid": _handle_invoice_paid,
    "customer.subscription.updated": _handle_subscription_updated,
    "customer.subscription.deleted": _handle_subscription_deleted,
    "payment_intent.succeeded": _handle_payment_intent_succeeded,
    "payment_intent.payment_failed": _handle_payment_failed,
    "invoice.payment_failed": _handle_invoice_payment_failed,
    "setup_intent.succeeded": _handle_setup_intent_succeeded,
    "charge.refunded": _handle_charge_refunded,
    "charge.dispute.created": _handle_charge_dispute_created,
}

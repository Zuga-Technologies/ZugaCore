"""One live plan per person, and a paid invoice nobody owns is loud (hm-#1360).

Run like the other credits tests: `core` must resolve to ZugaCore. Nothing here talks
to Stripe: its calls are stubbed, and a refused checkout must not reach them at all.
"""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.auth.models import CurrentUser
from core.credits import routes, stripe_service, webhooks
from core.credits.models import Subscription
from core.database.session import get_session


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


async def _seed(status):
    async with get_session() as s:
        s.add(Subscription(user_id="u1", tier="starter", status=status, tokens_per_cycle=950,
                           stripe_sub_id="sub_old", stripe_cust_id="cus_1"))


@pytest.fixture
def stripe_stub(monkeypatch):
    stub = MagicMock()
    stub.checkout.Session.create.return_value.url = "https://checkout.example"
    stub.billing_portal.Session.create.return_value.url = "https://portal.example"
    monkeypatch.setattr(stripe_service, "stripe", stub)
    monkeypatch.setattr(stripe_service, "_init_stripe", lambda: None)
    monkeypatch.setattr(stripe_service, "_get_price_id", lambda name: "price_x")
    monkeypatch.setattr(stripe_service, "get_or_create_customer", AsyncMock(return_value="cus_1"))
    return stub


async def _checkout():
    return await stripe_service.create_checkout_subscription(
        "u1", "u1@example.com", "plus", "https://ok", "https://no")


@pytest.mark.parametrize("status", ["active", "past_due", "cancelling", "unpaid"])
def test_a_plan_that_is_not_finished_blocks_a_second_checkout(session, stripe_stub, status):
    async def go():
        await _seed(status)
        with pytest.raises(ValueError) as refusal:
            await _checkout()
        return str(refusal.value)

    message = _run(go())
    assert "Manage billing" in message and "starter" in message
    assert stripe_stub.checkout.Session.create.call_count == 0


def test_a_failed_payment_says_to_fix_the_card(session, stripe_stub):
    async def go():
        await _seed("past_due")
        with pytest.raises(ValueError, match="update your card"):
            await _checkout()

    _run(go())


@pytest.mark.parametrize("status", ["expired", "cancelled"])
def test_a_finished_plan_can_be_bought_again(session, stripe_stub, status):
    async def go():
        await _seed(status)
        return await _checkout()

    assert _run(go()) == "https://checkout.example"


def test_a_past_due_user_can_reach_the_billing_portal(session, stripe_stub):
    """The refusal sends them there, so both the route and the plan card must be open to them."""
    user = CurrentUser(id="u1", email="u1@example.com", role="user", name="U")

    async def go():
        await _seed("past_due")
        return await routes.open_portal(user), await routes.my_subscription(user)

    portal, plan = _run(go())
    assert portal == {"portal_url": "https://portal.example"}
    assert plan["subscribed"] is True and plan["status"] == "past_due"  # shows Manage billing


def test_a_paid_renewal_for_an_unknown_subscription_is_an_error_log(session, monkeypatch, caplog):
    monkeypatch.setattr(webhooks, "_init_stripe", lambda: None)
    invoice = {"id": "in_123", "subscription": "sub_orphan", "billing_reason": "subscription_cycle",
               "customer_email": "person@example.com"}

    with caplog.at_level(logging.WARNING):
        result = _run(webhooks._handle_invoice_paid(invoice))

    assert result == {"status": "error", "reason": "subscription not found"}  # still a 200
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "in_123" in errors[0] and "sub_orphan" in errors[0]
    assert "person@example.com" not in errors[0]

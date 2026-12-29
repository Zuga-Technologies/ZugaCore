"""Tokens only for money that arrived, and back again when it leaves (hm-#1263).

Every test posts a signed event to the real webhook route. Stripe's API is faked;
anything not faked points at a closed local port, so no test can reach Stripe.
"""
import asyncio
import json

import pytest
import stripe
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from core.credits import stripe_service, webhooks
from core.credits.manager import get_balance
from core.credits.routes import router
from core.credits.stripe_service import SUBSCRIPTION_TIERS, TOPUP_PACKS
from core.credits.test_webhooks import _WEBHOOK_SECRET, _sign_stripe_payload

_USER = "u1"  # seeded by conftest
_PACK = TOPUP_PACKS["starter"]["tokens"]
_TIER = SUBSCRIPTION_TIERS["starter"]["tokens"]
_BONUS = int(_TIER * SUBSCRIPTION_TIERS["starter"]["bonus_pct"])


class FakeStripe:
    def __init__(self):
        self.cancelled: list[str] = []
        self.payments: dict[str, str] = {}  # payment_intent -> invoice id
        self.invoices: dict[str, dict] = {}

    def install(self, monkeypatch):
        monkeypatch.setattr(stripe, "api_base", "http://127.0.0.1:9")
        monkeypatch.setenv("STRIPE_SECRET_KEY", "not-a-real-stripe-key")
        monkeypatch.setattr(stripe.Subscription, "retrieve", lambda sid: stripe.Subscription.construct_from(
            {"id": sid, "object": "subscription",
             "status": "canceled" if sid in self.cancelled else "active",
             "items": {"object": "list", "data": [
                 {"current_period_start": 1_800_000_000, "current_period_end": 1_802_592_000}]}},
            "sk_test"))
        monkeypatch.setattr(stripe.Subscription, "cancel", lambda sid: self.cancelled.append(sid))
        monkeypatch.setattr(stripe.InvoicePayment, "list", lambda **kw: {
            "data": [{"invoice": self.payments[kw["payment"]["payment_intent"]]}]
            if kw["payment"]["payment_intent"] in self.payments else []})
        monkeypatch.setattr(stripe.Invoice, "retrieve", lambda iid: self.invoices[iid])


@pytest.fixture
def vendor(monkeypatch):
    fake = FakeStripe()
    fake.install(monkeypatch)
    return fake


@pytest.fixture
def client(session, monkeypatch, vendor):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", _WEBHOOK_SECRET)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, raise_server_exceptions=True) as c:
        yield c


def _post(client, event_type, obj, event_id="evt"):
    payload = json.dumps({"id": event_id, "object": "event", "type": event_type, "data": {"object": obj}})
    res = client.post("/api/webhooks/stripe", content=payload, headers={
        "stripe-signature": _sign_stripe_payload(payload, _WEBHOOK_SECRET),
        "content-type": "application/json"})
    assert res.status_code == 200, res.text
    return res.json()


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def _wallet(user=_USER):
    b = _run(get_balance(user))
    return {"sub": b["subscription"], "purchased": b["purchased"]}


def _rows(model, **where):
    from core.database.session import get_session

    async def read():
        async with get_session() as s:
            return (await s.execute(select(model).filter_by(**where))).scalars().all()

    return _run(read())


def _topup(status, user=_USER, pi="pi_1"):
    return {"id": "cs_top", "payment_intent": pi, "payment_status": status,
            "metadata": {"user_id": user, "type": "topup", "pack": "starter"}}


def _plan(status, user=_USER, sub="sub_1"):
    return {"id": "cs_sub", "subscription": sub, "customer": "cus_1", "payment_status": status,
            "metadata": {"user_id": user, "type": "subscription", "tier": "starter"}}


# ── payment_status ──────────────────────────────────────────────────────


def test_unpaid_checkout_credits_no_tokens(client):
    before = _wallet()

    body = _post(client, "checkout.session.completed", _topup("unpaid"))

    assert body == {"status": "awaiting_payment"}
    assert _wallet() == before


def test_delayed_payment_credits_exactly_once_when_it_succeeds(client):
    _post(client, "checkout.session.completed", _topup("unpaid"))
    before = _wallet()["purchased"]

    first = _post(client, "checkout.session.async_payment_succeeded", _topup("paid"))
    again = _post(client, "checkout.session.async_payment_succeeded", _topup("paid"))
    _post(client, "checkout.session.completed", _topup("unpaid"))  # late redelivery

    assert first["status"] == "topup_credited" and again["status"] == "already_processed"
    assert _wallet()["purchased"] == before + _PACK


def test_unpaid_plan_waits_without_tokens_and_blocks_a_second_one(client):
    from core.credits.models import Subscription

    _post(client, "checkout.session.completed", _plan("unpaid"))
    _post(client, "customer.subscription.updated",
          {"id": "sub_1", "status": "active", "cancel_at_period_end": False, "metadata": {}})

    assert _wallet() == {"sub": 0, "purchased": 0}
    assert [r.status for r in _rows(Subscription, user_id=_USER)] == ["pending"]
    with pytest.raises(ValueError, match="waiting for its first payment"):
        _run(stripe_service.create_checkout_subscription(
            _USER, "u1@example.com", "starter", "https://s", "https://c"))

    _post(client, "checkout.session.async_payment_succeeded", _plan("paid"))
    _post(client, "checkout.session.async_payment_succeeded", _plan("paid"))

    assert _wallet() == {"sub": _TIER, "purchased": _BONUS}
    assert [r.status for r in _rows(Subscription, user_id=_USER)] == ["active"]


def test_bounced_delayed_plan_is_cancelled_and_gives_nothing(client, vendor):
    from core.credits.models import Subscription

    _post(client, "checkout.session.completed", _plan("unpaid"))
    _post(client, "invoice.payment_failed",
          {"id": "in_1", "parent": {"subscription_details": {"subscription": "sub_1"}}})

    _post(client, "checkout.session.async_payment_failed", _plan("unpaid"))

    assert vendor.cancelled == ["sub_1"]
    assert [r.status for r in _rows(Subscription, user_id=_USER)] == ["expired"]
    assert _wallet() == {"sub": 0, "purchased": 0}


def test_paid_checkout_for_a_deleted_account_writes_nothing_back(client, vendor):
    from core.credits.models import Subscription, TokenBalance, TokenTransaction

    body = _post(client, "checkout.session.completed", _plan("paid", user="deleted-user"))

    assert body == {"status": "ignored", "reason": "account deleted"}
    assert vendor.cancelled == ["sub_1"]
    for model in (Subscription, TokenBalance, TokenTransaction):
        assert _rows(model, user_id="deleted-user") == []


# ── refunds and disputes of plan payments ───────────────────────────────


def _bought_a_plan(client, vendor):
    """First cycle paid on pi_first / in_first, one renewal on pi_renew / in_renew."""
    _post(client, "checkout.session.completed", _plan("paid"))
    vendor.payments.update(pi_first="in_first", pi_renew="in_renew")
    vendor.invoices["in_first"] = {"id": "in_first", "billing_reason": "subscription_create",
                                   "parent": {"subscription_details": {"subscription": "sub_1"}}}
    vendor.invoices["in_renew"] = {"id": "in_renew", "billing_reason": "subscription_cycle",
                                   "parent": {"subscription_details": {"subscription": "sub_1"}}}


def _refund(pi, amount=1000, refunded=1000, refund_id="re_1"):
    return {"id": f"ch_{pi}", "object": "charge", "payment_intent": pi,
            "amount": amount, "amount_refunded": refunded,
            "refunds": {"data": [{"id": refund_id, "amount": refunded, "status": "succeeded"}]}}


def test_refunded_subscription_loses_its_tokens_and_bonus_once(client, vendor):
    _bought_a_plan(client, vendor)
    assert _wallet() == {"sub": _TIER, "purchased": _BONUS}

    first = _post(client, "charge.refunded", _refund("pi_first"))
    again = _post(client, "charge.refunded", _refund("pi_first"))

    assert first["status"] == "refund" and first["tokens_clawed_back"] == _TIER + _BONUS
    assert again["status"] == "already_processed"
    assert _wallet() == {"sub": 0, "purchased": 0}


def test_half_refund_of_a_renewal_takes_half_a_cycle_and_no_bonus(client, vendor):
    _bought_a_plan(client, vendor)
    _post(client, "invoice.paid", vendor.invoices["in_renew"])
    assert _wallet() == {"sub": 2 * _TIER, "purchased": _BONUS}  # this cycle + rolled over

    body = _post(client, "charge.refunded", _refund("pi_renew", refunded=500))

    assert body["tokens_clawed_back"] == _TIER / 2
    assert _wallet() == {"sub": 2 * _TIER - _TIER / 2, "purchased": _BONUS}


def test_disputed_subscription_payment_takes_the_cycle_back(client, vendor):
    _bought_a_plan(client, vendor)

    body = _post(client, "charge.dispute.created",
                 {"id": "dp_1", "object": "dispute", "charge": "ch_1", "payment_intent": "pi_first"})

    assert body["status"] == "dispute", body
    assert _wallet() == {"sub": 0, "purchased": 0}


# ── a dead plan stays dead ──────────────────────────────────────────────


def test_a_redelivered_unpaid_checkout_does_not_revive_a_bounced_plan(client, vendor):
    from core.credits.models import Subscription

    _post(client, "checkout.session.completed", _plan("unpaid"))
    _post(client, "checkout.session.async_payment_failed", _plan("unpaid"))

    _post(client, "checkout.session.completed", _plan("unpaid"))

    assert [r.status for r in _rows(Subscription, user_id=_USER)] == ["expired"]


def test_an_older_dead_plan_does_not_replace_a_newer_row(client, vendor):
    from core.credits.models import Subscription

    _post(client, "checkout.session.completed", _plan("unpaid", sub="sub_old"))
    _post(client, "checkout.session.async_payment_failed", _plan("unpaid", sub="sub_old"))
    _post(client, "checkout.session.completed", _plan("unpaid", sub="sub_new"))
    _post(client, "checkout.session.async_payment_failed", _plan("unpaid", sub="sub_new"))

    _post(client, "checkout.session.completed", _plan("unpaid", sub="sub_old"))

    assert [(r.stripe_sub_id, r.status) for r in _rows(Subscription, user_id=_USER)] == [("sub_new", "expired")]


def test_no_pending_row_for_a_plan_stripe_already_ended(client, vendor):
    from core.credits.models import Subscription

    vendor.cancelled.append("sub_1")  # ended at Stripe before we ever heard of it

    _post(client, "checkout.session.completed", _plan("unpaid"))

    assert _rows(Subscription, user_id=_USER) == []


# ── never take back more than a payment gave ────────────────────────────


def _dispute(pi, dispute_id="dp_1"):
    return {"id": dispute_id, "object": "dispute", "charge": f"ch_{pi}", "payment_intent": pi}


def test_part_refund_then_dispute_takes_a_topup_back_only_once(client, vendor):
    _post(client, "checkout.session.completed", _topup("paid", pi="pi_a"))
    _post(client, "checkout.session.completed", {**_topup("paid", pi="pi_b"), "id": "cs_b"})
    assert _wallet()["purchased"] == 2 * _PACK

    _post(client, "charge.refunded", _refund("pi_a", refunded=500))
    body = _post(client, "charge.dispute.created", _dispute("pi_a"))

    assert body["tokens_clawed_back"] == _PACK / 2
    assert _wallet()["purchased"] == _PACK  # the other purchase is untouched


def test_part_refund_then_dispute_takes_a_plan_cycle_back_only_once(client, vendor):
    _bought_a_plan(client, vendor)
    _post(client, "invoice.paid", vendor.invoices["in_renew"])

    _post(client, "charge.refunded", _refund("pi_renew", refunded=500))
    body = _post(client, "charge.dispute.created", _dispute("pi_renew"))

    assert body["tokens_clawed_back"] == _TIER / 2
    assert _wallet() == {"sub": _TIER, "purchased": _BONUS}


def test_part_refund_then_dispute_splits_a_first_cycle_and_its_bonus(client, vendor):
    _bought_a_plan(client, vendor)
    _post(client, "invoice.paid", vendor.invoices["in_renew"])
    _post(client, "checkout.session.completed", _topup("paid", pi="pi_other"))

    _post(client, "charge.refunded", _refund("pi_first", refunded=500))
    body = _post(client, "charge.dispute.created", _dispute("pi_first"))

    assert body["tokens_clawed_back"] == (_TIER + _BONUS) / 2
    assert _wallet() == {"sub": _TIER, "purchased": _PACK}  # only the first payment's tokens went

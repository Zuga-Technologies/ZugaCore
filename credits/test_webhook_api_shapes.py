"""Stripe API shape tests (hm-#1125, hm-#1176).

On API 2025-03-31 and later (the installed SDK defaults to 2026-06-24) a
Subscription's current_period_* lives on its items, and an invoice names its
subscription at parent.subscription_details.subscription. The handlers used to
read the old places: a first subscription checkout raised AttributeError (500,
Stripe retried forever, no tokens) and every renewal invoice was "ignored".

Objects are built with the real SDK (construct_from), not SimpleNamespace, so a
field the real object lacks fails here too. Old-shape payloads stay supported
because a webhook endpoint can still be pinned to an older API version.

Run like the other credits tests: `core` must resolve to ZugaCore.
"""

import asyncio
import json
import time

import pytest
import stripe
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from core.credits import webhooks
from core.credits.routes import router
from core.credits.stripe_service import SUBSCRIPTION_TIERS
from core.credits.test_webhooks import _WEBHOOK_SECRET, _sign_stripe_payload

_USER = "u1"
NOW = int(time.time())
LATER = NOW + 2_592_000


def _new_sub(sub_id="sub_new"):
    return stripe.Subscription.construct_from({
        "id": sub_id, "object": "subscription",
        "items": {"object": "list", "data": [{
            "id": "si_1", "object": "subscription_item",
            "current_period_start": NOW, "current_period_end": LATER,
        }]},
    }, "sk_test")


def _old_sub(sub_id="sub_old"):
    return stripe.Subscription.construct_from({
        "id": sub_id, "object": "subscription",
        "current_period_start": NOW, "current_period_end": LATER,
    }, "sk_test")


# ── helpers ──────────────────────────────────────────────────────────

def test_period_bounds_reads_the_item_on_the_new_api():
    start, end = webhooks._period_bounds(_new_sub())
    assert (int(start.timestamp()), int(end.timestamp())) == (NOW, LATER)


def test_period_bounds_falls_back_to_the_legacy_top_level():
    start, end = webhooks._period_bounds(_old_sub())
    assert (int(start.timestamp()), int(end.timestamp())) == (NOW, LATER)


def test_period_bounds_reads_a_raw_webhook_dict():
    raw = {"id": "sub_x", "items": {"data": [{"current_period_start": NOW, "current_period_end": LATER}]}}
    start, end = webhooks._period_bounds(raw)
    assert int(end.timestamp()) == LATER


def test_period_bounds_with_nothing_is_none_not_a_crash():
    assert webhooks._period_bounds({"id": "sub_x"}) == (None, None)


def test_invoice_subscription_on_the_new_api():
    inv = stripe.Invoice.construct_from({
        "id": "in_1", "object": "invoice",
        "parent": {"type": "subscription_details", "subscription_details": {"subscription": "sub_new"}},
    }, "sk_test")
    assert webhooks._invoice_subscription_id(inv) == "sub_new"


def test_invoice_subscription_legacy_and_raw_dict():
    assert webhooks._invoice_subscription_id({"id": "in_1", "subscription": "sub_old"}) == "sub_old"
    raw_new = {"id": "in_2", "parent": {"subscription_details": {"subscription": "sub_new"}}}
    assert webhooks._invoice_subscription_id(raw_new) == "sub_new"
    assert webhooks._invoice_subscription_id({"id": "in_3"}) is None


def test_invoice_subscription_expanded_object():
    raw = {"id": "in_4", "parent": {"subscription_details": {"subscription": {"id": "sub_exp"}}}}
    assert webhooks._invoice_subscription_id(raw) == "sub_exp"


# ── end to end through the signed webhook route ──────────────────────

@pytest.fixture
def client(session, monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", _WEBHOOK_SECRET)
    monkeypatch.setattr(webhooks, "_init_stripe", lambda: None)
    monkeypatch.setattr(webhooks.stripe.Subscription, "retrieve", lambda sid: _new_sub(sid))
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, raise_server_exceptions=True) as c:
        yield c


def _post(client, event_type, obj, event_id):
    payload = json.dumps({"id": event_id, "object": "event", "type": event_type, "data": {"object": obj}})
    resp = client.post(
        "/api/webhooks/stripe", content=payload,
        headers={"stripe-signature": _sign_stripe_payload(payload, _WEBHOOK_SECRET),
                 "content-type": "application/json"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


async def _sub_row(sub_id):
    from core.credits.models import Subscription
    from core.database.session import get_session
    async with get_session() as s:
        row = (await s.execute(select(Subscription).where(Subscription.stripe_sub_id == sub_id))).scalar_one()
        return row.status, row.current_period_end


async def _ledger(stripe_id):
    from core.credits.models import TokenTransaction
    from core.database.session import get_session
    async with get_session() as s:
        rows = (await s.execute(select(TokenTransaction).where(TokenTransaction.stripe_id == stripe_id))).scalars().all()
        return [r.amount for r in rows]


def test_new_api_subscription_checkout_then_renewal_then_failure(client):
    body = _post(client, "checkout.session.completed", {
        "id": "cs_new", "subscription": "sub_new", "customer": "cus_new",
        "payment_status": "paid",
        "metadata": {"user_id": _USER, "type": "subscription", "tier": "starter"},
    }, "evt_new_1")
    assert body["status"] != "error", body
    status, period_end = _run(_sub_row("sub_new"))
    assert status == "active"
    assert abs(period_end.replace(tzinfo=None) - webhooks._ts(LATER).replace(tzinfo=None)).total_seconds() < 1
    assert len(_run(_ledger("sub_new"))) == 1

    # Renewal invoice in the new shape: no top-level `subscription`.
    body = _post(client, "invoice.paid", {
        "id": "in_new_2", "billing_reason": "subscription_cycle",
        "parent": {"type": "subscription_details", "subscription_details": {"subscription": "sub_new"}},
    }, "evt_new_2")
    assert body["status"] == "subscription_renewed", body
    assert len(_run(_ledger("in_new_2"))) == 1

    # A failed renewal marks the subscription past_due from the invoice event alone.
    body = _post(client, "invoice.payment_failed", {
        "id": "in_new_3",
        "parent": {"type": "subscription_details", "subscription_details": {"subscription": "sub_new"}},
    }, "evt_new_3")
    assert body["status"] == "past_due", body
    assert _run(_sub_row("sub_new"))[0] == "past_due"


def test_legacy_invoice_shape_still_renews(client):
    _post(client, "checkout.session.completed", {
        "id": "cs_old", "subscription": "sub_old2", "customer": "cus_old",
        "payment_status": "paid",
        "metadata": {"user_id": _USER, "type": "subscription", "tier": "starter"},
    }, "evt_old_1")
    body = _post(client, "invoice.paid", {
        "id": "in_old_2", "subscription": "sub_old2", "billing_reason": "subscription_cycle",
    }, "evt_old_2")
    assert body["status"] == "subscription_renewed", body


def test_subscription_updated_takes_the_period_from_the_item(client):
    _post(client, "checkout.session.completed", {
        "id": "cs_upd", "subscription": "sub_upd", "customer": "cus_upd",
        "payment_status": "paid",
        "metadata": {"user_id": _USER, "type": "subscription", "tier": "starter"},
    }, "evt_upd_1")
    later2 = LATER + 2_592_000
    body = _post(client, "customer.subscription.updated", {
        "id": "sub_upd", "status": "active", "cancel_at_period_end": False, "metadata": {},
        "items": {"data": [{"current_period_start": LATER, "current_period_end": later2}]},
    }, "evt_upd_2")
    assert body["status"] == "updated"
    _, period_end = _run(_sub_row("sub_upd"))
    assert abs(period_end.replace(tzinfo=None) - webhooks._ts(later2).replace(tzinfo=None)).total_seconds() < 1


# ── chargebacks (charge.dispute.created) ─────────────────────────────

def _topup(client, pi):
    from core.credits.test_webhooks import _topup_event
    body = _post(client, "checkout.session.completed", _topup_event(pack="starter", payment_intent=pi)["data"]["object"], f"evt_top_{pi}")
    assert body["status"] != "error", body


def test_dispute_claws_back_from_its_own_payment_intent(client, monkeypatch):
    """stripe 15.x has no to_dict_recursive(): the old handler swallowed an
    AttributeError and answered 200, so no chargeback was ever clawed back."""
    def no_api(_cid):
        raise AssertionError("a dispute that names its payment_intent needs no API call")
    monkeypatch.setattr(webhooks.stripe.Charge, "retrieve", no_api)
    _topup(client, "pi_disp_1")
    body = _post(client, "charge.dispute.created",
                 {"id": "dp_1", "object": "dispute", "charge": "ch_disp_1", "payment_intent": "pi_disp_1"}, "evt_dp_1")
    assert body["status"] == "dispute", body
    assert body["tokens_clawed_back"] > 0


def test_dispute_without_payment_intent_reads_the_charge(client, monkeypatch):
    monkeypatch.setattr(webhooks.stripe.Charge, "retrieve", lambda cid: stripe.Charge.construct_from(
        {"id": cid, "object": "charge", "payment_intent": "pi_disp_2"}, "sk_test"))
    _topup(client, "pi_disp_2")
    body = _post(client, "charge.dispute.created",
                 {"id": "dp_2", "object": "dispute", "charge": "ch_disp_2"}, "evt_dp_2")
    assert body["status"] == "dispute", body


# ── which invoices renew a cycle, and at which tier (hm-#1194) ───────────

_PRICES = {
    "STRIPE_PRICE_SUB_STARTER": "price_starter_t",
    "STRIPE_PRICE_SUB_PLUS": "price_plus_t",
    "STRIPE_PRICE_SUB_POWER": "price_power_t",
}


@pytest.fixture
def prices(monkeypatch):
    for name, value in _PRICES.items():
        monkeypatch.setenv(name, value)


def _subscribe(client, sub_id, tier="starter"):
    body = _post(client, "checkout.session.completed", {
        "id": f"cs_{sub_id}", "subscription": sub_id, "customer": "cus_x",
        "payment_status": "paid",
        "payment_status": "paid",
        "metadata": {"user_id": _USER, "type": "subscription", "tier": tier},
    }, f"evt_{sub_id}")
    assert body["status"] == "subscription_activated", body


def _renewal(sub_id, invoice_id, reason="subscription_cycle", lines=None):
    invoice = {
        "id": invoice_id, "billing_reason": reason,
        "parent": {"type": "subscription_details", "subscription_details": {"subscription": sub_id}},
    }
    if lines is not None:
        invoice["lines"] = {"object": "list", "data": lines}
    return invoice


def _row(sub_id):
    from core.credits.models import Subscription
    from core.database.session import get_session

    async def read():
        async with get_session() as s:
            row = (await s.execute(select(Subscription).where(Subscription.stripe_sub_id == sub_id))).scalar_one()
            return row.tier, row.tokens_per_cycle
    return _run(read())


def _new_line(price_id, proration=False):
    """A line as API 2025-03-31 and later writes it."""
    return {"pricing": {"type": "price_details", "price_details": {"price": price_id}},
            "parent": {"type": "subscription_item_details",
                       "subscription_item_details": {"proration": proration}}}


def _old_line(price_id, proration=False):
    """A line as older API versions write it."""
    return {"price": {"id": price_id, "object": "price"}, "proration": proration}


@pytest.mark.parametrize("reason", ["subscription_update", "manual", "subscription_threshold", None])
def test_an_invoice_that_is_not_a_billing_cycle_credits_nothing(client, reason):
    """A plan change bills a proration invoice with reason subscription_update. It used
    to be credited as a whole new cycle, and the invoice-id dedup only stops replays."""
    _subscribe(client, "sub_reason")
    before = len(_run(_ledger("sub_reason")))
    body = _post(client, "invoice.paid", _renewal("sub_reason", f"in_{reason}", reason), f"evt_{reason}")
    assert body["status"] == "skipped", body
    assert _run(_ledger(f"in_{reason}")) == []
    assert len(_run(_ledger("sub_reason"))) == before


def test_a_billing_cycle_invoice_still_renews(client):
    _subscribe(client, "sub_cycle")
    body = _post(client, "invoice.paid", _renewal("sub_cycle", "in_cycle"), "evt_cycle")
    assert body["status"] == "subscription_renewed", body
    assert _run(_ledger("in_cycle")) == [SUBSCRIPTION_TIERS["starter"]["tokens"]]


@pytest.mark.parametrize("line", [_new_line, _old_line], ids=["new_api_line", "old_api_line"])
def test_the_renewal_credits_the_tier_stripe_billed(client, prices, line):
    """Downgraded in the portal: the stored row still says power, Stripe bills starter."""
    _subscribe(client, "sub_down", tier="power")
    body = _post(client, "invoice.paid",
                 _renewal("sub_down", "in_down", lines=[line("price_starter_t")]), "evt_down")
    assert body["status"] == "subscription_renewed", body
    assert body["tokens"] == SUBSCRIPTION_TIERS["starter"]["tokens"]
    assert _run(_ledger("in_down")) == [SUBSCRIPTION_TIERS["starter"]["tokens"]]
    assert _row("sub_down") == ("starter", SUBSCRIPTION_TIERS["starter"]["tokens"])


def test_proration_lines_do_not_pick_the_tier(client, prices):
    """The renewal after a mid-cycle upgrade lists prorations for BOTH plans beside the
    plain line for the new one. Only the plain line says what the next cycle is."""
    _subscribe(client, "sub_up", tier="starter")
    lines = [_new_line("price_starter_t", proration=True), _new_line("price_plus_t", proration=True),
             _new_line("price_plus_t")]
    body = _post(client, "invoice.paid", _renewal("sub_up", "in_up", lines=lines), "evt_up")
    assert body["tokens"] == SUBSCRIPTION_TIERS["plus"]["tokens"], body
    assert _row("sub_up")[0] == "plus"


@pytest.mark.parametrize("lines", [
    None, [], [_new_line("price_from_some_other_product")], [_new_line("price_starter_t", proration=True)],
], ids=["no_lines", "empty", "unknown_price", "only_proration"])
def test_without_a_known_price_the_stored_tier_is_kept(client, prices, lines):
    _subscribe(client, "sub_keep", tier="plus")
    body = _post(client, "invoice.paid", _renewal("sub_keep", "in_keep", lines=lines), "evt_keep")
    assert body["tokens"] == SUBSCRIPTION_TIERS["plus"]["tokens"], body
    assert _row("sub_keep")[0] == "plus"


def test_without_configured_price_ids_the_stored_tier_is_kept(client, monkeypatch):
    for name in _PRICES:
        monkeypatch.delenv(name, raising=False)
    _subscribe(client, "sub_noenv", tier="plus")
    body = _post(client, "invoice.paid", _renewal("sub_noenv", "in_noenv", lines=[_new_line("")]), "evt_noenv")
    assert body["tokens"] == SUBSCRIPTION_TIERS["plus"]["tokens"], body

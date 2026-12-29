"""Tests for the Stripe webhook handler — signed-payload → token grant pipeline.

Catches SDK-shape regressions (e.g. Event/StripeObject no longer inheriting
from dict, breaking every .get() in the handlers) by synthesizing a real
HMAC-signed checkout.session.completed payload and asserting tokens credit
through the same path Stripe traffic uses.

Run from ZugaApp/backend/:
    cd E:/Programming/ZugaApp/backend && python -m pytest \
        ../../ZugaCore/credits/test_webhooks.py -v
"""

import asyncio
import hashlib
import hmac
import json
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.credits import webhooks
from core.credits.routes import router


_WEBHOOK_SECRET = "whsec_test_abc123"
_USER_ID = "u1"  # seeded by conftest


def _sign_stripe_payload(payload: str, secret: str) -> str:
    """Build a Stripe-format signature header.

    Mirrors stripe.WebhookSignature.verify_header:
        signed_payload = f"{timestamp}.{payload}"
        sig = hmac_sha256_hex(secret, signed_payload)
        header = f"t={timestamp},v1={sig}"
    """
    timestamp = str(int(time.time()))
    signed = f"{timestamp}.{payload}".encode()
    sig = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={sig}"


def _topup_event(
    user_id: str = _USER_ID,
    pack: str = "starter",
    payment_intent: str = "pi_test_001",
    event_id: str = "evt_test_001",
) -> dict:
    """Minimal checkout.session.completed event for a top-up purchase."""
    return {
        "id": event_id,
        "object": "event",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": "cs_test_001",
                "object": "checkout.session",
                "payment_intent": payment_intent,
                "payment_status": "paid",
                "metadata": {
                    "user_id": user_id,
                    "type": "topup",
                    "pack": pack,
                },
            }
        },
    }


@pytest.fixture
def client(session, monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", _WEBHOOK_SECRET)

    app = FastAPI()
    app.include_router(router)

    with TestClient(app, raise_server_exceptions=True) as c:
        yield c


def _balance(user_id: str) -> dict:
    """Helper — read balance synchronously inside a test."""
    from core.credits.manager import get_balance
    return asyncio.get_event_loop().run_until_complete(get_balance(user_id))


# ── Happy path ───────────────────────────────────────────────────────────


def test_topup_webhook_credits_tokens(client):
    """Synthetic checkout.session.completed → handler returns 200 + credit applied.

    This is the regression test for the SDK-shape bug — any .get() crashing on
    a Stripe StripeObject would surface here as a 500 instead of 200.
    """
    payload = json.dumps(_topup_event(pack="starter"))
    sig = _sign_stripe_payload(payload, _WEBHOOK_SECRET)

    resp = client.post(
        "/api/webhooks/stripe",
        content=payload,
        headers={"stripe-signature": sig, "content-type": "application/json"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "topup_credited"
    assert body["pack"] == "starter"
    assert body["tokens"] == 200  # TOPUP_PACKS["starter"] = 200 tokens

    bal = _balance(_USER_ID)
    assert bal["purchased"] >= 200


def test_topup_webhook_idempotent_on_retry(client):
    """Re-delivering the same event credits once, not twice."""
    event = _topup_event(pack="starter", payment_intent="pi_idempotent_test")
    payload = json.dumps(event)
    headers = {
        "stripe-signature": _sign_stripe_payload(payload, _WEBHOOK_SECRET),
        "content-type": "application/json",
    }

    r1 = client.post("/api/webhooks/stripe", content=payload, headers=headers)
    assert r1.status_code == 200
    assert r1.json()["status"] == "topup_credited"
    bal_after_first = _balance(_USER_ID)["purchased"]

    headers2 = {
        "stripe-signature": _sign_stripe_payload(payload, _WEBHOOK_SECRET),
        "content-type": "application/json",
    }
    r2 = client.post("/api/webhooks/stripe", content=payload, headers=headers2)
    assert r2.status_code == 200
    assert r2.json()["status"] == "already_processed"

    bal_after_second = _balance(_USER_ID)["purchased"]
    assert bal_after_first == bal_after_second, "idempotency guard failed — double credit"


# ── Negative paths ───────────────────────────────────────────────────────


def test_invalid_signature_rejected(client):
    """Malformed sig header → 400, no token grant."""
    payload = json.dumps(_topup_event())
    resp = client.post(
        "/api/webhooks/stripe",
        content=payload,
        headers={
            "stripe-signature": "t=1234,v1=deadbeef",
            "content-type": "application/json",
        },
    )
    assert resp.status_code == 400


def test_topup_unknown_pack_returns_error(client):
    """A signed event with an unknown pack name returns error, no credit."""
    payload = json.dumps(_topup_event(pack="bogus_pack"))
    sig = _sign_stripe_payload(payload, _WEBHOOK_SECRET)

    resp = client.post(
        "/api/webhooks/stripe",
        content=payload,
        headers={"stripe-signature": sig, "content-type": "application/json"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "error"


def test_topup_missing_user_id_returns_error(client):
    """Metadata without user_id → error, no credit."""
    event = _topup_event()
    event["data"]["object"]["metadata"].pop("user_id")
    payload = json.dumps(event)
    sig = _sign_stripe_payload(payload, _WEBHOOK_SECRET)

    resp = client.post(
        "/api/webhooks/stripe",
        content=payload,
        headers={"stripe-signature": sig, "content-type": "application/json"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "error"


# ── Refund / dispute helpers ─────────────────────────────────────────────


def _post(client, event: dict) -> dict:
    """POST a signed event to the webhook handler. Returns parsed JSON body."""
    payload = json.dumps(event)
    sig = _sign_stripe_payload(payload, _WEBHOOK_SECRET)
    resp = client.post(
        "/api/webhooks/stripe",
        content=payload,
        headers={"stripe-signature": sig, "content-type": "application/json"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _refund_event(
    payment_intent: str,
    amount: int = 200,
    amount_refunded: int = 200,
    refund_id: str = "re_test_001",
    event_id: str = "evt_refund_001",
) -> dict:
    return {
        "id": event_id,
        "object": "event",
        "type": "charge.refunded",
        "data": {
            "object": {
                "id": "ch_test_001",
                "object": "charge",
                "payment_intent": payment_intent,
                "amount": amount,
                "amount_refunded": amount_refunded,
                "refunds": {"object": "list", "data": [{"id": refund_id, "amount": amount_refunded}]},
            }
        },
    }


# ── Refund happy paths ────────────────────────────────────────────────────


def test_full_refund_claws_back_all_tokens(client):
    """Refund of 100% of charge → all credited tokens deducted."""
    pi = "pi_refund_full"
    _post(client, _topup_event(pack="starter", payment_intent=pi))
    bal_before = _balance(_USER_ID)["purchased"]
    assert bal_before >= 200

    body = _post(client, _refund_event(pi, amount=200, amount_refunded=200))
    assert body["status"] == "refund"
    assert body["tokens_clawed_back"] == 200

    bal_after = _balance(_USER_ID)["purchased"]
    assert bal_after == bal_before - 200


def test_partial_refund_claws_back_proportional(client):
    """Refund of 50% of charge → half the credited tokens deducted."""
    pi = "pi_refund_partial"
    _post(client, _topup_event(pack="starter", payment_intent=pi))
    bal_before = _balance(_USER_ID)["purchased"]

    body = _post(client, _refund_event(pi, amount=200, amount_refunded=100))
    assert body["status"] == "refund"
    assert body["tokens_clawed_back"] == 100

    bal_after = _balance(_USER_ID)["purchased"]
    assert bal_after == bal_before - 100


def test_refund_idempotent_on_retry(client):
    """Re-delivering the same refund event deducts once, not twice."""
    pi = "pi_refund_idem"
    _post(client, _topup_event(pack="starter", payment_intent=pi))

    body1 = _post(client, _refund_event(pi, refund_id="re_idem_001"))
    assert body1["status"] == "refund"
    bal_after_first = _balance(_USER_ID)["purchased"]

    body2 = _post(client, _refund_event(pi, refund_id="re_idem_001"))
    assert body2["status"] == "already_processed"

    bal_after_second = _balance(_USER_ID)["purchased"]
    assert bal_after_first == bal_after_second


def test_refund_floors_at_zero_when_already_spent(client):
    """If tokens were spent before refund, deduction floors at 0 — no negative balance."""
    from core.credits.manager import claw_back_purchased_tokens
    # Simulate prior spend by drawing the bucket below the refund amount
    pi = "pi_refund_floor"
    _post(client, _topup_event(pack="starter", payment_intent=pi))
    asyncio.get_event_loop().run_until_complete(
        claw_back_purchased_tokens(_USER_ID, 150, stripe_id="manual_spend_simulation", reason="test_setup")
    )
    bal_pre_refund = _balance(_USER_ID)["purchased"]

    body = _post(client, _refund_event(pi, amount=200, amount_refunded=200))
    assert body["status"] == "refund"
    # Only what's left can be reclaimed
    assert body["tokens_clawed_back"] <= bal_pre_refund

    bal_after = _balance(_USER_ID)["purchased"]
    assert bal_after >= 0  # never negative


def test_refund_for_unknown_payment_intent_is_ignored(client, monkeypatch):
    """Refund event for a payment we never recorded → ignored, no error. Stripe is
    asked first whether it paid a plan invoice (hm-#1263); it did not."""
    monkeypatch.setattr(webhooks, "_init_stripe", lambda: None)
    monkeypatch.setattr(webhooks.stripe.InvoicePayment, "list", lambda **kw: {"data": []})
    body = _post(client, _refund_event(payment_intent="pi_never_seen"))
    assert body["status"] == "ignored"


# ── Partial refunds: each one takes back only its own share (hm-#902) ─────
#
# Stripe's charge.amount_refunded is the running total, so reading it per event took
# the whole running share again on every later refund. A refund's own id and own
# amount are what count. Charge below: 1000 cents bought the 200-token starter pack,
# so a refund of 250 cents is 50 tokens.


def _refund_obj(refund_id: str, amount: int, status: str = "succeeded") -> dict:
    return {"id": refund_id, "object": "refund", "amount": amount, "status": status}


def _partial_event(
    payment_intent: str, refunds: list[dict] | None, cumulative: int, event_id: str = "evt_partial",
) -> dict:
    """charge.refunded after some refunds, newest first. refunds=None: the list is not
    in the event (Stripe leaves it out unless asked to expand it)."""
    charge = {
        "id": "ch_partial", "object": "charge", "payment_intent": payment_intent,
        "amount": 1000, "amount_refunded": cumulative,
    }
    if refunds is not None:
        charge["refunds"] = {"object": "list", "data": refunds, "has_more": False}
    return {"id": event_id, "object": "event", "type": "charge.refunded", "data": {"object": charge}}


def _listing(*refunds: dict):
    """What stripe.Refund.list returns: the charge's refunds, newest first."""
    class Listing:
        def auto_paging_iter(self):
            return iter(refunds)
    return Listing()


def test_second_partial_refund_takes_only_its_own_share(client):
    pi = "pi_two_partials"
    _post(client, _topup_event(pack="starter", payment_intent=pi))
    bal_before = _balance(_USER_ID)["purchased"]

    first = _refund_obj("re_p1", 250)
    second = _refund_obj("re_p2", 250)
    one = _post(client, _partial_event(pi, [first], 250, "evt_p1"))
    two = _post(client, _partial_event(pi, [second, first], 500, "evt_p2"))

    assert (one["status"], one["tokens_clawed_back"]) == ("refund", 50)
    assert (two["status"], two["tokens_clawed_back"]) == ("refund", 50)
    # 500 of 1000 cents refunded = half of the 200 tokens, in total
    assert _balance(_USER_ID)["purchased"] == bal_before - 100


def test_redelivered_partial_refund_events_claw_back_nothing_more(client):
    pi = "pi_partial_redelivery"
    _post(client, _topup_event(pack="starter", payment_intent=pi))
    first, second = _refund_obj("re_r1", 250), _refund_obj("re_r2", 250)
    event_1 = _partial_event(pi, [first], 250, "evt_r1")
    event_2 = _partial_event(pi, [second, first], 500, "evt_r2")
    _post(client, event_1)
    _post(client, event_2)
    after_both = _balance(_USER_ID)["purchased"]

    # Stripe redelivers both, the older one last: its payload still names re_r1 only
    assert _post(client, event_2)["status"] == "already_processed"
    assert _post(client, event_1)["status"] == "already_processed"
    assert _balance(_USER_ID)["purchased"] == after_both


def test_refunds_missing_from_the_event_are_listed_from_stripe(client, monkeypatch):
    """Without the list in the event, the old key was refund_<charge id>: the second
    partial refund read as already processed and clawed back nothing."""
    monkeypatch.setattr(webhooks, "_init_stripe", lambda: None)
    pi = "pi_listed"
    _post(client, _topup_event(pack="starter", payment_intent=pi))
    bal_before = _balance(_USER_ID)["purchased"]
    first, second = _refund_obj("re_l1", 250), _refund_obj("re_l2", 250)

    listed = {}
    def fake_list(**kwargs):
        listed.update(kwargs)
        return _listing(*listing_now)
    monkeypatch.setattr(webhooks.stripe.Refund, "list", fake_list)

    listing_now = [first]
    one = _post(client, _partial_event(pi, None, 250, "evt_l1"))
    listing_now = [second, first]
    two = _post(client, _partial_event(pi, None, 500, "evt_l2"))

    assert listed["charge"] == "ch_partial"
    assert (one["tokens_clawed_back"], two["tokens_clawed_back"]) == (50, 50)
    assert _balance(_USER_ID)["purchased"] == bal_before - 100


def test_an_event_that_arrives_late_still_gets_every_refund_once(client, monkeypatch):
    """Event 2 first: it sees both refunds in Stripe's list and takes both shares.
    Event 1 afterwards finds both done."""
    monkeypatch.setattr(webhooks, "_init_stripe", lambda: None)
    pi = "pi_out_of_order"
    _post(client, _topup_event(pack="starter", payment_intent=pi))
    bal_before = _balance(_USER_ID)["purchased"]
    first, second = _refund_obj("re_o1", 250), _refund_obj("re_o2", 250)
    monkeypatch.setattr(webhooks.stripe.Refund, "list", lambda **kw: _listing(second, first))

    two = _post(client, _partial_event(pi, None, 500, "evt_o2"))
    one = _post(client, _partial_event(pi, None, 250, "evt_o1"))

    assert (two["status"], two["tokens_clawed_back"]) == ("refund", 100)
    assert one["status"] == "already_processed"
    assert _balance(_USER_ID)["purchased"] == bal_before - 100


def test_a_failed_refund_takes_nothing_back(client):
    pi = "pi_failed_refund"
    _post(client, _topup_event(pack="starter", payment_intent=pi))
    bal_before = _balance(_USER_ID)["purchased"]
    body = _post(client, _partial_event(pi, [_refund_obj("re_f1", 250, status="failed")], 250, "evt_f1"))
    assert body["status"] == "ignored"
    assert _balance(_USER_ID)["purchased"] == bal_before


# ── Past-due (subscription payment failed) ────────────────────────────────


def test_payment_failed_event_with_no_invoice_is_ignored(client):
    """payment_intent.payment_failed without an invoice → ignored gracefully.

    Verifies the SDK-shape fix from today (getattr instead of .get on the
    StripeObject returned by stripe.Invoice.retrieve()) still allows the
    handler to short-circuit cleanly when there's no invoice.
    """
    event = {
        "id": "evt_payment_failed_001",
        "object": "event",
        "type": "payment_intent.payment_failed",
        "data": {"object": {"id": "pi_failed_001", "object": "payment_intent"}},
    }
    body = _post(client, event)
    assert body["status"] == "ignored"

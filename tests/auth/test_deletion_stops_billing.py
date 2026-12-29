"""Deleting an account stops its billing first, or deletes nothing (hm-#1334).

Through the real DELETE /api/auth/users/me. Stripe is faked; anything not faked
points at a closed local port.
"""
from types import SimpleNamespace

import pytest
import stripe
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from core.auth import account_deletion as ad
from core.auth import routes
from core.auth.middleware import get_current_user

UID = "u1"  # seeded by the db fixture
EMAIL = "u1@example.com"


class Page(list):
    def auto_paging_iter(self):
        return iter(self)


@pytest.fixture
def sql(db, monkeypatch):
    from core.database.session import get_session

    async def _go(statements):
        rows = None
        async with get_session() as s:
            for q in statements:
                res = await s.execute(text(q))
                if res.returns_rows:
                    rows = [tuple(r) for r in res.fetchall()]
        return rows

    monkeypatch.setattr(ad, "_hooks", {})

    async def revoke(sign_in):
        return None

    monkeypatch.setattr(routes, "revoke_all_sessions_for_user", revoke)
    return lambda *q: db.run_until_complete(_go(q))


@pytest.fixture
def client(sql):
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=UID, email=EMAIL)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def vendor(monkeypatch):
    """Stripe holding one customer of ours, one of somebody else's on the same email."""
    state = SimpleNamespace(
        subs={"sub_row": "active", "sub_unrecorded": "past_due", "sub_theirs": "active"},
        owned={"cus_row": ["sub_row"], "cus_other": ["sub_unrecorded"], "cus_theirs": ["sub_theirs"]},
        open_checkouts={"cus_row": ["cs_open"]}, expired=[], down=False)

    def cancel(sid):
        if state.down:
            raise stripe.APIConnectionError("Stripe is down")
        state.subs[sid] = "canceled"

    monkeypatch.setattr(stripe, "api_base", "http://127.0.0.1:9")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "not-a-real-stripe-key")
    monkeypatch.setattr(stripe.Customer, "list", lambda **kw: Page([
        SimpleNamespace(id="cus_other", metadata={"user_id": UID}),
        SimpleNamespace(id="cus_theirs", metadata={"user_id": "somebody-else"})]))
    monkeypatch.setattr(stripe.Subscription, "list", lambda **kw: Page(
        SimpleNamespace(id=s) for s in state.owned.get(kw["customer"], [])))
    monkeypatch.setattr(stripe.Subscription, "retrieve", lambda sid: SimpleNamespace(status=state.subs[sid]))
    monkeypatch.setattr(stripe.Subscription, "cancel", cancel)
    monkeypatch.setattr(stripe.checkout.Session, "list", lambda **kw: Page(
        SimpleNamespace(id=c) for c in state.open_checkouts.get(kw["customer"], [])))
    monkeypatch.setattr(stripe.checkout.Session, "expire", state.expired.append)
    return state


def _subscribed(sql):
    sql("INSERT INTO subscription (user_id, tier, stripe_sub_id, stripe_cust_id, status,"
        " tokens_per_cycle, created_at, updated_at) VALUES"
        f" ('{UID}', 'starter', 'sub_row', 'cus_row', 'active', 950, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)")


def _delete(client):
    return client.request("DELETE", "/api/auth/users/me", json={"confirm": EMAIL})


def test_delete_cancels_every_stripe_plan_of_this_account_only(client, sql, vendor):
    _subscribed(sql)

    res = _delete(client)

    assert res.status_code == 200, res.text
    assert vendor.subs == {"sub_row": "canceled", "sub_unrecorded": "canceled", "sub_theirs": "active"}
    assert vendor.expired == ["cs_open"]
    assert sql(f"SELECT id FROM users WHERE id = '{UID}'") == []


def test_failed_cancel_keeps_the_account_and_says_so(client, sql, vendor):
    _subscribed(sql)
    vendor.down = True

    res = _delete(client)

    assert res.status_code == 409, res.text
    assert res.json()["detail"].startswith("Nothing was deleted")
    assert sql(f"SELECT id FROM users WHERE id = '{UID}'") == [(UID,)]
    assert sql("SELECT stripe_sub_id FROM subscription") == [("sub_row",)]

    vendor.down = False
    assert _delete(client).status_code == 200


def test_open_plan_with_no_stripe_key_keeps_the_account(client, sql, monkeypatch):
    _subscribed(sql)
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)

    res = _delete(client)

    assert res.status_code == 409, res.text
    assert sql(f"SELECT id FROM users WHERE id = '{UID}'") == [(UID,)]


def test_account_without_payments_set_up_still_deletes(client, sql, monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)

    assert _delete(client).status_code == 200


def _tebex_plan(sql, expires="NULL", status="active"):
    sql("CREATE TABLE gamer_subscription (user_id TEXT, tier TEXT, status TEXT,"
        " tebex_transaction_id TEXT, expires_at DATETIME)",
        f"INSERT INTO gamer_subscription VALUES ('{UID}', 'pro', '{status}', 'tbx-1', {expires})")


def test_renewing_tebex_plan_blocks_deletion_before_anything_is_touched(client, sql, vendor):
    _subscribed(sql)
    _tebex_plan(sql)

    res = _delete(client)

    assert res.status_code == 409, res.text
    assert "Tebex" in res.json()["detail"]
    assert vendor.subs["sub_row"] == "active"  # Stripe was not touched either
    assert sql(f"SELECT id FROM users WHERE id = '{UID}'") == [(UID,)]


def test_tebex_plan_already_set_to_end_does_not_block(client, sql, monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    _tebex_plan(sql, expires="'2027-01-01'")

    assert _delete(client).status_code == 200


# ── Stripe does not know it, or nothing was ever bought ─────────────────


def _raise(error):
    def call(*args, **kwargs):
        raise error

    return call


def _unknown(kind="subscription", code="resource_missing"):
    return stripe.InvalidRequestError(f"No such {kind}", param="id", code=code)


def test_a_stored_plan_stripe_does_not_know_does_not_block(client, sql, vendor, monkeypatch):
    _subscribed(sql)
    monkeypatch.setattr(stripe.Customer, "list", lambda **kw: Page())
    monkeypatch.setattr(stripe.checkout.Session, "list", _raise(_unknown("customer")))
    monkeypatch.setattr(stripe.Subscription, "list", _raise(_unknown("customer")))
    monkeypatch.setattr(stripe.Subscription, "retrieve", _raise(_unknown()))

    res = _delete(client)

    assert res.status_code == 200, res.text


def test_any_other_stripe_refusal_still_keeps_the_account(client, sql, vendor, monkeypatch):
    _subscribed(sql)
    monkeypatch.setattr(stripe.Subscription, "retrieve", _raise(_unknown(code="something_else")))

    assert _delete(client).status_code == 409


@pytest.mark.parametrize("error", [
    stripe.APIConnectionError("Stripe is down"), stripe.AuthenticationError("bad key")])
def test_someone_who_never_paid_can_delete_while_stripe_is_unusable(client, sql, vendor, monkeypatch, error):
    for target in (stripe.Customer, stripe.Subscription, stripe.checkout.Session):
        monkeypatch.setattr(target, "list", _raise(error))

    res = _delete(client)

    assert res.status_code == 200, res.text


# ── failing after the cancel ────────────────────────────────────────────


def _broken_cleaner(monkeypatch):
    async def cleaner(person, preview):
        raise OSError("file store is away")

    monkeypatch.setitem(ad._hooks, "broken", cleaner)


def test_deletion_failing_after_the_cancel_says_the_plan_is_cancelled(client, sql, vendor, monkeypatch):
    _subscribed(sql)
    _broken_cleaner(monkeypatch)

    res = _delete(client)

    assert res.status_code == 500, res.text
    assert vendor.subs["sub_row"] == "canceled"
    assert "subscription is cancelled" in res.json()["detail"]
    assert sql(f"SELECT id FROM users WHERE id = '{UID}'") == [(UID,)]


def test_deletion_crashing_after_the_cancel_says_the_plan_is_cancelled(client, sql, vendor, monkeypatch):
    _subscribed(sql)

    async def crash(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(ad, "delete_person_data", crash)

    res = _delete(client)

    assert res.status_code == 500, res.text
    assert "subscription is cancelled" in res.json()["detail"]


def test_deletion_failing_with_no_plan_says_nothing_about_one(client, sql, vendor, monkeypatch):
    _broken_cleaner(monkeypatch)
    monkeypatch.setattr(stripe.Customer, "list", lambda **kw: Page())

    res = _delete(client)

    assert res.status_code == 500, res.text
    assert "subscription" not in res.json()["detail"]


def test_a_half_done_cancel_says_one_plan_is_already_cancelled(client, sql, vendor, monkeypatch):
    _subscribed(sql)
    working = stripe.Subscription.cancel

    def cancel(sid):
        if sid == "sub_unrecorded":
            raise stripe.APIConnectionError("Stripe is down")
        working(sid)

    monkeypatch.setattr(stripe.Subscription, "cancel", cancel)

    res = _delete(client)

    assert res.status_code == 409, res.text
    assert vendor.subs["sub_row"] == "canceled"
    assert "already cancelled" in res.json()["detail"]


def test_a_refunded_tebex_plan_still_blocks_deletion(client, sql, monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    _tebex_plan(sql, status="revoked")

    assert _delete(client).status_code == 409

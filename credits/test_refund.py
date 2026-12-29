"""A spend can be handed back when the thing it paid for never started (hm-#1357).

Charge first, refund only on a proven non-start: the refund puts the tokens back in the
buckets they came from, gives the monthly-cap room back, and runs once however often it
is asked.

Run like the other credits tests: `core` must resolve to ZugaCore.
"""

import asyncio

from sqlalchemy import select

from core.credits import manager
from core.credits.models import CreditLedger, TokenBalance, TokenTransaction
from core.database.session import get_session


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


async def _wallet() -> tuple:
    async with get_session() as s:
        w = (await s.execute(select(TokenBalance).where(TokenBalance.user_id == "u1"))).scalar_one()
    return (w.free_tokens, w.sub_rollover, w.sub_tokens, w.purchased_tokens, w.cap_spent_tokens)


async def _rows(model):
    async with get_session() as s:
        return list((await s.execute(select(model).order_by(model.id))).scalars().all())


async def _seed(**columns):
    async with get_session() as s:
        s.add(TokenBalance(user_id="u1", **{
            "free_tokens": 0, "sub_tokens": 0, "sub_rollover": 0, "purchased_tokens": 0, **columns,
        }))


async def _charge(tokens):
    return await manager.spend_with_receipt("u1", "u1@example.com", tokens, 0.25, "svc", "why")


def test_a_refund_puts_every_bucket_and_the_cap_back(session):
    async def go():
        await _seed(free_tokens=10, sub_rollover=20, sub_tokens=30, purchased_tokens=40)
        await manager.set_spending_cap("u1", 100)
        receipt = await _charge(45)
        after_charge = await _wallet()
        refunded = await manager.refund_spend(receipt)
        return after_charge, refunded, await _wallet(), await _rows(TokenTransaction), await _rows(CreditLedger)

    after_charge, refunded, wallet, txs, ledger = _run(go())
    assert after_charge == (0, 0, 15, 40, 45)
    assert refunded is True
    assert wallet == (10, 20, 30, 40, 0)
    assert [(t.type, t.amount, t.balance_after) for t in txs] == [("spend", -45, 55), ("refund", 45, 100)]
    assert sum(r.tokens_charged for r in ledger) == 0 and sum(r.cost_usd for r in ledger) == 0


def test_a_second_refund_of_the_same_spend_changes_nothing(session):
    async def go():
        await _seed(purchased_tokens=40)
        await manager.set_spending_cap("u1", 100)
        first = await _charge(5)
        await _charge(7)
        answers = [await manager.refund_spend(first), await manager.refund_spend(first)]
        return answers, await _wallet(), await _rows(TokenTransaction)

    answers, wallet, txs = _run(go())
    assert answers == [True, False]
    assert wallet == (0, 0, 0, 33, 7)
    assert [t.type for t in txs] == ["spend", "spend", "refund"]


def test_a_refused_spend_gives_no_receipt_and_writes_nothing(session):
    async def go():
        await _seed(purchased_tokens=40)
        await manager.set_spending_cap("u1", 3)
        return await _charge(5), await _wallet(), await _rows(TokenTransaction)

    receipt, wallet, txs = _run(go())
    assert receipt is None and txs == []
    assert wallet == (0, 0, 0, 40, 0)


def test_a_refund_leaves_a_newer_cap_window_alone(session):
    async def go():
        await _seed(purchased_tokens=40)
        await manager.set_spending_cap("u1", 100)
        receipt = await _charge(5)
        async with get_session() as s:
            w = (await s.execute(select(TokenBalance).where(TokenBalance.user_id == "u1"))).scalar_one()
            w.cap_period_start = w.cap_period_start.replace(year=w.cap_period_start.year + 1)
            w.cap_spent_tokens = 9
        await manager.refund_spend(receipt)
        return await _wallet()

    assert _run(go()) == (0, 0, 0, 40, 9)


def test_refunding_an_admin_spend_adds_no_tokens(session, monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", "u1@example.com")

    async def go():
        from core.auth.models import UserRecord
        async with get_session() as s:
            (await s.get(UserRecord, "u1")).email_verified = True
        await _seed(purchased_tokens=40)
        receipt = await _charge(5)
        return await manager.refund_spend(receipt), await _wallet(), await _rows(CreditLedger)

    refunded, wallet, ledger = _run(go())
    assert refunded is True and wallet == (0, 0, 0, 40, 0)
    assert sum(r.cost_usd for r in ledger) == 0

"""Wallet arithmetic after every change became one guarded UPDATE (hm-#900).

The races themselves are in test_webhook_concurrency.py. These pin what the UPDATEs must
still do for one caller: spend order, the ledger's balance_after, the floor, the cap.

Run like the other credits tests: `core` must resolve to ZugaCore.
"""

import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from core.credits import manager
from core.credits.models import TokenBalance, TokenTransaction
from core.database.session import get_session


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


async def _wallet(user_id="u1") -> TokenBalance:
    async with get_session() as s:
        return (await s.execute(select(TokenBalance).where(TokenBalance.user_id == user_id))).scalar_one()


async def _ledger(tx_type, user_id="u1") -> list[TokenTransaction]:
    async with get_session() as s:
        result = await s.execute(
            select(TokenTransaction).where(TokenTransaction.user_id == user_id, TokenTransaction.type == tx_type)
            .order_by(TokenTransaction.id)
        )
        return list(result.scalars().all())


async def _seed(**buckets):
    async with get_session() as s:
        s.add(TokenBalance(user_id="u1", **{
            "free_tokens": 0, "sub_tokens": 0, "sub_rollover": 0, "purchased_tokens": 0, **buckets,
        }))


async def _spend(tokens):
    return await manager.try_spend("u1", "u1@example.com", tokens, 0.0, "svc", "reason")


def test_a_spend_runs_through_the_buckets_in_order_and_ledgers_what_is_left(session):
    async def go():
        await _seed(free_tokens=10, sub_rollover=20, sub_tokens=30, purchased_tokens=40)
        assert await _spend(45) is True
        return await _wallet(), await _ledger("spend")

    wallet, spends = _run(go())
    assert (wallet.free_tokens, wallet.sub_rollover, wallet.sub_tokens, wallet.purchased_tokens) == (0, 0, 15, 40)
    assert [(t.amount, t.source, t.balance_after) for t in spends] == [(-45, "free", 55)]


def test_a_spend_larger_than_the_wallet_changes_nothing(session):
    async def go():
        await _seed(free_tokens=10, purchased_tokens=40)
        return await _spend(51), await _wallet(), await _ledger("spend")

    ok, wallet, spends = _run(go())
    assert ok is False and spends == []
    assert (wallet.free_tokens, wallet.purchased_tokens) == (10, 40)


def test_record_spend_takes_what_is_there_and_floors_at_zero(session):
    async def go():
        await _seed(free_tokens=10, purchased_tokens=5)
        await manager.record_spend("u1", 100, 0.0, "svc", "reason")
        return await _wallet(), await _ledger("spend")

    wallet, spends = _run(go())
    assert (wallet.free_tokens, wallet.purchased_tokens) == (0, 0)
    assert spends[0].balance_after == 0


def test_claw_back_floors_at_what_is_left_and_ledgers_that_amount(session):
    async def go():
        await _seed(free_tokens=7, purchased_tokens=30)
        result = await manager.claw_back_purchased_tokens("u1", 50, stripe_id="re_floor")
        return result, await _wallet(), await _ledger("refund")

    result, wallet, refunds = _run(go())
    assert result == {"tokens_clawed_back": 30, "new_total": 7}
    assert wallet.purchased_tokens == 0
    assert [(t.amount, t.balance_after) for t in refunds] == [(-30, 7)]


def test_a_renewal_rolls_the_old_cycle_over_and_sets_the_new_one(session):
    async def go():
        await _seed(sub_tokens=100, purchased_tokens=5)
        first = await manager.add_subscription_tokens("u1", 950, stripe_id="in_1")
        after_first = await _wallet()
        second = await manager.add_subscription_tokens("u1", 950, stripe_id="in_2")
        return first, after_first, second, await _wallet()

    first, after_first, second, wallet = _run(go())
    assert (after_first.sub_tokens, after_first.sub_rollover) == (950, 100)
    assert after_first.sub_rollover_exp is not None
    assert first["new_total"] == 1055
    # the second renewal rolls the first cycle's 950 over and drops the earlier 100: one cycle max
    assert (wallet.sub_tokens, wallet.sub_rollover) == (950, 950)
    assert second["new_total"] == 1905


def test_a_first_renewal_with_nothing_left_does_not_start_a_rollover(session):
    async def go():
        await _seed()
        await manager.add_subscription_tokens("u1", 950, stripe_id="in_1")
        return await _wallet()

    wallet = _run(go())
    assert (wallet.sub_tokens, wallet.sub_rollover, wallet.sub_rollover_exp) == (950, 0, None)


def test_the_monthly_cap_counts_spends_and_rolls_after_thirty_days(session):
    async def go():
        await _seed(purchased_tokens=1000)
        await manager.set_spending_cap("u1", 20)
        assert await _spend(15) is True
        assert await _spend(10) is False  # 15 + 10 > 20
        async with get_session() as s:    # 31 days on, the window starts over
            row = (await s.execute(select(TokenBalance).where(TokenBalance.user_id == "u1"))).scalar_one()
            row.cap_period_start = datetime.now(timezone.utc) - timedelta(days=31)
        assert await _spend(10) is True
        return await manager.get_spending_cap("u1")

    cap = _run(go())
    assert cap["spent_this_period"] == 10


def test_a_spend_over_the_cap_in_a_fresh_window_is_refused(session):
    async def go():
        await _seed(purchased_tokens=1000)
        await manager.set_spending_cap("u1", 20)
        return await _spend(25), await _wallet()

    ok, wallet = _run(go())
    assert ok is False and wallet.purchased_tokens == 1000


def test_transfer_moves_tokens_and_ledgers_both_sides(session):
    async def go():
        await _seed(free_tokens=10, purchased_tokens=100)
        async with get_session() as s:
            moved = await manager.transfer_tokens(
                session=s, buyer_id="u1", seller_id="seller", amount=50, creator_cut=35, platform_cut=15,
            )
        return moved, await _wallet(), await _wallet("seller")

    moved, buyer, seller = _run(go())
    assert (buyer.free_tokens, buyer.purchased_tokens) == (0, 60)
    assert seller.purchased_tokens == 35
    assert (moved["buyer_balance_after"], moved["seller_balance_after"]) == (60, 35)

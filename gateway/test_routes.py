"""hm-#1386: /api/ai/chat asks every limit before it pays the provider; /api/ai/tts is gone.

A user could set their own monthly cap to 0 and get paid answers for free: the check
before the call read the wallet only, and the charge after it was refused by the cap.

Run like the credits tests, with `core` resolving to ZugaCore and to ZugaPlatform's
core.budget: from ZugaPlatform's `backend/`, `pytest core/gateway/test_routes.py`.
"""
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import core.database.session as session_mod
from app.config import settings
from core.auth.middleware import get_current_user
from core.auth.models import CurrentUser, UserRecord
from core.budget import manager as budget
from core.credits import manager
from core.credits.models import CreditLedger, TokenBalance
from core.database.session import get_session, init_db
from core.gateway import routes
from core.gateway.providers import AIResponse

pytestmark = pytest.mark.asyncio

BODY = {"messages": [{"role": "user", "content": "hello"}], "max_tokens": 100, "task": "onboarding"}
COST = 0.0001


@pytest_asyncio.fixture
async def provider(monkeypatch):
    """The fake Venice call. The wallet, cap, ledger and daily budget are the real ones."""
    monkeypatch.setenv("ADMIN_EMAILS", "")
    monkeypatch.setattr(settings, "daily_budget_limit", 10.0)
    eng = create_async_engine("sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(session_mod, "_engine", eng)
    monkeypatch.setattr(session_mod, "_async_session",
                        async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False))
    await init_db()
    async with get_session() as s:
        s.add(UserRecord(id="u1", email="u1@example.com", auth_provider="password", role="user"))
        s.add(TokenBalance(user_id="u1", free_tokens=100.0))
    call = AsyncMock(return_value=AIResponse(
        content="hi", model="kimi-k2-5", input_tokens=10, output_tokens=20, cost_usd=COST))
    monkeypatch.setattr(routes, "call_venice", call)
    yield call
    await eng.dispose()


async def _post(path, body):
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(id="u1", email="u1@example.com")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        return await c.post(path, json=body)


async def _ledger():
    async with get_session() as s:
        return list((await s.execute(select(CreditLedger))).scalars())


async def test_the_tts_route_is_gone(provider):
    assert (await _post("/api/ai/tts", {"text": "hello"})).status_code == 404


async def test_a_cap_of_zero_is_refused_before_the_provider_is_called(provider):
    await manager.set_spending_cap("u1", 0)
    r = await _post("/api/ai/chat", BODY)
    assert r.status_code == 402
    assert r.json()["detail"]["error"] == "spending_cap_reached"
    assert provider.await_count == 0


async def test_a_cap_already_used_up_is_refused_before_the_provider_is_called(provider):
    await manager.set_spending_cap("u1", 20)
    assert await manager.try_spend("u1", "u1@example.com", 20, 0.0, "svc", "reason")
    r = await _post("/api/ai/chat", BODY)
    assert r.status_code == 402
    assert provider.await_count == 0


async def test_an_empty_wallet_is_refused_as_before(provider):
    assert await manager.try_spend("u1", "u1@example.com", 100, 0.0, "svc", "reason")
    r = await _post("/api/ai/chat", BODY)
    assert (r.status_code, r.json()["detail"]["error"]) == (402, "insufficient_tokens")
    assert provider.await_count == 0


async def test_a_used_up_daily_budget_is_refused_before_the_provider_is_called(provider, monkeypatch):
    monkeypatch.setattr(settings, "daily_budget_limit", 0.0)
    assert (await _post("/api/ai/chat", BODY)).status_code == 503
    assert provider.await_count == 0


async def test_under_the_cap_the_spend_is_recorded_everywhere(provider):
    await manager.set_spending_cap("u1", 50)
    r = await _post("/api/ai/chat", BODY)
    assert (r.status_code, r.json()["content"], provider.await_count) == (200, "hi", 1)

    tokens = manager.dollars_to_tokens(COST)
    [row] = await _ledger()
    assert (row.service, row.reason, row.cost_usd, row.tokens_charged) == ("venice", "onboarding", COST, tokens)
    assert (await manager.get_spending_cap("u1"))["spent_this_period"] == pytest.approx(tokens)
    assert (await budget.get_budget_status())["spent_today"] == pytest.approx(COST)


async def test_a_call_dearer_than_the_wallet_takes_what_is_left(provider):
    provider.return_value.cost_usd = 50.0
    assert (await _post("/api/ai/chat", BODY)).status_code == 200
    assert (await manager.get_balance("u1"))["total"] == 0
    assert len(await _ledger()) == 1


async def test_text_in_content_parts_counts_toward_the_estimate(provider):
    await manager.set_spending_cap("u1", 1)
    parts = [{"type": "text", "text": "word " * 40_000}]
    r = await _post("/api/ai/chat", {**BODY, "messages": [{"role": "user", "content": parts}]})
    assert r.status_code == 402
    assert provider.await_count == 0


# ── one model is sold (hm-#1472) ────────────────────────────────────────


async def _balance():
    return (await manager.get_balance("u1"))["total"]


@pytest.mark.parametrize("model", ["claude-opus-4-6", "llama-3.3-70b", "Kimi-K2-5", "gpt-5", "fastest"])
async def test_another_model_is_refused_before_the_provider_is_called(provider, model):
    before = await _balance()

    r = await _post("/api/ai/chat", {**BODY, "model": model})

    assert r.status_code == 400, r.text
    assert r.json()["detail"]["error"] == "unsupported_model"
    assert "kimi-k2-5" in r.json()["detail"]["message"]
    assert provider.await_count == 0
    assert await _ledger() == [] and await _balance() == before


@pytest.mark.parametrize("extra", [{}, {"model": None}, {"model": ""}, {"model": "kimi-k2-5"}, {"model": "fast"}])
async def test_every_name_callers_send_runs_the_one_model(provider, extra):
    r = await _post("/api/ai/chat", {**BODY, **extra})

    assert r.status_code == 200, r.text
    assert provider.await_args.kwargs["model"] == "kimi-k2-5"


def test_chat_is_priced_at_what_venice_bills():
    """Venice answers kimi-k2-5 with kimi-k2-6: $0.75 in, $3.50 out per 1M tokens (its price list, 2026-12-29)."""
    from core.gateway.providers import estimate_chat_cost

    assert estimate_chat_cost(1_000_000, 0) == pytest.approx(0.75)
    assert estimate_chat_cost(0, 1_000_000) == pytest.approx(3.50)

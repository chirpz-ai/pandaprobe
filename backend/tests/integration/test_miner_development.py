"""Local period recovery with real PostgreSQL, Redis and a synthetic decision provider."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
import redis.asyncio as redis
from sqlalchemy import select, text, update

from app.infrastructure.db.engine import async_session_factory
from app.infrastructure.db.models import (
    DecisionUsageModel,
    SubscriptionModel,
    TraceModel,
    UsageRecordModel,
)
from app.infrastructure.db.repositories.billing_repo import BillingRepository
from app.infrastructure.db.repositories.decision_usage_repo import DecisionLedger
from app.infrastructure.db.repositories.miner_maintenance_repo import dispatch_history
from app.infrastructure.db.repositories.miner_repo import PeriodTransition, subscription
from app.registry.constants import SubscriptionPlan, SubscriptionStatus
from app.registry.exceptions import AuthorizationError
from app.registry.settings import Environment, settings
from app.services.usage_service import UsageService

from .test_miner_api import API, CONSENT, synthetic_api, get, headers
from .test_miner_billing import reservation
from .test_miner_worker import ORG, PROJECT, activate, drain, synthetic_worker


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", Environment.DEVELOPMENT)
    monkeypatch.setattr(settings, "AUTH_ENABLED", False)


async def offline(db, *, plan=SubscriptionPlan.DEVELOPMENT, **fields):
    """Move the seeded subscription and its existing usage back several cycles."""
    end = datetime.now(UTC) - timedelta(days=105)
    start = end - timedelta(days=30)
    await db.execute(
        update(SubscriptionModel)
        .where(SubscriptionModel.org_id == ORG)
        .values(
            plan=plan,
            stripe_subscription_id=None,
            current_period_start=start,
            current_period_end=end,
            **fields,
        )
    )
    await db.execute(
        update(UsageRecordModel)
        .where(UsageRecordModel.org_id == ORG)
        .values(period_start=start, period_end=end, trace_count=17)
    )
    await db.commit()
    return end


async def test_old_traces_allow_activation_then_separate_backfill(local, api, db_session, worker, seed_trace):
    api.headers.pop("Authorization")
    end = await offline(db_session)
    old = end - timedelta(days=1)
    trace = await seed_trace(input="Question", output="Answer", started_at=old, ended_at=old, session_id=None)
    await db_session.execute(update(TraceModel).where(TraceModel.trace_id == trace.trace_id).values(created_at=old))
    await db_session.commit()

    policy = {"cap": 2}
    forecast = await api.post(API + "/estimate", json={"policy": policy})
    assert forecast.status_code == 200, forecast.text
    quote = forecast.json()
    assert quote["example"] and quote["sample"] == 0 and quote["plan"] == "DEVELOPMENT"
    assert datetime.fromisoformat(quote["period_end"]) == end + timedelta(days=120)
    assert (await get(api, "/usage"))["period_end"] == quote["period_end"]
    assert await db_session.scalar(select(SubscriptionModel.current_period_end)) == end
    await db_session.commit()
    body = dict(policy=policy, expected_version=0, consent=CONSENT, estimate_id=quote["estimate_id"])
    result = await api.post(API + "/start", headers=headers(), json=body)
    assert result.status_code == 200 and result.json()["state"] == "RUNNING", result.text
    assert not await drain(db_session, worker) and not worker.provider.calls

    window = dict(
        origin="backfill",
        kind="trace",
        start=(old - timedelta(hours=1)).isoformat(),
        end=end.isoformat(),
        event_limit=1,
    )
    preview = (await api.post(API + "/estimate", json={"policy": policy, **window})).json()
    assert preview["trace_scans"] == 1 and not preview["example"]
    assert not await dispatch_history(db_session)
    approval = dict(expected_version=1, accepted=True, estimate_id=preview["estimate_id"], **window)
    assert (await api.post(API + "/backfills", headers=headers(), json=approval)).status_code == 202
    assert await dispatch_history(db_session) == 1
    assert len(await drain(db_session, worker)) == 1
    await seed_trace(input="New question", output="Reply", session_id=None)
    assert len(await drain(db_session, worker)) == 1
    assert len(worker.provider.calls) == 2
    usage = await get(api, "/usage")
    assert usage["total_events"] == 2 and usage["remaining"] == 0
    assert usage["origins"] == {"live": 1, "backfill": 1, "catch_up": 0}
    assert usage["forecast"]["incremental_overage"] == "0"


async def test_concurrent_local_renewal_skips_idle_windows_and_preserves_history(local, db_session):
    end = await offline(db_session)
    async with async_session_factory.begin() as db:
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        sub, _ = await subscription(db, PROJECT)
        assert sub.current_period_end == end

    async def resolve(i):
        async with async_session_factory.begin() as db:
            if i % 2:
                sub = await BillingRepository(db).get_subscription_by_org(ORG)
            else:
                sub, _ = await subscription(db, PROJECT, lock=True)
            return sub.current_period_start

    current = end + timedelta(days=90)
    assert set(await asyncio.gather(*(resolve(i) for i in range(6)))) == {current}
    records = await db_session.scalars(
        select(UsageRecordModel).where(UsageRecordModel.org_id == ORG).order_by(UsageRecordModel.period_start)
    )
    previous, new = records
    assert previous.period_end == end and previous.trace_count == 17 and not previous.billed
    assert new.period_start == current and new.period_end == current + timedelta(days=30)
    assert new.trace_count == 0 and not new.billed


async def test_worker_can_renew_without_an_open_dashboard(local, worker, db_session, seed_trace):
    await db_session.execute(
        update(SubscriptionModel)
        .where(SubscriptionModel.org_id == ORG)
        .values(plan=SubscriptionPlan.DEVELOPMENT, stripe_subscription_id=None)
    )
    await activate(db_session, cap=1)
    end = await offline(db_session)
    sub = await db_session.scalar(select(SubscriptionModel).where(SubscriptionModel.org_id == ORG))
    old = reservation(sub, "trace", cap=1)
    old.update(now=end - timedelta(seconds=20), expires=end)
    assert await DecisionLedger(db_session).reserve(**old)
    await seed_trace(input="Question", output="Reply", session_id=None)
    await drain(db_session, worker)
    assert (await db_session.get(DecisionUsageModel, old["scan_id"])).status == "released"
    receipt = (
        await db_session.scalars(select(DecisionUsageModel).where(DecisionUsageModel.status == "settled"))
    ).one()
    assert receipt.period_start == end + timedelta(days=90)
    await seed_trace(input="Second", output="Reply", session_id=None)
    await drain(db_session, worker)
    assert len(worker.provider.calls) == 1


async def test_stale_local_subscription_cache_cannot_extend_an_old_period(db_session, worker, monkeypatch):
    end = await offline(db_session)
    async with redis.from_url(settings.REDIS_URL, decode_responses=True) as client:
        usage = UsageService(client, db_session)
        cached = await usage.refresh_subscription_cache(ORG)
        assert cached.current_period_end == end
        monkeypatch.setattr(settings, "APP_ENV", Environment.DEVELOPMENT)
        monkeypatch.setattr(settings, "AUTH_ENABLED", False)
        await usage.check_and_increment(ORG, "traces", project_id=PROJECT)
        await db_session.commit()
        current = await usage.get_current_usage(ORG)
        assert current.period_start == end + timedelta(days=90) and current.traces == 1


@pytest.mark.parametrize("plan", [SubscriptionPlan.HOBBY, SubscriptionPlan.STARTUP, SubscriptionPlan.ENTERPRISE])
async def test_local_server_never_renews_other_plans(local, api, db_session, plan):
    end = await offline(db_session, plan=plan)
    # The caller is an admin, even on Hobby. Only the stored plan is authoritative.
    api.headers["X-Subscription-Plan"] = "DEVELOPMENT"
    response = await api.post(API + "/estimate", json={"policy": {"cap": 1}})
    if plan == SubscriptionPlan.HOBBY:
        assert response.status_code == 403
        assert (await api.get(API)).status_code == 403
        with pytest.raises(AuthorizationError):
            await subscription(db_session, PROJECT, lock=True)
    else:
        assert response.status_code == 200 and response.json()["plan"] == plan
        with pytest.raises(PeriodTransition):
            await subscription(db_session, PROJECT, lock=True)
    body = dict(policy={"cap": 1}, expected_version=0, consent=CONSENT, estimate_id="c" * 64)
    result = await api.post(API + "/start", headers=headers(), json=body)
    assert result.status_code == (403 if plan == SubscriptionPlan.HOBBY else 409)
    sub = await BillingRepository(db_session).get_subscription_by_org(ORG)
    assert sub.plan == plan and sub.current_period_end == end


async def test_hobby_downgrade_wins_over_a_stale_local_preview(local, api, db_session):
    end = await offline(db_session)
    policy = {"cap": 3}
    quote = (await api.post(API + "/estimate", json={"policy": policy})).json()
    async with async_session_factory.begin() as writer:
        await BillingRepository(writer).update_subscription(ORG, plan=SubscriptionPlan.HOBBY)
    body = dict(policy=policy, expected_version=0, consent=CONSENT, estimate_id=quote["estimate_id"])
    assert (await api.post(API + "/start", headers=headers(), json=body)).status_code == 403
    with pytest.raises(AuthorizationError):
        await subscription(db_session, PROJECT, lock=True)
    sub = await BillingRepository(db_session).get_subscription_by_org(ORG)
    assert sub.plan == SubscriptionPlan.HOBBY and sub.current_period_end == end


@pytest.mark.parametrize("environment", [Environment.DEVELOPMENT, Environment.STAGING, Environment.PRODUCTION])
async def test_development_plan_cannot_renew_on_authenticated_servers(db_session, monkeypatch, environment):
    end = await offline(db_session)
    monkeypatch.setattr(settings, "APP_ENV", environment)
    monkeypatch.setattr(settings, "AUTH_ENABLED", True)
    with pytest.raises(AuthorizationError):
        await subscription(db_session, PROJECT, lock=True)
    sub = await BillingRepository(db_session).get_subscription_by_org(ORG)
    assert sub.current_period_end == end


@pytest.mark.parametrize("fields", [{"status": SubscriptionStatus.CANCELED}, {"stripe_customer_id": "cus_test"}])
async def test_inactive_or_stripe_linked_development_is_not_renewed(local, db_session, fields):
    end = await offline(db_session, **fields)
    with pytest.raises((AuthorizationError, PeriodTransition)):
        await subscription(db_session, PROJECT, lock=True)
    sub = await BillingRepository(db_session).get_subscription_by_org(ORG)
    assert sub.current_period_end == end

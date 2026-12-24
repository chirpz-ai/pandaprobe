"""Settlement, concurrency and Stripe projection with no live external services."""

import asyncio
from datetime import datetime, UTC, timedelta
from uuid import uuid4

import pytest
import redis.asyncio as redis
from sqlalchemy import select, func, delete

from app.core.billing.plans import overage_by_item
from app.infrastructure.db.models import SubscriptionModel, MinerPolicyModel, DecisionUsageModel, UsageRecordModel
from app.infrastructure.db.engine import async_session_factory
from app.infrastructure.db.repositories.decision_usage_repo import DecisionLedger
from app.infrastructure.db.repositories.billing_repo import BillingRepository
from app.services.billing_reporting_service import BillingReportingService
from app.services.billing_service import get_billing_overview
from app.services.usage_service import UsageService
from app.registry.exceptions import ConflictError
from app.registry.settings import settings

from .conftest import TEST_PROJECT_ID as PROJECT, TEST_ORG_ID as ORG


@pytest.fixture
async def subscription(db_session):
    db_session.add(MinerPolicyModel(project_id=PROJECT))
    await db_session.commit()
    return await db_session.scalar(select(SubscriptionModel).where(SubscriptionModel.org_id == ORG))


def reservation(sub, kind, cap=None):
    now = datetime.now(UTC)
    return dict(
        project=PROJECT,
        sub=sub,
        kind=kind,
        origin="live",
        scan_id=uuid4().hex,
        lease=uuid4(),
        now=now,
        expires=now + timedelta(minutes=1),
        cap=cap,
    )


async def test_competing_trace_session_last_slot(db_session, subscription):
    async def compete(kind):
        async with async_session_factory.begin() as db:
            return await DecisionLedger(db).reserve(**reservation(subscription, kind, 1))

    assert sum(await asyncio.gather(compete("trace"), compete("session"))) == 1
    ledger = DecisionLedger(db_session)
    with pytest.raises(ConflictError):
        await ledger.check_close(ORG, subscription.current_period_start)
    assert await ledger.expire(datetime.now(UTC) + timedelta(minutes=5)) == 1
    assert await ledger.reserve(**reservation(subscription, "trace", 1))


async def test_settlement_reconciliation_and_invoice(db_session, subscription):
    sub = subscription
    sub.stripe_customer_id = "cus_test"
    ledger = DecisionLedger(db_session)
    async with redis.from_url(settings.REDIS_URL, decode_responses=True) as r:
        svc = UsageService(r, db_session)
        await svc.delete_usage_key(ORG, sub.current_period_start)
        await svc.check_and_increment(ORG, "traces", 100_000, project_id=PROJECT)
        for kind in ("trace", "trace", "trace", "session"):
            params = reservation(sub, kind, 4)
            assert await ledger.reserve(**params)
            assert await ledger.reserve(**params)
            assert await ledger.settle(PROJECT, sub, params["scan_id"], params["lease"], params["now"])
            assert not await ledger.settle(PROJECT, sub, params["scan_id"], uuid4(), params["now"])
            assert await ledger.reserve(**{**params, "lease": uuid4()})
        assert not await ledger.reserve(**reservation(sub, "trace", 4))
        await db_session.commit()
        await svc.sync_to_database(ORG)
        await db_session.commit()
        summary = await svc.get_current_usage(ORG)
        assert (
            summary.traces,
            summary.decision_trace_evals,
            summary.decision_session_evals,
            summary.total_events,
        ) == (100000, 3, 1, 100004)
        overview = await get_billing_overview(ORG, db_session, r)
        assert overview.miner_events == 4 and overview.projects[0]["traces"] == 100000 and overview.overage_events == 4
        # Simulate cache loss and a legacy writer saving exactly the original counters.
        await svc.delete_usage_key(ORG, sub.current_period_start)
        repo = BillingRepository(db_session)
        await repo.upsert_usage_counters(ORG, sub.current_period_start, sub.current_period_end, trace_count=100000)
        await svc.sync_to_database(ORG)
        assert (await svc.get_current_usage(ORG)).total_events == 100004
        report = await BillingReportingService(db_session).stage(
            await repo.get_subscription_by_org(ORG), sub.current_period_start
        )
        assert set(report.requests) == {"events"} and report.requests["events"]["amount"] == 2
        assert report.snapshot_counts["decision_session_evals"] == 1
        assert (
            await BillingReportingService(db_session).stage(
                await repo.get_subscription_by_org(ORG), sub.current_period_start
            )
            is None
        )
        await svc.delete_usage_key(ORG, sub.current_period_start)


async def test_closed_or_released_lease_cannot_bill(db_session, subscription):
    ledger = DecisionLedger(db_session)
    params = reservation(subscription, "trace")
    assert await ledger.reserve(**params)
    await ledger.release(PROJECT, params["scan_id"], params["lease"])
    with pytest.raises(ConflictError):
        await ledger.settle(PROJECT, subscription, params["scan_id"], params["lease"], params["now"])
    assert await ledger.reserve(**params)
    await BillingRepository(db_session).mark_billed(ORG, subscription.current_period_start, "inv_test")
    with pytest.raises(ConflictError):
        await ledger.settle(PROJECT, subscription, params["scan_id"], params["lease"], params["now"])


async def test_meter_drift_repair_caps_and_origin_charts(db_session, subscription):
    from sqlalchemy import update
    from app.infrastructure.db.models import DecisionUsageDayModel as Day, MinerMeterModel as Meter
    from app.infrastructure.db.repositories.miner_maintenance_repo import reconcile_meters
    from app.services.miner_usage_service import MinerUsage

    db = db_session
    p = await db.get(MinerPolicyModel, PROJECT)
    p.policy = {"cap": 20}
    await db.commit()
    ledger = DecisionLedger(db)
    async with redis.from_url(settings.REDIS_URL, decode_responses=True) as r:
        service = MinerUsage(db, r, PROJECT)
        for index in range(1, 21):
            params = reservation(subscription, "session" if index % 5 == 0 else "trace", 20)
            params["origin"] = "backfill" if index % 2 else "catch_up" if index % 4 == 0 else "live"
            assert await ledger.reserve(**params)
            assert await ledger.settle(PROJECT, subscription, params["scan_id"], params["lease"], params["now"])
            assert not await ledger.settle(PROJECT, subscription, params["scan_id"], uuid4(), params["now"])
            if index in (15, 16, 19, 20):
                await db.commit()
                report = await service.actual()
                assert report["warning"] == {15: None, 16: 80, 19: 95, 20: 100}[index]
                assert report["remaining"] == report["forecast"]["additional_events"] == 20 - index
                assert report["total_events"] == index and report["reserved"] == 0
        assert report["origins"] == {"live": 5, "catch_up": 5, "backfill": 10}
        assert sum(d["trace"] + d["session"] for d in (await service.actual("backfill"))["daily"]) == 10
        assert report["decision_session_evals"] == 4
        assert not await reconcile_meters(db)
        await db.execute(delete(Day))
        assert (await service.actual())["daily"] == report["daily"]  # fail over before background repair
        assert await reconcile_meters(db) == 1
        assert await db.scalar(select(func.sum(Day.traces))) == 16
        # A balanced but wrongly attributed projection is repaired as well.
        await db.execute(update(Day).where(Day.origin == "backfill").values(traces=Day.traces - 1))
        await db.execute(update(Day).where(Day.origin == "live").values(traces=Day.traces + 1))
        assert await reconcile_meters(db) == 1
        assert (await service.actual())["origins"] == report["origins"]
        await db.execute(delete(Meter))
        # A missing meter cannot extend the cap.
        assert not await ledger.reserve(**reservation(subscription, "trace", 20))
        assert (await service.actual())["total_events"] == 20
        assert not await reconcile_meters(db)


async def test_operational_receipts_compact_once_and_retain_unknowns(db_session, subscription):
    from sqlalchemy import update
    from app.infrastructure.db.models import DecisionAttemptModel as Attempt, DecisionAttemptDayModel as Archive
    from app.infrastructure.db.repositories.miner_maintenance_repo import compact_attempts
    from app.services.miner_usage_service import MinerUsage

    db = db_session
    start = subscription.current_period_start - timedelta(days=5)
    subscription.current_period_start = start
    await db.execute(update(UsageRecordModel).where(UsageRecordModel.org_id == ORG).values(period_start=start))
    await db.commit()
    ledger = DecisionLedger(db)
    for _ in range(2):
        p = reservation(subscription, "session")
        assert await ledger.reserve(**p)
        assert await ledger.settle(PROJECT, subscription, p["scan_id"], p["lease"], p["now"])
        for j, status in enumerate(("timeout", "published", "corrected")):
            db.add(
                Attempt(
                    id=uuid4(),
                    project_id=PROJECT,
                    scan_id=p["scan_id"],
                    model="test",
                    bundle="bundle",
                    price_revision="v1",
                    period_start=start,
                    retry=j == 1,
                    estimated_tokens=120,
                    input_tokens=100 if j else None,
                    cost_nano_usd=10000 if j else None,
                    outcome=status,
                    created_at=datetime.now(UTC) - timedelta(days=3 if j != 2 else 0),
                )
            )
    await db.commit()
    async with redis.from_url(settings.REDIS_URL, decode_responses=True) as r:
        service = MinerUsage(db, r, PROJECT)

        def figures(report):
            return tuple(report[k] for k in ("failed", "retried", "corrected", "total_events"))

        assert figures(await service.actual()) == (2, 2, 2, 2)
        assert await compact_attempts(db, 1) == 1
        await db.rollback()
        assert not await db.scalar(select(func.count()).select_from(Archive))

        async def run_batch():
            async with async_session_factory.begin() as other:
                return await compact_attempts(other, 2)

        assert sum(await asyncio.gather(run_batch(), run_batch())) == 4
        assert await compact_attempts(db) == 0
        assert await db.scalar(select(func.count()).select_from(Attempt)) == 2
        assert await db.scalar(select(func.sum(Archive.unknown_usage))) == 2
        assert await db.scalar(select(func.sum(Archive.input_tokens))) == 200
        assert await db.scalar(select(func.sum(Archive.cost_nano_usd))) == 20000
        assert figures(await service.actual()) == (2, 2, 2, 2)


async def test_project_checkpoint_restores_original_counts_after_cache_loss(db_session, subscription):
    """A decision-only cache rebuild must not start the original meters at one."""
    from app.infrastructure.db.models import ProjectModel

    period = subscription.current_period_start
    other = uuid4()
    db_session.add(ProjectModel(id=other, org_id=ORG, name="another-project"))
    await db_session.commit()
    async with redis.from_url(settings.REDIS_URL, decode_responses=True) as r:
        svc = UsageService(r, db_session)
        await svc.delete_usage_key(ORG, period)
        await svc.check_and_increment(ORG, "traces", 7, project_id=PROJECT)
        await svc.check_and_increment(ORG, "trace_evals", 6, project_id=PROJECT)
        await svc.check_and_increment(ORG, "session_evals", 4, project_id=other)
        await svc.rollback_increment(ORG, "session_evals", 1, project_id=other)
        data = reservation(subscription, "trace")
        ledger = DecisionLedger(db_session)
        assert await ledger.reserve(**data)
        assert await ledger.settle(PROJECT, subscription, data["scan_id"], data["lease"], data["now"])
        await svc.sync_to_database(ORG)
        await db_session.commit()
        await svc.delete_usage_key(ORG, period)
        await svc.sync_to_database(ORG)
        await db_session.commit()
        assert set(await r.hgetall(svc._usage_key(ORG, period))) == {"decision_trace_evals", "decision_session_evals"}
        summary = await get_billing_overview(ORG, db_session, r)
        assert summary.total_events == 17 and summary.miner_events == 1
        rows = {row["project_id"]: row for row in summary.projects}
        assert rows[str(PROJECT)]["traces"] == 7 and rows[str(other)]["session_evals"] == 3

        async def add():
            async with async_session_factory() as db:
                return await UsageService(r, db).check_and_increment(ORG, "traces", project_id=PROJECT)

        assert sorted(await asyncio.gather(*(add() for _ in range(8)))) == list(range(8, 16))
        await svc.sync_to_database(ORG)
        await db_session.commit()
        await svc.delete_usage_key(ORG, period)
        await db_session.execute(delete(ProjectModel).where(ProjectModel.id == other))
        await db_session.commit()
        assert await svc.check_and_increment(ORG, "trace_evals", 1, project_id=PROJECT) == 7
        summary = await get_billing_overview(ORG, db_session, r)
        assert summary.total_events == 26 and summary.miner_events == 1
        rows = {row["project_id"]: row for row in summary.projects}
        assert rows[str(other)]["name"] == "Deleted project" and rows[str(other)]["session_evals"] == 3
        assert rows[str(PROJECT)]["traces"] == 15 and rows[str(PROJECT)]["trace_evals"] == 7
        await svc.delete_usage_key(ORG, period)


async def test_billing_snapshot_matches_a_concurrent_settlement_and_deleted_project(
    db_session, subscription, monkeypatch
):
    from app.infrastructure.db.models import ProjectModel

    other = uuid4()
    db_session.add(ProjectModel(id=other, org_id=ORG, name="later deleted"))
    await db_session.flush()
    db_session.add(MinerPolicyModel(project_id=other))
    await db_session.commit()
    read = DecisionLedger.organization_projects

    async def concurrent(self, org, period, expected):
        assert expected == (0, 0)
        async with async_session_factory.begin() as writer:
            ledger = DecisionLedger(writer)
            for project, kind in [(PROJECT, "trace"), (other, "session")]:
                data = {**reservation(subscription, kind), "project": project}
                assert await ledger.reserve(**data)
                assert await ledger.settle(project, subscription, data["scan_id"], data["lease"], data["now"])
        return await read(self, org, period, expected)

    async with redis.from_url(settings.REDIS_URL, decode_responses=True) as r:
        await UsageService(r, db_session).delete_usage_key(ORG, subscription.current_period_start)
        with monkeypatch.context() as patch:
            patch.setattr(DecisionLedger, "organization_projects", concurrent)
            current = await get_billing_overview(ORG, db_session, r)
        assert current.miner_events == current.total_events == 2
        assert sum(row["miner_events"] for row in current.projects) == 2
        assert current.decision_trace_evals.used == current.decision_session_evals.used == 1
        await db_session.execute(delete(ProjectModel).where(ProjectModel.id == other))
        await db_session.commit()
        after = await get_billing_overview(ORG, db_session, r)
        assert after.total_events == after.miner_events == 2
        deleted = next(row for row in after.projects if row["project_id"] == str(other))
        assert deleted["name"] == "Deleted project" and deleted["decision_session_evals"] == 1
        summary = await UsageService(r, db_session).get_current_usage(ORG)
        assert summary.miner_events == summary.total_events == 2
        assert summary.miner.traces == summary.miner.sessions == 1
        assert (await BillingRepository(db_session).list_usage_history(ORG))[0].miner_events == 2


async def test_reconciliation_does_not_lock_a_healthy_settlement_or_overwrite_closed_counts(db_session, subscription):
    from sqlalchemy import update, text

    period = subscription.current_period_start
    ledger = DecisionLedger(db_session)
    assert await ledger.reconcile(ORG, period) == (0, 0)
    async with async_session_factory.begin() as other:
        await other.execute(text("SET LOCAL lock_timeout = '500ms'"))
        writer = DecisionLedger(other)
        data = reservation(subscription, "trace")
        assert await writer.reserve(**data)
        assert await writer.settle(PROJECT, subscription, data["scan_id"], data["lease"], data["now"])
    assert await ledger.reconcile(ORG, period) == (1, 0)
    damage = update(UsageRecordModel).where(UsageRecordModel.org_id == ORG).values(decision_trace_eval_count=7)
    await db_session.execute(damage)
    assert await ledger.reconcile(ORG, period) == (1, 0)
    repo = BillingRepository(db_session)
    assert (await repo.get_current_usage_record(ORG, period)).decision_trace_eval_count == 1
    await repo.mark_billed(ORG, period, "test_invoice")
    await db_session.execute(damage)
    with pytest.raises(ConflictError, match="Closed decision period"):
        await ledger.reconcile(ORG, period)
    assert (await repo.get_current_usage_record(ORG, period)).decision_trace_eval_count == 7


async def test_usage_breakdown_counts_only_miner_settlements_and_preserves_offline_categories(
    db_session, subscription
):
    from sqlalchemy import update
    from app.infrastructure.db.models import MinerMeterModel

    start = subscription.current_period_start
    repo = BillingRepository(db_session)
    await repo.upsert_usage_counters(
        ORG, start, subscription.current_period_end, trace_count=12, session_eval_count=14
    )
    ledger = DecisionLedger(db_session)
    for kind in ("trace", "session"):
        data = reservation(subscription, kind)
        assert await ledger.reserve(**data)
        assert await ledger.settle(PROJECT, subscription, data["scan_id"], data["lease"], data["now"])
    # Simulate a future independent source using the same organization counters.
    await db_session.execute(
        update(DecisionUsageModel).where(DecisionUsageModel.kind == "session").values(source="other")
    )
    await db_session.execute(update(MinerMeterModel).where(MinerMeterModel.project_id == PROJECT).values(sessions=0))
    await db_session.commit()
    async with redis.from_url(settings.REDIS_URL, decode_responses=True) as r:
        svc = UsageService(r, db_session)
        await svc.delete_usage_key(ORG, start)
        await r.hset(svc._usage_key(ORG, start), mapping={"trace_evals": 4, "session_evals": 0})
        await svc.sync_to_database(ORG)
        await db_session.commit()
        await svc.delete_usage_key(ORG, start)
        billing = await get_billing_overview(ORG, db_session, r)
        assert billing.total_events == 18
        assert billing.decision_trace_evals.used == billing.decision_session_evals.used == 1
        assert billing.miner_events == billing.projects[0]["miner_events"] == 1
        assert billing.projects[0]["decision_session_evals"] == 0
        summary = await svc.get_current_usage(ORG)
        assert summary.total_events == 18
        assert summary.miner_events == summary.miner.traces == 1
        assert summary.decision_session_evals == 1 and summary.miner.sessions == 0
        history = (await repo.list_usage_history(ORG))[0]
        assert history.miner_events == 1 and sum(history.counts.values()) == 18


async def test_same_day_period_change_isolates_original_and_decision_counts(db_session, subscription):
    from app.registry.constants import SubscriptionPlan

    repo = BillingRepository(db_session)
    start = subscription.current_period_start
    end = subscription.current_period_end
    second = start + (start.replace(hour=23, minute=59, second=59, microsecond=999999) - start) / 2
    async with redis.from_url(settings.REDIS_URL, decode_responses=True) as r:
        usage = UsageService(r, db_session)
        await usage.delete_usage_key(ORG, start)
        await usage.invalidate_subscription_cache(ORG)
        await usage.check_and_increment(ORG, "traces", 1_100, project_id=PROJECT)
        ledger = DecisionLedger(db_session)
        data = reservation(subscription, "trace")
        assert await ledger.reserve(**data)
        assert await ledger.settle(PROJECT, subscription, data["scan_id"], data["lease"], data["now"])
        await usage.sync_to_database(ORG)
        await repo.mark_billed(ORG, start, "test_invoice")
        await repo.update_subscription(ORG, plan=SubscriptionPlan.HOBBY.value, current_period_start=second)
        await repo.create_usage_record(ORG, second, end)
        await db_session.commit()
        await usage.refresh_subscription_cache(ORG)
        assert (await usage.get_current_usage(ORG)).total_events == 0
        assert await usage.check_and_increment(ORG, "traces", 5, project_id=PROJECT) == 5
        await usage.rollback_increment(ORG, "traces", 1, project_id=PROJECT)
        await usage.sync_to_database(ORG)
        await usage.sync_to_database(ORG, period_start=start, period_end=end)
        await db_session.commit()
        before = await usage.get_period_counts(ORG, start)
        assert before["traces"] == 1_100 and before["decision_trace_evals"] == 1
        current = await get_billing_overview(ORG, db_session, r)
        assert current.total_events == current.projects[0]["traces"] == 4 and current.miner_events == 0
        await usage.delete_usage_key(ORG, second)
        await usage.invalidate_subscription_cache(ORG)
        assert await usage.check_and_increment(ORG, "traces", project_id=PROJECT) == 5
        await usage.delete_usage_key(ORG, start)
        assert (await usage.get_current_usage(ORG)).total_events == 5
        await usage.delete_usage_key(ORG, second)
        await usage.invalidate_subscription_cache(ORG)


async def test_warm_meter_enforces_cap_across_writers_and_rollbacks(db_session, subscription):
    """Exercise first-time admission under a shared, already-existing meter."""
    from app.infrastructure.db.models import MinerMeterModel as Meter

    ledger = DecisionLedger(db_session)
    meter = await ledger.meter(PROJECT, subscription.current_period_start)
    await db_session.commit()
    # An accepted reservation and a later failed write are a single unit of work.
    async with async_session_factory() as db:
        first = reservation(subscription, "session", 3)
        assert await DecisionLedger(db).reserve(**first)
        await db.rollback()
    assert await db_session.get(DecisionUsageModel, first["scan_id"]) is None
    assert await ledger.balance(PROJECT, subscription) == (0, 0, 0)

    async def compete(params):
        async with async_session_factory.begin() as db:
            return await DecisionLedger(db).reserve(**params)

    requests = [reservation(subscription, ("trace", "session")[n % 2], 3) for n in range(18)]
    async with asyncio.timeout(10):
        accepted = await asyncio.gather(*(compete(p) for p in requests))
    winners = [p for p, ok in zip(requests, accepted, strict=True) if ok]
    assert len(winners) == 3
    assert await ledger.balance(PROJECT, subscription) == (0, 0, 3)
    assert await db_session.scalar(select(func.count()).select_from(DecisionUsageModel)) == 3
    for p in winners:
        assert await ledger.reserve(**p)
        assert not await ledger.reserve(**{**p, "lease": uuid4()})
        assert await ledger.settle(PROJECT, subscription, p["scan_id"], p["lease"], datetime.now(UTC))
    traces = sum(p["kind"] == "trace" for p in winners)
    assert (meter.traces, meter.sessions, meter.reserved) == (traces, 3 - traces, 0)
    assert not await ledger.reserve(**reservation(subscription, "session", 3))
    assert await ledger.reconcile(ORG, subscription.current_period_start) == (traces, 3 - traces)


async def test_warm_meter_reservation_is_idempotent_for_competing_leases(db_session, subscription):
    ledger = DecisionLedger(db_session)
    meter = await ledger.meter(PROJECT, subscription.current_period_start)
    await db_session.commit()
    common = reservation(subscription, "trace", 4)

    async def compete(lease):
        async with async_session_factory.begin() as db:
            return await DecisionLedger(db).reserve(**{**common, "lease": lease})

    leases = [uuid4() for _ in range(8)]
    async with asyncio.timeout(10):
        results = await asyncio.gather(*(compete(token) for token in leases))
    assert sum(results) == 1
    lease = leases[results.index(True)]
    assert await ledger.reserve(**{**common, "lease": lease})
    assert meter.reserved == 1
    with pytest.raises(ConflictError, match="Invalid scan ownership"):
        await ledger.reserve(**{**common, "kind": "session"})
    with pytest.raises(ConflictError, match="Expired or stale"):
        await ledger.settle(PROJECT, subscription, common["scan_id"], uuid4(), datetime.now(UTC))
    assert await ledger.settle(PROJECT, subscription, common["scan_id"], lease, datetime.now(UTC))
    assert (meter.traces, meter.sessions, meter.reserved) == (1, 0, 0)
    assert await db_session.scalar(select(func.count()).select_from(DecisionUsageModel)) == 1


async def test_close_expires_multiple_pages_without_a_worker(subscription, db_session):
    """A crashed fleet cannot leave a closing period stuck on the first page."""
    from app.infrastructure.db.models import MinerMeterModel as Meter

    db = db_session
    now = datetime.now(UTC)
    period = subscription.current_period_start
    db.add(Meter(project_id=PROJECT, period_start=period, reserved=521))
    db.add_all(
        [
            DecisionUsageModel(
                scan_id=uuid4().hex,
                reservation=uuid4(),
                org_id=ORG,
                project_id=PROJECT,
                source="miner",
                origin="live",
                kind="trace" if n % 2 else "session",
                status="reserved",
                period_start=period,
                period_end=subscription.current_period_end,
                reserved_at=now - timedelta(minutes=2),
                expires_at=now - timedelta(minutes=1),
            )
            for n in range(521)
        ]
    )
    await db.commit()
    ledger = DecisionLedger(db)
    await ledger.check_close(ORG, period)
    assert await db.scalar(select(Meter.reserved)) == 0
    assert (
        await db.scalar(
            select(func.count())
            .select_from(DecisionUsageModel)
            .where(
                DecisionUsageModel.status == "released",
                DecisionUsageModel.reservation.is_(None),
                DecisionUsageModel.expires_at.is_(None),
            )
        )
        == 521
    )
    assert await ledger.expire(now) == 0
    assert await ledger.reconcile(ORG, period) == (0, 0)


async def test_expiry_skips_replacement_and_settled_scans(subscription, db_session, monkeypatch):
    """Competing leases can change while expiration waits to lock the meter."""
    from app.infrastructure.db.models import MinerMeterModel as Meter

    db = db_session
    ledger = DecisionLedger(db)
    trace = reservation(subscription, "trace")
    session = reservation(subscription, "session")
    for params in (trace, session):
        assert await ledger.reserve(**params)
    await db.commit()
    cutoff = datetime.now(UTC) + timedelta(minutes=5)
    new_lease = uuid4()
    original = ledger.meter

    async def replace_then_lock(*key):
        async with async_session_factory.begin() as other:
            peer = DecisionLedger(other)
            assert await peer.reserve(
                **{**trace, "now": cutoff, "expires": cutoff + timedelta(minutes=1), "lease": new_lease}
            )
            assert await peer.settle(PROJECT, subscription, session["scan_id"], session["lease"], session["now"])
        return await original(*key)

    monkeypatch.setattr(ledger, "meter", replace_then_lock)
    assert await ledger.expire(cutoff) == 0
    receipt = await db.get(DecisionUsageModel, trace["scan_id"], populate_existing=True)
    assert receipt.reservation == new_lease
    assert (await db.execute(select(Meter.reserved, Meter.sessions))).one() == (1, 1)


async def test_attempt_activity_follows_period_across_rollover_and_compaction(db_session, subscription):
    """The attempt's authorized period, including the fallback for old rows, survives archiving."""
    from sqlalchemy import update

    from app.infrastructure.db.models import DecisionAttemptModel as Attempt
    from app.infrastructure.db.repositories.miner_maintenance_repo import compact_attempts
    from app.services.miner_usage_service import MinerUsage

    db = db_session
    start = datetime.now(UTC) - timedelta(days=7)
    subscription.current_period_start = start
    await db.execute(update(UsageRecordModel).where(UsageRecordModel.org_id == ORG).values(period_start=start))
    await db.commit()
    ledger = DecisionLedger(db)
    p = reservation(subscription, "trace")
    assert await ledger.reserve(**p)
    assert await ledger.settle(PROJECT, subscription, p["scan_id"], p["lease"], p["now"])
    before = start - timedelta(seconds=1)
    after = start + timedelta(seconds=1)
    # Include a timed-out legacy receipt, a retry which succeeded, a later
    # free correction, and an old-period error observed after the boundary.
    for outcome, period, created, retry in [
        ("timeout", None, before, False),
        ("published", start, after, True),
        ("corrected", start, after, False),
        ("period_closed", start - timedelta(days=30), after, True),
        ("received", start, after, False),
        ("superseded", start, after, False),
    ]:
        db.add(
            Attempt(
                id=uuid4(),
                project_id=PROJECT,
                scan_id=p["scan_id"],
                model="test",
                bundle="bundle",
                price_revision="v1",
                period_start=period,
                retry=retry,
                estimated_tokens=120,
                outcome=outcome,
                created_at=created,
            )
        )
    await db.commit()
    async with redis.from_url(settings.REDIS_URL, decode_responses=True) as r:
        service = MinerUsage(db, r, PROJECT)
        for n in (1, 5, 0):
            actual = await service.actual()
            assert [actual[k] for k in ("failed", "retried", "corrected", "total_events")] == [1, 1, 1, 1]
            assert await compact_attempts(db, n or 1) == n
            await db.commit()
